"use client";

import { useState } from "react";
import { Download, Eye, EyeOff, FileSpreadsheet, ShieldCheck } from "lucide-react";
import { downloadApplicationExport } from "@/lib/api";
import { redactDob, redactPan } from "@/lib/redact";
import { STEP_PLAN, BANK_LABELS } from "@/lib/form-schema";
import type { Draft } from "@/store/useOnboardingStore";
import { clubbedCurrentItr, clubbedPreviousItr, computePhase1GrossAverageIncome, isAgriculture, profileTypeFor, useOnboardingStore } from "@/store/useOnboardingStore";
import type { EvaluationResponse } from "@/lib/types";

function missedPaymentSummary(draft: Draft): string {
  if (!draft.hasMissedPayment) return "None";
  return draft.missedOver90 ? "Yes, >90 days overdue" : "Yes, <90 days overdue";
}

/**
 * Final Step Review Card Component - Day Mode
 * Clean summary board with print/export options (PDF/Excel) and PII masking toggle.
 */
export function ReviewCard({
  draft,
  onEdit,
  applicationId,
  result,
  onSubmitApplication,
  submittingApplication,
}: {
  draft: Draft;
  onEdit: (stepId: number) => void;
  applicationId?: string | null;
  result?: EvaluationResponse | null;
  onSubmitApplication?: () => void;
  submittingApplication?: boolean;
}) {
  const [revealed, setRevealed] = useState(false);
  const [exporting, setExporting] = useState<"pdf" | "excel" | null>(null);

  const profile = profileTypeFor(draft);
  const isCompany = draft.entityType === "Company";
  const plan = STEP_PLAN[draft.entityType];
  const phase1Result = useOnboardingStore((s) => s.phase1IncomeResult);
  const currentYearDocData = useOnboardingStore((s) => s.currentYearDocData);
  const prevYearDocData = useOnboardingStore((s) => s.prevYearDocData);
  const avgGrossIncome = computePhase1GrossAverageIncome(currentYearDocData, prevYearDocData);
  const salariedGrossRaw = Number(draft.grossSalary || 0);
  const salariedNetRaw = Number(draft.netSalary || 0);
  const hasSalariedPayslipIncome =
    profile === "Salaried" && (salariedGrossRaw > 0 || salariedNetRaw > 0);
  const salariedGrossMonthly = salariedGrossRaw > 0 ? salariedGrossRaw : salariedNetRaw;
  const salariedNetMonthly = salariedNetRaw > 0 ? salariedNetRaw : salariedGrossRaw;

  const pan = isCompany ? draft.companyPan : draft.pan;
  const name = isCompany ? draft.companyName : draft.applicantName;

  async function handleExport(format: "pdf" | "excel") {
    if (!applicationId) return;
    setExporting(format);
    try {
      await downloadApplicationExport(applicationId, format);
    } catch {
      window.print();
    } finally {
      setExporting(null);
    }
  }

  const groups: { step: number; title: string; rows: [string, string][] }[] = [
    {
      step: 1,
      title: "Identity Profile",
      rows: [
        ["Applicant Name", name || "—"],
        ["Entity Type", isCompany ? "Corporate Company" : "Individual Applicant"],
        ["PAN Identification", pan ? (revealed ? pan : redactPan(pan)) : "—"],
        ...(draft.entityType === "Individual"
          ? ([["Date of Birth", draft.dob ? (revealed ? draft.dob : redactDob(draft.dob)) : "—"]] as [string, string][])
          : []),
      ],
    },
    ...(isCompany
      ? []
      : [{
          step: 2,
          title: "Address & Location",
          rows: [
            ["PIN Code", draft.pincode || "—"],
            ["City & State", [draft.cityName, draft.stateName].filter(Boolean).join(", ") || "—"],
            ["Residence Status", draft.residentDetails],
          ] as [string, string][],
        }]),
    {
      step: 3,
      title: "Employment & Financials",
      rows:
        profile === "Salaried"
          ? [
              ["Profile Type", "Salaried Professional"],
              ["Job Tenure", draft.tenureBand],
              ["Income Proof", draft.form16Status === "Form 16" ? `Form 16 (${draft.form16Years} yrs)` : draft.form16Status],
              ["Monthly Gross Salary (Payslip)", draft.grossSalary ? `₹${Number(draft.grossSalary).toLocaleString("en-IN")}` : "—"],
              ["Monthly Net Salary (Take-home)", draft.netSalary ? `₹${Number(draft.netSalary).toLocaleString("en-IN")}` : "—"],
            ]
          : profile === "Company"
          ? [
              ["Profile Type", "Registered Corporate Entity"],
              ["GST / Udyam ID", draft.companyGstin || "—"],
              ["Declared ITR", `₹${Number(draft.companyCurrentITRAmount || 0).toLocaleString("en-IN")}`],
            ]
          : profile === "Rental Income"
          ? [
              ["Profile Type", "Rental Income"],
              ["Let Property", draft.rentalPropertyAddress || "—"],
              ["Documentation", draft.rentalIncomeType],
            ]
          : isAgriculture(draft)
          ? ([
              ["Profile Type", "Agriculture / Farming"],
              ["Registered Business?", draft.isRegisteredBusiness ? "Yes" : "No"],
              ["Land", `${draft.ownsAgriculturalLand ? "Owned" : "Not owned"} — ${draft.agriculturalLandLocation || "—"}`],
              ["Annual Agricultural Income", `₹${Number(draft.annualAgriculturalIncome || 0).toLocaleString("en-IN")}`],
              ...(draft.isRegisteredBusiness
                ? [
                    ["Business Inception", draft.businessEstablishmentDate || "—"],
                    ["Business Proof", draft.businessProof || "—"],
                    ["Declared ITR", `₹${Number(draft.currentITRAmount || 0).toLocaleString("en-IN")}`],
                  ]
                : []),
            ] as [string, string][])
          : [
              ["Profile Type", "Self-Employed Entity"],
              ["Business Inception", draft.businessEstablishmentDate || "—"],
              ["Declared ITR", `₹${Number(draft.currentITRAmount || 0).toLocaleString("en-IN")}`],
            ],
    },
    {
      step: 4,
      title: "Banking & Bureau Metrics",
      rows: [
        ["Primary Account Bank", draft.existingAccountBank],
        ["Target Loan Product", draft.loanType],
        ["Loan Amount Required", draft.loanAmountRequired ? `₹${Number(draft.loanAmountRequired).toLocaleString("en-IN")}` : "—"],
        ["Tenure (Months)", draft.tenureMonths ? `${draft.tenureMonths} months` : "—"],
        ["CIBIL Score", String(draft.bureauCibilScore)],
        ["Repayment Delinquency", missedPaymentSummary(draft)],
        ["Settled / Written-off Accounts", draft.hasWriteOff ? "Yes (Flagged)" : "None"],
      ],
    },
    ...(isCompany
      ? []
      : [{
          step: 5,
          title: "Co-Applicant Details",
          rows: [
            ["Age Extension Pooling", draft.coAppAgeRelation],
            ["Income Aggregation", draft.coAppIncomeRelation],
            // The figure the banks actually score once income is pooled.
            ...(draft.coAppIncomeRelation !== "None"
              ? ([[
                  "Clubbed Income (Current / Previous)",
                  `₹${clubbedCurrentItr(draft).toLocaleString("en-IN")} / `
                    + `₹${clubbedPreviousItr(draft).toLocaleString("en-IN")}`,
                ]] as [string, string][])
              : []),
          ] as [string, string][],
        }]),
    {
      step: 6,
      title: "Phase 1 & 2 Income Assessment",
      rows: hasSalariedPayslipIncome
        ? [
            ["Gross Income (Annualized)", `₹${Math.round(salariedGrossMonthly * 12).toLocaleString("en-IN")} / yr`],
            ["Net Income (Annualized)", `₹${Math.round(salariedNetMonthly * 12).toLocaleString("en-IN")} / yr`],
            ["CRE Base Monthly Net Income", `₹${Math.round(salariedNetMonthly).toLocaleString("en-IN")} / mo`],
            ["Existing Monthly EMI", draft.existingEmi ? `₹${Number(draft.existingEmi).toLocaleString("en-IN")}` : "₹0"],
          ]
        : [
            ["Current Year Assessed Income", `₹${Math.round(phase1Result.income_current_year).toLocaleString("en-IN")}`],
            ["Previous Year Assessed Income", `₹${Math.round(phase1Result.income_previous_year).toLocaleString("en-IN")}`],
            ["Average Gross Income", `₹${Math.round(avgGrossIncome).toLocaleString("en-IN")} / yr`],
            ["Average Net Income", `₹${Math.round(phase1Result.average_income).toLocaleString("en-IN")} / yr`],
            ["CRE Base Monthly Net Income", `₹${Math.round(phase1Result.average_income / 12).toLocaleString("en-IN")} / mo`],
            ["Existing Monthly EMI", draft.existingEmi ? `₹${Number(draft.existingEmi).toLocaleString("en-IN")}` : "₹0"],
          ],
    },

    ...(result
      ? [
          {
            step: 7,
            title: "Engine Decision",
            rows: [
              ["Overall Status", result.status],
              [
                "Decision Details",
                result.overall_eligible
                  ? `Application approved with ${BANK_LABELS[result.selected_bank]}. Parameters meet all risk threshold limits.`
                  : `Application does not meet the eligibility limits for ${BANK_LABELS[result.selected_bank]}.`,
              ],
            ] as [string, string][],
          },
          {
            step: 7,
            title: "Reference ID",
            rows: [["Application Reference ID", result.application_id || "—"]] as [string, string][],
          },
        ]
      : []),
  ];

  return (
    <section className="glass-panel rounded-2xl p-6 shadow-sm border border-line flex flex-col gap-6">
      {/* Header with Print/Export triggers */}
      <div className="flex flex-wrap items-center justify-between gap-4 border-b border-line pb-4">
        <div>
          <span className="text-xs uppercase tracking-wider text-brand-600 font-bold flex items-center gap-1">
            <ShieldCheck size={14} /> APPLICATION SUMMARY
          </span>
          <h2 className="text-xl font-bold tracking-tight text-ink mt-0.5">
            Review Your Application Parameters
          </h2>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {/* PII Masking Toggle Button */}
          <button
            type="button"
            onClick={() => setRevealed((r) => !r)}
            className="flex min-h-[40px] items-center gap-2 rounded-xl border border-line bg-white px-3.5 py-2 text-xs font-semibold text-ink hover:border-line-strong hover:bg-bg-raised transition-all"
          >
            {revealed ? <EyeOff size={14} className="text-brand-600" /> : <Eye size={14} className="text-brand-600" />}
            <span>{revealed ? "Hide PII" : "Unmask PII"}</span>
          </button>

          {/* Export PDF
          <button
            type="button"
            onClick={() => handleExport("pdf")}
            disabled={exporting !== null}
            className="flex min-h-[40px] items-center gap-2 rounded-xl border border-brand-500/30 bg-brand-500/10 px-3.5 py-2 text-xs font-bold text-brand-600 hover:border-brand-500 hover:bg-brand-500/20 transition-all disabled:opacity-50"
          >
            <Download size={14} />
            <span>{exporting === "pdf" ? "Exporting..." : "PDF"}</span>
          </button> */}

          {/* Export Excel */}
          {/* <button
            type="button"
            onClick={() => handleExport("excel")}
            disabled={exporting !== null}
            className="flex min-h-[40px] items-center gap-2 rounded-xl border border-brand-indigo/30 bg-brand-indigo/10 px-3.5 py-2 text-xs font-bold text-brand-indigo hover:border-brand-indigo hover:bg-brand-indigo/20 transition-all disabled:opacity-50"
          >
            <FileSpreadsheet size={14} />
            <span>{exporting === "excel" ? "Exporting..." : "Excel"}</span>
          </button> */}
        </div>
      </div>

      {/* Summary Grid Groups */}
      <div className="flex flex-col gap-4">
        {groups.map((group) => (
          <div key={group.step} className="rounded-xl border border-line bg-white p-4 shadow-xs">
            <div className="flex items-center justify-between border-b border-line pb-2.5">
              <h3 className="text-sm font-bold text-ink tracking-wide">{group.title}</h3>
              {plan.includes(group.step) && (
                <button
                  type="button"
                  onClick={() => onEdit(group.step)}
                  className="text-xs font-bold text-brand-600 hover:underline transition-colors"
                >
                  Edit Step {group.step} &rarr;
                </button>
              )}
            </div>

            <dl className="mt-3 grid gap-x-6 gap-y-2.5 sm:grid-cols-2">
              {group.rows.map(([label, value]) => (
                <div key={label} className="flex items-baseline justify-between gap-4 border-b border-line pb-1">
                  <dt className="text-xs font-medium text-ink-subtle">{label}</dt>
                  <dd className="numeric text-xs font-bold text-ink truncate max-w-[200px]" title={value}>
                    {value}
                  </dd>
                </div>
              ))}
            </dl>
          </div>
        ))}
      </div>

      {/* Submit Application Button */}
      {onSubmitApplication && (
        <div className="border-t border-line pt-6 flex justify-end">
          <button
            type="button"
            onClick={onSubmitApplication}
            disabled={submittingApplication}
            className="group relative flex min-h-[48px] items-center gap-2 overflow-hidden rounded-xl bg-gradient-to-r from-brand-500 via-brand-indigo to-brand-violet px-8 py-3 text-sm font-extrabold text-white shadow-glow transition-all duration-300 hover:scale-[1.02] hover:shadow-[0_4px_25px_rgba(13,148,136,0.35)] active:scale-[0.98] disabled:opacity-60"
          >
            {submittingApplication ? (
              <>
                <span className="h-4 w-4 animate-spin rounded-full border-2 border-white border-t-transparent" />
                <span>Submitting Application...</span>
              </>
            ) : (
              <>
                <ShieldCheck size={18} />
                <span>Submit Application</span>
              </>
            )}
          </button>
        </div>
      )}
    </section>
  );
}
