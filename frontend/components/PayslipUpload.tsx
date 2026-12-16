"use client";

import { useRef, useState } from "react";
import {
  AlertTriangle,
  BadgeCheck,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  FileText,
  Loader2,
  RotateCcw,
  UserCheck,
  XCircle,
} from "lucide-react";
import {
  MAX_UPLOAD_BYTES,
  extractPayslipBatchStream,
  type PayslipBatchExtraction,
  type PayslipMonthSummary,
  type PayslipPipelineEvent,
} from "@/lib/api";
import { useOnboardingStore } from "@/store/useOnboardingStore";

type Evidence = Record<string, any>;

function salaryAmount(value?: number | null) {
  return value == null ? "Unavailable" : `₹${value.toLocaleString("en-IN")}`;
}

// Backend gate & cross-slip batch reasons, in words an applicant can check against their payslips.
const REVIEW_REASON_TEXT: Record<string, string> = {
  ambiguous_salary_total: "The earnings column total needs to be checked against the printed gross salary.",
  monthly_plus_arrears_mismatch: "Monthly pay plus arrears differs from the printed total.",
  invalid_salary_totals: "The gross and net amounts could not be reconciled.",
  earning_items_do_not_sum_to_gross: "The earnings listed don't add up to the gross salary.",
  deduction_items_do_not_sum_to_total: "The deductions listed don't add up to the total deductions.",
  gross_minus_deductions_does_not_equal_net: "Gross salary minus deductions doesn't equal the net pay.",
  gross_salary_missing: "The gross salary couldn't be found.",
  total_deductions_missing: "The total deductions couldn't be found.",
  net_pay_missing: "The net pay couldn't be found.",
  net_exceeds_gross: "The net pay is higher than the gross salary.",
  net_pay_not_positive: "The net pay couldn't be read correctly.",
  period_missing: "The pay month couldn't be found.",
  no_earning_items: "No earnings could be read.",
  insufficient_payslips: "Fewer than 3 monthly payslips were uploaded; upload 3 distinct months for a full average.",
  duplicate_document: "Two uploaded payslips appear to be identical files.",
  duplicate_pay_period: "Two uploaded payslips are for the same salary month.",
  missing_pay_period: "One or more payslips didn't clearly show the salary month and year.",
  employee_mismatch: "Employee name or PAN differs across the uploaded payslips.",
  employer_changed: "Employer name differs across the uploaded payslips.",
  high_salary_variance: "Monthly gross salary varies by more than 25% across the uploaded payslips.",
  slip_requires_review: "One or more payslips had totals that didn't reconcile automatically.",
  slip_extraction_failed: "One or more payslips could not be read cleanly.",
};

function mapReason(r: string): string | undefined {
  if (r.startsWith("llm_ungrounded")) {
    return "Some figures couldn't be matched to the payslip text.";
  }
  return REVIEW_REASON_TEXT[r];
}

function reviewReasons(evidence: Evidence): string[] {
  const raw: string[] = [...(evidence.reviewReasons ?? [])];
  for (const month of (evidence.monthBreakdown ?? []) as PayslipMonthSummary[]) {
    for (const r of month.reviewReasons ?? []) {
      raw.push(r);
    }
  }
  return Array.from(new Set(raw.map(mapReason).filter(Boolean) as string[]));
}

function SingleSlipDetails({ slip }: { slip: PayslipMonthSummary }) {
  const extracted = (slip.extracted ?? {}) as Evidence;
  const breakdown = (extracted.transparentBreakdown ?? {}) as Evidence;
  const earningsList: Array<{ label: string; amount: number | null }> = breakdown.earningsBreakdown ?? [];
  const deductionsList: Array<{ label: string; amount: number | null }> = breakdown.deductionsBreakdown ?? [];
  const sourceLabel =
    slip.extractionSource === "rust_engine"
      ? "Rust Engine"
      : slip.extractionSource === "deterministic"
        ? "Deterministic"
        : "Local AI";

  const textSource = extracted.textSource;
  const ocrLabel =
    textSource === "paddle_vl"
      ? "PaddleOCR-VL-1.6"
      : textSource === "ocr"
        ? "Tesseract OCR"
        : textSource === "pdf_text"
          ? "PDF Text"
          : null;

  return (
    <div className="rounded-md border border-line bg-bg-raised p-2.5 text-[0.75rem]">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 font-medium text-ink">
          <span>{slip.payPeriod || "Unknown period"}</span>
          <span className="text-ink-muted">({slip.filename})</span>
        </div>
        <div className="flex items-center gap-2">
          <span className="rounded bg-white px-2 py-0.5 text-[0.6875rem] border border-line text-ink-muted">
            {sourceLabel}
          </span>
          {ocrLabel && (
            <span className="rounded bg-white px-2 py-0.5 text-[0.6875rem] border border-line text-ink-muted">
              {ocrLabel}
            </span>
          )}
          {slip.extractionConfidence != null && (
            <AccuracyBadge pct={Math.round(slip.extractionConfidence * 100)} />
          )}
          {slip.reviewRequired ? (
            <span className="text-warning font-medium">Needs check</span>
          ) : (
            <span className="text-success font-medium">Verified</span>
          )}
        </div>
      </div>

      <div className="mt-1.5 grid grid-cols-3 gap-2 text-[0.75rem]">
        <div>Gross: <strong>{salaryAmount(slip.grossSalary)}</strong></div>
        <div>Deductions: <strong>{salaryAmount(slip.totalDeductions)}</strong></div>
        <div>Net: <strong>{salaryAmount(slip.netSalary)}</strong></div>
      </div>

      {breakdown.otherGrossAmounts?.length > 0 && (
        <p className="mt-1 text-warning">
          Other gross amounts printed on the slip — {breakdown.otherGrossAmounts.map(salaryAmount).join(", ")}
        </p>
      )}
      {breakdown.amountSources?.netSalary === "computed_from_gross_minus_deductions" && (
        <p className="mt-1 text-ink-muted">Net pay calculated from gross minus deductions.</p>
      )}
      {(earningsList.length > 0 || deductionsList.length > 0) && (
        <div className="mt-2 grid gap-2 border-t border-line pt-2 sm:grid-cols-2">
          {earningsList.length > 0 && (
            <div>
              <div className="font-medium text-ink-muted mb-0.5">Earnings</div>
              {earningsList.map((item, idx) => (
                <div key={idx} className="flex justify-between">
                  <span>{item.label}</span>
                  <span className="font-mono">₹{(item.amount ?? 0).toLocaleString("en-IN")}</span>
                </div>
              ))}
            </div>
          )}
          {deductionsList.length > 0 && (
            <div>
              <div className="font-medium text-ink-muted mb-0.5">Deductions</div>
              {deductionsList.map((item, idx) => (
                <div key={idx} className="flex justify-between text-danger">
                  <span>{item.label}</span>
                  <span className="font-mono">
                    {(item.amount ?? 0) < 0 ? "+" : "-"}₹{Math.abs(item.amount ?? 0).toLocaleString("en-IN")}
                  </span>
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function Breakdown({ evidence }: { evidence: Evidence }) {
  const [expanded, setExpanded] = useState(true);
  const evaluated = (evidence.evaluated ?? {}) as Evidence;
  const months: PayslipMonthSummary[] = evidence.monthBreakdown ?? [];
  const isBatch = months.length > 0;
  const included = evidence.verifiedSlipCount ?? evidence.slipCount ?? months.length;
  const hasAverage = !isBatch || included > 0;

  // Support both batch (3-slip average) and legacy single-slip persisted state.
  const breakdown = (evidence.transparentBreakdown ?? {}) as Evidence;
  const metadata = (breakdown.employeeMetadata ?? {}) as Evidence;

  const avgGross = Number(
    evaluated.monthlyGrossSalary ?? evidence.averageGrossSalary ?? evidence.grossSalary ?? 0,
  );
  const avgNet = Number(
    evaluated.monthlyNetSalary ?? evidence.averageNetSalary ?? breakdown.monthlyNetSalary ?? evidence.netSalary ?? 0,
  );
  const annualGross = Number(
    evaluated.annualGrossSalary ?? evidence.annualGrossProjection ?? avgGross * 12,
  );
  const paymentMethod = String(
    evaluated.salaryPaymentMethod ?? evidence.salaryPaymentMethod ?? "Bank Account",
  );
  const verified = evidence.reviewRequired === false;
  const employerName = evidence.employerName ?? metadata.employerName;
  const applicantName = evidence.applicantName ?? metadata.applicantName;
  const panNumber = evidence.panNumber ?? metadata.panNumber;

  return (
    <div className="rounded-lg border border-line bg-white p-3.5 text-[0.8125rem] text-ink">
      <div className="flex items-center justify-between font-semibold">
        <span>
          {isBatch
            ? `Payslip Summary (${included} of ${months.length} slips included)`
            : "Payslip Transparency Breakdown"}
        </span>
        <button type="button" onClick={() => setExpanded(!expanded)} className="text-[0.75rem] text-brand-600 underline">
          {expanded ? "Hide details" : "Show details"}
        </button>
      </div>

      <div className="mt-2 grid grid-cols-2 gap-2 text-[0.8125rem] sm:grid-cols-4">
        <div>
          <span className="text-ink-muted block text-[0.75rem]">Avg Monthly Gross</span>
          <span className={`font-semibold ${verified ? "text-success" : "text-warning"}`}>
            {salaryAmount(hasAverage ? avgGross : null)}
          </span>
        </div>
        <div>
          <span className="text-ink-muted block text-[0.75rem]">Avg Monthly Net</span>
          <span className={`font-semibold ${verified ? "text-success" : "text-warning"}`}>
            {salaryAmount(hasAverage ? avgNet : null)}
          </span>
        </div>
        <div>
          <span className="text-ink-muted block text-[0.75rem]">Annual Gross Projection</span>
          <span className="font-semibold">{salaryAmount(hasAverage ? annualGross : null)}</span>
        </div>
        <div>
          <span className="text-ink-muted block text-[0.75rem]">Salary Receive Mode</span>
          <span className="font-semibold">{paymentMethod}</span>
        </div>
      </div>

      {isBatch && included > 1 && (
        <div className="mt-2 flex flex-wrap gap-4 text-[0.75rem] text-ink-muted">
          <span>Gross range: ₹{Number(evidence.minGrossSalary ?? 0).toLocaleString("en-IN")} – ₹{Number(evidence.maxGrossSalary ?? 0).toLocaleString("en-IN")}</span>
          <span>Net range: ₹{Number(evidence.minNetSalary ?? 0).toLocaleString("en-IN")} – ₹{Number(evidence.maxNetSalary ?? 0).toLocaleString("en-IN")}</span>
          <span>Variance: {Number(evidence.grossVariancePct ?? 0).toFixed(1)}%</span>
        </div>
      )}

      {expanded && (
        <div className="mt-3 flex flex-col gap-2.5 border-t border-line pt-3">
          {(employerName || applicantName || panNumber) && (
            <div className="flex flex-wrap gap-x-4 gap-y-1 rounded-md bg-bg-raised p-2 text-[0.75rem]">
              {employerName && <div><strong>Employer:</strong> {employerName}</div>}
              {applicantName && <div><strong>Employee:</strong> {applicantName}</div>}
              {panNumber && <div><strong>PAN:</strong> {panNumber}</div>}
            </div>
          )}

          {isBatch && (
            <div className="flex flex-col gap-2">
              {months.map((slip, idx) => (
                <SingleSlipDetails key={`${slip.filename}-${idx}`} slip={slip} />
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

export function PayslipUpload() {
  const verified = useOnboardingStore((s) => s.payslipVerified);
  const apply = useOnboardingStore((s) => s.applyPayslipExtraction);
  const clear = useOnboardingStore((s) => s.clearPayslipExtraction);

  const inputRef = useRef<HTMLInputElement>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [events, setEvents] = useState<PayslipPipelineEvent[]>([]);
  const [showTrace, setShowTrace] = useState(false);
  // Figures the backend could not verify: shown for the applicant to check, and
  // applied to the application (salary feeds eligibility) only once they confirm.
  const [pending, setPending] = useState<{ evidence: Evidence; filename: string } | null>(null);

  function upsertEvent(ev: PayslipPipelineEvent) {
    setEvents((prev) => {
      const key = `${ev.fileIndex ?? "batch"}:${ev.stepKey}`;
      const idx = prev.findIndex((item) => `${item.fileIndex ?? "batch"}:${item.stepKey}` === key);
      if (idx === -1) return [...prev, ev];
      const next = [...prev];
      next[idx] = ev;
      return next;
    });
  }

  async function upload(fileList: FileList | null) {
    setError(null);
    setPending(null);
    if (!fileList || fileList.length === 0) return;

    const files = Array.from(fileList);
    if (files.length > 3) {
      setError("Upload up to 3 monthly payslip PDFs.");
      return;
    }
    for (const file of files) {
      if (file.size > MAX_UPLOAD_BYTES) {
        setError(`'${file.name}' is ${(file.size / 1_048_576).toFixed(1)} MB. The limit is 5 MB per file.`);
        return;
      }
      if (file.type !== "application/pdf") {
        setError(`'${file.name}' is not a PDF. Upload all payslips as PDF files.`);
        return;
      }
    }

    const label = files.map((f) => f.name).join(", ");
    setEvents([]);
    setShowTrace(false);
    setBusy(true);
    try {
      const result: PayslipBatchExtraction = await extractPayslipBatchStream(files, upsertEvent);
      if (!result.monthBreakdown.some((m) => m.grossSalary != null || m.netSalary != null)) {
        setError("None of the uploaded payslips could be read cleanly. Please upload clearer PDFs.");
        return;
      }
      if (result.reviewRequired === false) {
        apply(result as unknown as Record<string, unknown>, label);
      } else {
        setPending({ evidence: result as unknown as Evidence, filename: label });
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "The payslips could not be parsed.");
    } finally {
      setBusy(false);
      if (inputRef.current) inputRef.current.value = "";
    }
  }

  const shown = verified ?? pending;
  const evidence = (shown?.evidence ?? {}) as Evidence;
  const incomplete = evidence.verifiedSlipCount != null && evidence.verifiedSlipCount < evidence.slipCount;
  const confirmedByApplicant = Boolean(verified) && evidence.reviewRequired !== false;

  return (
    <div className="flex flex-col gap-3 rounded-xl border border-line bg-bg-raised p-4">
      <input
        ref={inputRef}
        id="payslipReport"
        type="file"
        multiple
        accept="application/pdf"
        className="sr-only"
        onChange={(e) => upload(e.target.files)}
      />

      {!shown && (
        <>
          <div className="flex flex-wrap items-center gap-3">
            <button
              type="button"
              onClick={() => inputRef.current?.click()}
              disabled={busy}
              className="flex min-h-[44px] items-center gap-2 rounded-md border border-line bg-white px-4 py-2 text-[0.875rem] text-ink transition-colors hover:border-line-strong disabled:opacity-60"
            >
              {busy ? <Loader2 size={15} aria-hidden className="animate-spin" /> : <FileText size={15} aria-hidden />}
              {busy ? "Reading payslips…" : "Upload 3 Monthly Payslips (PDF)"}
            </button>
            <p className="text-[0.8125rem] text-ink">
              Select up to 3 monthly payslip PDFs to auto-calculate your average Gross & Net salary.
            </p>
          </div>
          <p aria-live="polite" className="sr-only">
            {busy ? "Reading your payslips" : ""}
          </p>
          {busy && events.length > 0 && <PipelineChecklist events={events} />}
        </>
      )}

      {shown && (
        <div className="flex flex-col gap-3">
          <div className="flex flex-wrap items-center gap-2">
            {verified && !confirmedByApplicant && (
              <span className="flex items-center gap-1.5 rounded-full bg-success-bg px-3 py-1 text-[0.8125rem] font-medium text-success">
                <BadgeCheck size={15} aria-hidden />
                Verified via Payslips
              </span>
            )}
            {confirmedByApplicant && (
              <span className="flex items-center gap-1.5 rounded-full bg-bg-raised px-3 py-1 text-[0.8125rem] font-medium text-ink">
                <UserCheck size={15} aria-hidden />
                Confirmed by applicant
              </span>
            )}
            {pending && !verified && (
              <span className="flex items-center gap-1.5 rounded-full bg-warning-bg px-3 py-1 text-[0.8125rem] font-medium text-warning">
                <AlertTriangle size={15} aria-hidden />
                Check these figures
              </span>
            )}
            <span className="numeric text-[0.8125rem] text-ink font-medium">{shown.filename}</span>
            <button
              type="button"
              onClick={() => {
                clear();
                setPending(null);
                setEvents([]);
                setShowTrace(false);
              }}
              className="ml-auto flex min-h-[44px] items-center gap-1.5 text-[0.8125rem] text-brand-600 underline underline-offset-2"
            >
              <RotateCcw size={14} aria-hidden />
              Clear
            </button>
          </div>

          {pending && !verified && (
            <div role="status" className="rounded-lg border border-line bg-warning-bg p-3 text-[0.8125rem] text-ink">
              <p className="font-medium">We read your payslips, please review these notes:</p>
              <ul className="mt-1 list-disc pl-5">
                {reviewReasons(evidence).map((reason) => (
                  <li key={reason}>{reason}</li>
                ))}
              </ul>
              <p className="mt-2">
                {incomplete
                  ? "Only reconciled slips count toward the averages. Enter salary manually or upload clearer copies."
                  : "Compare the averages and monthly figures with your payslips before confirming."}
              </p>
              <div className="mt-2 flex flex-wrap gap-2">
                {!incomplete && (
                  <button
                    type="button"
                    onClick={() => {
                      apply(pending.evidence, pending.filename);
                      setPending(null);
                    }}
                    className="min-h-[44px] rounded-md bg-brand-600 px-4 py-2 font-medium text-white hover:bg-brand-700"
                  >
                    These figures match my payslips
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => setPending(null)}
                  className="min-h-[44px] rounded-md border border-line bg-white px-4 py-2 text-ink hover:border-line-strong"
                >
                  Enter salary manually
                </button>
              </div>
            </div>
          )}

          <Breakdown evidence={evidence} />

          {events.length > 0 && (
            <div className="border-t border-line pt-2">
              <button
                type="button"
                onClick={() => setShowTrace((v) => !v)}
                className="flex items-center gap-1.5 text-[0.8125rem] font-medium text-brand-600 hover:underline"
              >
                {showTrace ? <ChevronUp size={14} aria-hidden /> : <ChevronDown size={14} aria-hidden />}
                {showTrace ? "Hide Pipeline Trace" : `Pipeline Trace (${events.length} steps)`}
              </button>
              {showTrace && (
                <div className="mt-2">
                  <PipelineChecklist events={events} />
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {!shown && !busy && events.length > 0 && (
        <PipelineChecklist events={events} />
      )}

      {error && <p className="text-[0.8125rem] font-medium text-danger">{error}</p>}
    </div>
  );
}

function StepIcon({ status }: { status: PayslipPipelineEvent["status"] }) {
  if (status === "in_progress") {
    return <Loader2 size={14} aria-hidden className="shrink-0 animate-spin text-brand-600" />;
  }
  if (status === "done") {
    return <CheckCircle2 size={14} aria-hidden className="shrink-0 text-success" />;
  }
  if (status === "warning") {
    return <AlertTriangle size={14} aria-hidden className="shrink-0 text-warning" />;
  }
  return <XCircle size={14} aria-hidden className="shrink-0 text-danger" />;
}

function PipelineChecklist({ events }: { events: PayslipPipelineEvent[] }) {
  const groups = new Map<string, { title: string; items: PayslipPipelineEvent[] }>();
  for (const ev of events) {
    const key = ev.fileIndex === null ? "batch" : String(ev.fileIndex);
    const existing = groups.get(key);
    if (existing) {
      existing.items.push(ev);
    } else {
      const title = ev.fileIndex === null ? "Batch Aggregation" : `Payslip ${ev.fileIndex + 1}: ${ev.filename}`;
      groups.set(key, { title, items: [ev] });
    }
  }

  return (
    <div className="flex flex-col gap-2.5 rounded-lg border border-line bg-white p-3">
      {Array.from(groups.entries()).map(([groupKey, group]) => (
        <div key={groupKey} className="flex flex-col gap-1">
          <p className="text-[0.75rem] font-semibold uppercase tracking-wide text-muted">{group.title}</p>
          <ul className="flex flex-col gap-1">
            {group.items.map((ev) => (
              <li
                key={`${groupKey}:${ev.stepKey}`}
                className="flex items-start gap-2 rounded px-1.5 py-1 text-[0.8125rem]"
              >
                <span className="mt-0.5">
                  <StepIcon status={ev.status} />
                </span>
                <span className="flex-1 text-ink">
                  <span className={ev.status === "in_progress" ? "font-medium" : ""}>{ev.label}</span>
                  {ev.detail ? <span className="ml-1.5 text-[0.75rem] text-muted">— {ev.detail}</span> : null}
                </span>
                {ev.accuracyPct != null && <AccuracyBadge pct={ev.accuracyPct} />}
              </li>
            ))}
          </ul>
        </div>
      ))}
    </div>
  );
}

function AccuracyBadge({ pct }: { pct: number }) {
  const tone =
    pct >= 90
      ? "bg-success-bg text-success"
      : pct >= 70
        ? "bg-warning-bg text-warning"
        : "bg-red-50 text-danger";
  return (
    <span className={`shrink-0 rounded-full px-2 py-0.5 text-[0.6875rem] font-semibold numeric ${tone}`}>
      Accuracy {pct}%
    </span>
  );
}
