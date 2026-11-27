"use client";

import { useState } from "react";
import {
  Calculator,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Download,
  FileSpreadsheet,
  ShieldAlert,
  TrendingUp,
  XCircle,
} from "lucide-react";
import { downloadApplicationExport } from "@/lib/api";
import { BANK_LABELS } from "@/lib/form-schema";
import { BANK_CODES } from "@/lib/types";
import type { BankCode, BankFoirDetail, EvaluationResponse, RuleOutcome } from "@/lib/types";
import { useOnboardingStore } from "@/store/useOnboardingStore";


function RuleTable({ rules, passed }: { rules: RuleOutcome[]; passed: boolean }) {
  if (rules.length === 0) return null;
  return (
    <div className="mt-3">
      <h4 className={`text-xs font-bold uppercase tracking-wider ${passed ? "text-success" : "text-danger"}`}>
        {passed ? "Passed Rules" : "Rejection Triggers"} ({rules.length})
      </h4>
      <div className="mt-2 overflow-x-auto rounded-xl border border-line bg-bg-raised p-2">
        <table className="w-full min-w-[440px] border-collapse text-xs">
          <thead>
            <tr className="border-b border-line text-left text-ink-subtle">
              <th className="py-2 px-3 font-semibold">Rule & Description</th>
              <th className="py-2 px-3 font-semibold">Applicant Value</th>
              <th className="py-2 px-3 font-semibold">Policy Threshold</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-line">
            {rules.map((rule) => (
              <tr key={rule.rule_id} className="hover:bg-white transition-colors">
                <td className="py-2 px-3">
                  <span className="flex items-start gap-2">
                    {passed ? (
                      <CheckCircle2 size={15} className="mt-0.5 shrink-0 text-success" />
                    ) : (
                      <XCircle size={15} className="mt-0.5 shrink-0 text-danger" />
                    )}
                    <span>
                      <span className="font-bold text-ink">{rule.parameter_name}</span>
                      <span className="numeric ml-2 rounded bg-white px-1.5 py-0.5 text-[0.6875rem] font-bold text-ink-subtle border border-line">
                        {rule.rule_id}
                      </span>
                      {rule.description && (
                        <span className="mt-0.5 block text-ink-muted leading-relaxed font-medium">{rule.description}</span>
                      )}
                    </span>
                  </span>
                </td>
                <td className="numeric py-2 px-3 font-bold text-ink">{rule.user_value}</td>
                <td className="numeric py-2 px-3 text-ink-muted">{rule.limit_value}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

const inr = (n: number) => `₹${Math.round(Number(n)).toLocaleString("en-IN")}`;

/** Phase 3: rate from the bank's CIBIL table and the loan the processed income supports. */
function LoanEligibilityBox({ detail }: { detail: BankFoirDetail }) {
  const covers = detail.covers_required;
  return (
    <div className="rounded-xl border border-brand-200 bg-gradient-to-r from-brand-50/60 via-white to-sky-50/40 p-4 shadow-2xs">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-brand-100 pb-2.5">
        <div className="flex items-center gap-2">
          <div className="flex h-6 w-6 items-center justify-center rounded-lg bg-brand-600 text-white text-xs shadow-2xs">
            <TrendingUp size={13} />
          </div>
          <span className="text-xs font-bold uppercase tracking-wider text-brand-800">
            Phase 3: Loan Eligibility
          </span>
        </div>
        <span className="rounded-full bg-brand-100 px-2.5 py-0.5 text-[0.6875rem] font-bold text-brand-700">
          {detail.roi_scheme} • CIBIL {detail.roi_cibil_band}
        </span>
      </div>

      <div className="mt-3 grid gap-3 sm:grid-cols-4">
        <div className="rounded-lg bg-white p-2.5 border border-line shadow-2xs">
          <span className="text-[0.6875rem] text-ink-subtle font-medium block">
            Rate of Interest ({detail.work_type})
          </span>
          <span className="font-mono text-xs font-bold text-ink">
            {Number(detail.roi_percentage).toFixed(2)}% p.a.
          </span>
        </div>

        <div className="rounded-lg bg-white p-2.5 border border-line shadow-2xs">
          <span className="text-[0.6875rem] text-ink-subtle font-medium block">
            EMI per ₹1 Lakh ({detail.tenure_months} months)
          </span>
          <span className="font-mono text-xs font-bold text-brand-700">
            {inr(detail.emi_per_lakh ?? 0)}
          </span>
        </div>

        <div className="rounded-lg bg-white p-2.5 border border-line shadow-2xs">
          <span className="text-[0.6875rem] text-ink-subtle font-medium block">
            Requested Loan
          </span>
          {detail.loan_amount_required != null ? (
            <span className="font-mono text-xs font-bold text-ink">
              {inr(detail.loan_amount_required)}
              <span className="block text-[0.625rem] text-ink-muted font-medium">
                EMI {inr(detail.required_emi ?? 0)}/mo
              </span>
            </span>
          ) : (
            <span className="text-xs text-ink-muted">Not given</span>
          )}
        </div>

        <div className="rounded-lg bg-emerald-50/80 p-2.5 border border-emerald-200 shadow-2xs">
          <span className="text-[0.6875rem] text-emerald-800 font-bold block">
            Eligible Loan Amount
          </span>
          <span className="font-mono text-sm font-black text-emerald-950">
            {inr(detail.eligible_loan_amount ?? 0)}
          </span>
        </div>
      </div>

      <div className="mt-2.5 text-[0.6875rem] text-ink-subtle flex flex-wrap items-center justify-between gap-1 pt-1 border-t border-brand-100/50">
        <span>
          <strong>Formula:</strong> ₹1,00,000 × {inr(detail.final_processed_income)} ÷{" "}
          {inr(detail.emi_per_lakh ?? 0)} = {inr(detail.eligible_loan_amount ?? 0)}
        </span>
        {covers != null && (
          <span
            className={`px-2 py-0.5 rounded font-bold border ${
              covers
                ? "text-emerald-700 bg-emerald-50 border-emerald-200"
                : "text-danger bg-red-50 border-red-200"
            }`}
          >
            {covers
              ? "✓ Covers requested loan"
              : `✕ Short by ${inr((detail.loan_amount_required ?? 0) - (detail.eligible_loan_amount ?? 0))}`}
          </span>
        )}
      </div>
    </div>
  );
}

function BankCard({ bank, result }: { bank: BankCode; result: EvaluationResponse }) {
  const [open, setOpen] = useState(false);
  const report = result.evaluation_report?.[bank];
  const eligible = report?.is_eligible ?? result.bank_eligibility[bank];
  const passedCount = report?.passed_rules.length ?? 0;
  const failedCount = report?.failed_rules.length ?? 0;

  const clientFoir = useOnboardingStore((s) => s.phase2FoirResult?.bank_foir_results?.[bank]);
  const foirDetail = result.foir_assessment?.[bank] ?? clientFoir;

  return (
    <li className="glass-card rounded-xl border border-line overflow-hidden shadow-xs">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className="flex min-h-[52px] w-full items-center justify-between gap-3 px-4 py-3.5 text-left transition-colors hover:bg-bg-raised"
      >
        <span className="flex items-center gap-2.5">
          {open ? <ChevronDown size={18} className="text-brand-600" /> : <ChevronRight size={18} className="text-ink-subtle" />}
          <span className="text-sm font-bold text-ink">{BANK_LABELS[bank]}</span>
        </span>
        <span className="flex items-center gap-3">
          {foirDetail && (
            <span className="hidden sm:inline-flex items-center gap-1 numeric text-xs font-mono font-bold text-emerald-700 bg-emerald-50 px-2.5 py-1 rounded-md border border-emerald-200">
              Processed: ₹{Number(foirDetail.final_processed_income).toLocaleString("en-IN")}
            </span>
          )}
          {foirDetail?.eligible_loan_amount != null && (
            <span className="hidden sm:inline-flex items-center gap-1 numeric text-xs font-mono font-bold text-brand-700 bg-brand-50 px-2.5 py-1 rounded-md border border-brand-200">
              Eligible Loan: {inr(foirDetail.eligible_loan_amount)}
            </span>
          )}
          <span className="numeric text-xs font-mono text-ink-subtle bg-bg-raised px-2 py-1 rounded-md border border-line">
            {passedCount}✓ {failedCount}✕
          </span>
          <span
            className={`flex items-center gap-1.5 text-xs font-bold tracking-wider ${
              eligible ? "text-success" : "text-danger"
            }`}
          >
            {eligible ? <CheckCircle2 size={16} /> : <XCircle size={16} />}
            <span>{eligible ? "ELIGIBLE" : "NOT ELIGIBLE"}</span>
          </span>
        </span>
      </button>

      {open && (
        <div className="border-t border-line bg-white p-4 space-y-4">
          {/* Phase 2: Bank FOIR & Final Processed Income Highlight Card */}
          {foirDetail && (
            <div className="rounded-xl border border-brand-200 bg-gradient-to-r from-brand-50/60 via-white to-emerald-50/40 p-4 shadow-2xs">
              <div className="flex flex-wrap items-center justify-between gap-2 border-b border-brand-100 pb-2.5">
                <div className="flex items-center gap-2">
                  <div className="flex h-6 w-6 items-center justify-center rounded-lg bg-brand-600 text-white text-xs shadow-2xs">
                    <Calculator size={13} />
                  </div>
                  <span className="text-xs font-bold uppercase tracking-wider text-brand-800">
                    Phase 2: Bank FOIR & Final Processed Income
                  </span>
                </div>
                <span className="rounded-full bg-brand-100 px-2.5 py-0.5 text-[0.6875rem] font-bold text-brand-700">
                  {foirDetail.work_type} • FOIR {Math.round(foirDetail.foir_percentage * 100)}%
                </span>
              </div>

              <div className="mt-3 grid gap-3 sm:grid-cols-4">
                <div className="rounded-lg bg-white p-2.5 border border-line shadow-2xs">
                  <span className="text-[0.6875rem] text-ink-subtle font-medium block">
                    Base Assessed Income
                  </span>
                  <span className="font-mono text-xs font-bold text-ink">
                    ₹{Number(foirDetail.base_income).toLocaleString("en-IN")}
                    <span className="text-[0.625rem] text-ink-muted ml-1">
                      /mo
                    </span>
                  </span>
                </div>

                <div className="rounded-lg bg-white p-2.5 border border-line shadow-2xs">
                  <span className="text-[0.6875rem] text-ink-subtle font-medium block">
                    FOIR Capacity ({Math.round(foirDetail.foir_percentage * 100)}%)
                  </span>
                  <span className="font-mono text-xs font-bold text-brand-700">
                    ₹{Number(foirDetail.foir_based_income).toLocaleString("en-IN")}
                  </span>
                </div>

                <div className="rounded-lg bg-white p-2.5 border border-line shadow-2xs">
                  <span className="text-[0.6875rem] text-ink-subtle font-medium block">
                    Less: Existing EMI
                  </span>
                  <span className="font-mono text-xs font-bold text-danger">
                    - ₹{Number(foirDetail.existing_emi).toLocaleString("en-IN")}
                  </span>
                </div>

                <div className="rounded-lg bg-emerald-50/80 p-2.5 border border-emerald-200 shadow-2xs">
                  <span className="text-[0.6875rem] text-emerald-800 font-bold block">
                    Final Processed Income
                  </span>
                  <span className="font-mono text-sm font-black text-emerald-950">
                    ₹{Number(foirDetail.final_processed_income).toLocaleString("en-IN")}
                  </span>
                </div>
              </div>

              <div className="mt-2.5 text-[0.6875rem] text-ink-subtle flex flex-wrap items-center justify-between gap-1 pt-1 border-t border-brand-100/50">
                <span><strong>Policy Tier:</strong> {foirDetail.bracket_description}</span>
                {foirDetail.notes && (
                  <span className="text-amber-700 bg-amber-50 px-2 py-0.5 rounded font-medium border border-amber-200">
                    ⚠️ {foirDetail.notes}
                  </span>
                )}
              </div>
            </div>
          )}

          {foirDetail?.eligible_loan_amount != null && <LoanEligibilityBox detail={foirDetail} />}

          {report && (
            <>
              <RuleTable rules={report.failed_rules} passed={false} />
              <RuleTable rules={report.passed_rules} passed />
            </>
          )}
        </div>
      )}
    </li>
  );
}


/** Per-bank audit cards plus the document export actions. */
export function AuditCards({ result }: { result: EvaluationResponse }) {
  const [busy, setBusy] = useState<"pdf" | "excel" | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function exportAs(format: "pdf" | "excel") {
    if (!result.application_id) return;
    setBusy(format);
    setError(null);
    try {
      await downloadApplicationExport(result.application_id, format);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Export failed.");
    } finally {
      setBusy(null);
    }
  }

  const banks = [...BANK_CODES].sort(
    (a, b) => Number(result.bank_eligibility[b]) - Number(result.bank_eligibility[a]),
  );

  return (
    <section aria-label="Evaluation audit" className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-line pb-3">
        <div>
          <span className="text-xs uppercase tracking-wider text-brand-600 font-bold flex items-center gap-1">
            <ShieldAlert size={14} /> Full Audit Trail
          </span>
          <h2 className="text-xl font-bold tracking-tight text-ink mt-0.5">
            Bank Policy Rule Execution Audit
          </h2>
        </div>

        <div className="flex gap-2">
          <button
            type="button"
            onClick={() => exportAs("pdf")}
            disabled={!result.application_id || busy !== null}
            className="flex min-h-[44px] items-center gap-2 rounded-xl border border-line bg-white px-4 py-2.5 text-xs font-bold text-ink transition-all hover:border-brand-500 hover:bg-brand-500/10 hover:text-brand-600 disabled:opacity-40"
          >
            <Download size={15} />
            {busy === "pdf" ? "Preparing PDF..." : "Export PDF Audit"}
          </button>
          <button
            type="button"
            onClick={() => exportAs("excel")}
            disabled={!result.application_id || busy !== null}
            className="flex min-h-[44px] items-center gap-2 rounded-xl border border-line bg-white px-4 py-2.5 text-xs font-bold text-ink transition-all hover:border-brand-indigo hover:bg-brand-indigo/10 hover:text-brand-indigo disabled:opacity-40"
          >
            <FileSpreadsheet size={15} />
            {busy === "excel" ? "Preparing Excel..." : "Export Excel Audit"}
          </button>
        </div>
      </div>

      {!result.application_id && (
        <p className="text-xs text-ink-subtle">
          Audit exports require a persisted reference ID.
        </p>
      )}
      {error && (
        <p role="alert" className="rounded-xl border border-danger/30 bg-danger-bg p-3.5 text-xs font-bold text-danger">
          {error}
        </p>
      )}

      <ul className="flex flex-col gap-2.5">
        {banks.map((bank) => (
          <BankCard key={bank} bank={bank} result={result} />
        ))}
      </ul>
    </section>
  );
}
