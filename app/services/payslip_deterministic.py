"""Deterministic layout-independent payslip extractor (runs before Ollama).

Operates on visual rows emitted by `payslip_reader` (where side-by-side
Earnings | Deductions tables have already been split into sequential blocks).
Extracts pay period, employee/employer identity, itemized earnings & deductions,
and totals using field aliases and column headers, ignoring YTD/Annual/CTC/Employer
columns. Every extraction is verified by `payslip_gate.evaluate()`; only when
all gate checks pass is the result accepted without invoking the local LLM.
"""

from dataclasses import dataclass
import re
from typing import Any, Dict, List, Optional, Tuple

from app.services import payslip_gate
from app.services.payslip_reader import Row

_MONTHS = (
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
)
_MONTH_ABBR = {m[:3]: m.capitalize() for m in _MONTHS}
_MONTH_FULL_OR_ABBR = re.compile(
    r"\b(" + "|".join(m[:3] + r"(?:[a-z]+)?" for m in _MONTHS) + r")[\s,./'-]*((?:19|20)\d{2}|'\d{2}|\d{2})\b",
    re.IGNORECASE,
)
_NUMERIC_PERIOD = re.compile(r"\b(?:0?[1-9]|[12]\d|3[01])[./-](0?[1-9]|1[0-2])[./-]((?:19|20)\d{2})\b")
_MONTH_YEAR_NUM = re.compile(r"\b(0?[1-9]|1[0-2])[./-]((?:19|20)\d{2})\b")
_PAN_RE = re.compile(r"\b([A-Z]{5}[0-9]{4}[A-Z])\b")
_UAN_RE = re.compile(r"\b(\d{12})\b")
_ACCT_RE = re.compile(r"\b([X*\d]{6,20})\b", re.IGNORECASE)
_AMOUNT_RE = re.compile(
    r"^\s*(?:rs\.?|inr|₹)?\s*(\(?-?\d[\d,]*(?:\.\d{1,2})?\)?)\s*$",
    re.IGNORECASE,
)
_INLINE_AMOUNT_RE = re.compile(
    r"(?:rs\.?|inr|₹)?\s*(\(?-?\d[\d,]*(?:\.\d{1,2})?\)?)\s*$",
    re.IGNORECASE,
)

_EARNINGS_HEAD = re.compile(r"^\s*earnings?\b", re.IGNORECASE)
_DEDUCTIONS_HEAD = re.compile(r"^\s*deductions?\b", re.IGNORECASE)
_TOTAL_EARN_LABEL = re.compile(
    r"^\s*(?:total\s+earnings?|gross\s+(?:earnings?|salary|pay)|total\s+gross)\b", re.IGNORECASE
)
_TOTAL_DED_LABEL = re.compile(
    r"^\s*(?:total\s+deductions?|gross\s+deductions?|total\s+recovery)\b", re.IGNORECASE
)
_GENERIC_TOTAL = re.compile(r"^\s*total\s*$", re.IGNORECASE)
_NET_PAY_LABEL = re.compile(
    r"^\s*(?:net\s+(?:pay|salary|payment|payable|amount)|take\s+home(?:\s+pay)?)\b", re.IGNORECASE
)
_SKIP_COLUMNS = re.compile(r"\b(ytd|year\s*to\s*date|annual|ctc|projected|cumulative|arrear|rate|base)\b", re.IGNORECASE)
_AMOUNT_COL_HEADERS = re.compile(r"\b(amount|actual|earned|payable|current|rupees|inr|rs\.?|total)\b", re.IGNORECASE)
_PREFERRED_COL_HEADERS = re.compile(r"\b(total|payable)\b", re.IGNORECASE)
_EMPLOYER_CONTRIB = re.compile(r"\bemployer\b", re.IGNORECASE)
_COMPANY_HINT = re.compile(
    r"\b(?:pvt\.?|private|ltd\.?|limited|llp|inc\.?|corp\.?|bank|technologies|solutions|services|enterprises|government|department)\b",
    re.IGNORECASE,
)
_STOP_TABLE = re.compile(
    r"^\s*(?:in\s+words|rupees\s+|note\s*:|days\s+in\s+month|leave\s+details|attendance|income\s+tax\s+worksheet|tax\s+working|deduction\s+under\s+chapter\s+vi-a|taxable\s+hra|tds\s+deducted)\b",
    re.IGNORECASE,
)


@dataclass
class DeterministicExtraction:
    statement: Dict[str, Any]
    identity: Dict[str, Optional[str]]
    reasons: List[str]
    checks_run: int

    @property
    def status(self) -> str:
        return payslip_gate.AUTO_ACCEPT if not self.reasons else payslip_gate.NEEDS_REVIEW

    @property
    def confidence(self) -> float:
        if not self.checks_run:
            return 0.0
        return round(max(self.checks_run - len(self.reasons), 0) / self.checks_run, 2)


def _parse_amount(text: str) -> Optional[float]:
    m = _AMOUNT_RE.match(text.strip())
    if not m:
        return None
    raw = m.group(1).strip()
    negative = False
    if raw.startswith("(") and raw.endswith(")"):
        negative = True
        raw = raw[1:-1].strip()
    elif raw.startswith("-"):
        negative = True
        raw = raw[1:].strip()
    try:
        val = float(raw.replace(",", ""))
    except ValueError:
        return None
    return -val if negative else val


def _amount_dict(value: float, label: str, method: str = "deterministic_rule", conf: float = 0.95) -> Dict[str, Any]:
    return {
        "value": round(float(value), 2),
        "currency": "INR",
        "raw_label": label,
        "raw_value_string": f"{value:.2f}",
        "match_method": method,
        "confidence": conf,
    }


def _extract_period(rows: List[Row]) -> Tuple[Optional[str], Optional[int]]:
    # Prioritize lines mentioning payslip/salary/period/month first.
    prioritized = sorted(
        rows[:20],
        key=lambda r: 0 if re.search(r"\b(payslip|pay\s*slip|salary\s*slip|month|period)\b", r.text(), re.I) else 1,
    )
    for row in prioritized:
        text = row.text()
        m = _MONTH_FULL_OR_ABBR.search(text)
        if m:
            mon_key = m.group(1)[:3].lower()
            yr_raw = m.group(2).lstrip("'")
            year = int(yr_raw) if len(yr_raw) == 4 else 2000 + int(yr_raw)
            if 2000 <= year <= 2099 and mon_key in _MONTH_ABBR:
                return _MONTH_ABBR[mon_key], year
    for row in prioritized:
        text = row.text()
        m = _NUMERIC_PERIOD.search(text) or _MONTH_YEAR_NUM.search(text)
        if m:
            mon_num, year = int(m.group(1)), int(m.group(2))
            if 1 <= mon_num <= 12 and 2000 <= year <= 2099:
                return _MONTHS[mon_num - 1].capitalize(), year
    return None, None


def _cell_after_label(rows: List[Row], label_re: re.Pattern) -> Optional[str]:
    for row in rows:
        for i, cell in enumerate(row.cells):
            if label_re.search(cell):
                # Inline "Employee Name: Foo"
                if ":" in cell:
                    after = cell.split(":", 1)[1].strip()
                    if after:
                        return after
                if i + 1 < len(row.cells):
                    cand = row.cells[i + 1].strip()
                    if cand:
                        return cand
    return None


def _extract_identity(rows: List[Row]) -> Dict[str, Optional[str]]:
    full_text = "\n".join(r.text() for r in rows)
    pan_m = _PAN_RE.search(full_text)
    pan = pan_m.group(1) if pan_m else None

    emp_name = _cell_after_label(rows, re.compile(r"\b(?:employee|emp|staff|associate)\s*name\b", re.I))
    if emp_name and re.search(r"\b(?:pan|uan|code|id|dob|gender|department)\b", emp_name, re.I):
        emp_name = None

    employer_name = _cell_after_label(rows, re.compile(r"\b(?:name\s+of\s+establishment|employer\s*name|company\s*name)\b", re.I))
    if not employer_name:
        for row in rows[:8]:
            line = row.cells[0].strip() if row.cells else ""
            if line and _COMPANY_HINT.search(line) and not re.search(r"\b(payslip|salary\s*slip)\b", line, re.I):
                employer_name = line
                break

    uan_raw = _cell_after_label(rows, re.compile(r"\buan\b", re.I))
    uan_m = _UAN_RE.search(uan_raw or "")
    uan = uan_m.group(1) if uan_m else None

    acct_raw = _cell_after_label(rows, re.compile(r"\b(?:bank\s*a/?c|account\s*(?:no|number)|a/?c\s*no)\b", re.I))
    acct_m = _ACCT_RE.search(acct_raw or "")
    bank_account = acct_m.group(1) if acct_m else None

    return {
        "employee_name": emp_name.lstrip(":").strip() if emp_name else None,
        "employer_name": employer_name.lstrip(":").strip() if employer_name else None,
        "pan": pan,
        "uan": uan,
        "bank_account": bank_account,
    }


def _pick_amount_column(
    header_cells: List[str], header_xs: Tuple[float, ...] = ()
) -> Tuple[Optional[int], set[int], Optional[float], List[float]]:
    """Return preferred column index/x and YTD/skip indices/xs."""
    skip: set[int] = set()
    skip_xs: List[float] = []
    preferred: Optional[int] = None
    preferred_x: Optional[float] = None
    fallback: Optional[int] = None
    fallback_x: Optional[float] = None
    for idx, cell in enumerate(header_cells):
        x = header_xs[idx] if idx < len(header_xs) else None
        if _SKIP_COLUMNS.search(cell):
            skip.add(idx)
            if x is not None:
                skip_xs.append(x)
        elif idx > 0 and _PREFERRED_COL_HEADERS.search(cell):
            preferred = idx
            preferred_x = x
        elif idx > 0 and _AMOUNT_COL_HEADERS.search(cell) and fallback is None:
            fallback = idx
            fallback_x = x
    if preferred is not None:
        return preferred, skip, preferred_x, skip_xs
    return fallback, skip, fallback_x, skip_xs


def _row_label_and_amount(
    row: Row,
    preferred_idx: Optional[int],
    skip_indices: set[int],
    preferred_x: Optional[float] = None,
    skip_xs: Tuple[float, ...] = (),
) -> Tuple[Optional[str], Optional[float]]:
    if not row.cells:
        return None, None
    # Single-cell row like "Basic Salary 20,000.00"
    if len(row.cells) == 1:
        m = _INLINE_AMOUNT_RE.search(row.cells[0])
        if m:
            val = _parse_amount(m.group(1))
            lbl = row.cells[0][: m.start()].strip(" :-|")
            if lbl and val is not None:
                return lbl, val
        return None, None

    label = row.cells[0].strip(" :-")
    if not label or _parse_amount(label) is not None:
        return None, None

    # When x-coordinates are available, match by nearest x-coordinate so blank middle columns
    # (e.g. missing Rate cell) don't shift indices.
    if preferred_x is not None and len(row.xs) == len(row.cells):
        numeric_candidates: List[Tuple[int, float, float]] = []
        for idx in range(1, len(row.cells)):
            val = _parse_amount(row.cells[idx])
            if val is not None:
                numeric_candidates.append((idx, row.xs[idx], val))
        if numeric_candidates:
            best = min(numeric_candidates, key=lambda c: abs(c[1] - preferred_x))
            return label, best[2]

    # Use explicit column index when header gave one (e.g. Earnings | Amount | YTD -> col 1).
    if preferred_idx is not None and preferred_idx < len(row.cells) and preferred_idx not in skip_indices:
        val = _parse_amount(row.cells[preferred_idx])
        if val is not None:
            return label, val

    # Otherwise pick the first numeric cell after the label that isn't a skipped YTD column.
    for idx in range(1, len(row.cells)):
        if len(row.xs) == len(row.cells) and skip_xs:
            x = row.xs[idx]
            if any(abs(x - sx) < 35.0 for sx in skip_xs):
                continue
        elif idx in skip_indices:
            continue
        val = _parse_amount(row.cells[idx])
        if val is not None:
            return label, val
    return None, None


def extract(rows: List[Row]) -> DeterministicExtraction:
    """Attempt layout-independent deterministic extraction; verify via `payslip_gate`."""
    section: Optional[str] = None
    preferred_idx: Optional[int] = None
    skip_indices: set[int] = set()
    preferred_x: Optional[float] = None
    skip_xs: Tuple[float, ...] = ()
    has_section_headers = False

    earnings_items: List[Dict[str, Any]] = []
    deductions_items: List[Dict[str, Any]] = []
    gross: Optional[Dict[str, Any]] = None
    total_deductions: Optional[Dict[str, Any]] = None
    net_pay: Optional[Dict[str, Any]] = None

    for row in rows:
        first = row.cells[0].strip() if row.cells else ""
        row_text = row.text()

        if re.search(r"income\s+tax\s+worksheet|^\s*tax\s+working\b", row_text, re.IGNORECASE):
            break

        if _STOP_TABLE.match(first):
            section = None
            preferred_idx = None
            skip_indices = set()
            preferred_x = None
            skip_xs = ()
            continue

        # Detect Net Pay anywhere (usually below tables, sometimes inside summary).
        if any(_NET_PAY_LABEL.match(c) for c in row.cells):
            lbl, val = _row_label_and_amount(row, None, skip_indices, None, skip_xs)
            if val is not None and net_pay is None:
                net_pay = _amount_dict(val, lbl or "NET PAY")
                continue

        # Detect explicit section headers (emitted by split_side_by_side or vertical slips).
        if _EARNINGS_HEAD.match(first) and not _TOTAL_EARN_LABEL.match(first):
            has_section_headers = True
            section = "earnings"
            preferred_idx, skip_indices, preferred_x, sxs = _pick_amount_column(row.cells, row.xs)
            skip_xs = tuple(sxs)
            continue
        if _DEDUCTIONS_HEAD.match(first) and not _TOTAL_DED_LABEL.match(first):
            has_section_headers = True
            section = "deductions"
            preferred_idx, skip_indices, preferred_x, sxs = _pick_amount_column(row.cells, row.xs)
            skip_xs = tuple(sxs)
            continue

        # Header continuation row like "Description | Fixed | Amount" or "Particulars | Amount | YTD"
        if section is not None and (
            any(_SKIP_COLUMNS.search(c) for c in row.cells)
            or (len(row.cells) >= 2 and all(_parse_amount(c) is None for c in row.cells) and any(_AMOUNT_COL_HEADERS.search(c) for c in row.cells))
        ):
            p_idx, s_idx, p_x, sxs = _pick_amount_column(row.cells, row.xs)
            if p_idx is not None or s_idx:
                preferred_idx, skip_indices, preferred_x, skip_xs = p_idx, s_idx, p_x, tuple(sxs)
            continue

        # Require explicit section structure before claiming deterministic line items
        # (prevents misclassifying unsplit multi-column rows without headers).
        if not has_section_headers:
            continue

        lbl, val = _row_label_and_amount(row, preferred_idx, skip_indices, preferred_x, skip_xs)
        if lbl is None or val is None:
            continue

        if _TOTAL_EARN_LABEL.match(lbl) or (_GENERIC_TOTAL.match(lbl) and section == "earnings"):
            if gross is None:
                gross = _amount_dict(val, lbl)
            section = None
            continue
        if _TOTAL_DED_LABEL.match(lbl) or (_GENERIC_TOTAL.match(lbl) and section == "deductions"):
            if total_deductions is None:
                total_deductions = _amount_dict(val, lbl)
            section = None
            continue

        if _EMPLOYER_CONTRIB.search(lbl) or _SKIP_COLUMNS.search(lbl):
            continue
        if val == 0:
            continue

        entry = {
            "raw_label": lbl,
            "canonical_category": "deterministic_extracted",
            "amount": _amount_dict(val, lbl, "deterministic_rule", 0.95),
            "frequency": "monthly",
            "page": row.page,
        }
        if section == "earnings":
            earnings_items.append(entry)
        elif section == "deductions":
            deductions_items.append(entry)

    # Derive net pay only when gross and total_deductions were explicitly printed.
    if net_pay is None and gross is not None and total_deductions is not None:
        net_pay = _amount_dict(
            round(gross["value"] - total_deductions["value"], 2),
            "NET PAY",
            "computed_from_gross_minus_deductions",
            0.85,
        )

    month, year = _extract_period(rows)
    statement = {
        "period": {"period_type": "monthly", "month": month, "year": year},
        "earnings": {"items": earnings_items},
        "deductions": {"items": deductions_items},
        "summary": {
            "gross_salary": gross,
            "total_deductions": total_deductions,
            "net_pay": net_pay,
        },
        "reconciliation": None,
    }
    gate = payslip_gate.evaluate(statement)
    identity = _extract_identity(rows)
    return DeterministicExtraction(statement, identity, gate.failures, gate.checks_run)
