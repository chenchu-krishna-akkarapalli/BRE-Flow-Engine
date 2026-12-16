import { redactPii } from "./redact";
import type {
  EvaluationResponse,
  OnboardingFormRequest,
  Phase1IncomeCalculationRequest,
  Phase1IncomeCalculationResponse,
  Phase2FoirCalculationResponse,
  ValidationErrorItem,
} from "./types";

const API_BASE = process.env.NEXT_PUBLIC_API_BASE ?? "http://127.0.0.1:8000";
const TENANT_ID = process.env.NEXT_PUBLIC_TENANT_ID ?? "default";

/** A 422 from the backend's discriminated-union validation, mapped to the
 *  step that owns the offending field so the wizard can navigate to it. */
export class FormValidationError extends Error {
  readonly issues: ValidationErrorItem[];
  constructor(issues: ValidationErrorItem[]) {
    super(issues[0]?.msg ?? "The submission failed validation.");
    this.name = "FormValidationError";
    this.issues = issues;
  }
  /** Top-level section the first failure belongs to: identity | address | ... */
  get section(): string | undefined {
    return this.issues[0]?.loc.find(
      (part) => typeof part === "string" && part !== "body",
    ) as string | undefined;
  }
}

export class ApiError extends Error {
  readonly status: number;
  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

export class NetworkOfflineError extends Error {
  constructor(message = "You are currently offline. Please check your internet connection.") {
    super(message);
    this.name = "NetworkOfflineError";
  }
}

export class RequestTimeoutError extends Error {
  readonly timeoutMs: number;
  constructor(timeoutMs: number) {
    super(`Request timed out after ${Math.round(timeoutMs / 1000)} seconds. Please check your connection and try again.`);
    this.name = "RequestTimeoutError";
    this.timeoutMs = timeoutMs;
  }
}

export interface FetchWithRetryOptions extends RequestInit {
  timeoutMs?: number;
  retries?: number;
  retryDelayMs?: number;
}

/**
 * Resilient fetch wrapper with 15s timeout, exponential backoff retries on 5xx or connection drops,
 * and offline pre-flight checks.
 */
export async function fetchWithRetry(
  url: string,
  options: FetchWithRetryOptions = {},
): Promise<Response> {
  const {
    timeoutMs = 15000,
    retries = 2,
    retryDelayMs = 1000,
    ...fetchOptions
  } = options;

  // 1. Offline pre-flight guard
  if (typeof navigator !== "undefined" && navigator.onLine === false) {
    throw new NetworkOfflineError();
  }

  // 2. Set up 15s timeout with AbortController
  const controller = new AbortController();
  let timedOut = false;
  const timeoutId = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, timeoutMs);

  // Link caller-supplied signal if present
  if (fetchOptions.signal) {
    fetchOptions.signal.addEventListener("abort", () => {
      controller.abort(fetchOptions.signal?.reason);
    });
  }

  try {
    const res = await fetch(url, {
      ...fetchOptions,
      signal: controller.signal,
    });
    clearTimeout(timeoutId);

    // Exponential backoff retry on transient 5xx server errors
    if (!res.ok && res.status >= 500 && retries > 0) {
      if (process.env.NODE_ENV !== "production") {
        console.warn(`[API] Server error ${res.status} on ${url}. Retrying in ${retryDelayMs}ms (${retries} attempts left)...`);
      }
      await new Promise((r) => setTimeout(r, retryDelayMs));
      return fetchWithRetry(url, {
        ...options,
        retries: retries - 1,
        retryDelayMs: retryDelayMs * 2,
      });
    }

    return res;
  } catch (err: unknown) {
    clearTimeout(timeoutId);

    if (timedOut) {
      throw new RequestTimeoutError(timeoutMs);
    }

    // If aborted explicitly by caller, don't retry
    if (fetchOptions.signal?.aborted) {
      throw err;
    }

    // Retry transient network errors (TypeError, connection dropped)
    if (retries > 0 && err instanceof Error && err.name !== "AbortError") {
      if (process.env.NODE_ENV !== "production") {
        console.warn(`[API] Network error on ${url}: ${err.message}. Retrying in ${retryDelayMs}ms (${retries} attempts left)...`);
      }
      await new Promise((r) => setTimeout(r, retryDelayMs));
      return fetchWithRetry(url, {
        ...options,
        retries: retries - 1,
        retryDelayMs: retryDelayMs * 2,
      });
    }

    throw err;
  }
}

/** Logging hook — never receives raw PII. */
export function logSubmission(payload: OnboardingFormRequest): void {
  if (process.env.NODE_ENV === "production") return;
  console.info("[onboarding] submitting", redactPii(payload));
}

// In-flight evaluation deduplication map
const inFlightEvaluationMap = new Map<string, Promise<EvaluationResponse>>();

export function evaluateOnboardingForm(
  payload: OnboardingFormRequest,
  signal?: AbortSignal,
  tenantId?: string | null,
): Promise<EvaluationResponse> {
  const cacheKey = JSON.stringify({ payload, tenantId });
  const existing = inFlightEvaluationMap.get(cacheKey);
  if (existing) {
    if (process.env.NODE_ENV !== "production") {
      console.info("[API] Deduplicating concurrent evaluateOnboardingForm request");
    }
    return existing;
  }

  const promise = (async () => {
    logSubmission(payload);

    const response = await fetchWithRetry(`${API_BASE}/api/v1/onboarding/evaluate/form`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Tenant-ID": tenantId || TENANT_ID,
      },
      body: JSON.stringify(payload),
      signal,
    });

    if (response.status === 422) {
      const body = (await response.json()) as { detail?: ValidationErrorItem[] };
      throw new FormValidationError(body.detail ?? []);
    }
    if (!response.ok) {
      throw new ApiError(response.status, `Evaluation failed (${response.status}).`);
    }

    return (await response.json()) as EvaluationResponse;
  })().finally(() => {
    inFlightEvaluationMap.delete(cacheKey);
  });

  inFlightEvaluationMap.set(cacheKey, promise);
  return promise;
}

/** Fetch an export and hand it to the browser as a native download.
 *
 * The endpoint streams a binary with a Content-Disposition filename; fetching
 * it as a blob (rather than navigating) keeps the X-Tenant-ID header on the
 * request, which a plain <a href> could not carry. */
export async function downloadApplicationExport(
  applicationId: string,
  format: "pdf" | "excel",
): Promise<void> {
  const response = await fetchWithRetry(
    `${API_BASE}/api/v1/onboarding/applications/${applicationId}/export?format=${format}`,
    { headers: { "X-Tenant-ID": TENANT_ID } },
  );
  if (!response.ok) {
    throw new ApiError(response.status, `Export failed (${response.status}).`);
  }

  const blob = await response.blob();
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = `flowbre-eligibility-${applicationId}.${format === "pdf" ? "pdf" : "xlsx"}`;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}

// --------------------------------------------------------------------------- //
// Document extraction & OTP verification (add-on.md)
// --------------------------------------------------------------------------- //

export const MAX_UPLOAD_BYTES = 5 * 1024 * 1024;
export const ACCEPTED_UPLOAD_TYPES = ["image/jpeg", "image/png", "application/pdf"];

export interface DocumentExtraction {
  document_type: "pan" | "aadhaar" | "itr";
  filename: string;
  size_bytes: number;
  extracted: Record<string, string | null>;
  populated: boolean;
  // True when the OCR stack was unavailable and the fields came from a
  // filename scan — never present these as read off the document.
  simulated: boolean;
}

// The file is posted, read and discarded; nothing is stored server-side.
export async function extractDocument(
  documentType: "pan" | "aadhaar" | "itr",
  file: File,
): Promise<DocumentExtraction> {
  if (documentType === "itr") {
    const itrRes = await extractItrDocument(file);
    const income = itrRes.data?.taxable_income_and_tax_details?.total_income;
    const taxAndFee = itrRes.data?.taxable_income_and_tax_details?.total_tax_interest_and_fee_payable;
    const pan = itrRes.data?.assessee_info?.pan;
    const name = itrRes.data?.assessee_info?.name;
    const ack = itrRes.data?.return_details?.acknowledgement_number;
    return {
      document_type: "itr",
      filename: file.name,
      size_bytes: file.size,
      populated: true,
      simulated: false,
      extracted: {
        total_income: income !== undefined && income !== null ? String(income) : "",
        total_tax_interest_and_fee_payable: taxAndFee !== undefined && taxAndFee !== null ? String(taxAndFee) : "",
        pan: pan ?? "",
        name: name ?? "",
        acknowledgement_number: ack ?? "",
      },
    };
  }

  const form = new FormData();
  form.append("file", file);

  const response = await fetchWithRetry(
    `${API_BASE}/api/v1/onboarding/documents/${documentType}/extract`,
    { method: "POST", headers: { "X-Tenant-ID": TENANT_ID }, body: form },
  );
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new ApiError(response.status, body?.detail ?? `Extraction failed (${response.status}).`);
  }
  return (await response.json()) as DocumentExtraction;
}

export interface CibilAccountDetail {
  key: string;
  index: number;
  accountType: string;
  status: string;
  isActive: boolean;
  emi: number;
  repaymentTenure?: number | null;
  interestRate?: number | null;
  paymentFrequency?: string | null;
  accountNumber?: string | null;
  memberName?: string | null;
  sanctionedAmount?: number | null;
  currentBalance?: number | null;
  amountOverdue?: number | null;
  worstDpd: number;
  startDate?: string | null;
  endDate?: string | null;
  lastPayment?: string | null;
}

export interface CibilConsumerInfo {
  name: string;
  pan?: string | null;
  dateOfBirth?: string | null;
  gender?: string | null;
  controlNumber?: string | null;
  reportDate?: string | null;
}

export interface CibilAccountsSummary {
  totalAccounts: number;
  activeAccounts: number;
  closedAccounts: number;
  totalBalance: number;
  totalSanctionedAmount: number;
  totalActiveEmi: number;
  totalEmi: number;
}

export interface CibilExtraction {
  success: boolean;
  filename: string;
  size_bytes: number;
  status: string;
  message: string;
  extracted: Record<string, any>;
}

export async function extractCibilReport(file: File): Promise<CibilExtraction> {
  const form = new FormData();
  form.append("file", file);

  const response = await fetchWithRetry(`${API_BASE}/api/v1/onboarding/documents/cibil/extract`, {
    method: "POST",
    headers: { "X-Tenant-ID": TENANT_ID },
    body: form,
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new ApiError(response.status, body?.detail ?? `CIBIL parsing failed (${response.status}).`);
  }
  return (await response.json()) as CibilExtraction;
}

export interface PayslipExtraction {
  filename: string;
  extraction_status: string;
  message: string;
  extracted: Record<string, string | number | boolean | null>;
}

export interface PayslipMonthSummary {
  filename: string;
  extractionStatus: string;
  message: string;
  payPeriod: string | null;
  grossSalary: number | null;
  netSalary: number | null;
  totalDeductions: number | null;
  extractionSource: string | null;
  textSource: string | null;
  extractionConfidence: number | null;
  reviewRequired: boolean;
  reviewReasons: string[];
  extracted: Record<string, unknown>;
}

export interface PayslipBatchExtraction {
  slipCount: number;
  verifiedSlipCount?: number;
  expectedCount: number;
  averageGrossSalary: number;
  averageNetSalary: number;
  averageTotalDeductions: number;
  annualGrossProjection: number;
  minGrossSalary: number;
  maxGrossSalary: number;
  minNetSalary: number;
  maxNetSalary: number;
  grossVariancePct: number;
  salaryPaymentMethod: string;
  employerName: string | null;
  applicantName: string | null;
  panNumber: string | null;
  reviewRequired: boolean;
  reviewReasons: string[];
  monthBreakdown: PayslipMonthSummary[];
  evaluated: Record<string, unknown>;
}

export async function extractPayslipReport(file: File): Promise<PayslipExtraction> {
  const form = new FormData();
  form.append("file", file);

  const response = await fetchWithRetry(`${API_BASE}/api/v1/onboarding/documents/payslip/extract`, {
    method: "POST",
    headers: { "X-Tenant-ID": TENANT_ID },
    body: form,
    // Scanned slips are OCR'd and may reach the local model (cold start up to minutes);
    // matches nginx/gunicorn's timeout. No retries: each one would redo the whole extraction.
    timeoutMs: 420_000,
    retries: 0,
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new ApiError(response.status, body?.detail ?? `Payslip parsing failed (${response.status}).`);
  }
  return (await response.json()) as PayslipExtraction;
}

export async function extractPayslipBatch(files: File[]): Promise<PayslipBatchExtraction> {
  const form = new FormData();
  for (const file of files) {
    form.append("files", file);
  }

  const response = await fetchWithRetry(`${API_BASE}/api/v1/onboarding/documents/payslip/extract-batch`, {
    method: "POST",
    headers: { "X-Tenant-ID": TENANT_ID },
    body: form,
    timeoutMs: 420_000,
    retries: 0,
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new ApiError(response.status, body?.detail ?? `Payslip batch parsing failed (${response.status}).`);
  }
  return (await response.json()) as PayslipBatchExtraction;
}

export interface PayslipPipelineEvent {
  type: "step";
  fileIndex: number | null;
  filename: string;
  stepKey: string;
  label: string;
  status: "in_progress" | "done" | "warning" | "failed";
  detail?: string | null;
  accuracyPct?: number | null;
}

export async function extractPayslipBatchStream(
  files: File[],
  onEvent: (event: PayslipPipelineEvent) => void,
): Promise<PayslipBatchExtraction> {
  const form = new FormData();
  for (const file of files) {
    form.append("files", file);
  }

  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), 420_000);
  let response: Response;
  try {
    response = await fetch(`${API_BASE}/api/v1/onboarding/documents/payslip/extract-batch/stream`, {
      method: "POST",
      headers: { "X-Tenant-ID": TENANT_ID },
      body: form,
      signal: controller.signal,
    });
  } catch (err) {
    clearTimeout(timeoutId);
    if (err instanceof DOMException && err.name === "AbortError") {
      throw new ApiError(504, "The payslip pipeline timed out after 420s.");
    }
    throw err;
  }

  if (!response.ok) {
    clearTimeout(timeoutId);
    const body = await response.json().catch(() => null);
    throw new ApiError(response.status, body?.detail ?? `Payslip batch parsing failed (${response.status}).`);
  }
  if (!response.body) {
    clearTimeout(timeoutId);
    throw new ApiError(500, "Streaming response body was unavailable.");
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let finalResult: PayslipBatchExtraction | null = null;

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });

      let sepIdx = buffer.indexOf("\n\n");
      while (sepIdx !== -1) {
        const rawBlock = buffer.slice(0, sepIdx);
        buffer = buffer.slice(sepIdx + 2);
        for (const line of rawBlock.split("\n")) {
          const trimmed = line.trim();
          if (!trimmed.startsWith("data:")) continue;
          const jsonStr = trimmed.slice(5).trim();
          if (!jsonStr) continue;
          const msg = JSON.parse(jsonStr) as
            | PayslipPipelineEvent
            | { type: "result"; payload: PayslipBatchExtraction }
            | { type: "error"; detail?: string };
          if (msg.type === "step") {
            onEvent(msg);
          } else if (msg.type === "result") {
            finalResult = msg.payload;
          } else if (msg.type === "error") {
            throw new ApiError(422, msg.detail ?? "Payslip pipeline failed.");
          }
        }
        sepIdx = buffer.indexOf("\n\n");
      }
    }
  } finally {
    clearTimeout(timeoutId);
    reader.releaseLock();
  }

  if (!finalResult) {
    throw new ApiError(500, "Payslip stream ended without a final result.");
  }
  return finalResult;
}

export interface CoiExtraction {
  filename: string;
  extraction_status: string;
  message: string;
  extracted: Record<string, unknown>;
}

export async function extractCoiReport(file: File): Promise<CoiExtraction> {
  const form = new FormData();
  form.append("file", file);

  const response = await fetchWithRetry(`${API_BASE}/api/v1/onboarding/documents/coi/extract`, {
    method: "POST",
    headers: { "X-Tenant-ID": TENANT_ID },
    body: form,
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new ApiError(response.status, body?.detail ?? `COI parsing failed (${response.status}).`);
  }
  return (await response.json()) as CoiExtraction;
}

export interface ItrExtraction {
  status: string;
  data: {
    _meta?: { ocr_used: boolean; source: string };
    assessee_info?: {
      pan?: string;
      name?: string;
      address?: string;
      status?: string;
      assessment_year?: string;
      financial_year?: string;
    };
    return_details?: {
      form_number?: string;
      filed_u_s?: string;
      acknowledgement_number?: string;
      date_of_filing?: string;
    };
    taxable_income_and_tax_details?: {
      current_year_business_loss?: number;
      total_income?: number;
      book_profit_under_mat?: number;
      adjusted_total_income_under_amt?: number;
      net_tax_payable?: number;
      interest_and_fee_payable?: number;
      total_tax_interest_and_fee_payable?: number;
      taxes_paid?: number;
      tax_payable_or_refundable?: number;
    };
    accreted_income_and_tax_details?: Record<string, unknown>;
    verification_details?: Record<string, unknown>;
  };
}

export async function extractItrDocument(file: File): Promise<ItrExtraction> {
  const form = new FormData();
  form.append("file", file);

  const response = await fetchWithRetry(`${API_BASE}/api/v1/onboarding/documents/itr/extract`, {
    method: "POST",
    headers: { "X-Tenant-ID": TENANT_ID },
    body: form,
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new ApiError(response.status, body?.detail ?? `ITR parsing failed (${response.status}).`);
  }
  return (await response.json()) as ItrExtraction;
}

export interface OtpChallenge {
  challenge_id: string;
  channel: "email" | "mobile";
  sent_to: string;
  expires_in_seconds: number;
  demo_code?: string | null;
}

export async function sendOtp(channel: "email" | "mobile", target: string): Promise<OtpChallenge> {
  const response = await fetchWithRetry(`${API_BASE}/api/v1/onboarding/verification/otp/send`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Tenant-ID": TENANT_ID },
    body: JSON.stringify({ channel, target }),
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new ApiError(response.status, body?.detail ?? `Could not send a code (${response.status}).`);
  }
  return (await response.json()) as OtpChallenge;
}

export async function verifyOtp(
  challengeId: string,
  code: string,
): Promise<{ verified: boolean; attempts_remaining: number }> {
  const response = await fetchWithRetry(`${API_BASE}/api/v1/onboarding/verification/otp/verify`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Tenant-ID": TENANT_ID },
    body: JSON.stringify({ challenge_id: challengeId, code }),
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new ApiError(response.status, body?.detail ?? `Verification failed (${response.status}).`);
  }
  return (await response.json()) as { verified: boolean; attempts_remaining: number };
}

export async function calculatePhase1Income(
  payload: Phase1IncomeCalculationRequest,
): Promise<Phase1IncomeCalculationResponse> {
  const response = await fetchWithRetry(`${API_BASE}/api/v1/onboarding/income/phase1-calculate`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Tenant-ID": TENANT_ID,
    },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new ApiError(
      response.status,
      body?.detail ?? `Phase 1 income calculation failed (${response.status}).`,
    );
  }
  return (await response.json()) as Phase1IncomeCalculationResponse;
}

export async function calculatePhase2Foir(params: {
  average_income: number;
  occupation: string;
  existing_emi: number;
}): Promise<Phase2FoirCalculationResponse> {
  const response = await fetchWithRetry(`${API_BASE}/api/v1/onboarding/income/phase2-foir`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Tenant-ID": TENANT_ID,
    },
    body: JSON.stringify(params),
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new ApiError(
      response.status,
      body?.detail ?? `Phase 2 FOIR calculation failed (${response.status}).`,
    );
  }
  return (await response.json()) as Phase2FoirCalculationResponse;
}
