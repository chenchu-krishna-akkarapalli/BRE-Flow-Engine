"""3-Payslip cross-document validation and Gross/Net averaging engine.

Validates up to three uploaded monthly payslips for identity consistency,
distinct salary periods, duplicate documents, and abnormal variance, then
computes paise-accurate Average Gross Salary and Average Net Salary for BRE
and Phase-2 FOIR evaluation.
"""

from typing import Any, Dict, List, Optional, Tuple

from app.core.config import settings

_MONTH_ORDER = {
    "january": 1, "february": 2, "march": 3, "april": 4,
    "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
}


def _norm_text(val: Optional[str]) -> str:
    return " ".join((val or "").upper().split())


def _period_key(fields: Dict[str, Any]) -> Optional[Tuple[int, int]]:
    period = fields.get("payPeriod") or {}
    month = str(period.get("month") or "").strip().lower()
    year = period.get("year")
    if month in _MONTH_ORDER and isinstance(year, int):
        return (year, _MONTH_ORDER[month])
    return None


def _period_label(fields: Dict[str, Any]) -> Optional[str]:
    period = fields.get("payPeriod") or {}
    month = period.get("month")
    year = period.get("year")
    if month and year:
        return f"{month} {year}"
    return None


def _paise(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return round(num * 100)


def aggregate_payslips(
    slips: List[Dict[str, Any]],
    *,
    expected_count: int = 3,
    variance_threshold_pct: Optional[float] = None,
) -> Dict[str, Any]:
    """Reconcile multiple payslip extractions and compute Average Gross & Net salary.

    Each entry in `slips` has:
        {"filename": str, "extraction_status": str, "message": str, "extracted": dict}
    """
    threshold = (
        float(variance_threshold_pct)
        if variance_threshold_pct is not None
        else float(getattr(settings, "PAYSLIP_VARIANCE_THRESHOLD_PCT", 25.0))
    )

    reasons: List[str] = []
    if len(slips) < expected_count:
        reasons.append("insufficient_payslips")

    seen_hashes: set[str] = set()
    seen_periods: set[Tuple[int, int]] = set()
    pans: set[str] = set()
    names: set[str] = set()
    employers: set[str] = set()

    gross_paise_list: List[int] = []
    net_paise_list: List[int] = []
    ded_paise_list: List[int] = []

    month_items: List[Dict[str, Any]] = []
    payment_methods: List[str] = []

    for slip in slips:
        status = slip.get("extraction_status", "FAILED")
        fields = slip.get("extracted") or {}
        file_hash = str(fields.get("fileHash") or "")
        if file_hash:
            if file_hash in seen_hashes:
                reasons.append("duplicate_document")
            seen_hashes.add(file_hash)

        if status != "SUCCESS":
            reasons.append("slip_extraction_failed")
        elif fields.get("reviewRequired", True):
            reasons.append("slip_requires_review")

        pkey = _period_key(fields)
        if pkey is None:
            reasons.append("missing_pay_period")
        else:
            if pkey in seen_periods:
                reasons.append("duplicate_pay_period")
            seen_periods.add(pkey)

        pan = _norm_text(fields.get("panNumber"))
        if pan:
            pans.add(pan)
        name = _norm_text(fields.get("applicantName"))
        if name:
            names.add(name)
        employer = _norm_text(fields.get("employerName"))
        if employer:
            employers.add(employer)

        gross_p = _paise(fields.get("grossSalary"))
        net_p = _paise(fields.get("netSalary"))
        ded_p = _paise((fields.get("transparentBreakdown") or {}).get("totalDeductions"))

        # Use the same verified month set for both averages. Keep provisional
        # amounts visible only in monthBreakdown for manual review.
        if status == "SUCCESS" and not fields.get("reviewRequired", True):
            if gross_p and net_p and 0 < net_p <= gross_p:
                gross_paise_list.append(gross_p)
                net_paise_list.append(net_p)
                if ded_p is not None and ded_p >= 0:
                    ded_paise_list.append(ded_p)
            else:
                reasons.append("invalid_salary_totals")

        pm = fields.get("salaryPaymentMethod")
        if pm:
            payment_methods.append(str(pm))

        month_items.append({
            "filename": slip.get("filename", ""),
            "extractionStatus": status,
            "message": slip.get("message", ""),
            "payPeriod": _period_label(fields),
            "_sortKey": pkey or (9999, 99),
            "grossSalary": fields.get("grossSalary"),
            "netSalary": fields.get("netSalary"),
            "totalDeductions": (fields.get("transparentBreakdown") or {}).get("totalDeductions"),
            "extractionSource": fields.get("extractionSource"),
            "textSource": fields.get("textSource"),
            "extractionConfidence": fields.get("extractionConfidence"),
            "reviewRequired": bool(fields.get("reviewRequired", True)),
            "reviewReasons": fields.get("reviewReasons") or [],
            "extracted": fields,
        })

    # Identity & employer consistency across slips.
    if len(pans) > 1:
        reasons.append("employee_mismatch")
    elif not pans and len(names) > 1:
        reasons.append("employee_mismatch")
    if len(employers) > 1:
        reasons.append("employer_changed")

    # Sort months chronologically while preserving upload order for missing periods.
    month_items.sort(key=lambda item: item["_sortKey"])
    for item in month_items:
        item.pop("_sortKey", None)

    avg_gross = round(sum(gross_paise_list) / len(gross_paise_list) / 100.0, 2) if gross_paise_list else 0.0
    avg_net = round(sum(net_paise_list) / len(net_paise_list) / 100.0, 2) if net_paise_list else 0.0
    avg_ded = round(sum(ded_paise_list) / len(ded_paise_list) / 100.0, 2) if ded_paise_list else 0.0

    min_gross = round(min(gross_paise_list) / 100.0, 2) if gross_paise_list else 0.0
    max_gross = round(max(gross_paise_list) / 100.0, 2) if gross_paise_list else 0.0
    min_net = round(min(net_paise_list) / 100.0, 2) if net_paise_list else 0.0
    max_net = round(max(net_paise_list) / 100.0, 2) if net_paise_list else 0.0

    variance_pct = 0.0
    if len(gross_paise_list) >= 2 and avg_gross > 0:
        variance_pct = round(((max_gross - min_gross) / avg_gross) * 100.0, 2)
        if variance_pct > threshold:
            reasons.append("high_salary_variance")

    unique_reasons = list(dict.fromkeys(reasons))
    review_required = bool(unique_reasons)

    salary_payment_method = (
        "Bank Account" if any(pm == "Bank Account" for pm in payment_methods) else (payment_methods[0] if payment_methods else "Bank Account")
    )
    first_meta = next(
        ((m.get("extracted") or {}).get("transparentBreakdown", {}).get("employeeMetadata", {}) for m in month_items if m.get("extracted")),
        {},
    )

    return {
        "slipCount": len(slips),
        "verifiedSlipCount": len(gross_paise_list),
        "expectedCount": expected_count,
        "averageGrossSalary": avg_gross,
        "averageNetSalary": avg_net,
        "averageTotalDeductions": avg_ded,
        "annualGrossProjection": round(avg_gross * 12.0, 2),
        "minGrossSalary": min_gross,
        "maxGrossSalary": max_gross,
        "minNetSalary": min_net,
        "maxNetSalary": max_net,
        "grossVariancePct": variance_pct,
        "salaryPaymentMethod": salary_payment_method,
        "employerName": next(iter(employers), None) if len(employers) == 1 else first_meta.get("employerName"),
        "applicantName": first_meta.get("applicantName"),
        "panNumber": next(iter(pans), None) if len(pans) == 1 else first_meta.get("panNumber"),
        "reviewRequired": review_required,
        "reviewReasons": unique_reasons,
        "monthBreakdown": month_items,
        "evaluated": {
            "monthlyGrossSalary": avg_gross,
            "monthlyNetSalary": avg_net,
            "annualGrossSalary": round(avg_gross * 12.0, 2),
            "salaryPaymentMethod": salary_payment_method,
        },
    }
