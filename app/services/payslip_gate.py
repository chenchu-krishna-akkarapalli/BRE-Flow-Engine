"""Label-free acceptance gate: a payslip's own arithmetic decides whether an
extraction can be trusted, so unseen layouts need no expected JSON.

Port of the former Rust `payslip-domain::gate`; check names are unchanged
because they reach the frontend as `reviewReasons`.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

AUTO_ACCEPT = "auto_accept"
NEEDS_REVIEW = "needs_review"

# Payslips round per line item; a rupee absorbs that without hiding real misses.
TOLERANCE_PAISE = 100

STRUCTURAL_BLOCKING_REASONS = frozenset(
    {
        "truncated_table_recognition",
        "unresolved_merged_cell",
        "conflicting_region_totals",
        "overlapping_salary_components",
        "ambiguous_child_table_boundary",
        "multiple_net_pay_candidates",
        "unresolved_payable_column",
        "incomplete_child_table",
    }
)


@dataclass
class GateResult:
    checks_run: int = 0
    failures: List[str] = field(default_factory=list)

    @property
    def status(self) -> str:
        return AUTO_ACCEPT if not self.failures else NEEDS_REVIEW

    @property
    def confidence(self) -> float:
        if not self.checks_run:
            return 0.0
        return round((self.checks_run - len(self.failures)) / self.checks_run, 2)


def is_unpaid_grade_pay(label: str) -> bool:
    """7th-CPC government slips print GRADE PAY beside BASIC PAY but leave it out of gross.
    The gate accepts its exclusion only when that makes the earnings match exactly."""
    return "GRADE PAY" in label.upper()


def _paise(field_: Optional[Dict[str, Any]]) -> Optional[int]:
    value = (field_ or {}).get("value")
    return None if value is None else round(value * 100)


def _is_computed(field_: Optional[Dict[str, Any]]) -> bool:
    return str((field_ or {}).get("match_method") or "").startswith("computed")


def _sum_items(items: List[Dict[str, Any]]) -> int:
    return sum(_paise(i.get("amount")) or 0 for i in items)


def evaluate(statement: Dict[str, Any]) -> GateResult:
    summary = statement.get("summary") or {}
    period = statement.get("period") or {}
    earnings = (statement.get("earnings") or {}).get("items") or []
    deductions = (statement.get("deductions") or {}).get("items") or []
    gross = _paise(summary.get("gross_salary"))
    ded = _paise(summary.get("total_deductions"))
    net = _paise(summary.get("net_pay"))
    result = GateResult()

    def check(ok: bool, reason: str) -> None:
        result.checks_run += 1
        if not ok:
            result.failures.append(reason)

    check(gross is not None, "gross_salary_missing")
    check(net is not None, "net_pay_missing")
    # Without a deduction total nothing ties net to gross: a missed deduction would
    # leave "net = gross" looking consistent. A slip with none states 0.00.
    check(ded is not None, "total_deductions_missing")
    check(bool(period.get("month")) and bool(period.get("year")), "period_missing")
    check(bool(earnings), "no_earning_items")

    if net is not None:
        check(net > 0, "net_pay_not_positive")
    if gross is not None and net is not None:
        check(net <= gross, "net_exceeds_gross")

    # A computed total trivially equals its own components; only stated totals count.
    if gross is not None and not _is_computed(summary.get("gross_salary")):
        items = _sum_items(earnings)
        grade = _sum_items([i for i in earnings if is_unpaid_grade_pay(i.get("raw_label", ""))])
        ok = abs(gross - items) <= TOLERANCE_PAISE or (grade != 0 and abs(gross - (items - grade)) <= TOLERANCE_PAISE)
        check(ok, "earning_items_do_not_sum_to_gross")
    if gross is not None and ded is not None and net is not None:
        check(abs(gross - ded - net) <= TOLERANCE_PAISE, "gross_minus_deductions_does_not_equal_net")
    if ded is not None:
        check(abs(ded - _sum_items(deductions)) <= TOLERANCE_PAISE, "deduction_items_do_not_sum_to_total")

    return result

def rank(statement: Dict[str, Any], reasons: List[str]) -> tuple:
    """Prefer reconciled, printed summary evidence before component completeness."""
    summary = statement.get("summary") or {}
    amounts = [summary.get(k) for k in ("gross_salary", "net_pay", "total_deductions")]
    missing = sum(_paise(a) is None for a in amounts)
    conflicts = sum(r in {"net_exceeds_gross", "net_pay_not_positive",
                          "gross_minus_deductions_does_not_equal_net"} for r in reasons)
    return (bool(reasons), missing + conflicts, sum(map(_is_computed, amounts)), len(reasons))


def _fpaise(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        return round(float(val) * 100)
    except (TypeError, ValueError):
        return None


def audit_final_fields(fields: Dict[str, Any]) -> Dict[str, Any]:
    """Mandatory independent post-mapping arithmetic and period audit.

    Re-verifies the final serialized values leaving `payslip_service` so an
    inconsistent net/gross figure or omitted mismatch reason can never be
    auto-accepted by the lending BRE.
    """
    if not fields:
        return fields

    tb = fields.get("transparentBreakdown") or {}
    sources = tb.get("amountSources") or {}
    earnings = tb.get("earningsBreakdown") or []
    deductions = tb.get("deductionsBreakdown") or []
    period = fields.get("payPeriod") or {}

    gross = _fpaise(fields.get("grossSalary"))
    net = _fpaise(fields.get("netSalary"))
    ded = _fpaise(tb.get("totalDeductions"))

    failures: List[str] = []
    checks_run = 0

    def check(ok: bool, reason: str) -> None:
        nonlocal checks_run
        checks_run += 1
        if not ok:
            failures.append(reason)

    check(gross is not None, "gross_salary_missing")
    check(net is not None, "net_pay_missing")
    check(ded is not None, "total_deductions_missing")

    mon = period.get("month")
    yr = period.get("year")
    check(
        bool(mon) and isinstance(yr, int) and 2000 <= yr <= 2099,
        "period_missing",
    )
    check(bool(earnings), "no_earning_items")

    if net is not None:
        check(net > 0, "net_pay_not_positive")
    if gross is not None and net is not None:
        check(net <= gross, "net_exceeds_gross")

    if gross is not None and earnings and sources.get("grossSalary") != "computed_from_components":
        earn_sum = sum(_fpaise(i.get("amount")) or 0 for i in earnings)
        grade = sum(
            _fpaise(i.get("amount")) or 0
            for i in earnings
            if is_unpaid_grade_pay(str(i.get("label") or ""))
        )
        ok = abs(gross - earn_sum) <= TOLERANCE_PAISE or (
            grade != 0 and abs(gross - (earn_sum - grade)) <= TOLERANCE_PAISE
        )
        check(ok, "earning_items_do_not_sum_to_gross")

    if gross is not None and ded is not None and net is not None:
        check(abs(gross - ded - net) <= TOLERANCE_PAISE, "gross_minus_deductions_does_not_equal_net")

    if ded is not None and deductions:
        ded_sum = sum(_fpaise(i.get("amount")) or 0 for i in deductions)
        check(abs(ded - ded_sum) <= TOLERANCE_PAISE, "deduction_items_do_not_sum_to_total")

    existing = list(fields.get("reviewReasons") or [])
    merged = list(dict.fromkeys(existing + failures))
    fields["reviewReasons"] = merged
    has_blocking_structural = any(r in STRUCTURAL_BLOCKING_REASONS for r in merged)
    if failures or has_blocking_structural or fields.get("reviewRequired"):
        fields["reviewRequired"] = bool(merged) if merged else bool(fields.get("reviewRequired"))
    else:
        fields["reviewRequired"] = bool(merged)

    if (failures or has_blocking_structural) and checks_run > 0:
        audited_conf = round(max(checks_run - len(merged), 0) / checks_run, 2)
        prev_conf = fields.get("extractionConfidence")
        fields["extractionConfidence"] = (
            min(float(prev_conf), audited_conf) if prev_conf is not None else audited_conf
        )
    return fields
