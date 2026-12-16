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
from app.services.payslip_reader import Row, expand_inline_grid

_MONTHS = (
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
)
_MONTH_ABBR = {m[:3]: m.capitalize() for m in _MONTHS}
_MONTH_FULL_OR_ABBR = re.compile(
    r"\b(" + "|".join(m[:3] + r"(?:[a-z]+)?" for m in _MONTHS) + r")[\s,./'|-]*((?:19|20)\d{2}|'\d{2}|\d{2})\b",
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

_EARNINGS_HEAD = re.compile(r"^\s*(?:earnings?|emoluments?)\b", re.IGNORECASE)
_DEDUCTIONS_HEAD = re.compile(r"^\s*(?:deductions?|recoveries)\b", re.IGNORECASE)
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
_SKIP_COLUMNS = re.compile(r"\b(ytd|year\s*to\s*date|annual|ctc|projected|cumulative|arrears?|rate|base|fixed|reference(?:\s+amount)?)\b", re.IGNORECASE)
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


_PERIOD_EXCLUDE_RE = re.compile(
    r"\b(?:dob|date\s+of\s+birth|doj|date\s+of\s+joining|joining|appointment|retirement|"
    r"increment|next\s+inc|w\.?e\.?f\.?|generated|printed|print\s+date|financial\s+year|"
    r"assessment|fy\s*\d{2,4}|last\s+pay|valid\s+upto)\b",
    re.IGNORECASE,
)
_PERIOD_POSITIVE_RE = re.compile(
    r"\b(?:pay\s*slip(?:\s+for)?|salary\s*slip(?:\s+for)?|pay\s*period|"
    r"salary\s*month|month\s*(?:/|&)?\s*year|for\s+the\s+month\s+of|pay\s+month|bill\s+unit)\b",
    re.IGNORECASE,
)


def _strip_excluded_date_segments(row: Row) -> Tuple[str, bool]:
    """Return cell fragments that are not DOB/DOJ/Increment/FY metadata, and whether positive context appeared."""
    kept: List[str] = []
    positive = bool(_PERIOD_POSITIVE_RE.search(row.text()))
    cells = row.cells
    idx = 0
    while idx < len(cells):
        c = cells[idx]
        if _PERIOD_EXCLUDE_RE.search(c):
            # Also skip its paired value cell immediately to the right ("Date of Joining | 06 May 2024")
            if ":" not in c and idx + 1 < len(cells):
                idx += 2
                continue
            idx += 1
            continue
        kept.append(c)
        idx += 1
    return " | ".join(kept), positive


def extract_salary_period(rows: List[Row]) -> Tuple[Optional[str], Optional[int]]:
    """Context-scored salary month/year extraction, filtering DOB/DOJ/increment/FY dates."""
    candidates: List[Tuple[int, str, bool]] = []
    for pos_idx, row in enumerate(rows[:35]):
        cleaned, positive = _strip_excluded_date_segments(row)
        if not cleaned:
            continue
        has_month_kw = bool(re.search(r"\b(?:month|period)\b", cleaned, re.I))
        priority = 0 if positive else (1 if (has_month_kw or pos_idx < 10) else 2)
        candidates.append((priority, cleaned, positive))
    candidates.sort(key=lambda item: item[0])

    # 1. Explicit named month + year (e.g. "Pay Slip for the month of February 2026")
    for _, text, _ in candidates:
        m = _MONTH_FULL_OR_ABBR.search(text)
        if m:
            mon_key = m.group(1)[:3].lower()
            yr_raw = m.group(2).lstrip("'")
            year = int(yr_raw) if len(yr_raw) == 4 else 2000 + int(yr_raw)
            if 2000 <= year <= 2099 and mon_key in _MONTH_ABBR:
                return _MONTH_ABBR[mon_key], year

    # 2. Numeric MM/YYYY or DD.MM.YYYY only with positive payslip context or recent non-excluded line
    for _, text, positive in candidates:
        m = _NUMERIC_PERIOD.search(text) or _MONTH_YEAR_NUM.search(text)
        if m:
            mon_num, year = int(m.group(1)), int(m.group(2))
            if 1 <= mon_num <= 12 and (positive or 2020 <= year <= 2099) and 2000 <= year <= 2099:
                return _MONTHS[mon_num - 1].capitalize(), year
    return None, None


def _extract_period(rows: List[Row]) -> Tuple[Optional[str], Optional[int]]:
    return extract_salary_period(rows)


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


def payable_rows(rows: List[Row]) -> List[Row]:
    """Resolve named amount columns once for deterministic extraction and LLM grounding.

    Align sparse numeric rows by horizontal position. A blank payable cell must
    never fall back to Rate, Arrears or YTD. Keep the full grid for audit.
    """
    out = []
    header = None
    for row in expand_inline_grid(rows):
        if not row.cells:
            continue
        first = row.cells[0]
        if re.search(r"income\s+tax\s+worksheet|^\s*tax\s+working\b", row.text(), re.I):
            break
        if header and (row.page != header.page or _STOP_TABLE.match(first)
                       or _NET_PAY_LABEL.match(first) or _EARNINGS_HEAD.match(first)
                       or _DEDUCTIONS_HEAD.match(first)):
            header = None
        if (len(row.cells) >= 3 and not any(_parse_amount(c) is not None for c in row.cells)
                and not any(_DEDUCTIONS_HEAD.match(c) for c in row.cells[1:])):
            idx, _, _, _ = _pick_amount_column(row.cells, row.xs)
            if idx is not None and any(_SKIP_COLUMNS.search(c) or _AMOUNT_COL_HEADERS.search(c)
                                       for j, c in enumerate(row.cells[1:], 1) if j != idx):
                header, payable = row, idx
                out.append(Row(row.page, [first, row.cells[idx]], [row.xs[0], row.xs[idx]] if
                               len(row.xs) == len(row.cells) else [], row.y0, row.y1))
                continue
        if header and len(row.cells) > 1 and all(not c.strip() or _parse_amount(c) is not None
                                                for c in row.cells[1:]):
            slots = {}
            if len(header.xs) == len(header.cells) and len(row.xs) == len(row.cells):
                for j, x in enumerate(row.xs[1:], 1):
                    k = min(range(1, len(header.xs)), key=lambda k: abs(header.xs[k] - x))
                    if k in slots:
                        slots = {}
                        break
                    slots[k] = j
            elif len(row.cells) == len(header.cells):
                slots = {j: j for j in range(1, len(row.cells))}
            evidence = {c: row.cells[slots[j]] if j in slots else ''
                        for j, c in enumerate(header.cells[1:], 1)}
            pos = slots.get(payable)
            out.append(Row(row.page, [first, row.cells[pos] if pos else ''],
                           [row.xs[0], row.xs[pos]] if pos and row.xs else [],
                           row.y0, row.y1, [row.confs[0], row.confs[pos]] if pos and row.confs else [],
                           evidence))
            if _TOTAL_EARN_LABEL.match(first) or _TOTAL_DED_LABEL.match(first) or _GENERIC_TOTAL.match(first):
                header = None
            continue
        out.append(row)
    return out


def column_conflicts(rows: List[Row]) -> List[str]:
    """Only enforce addition on an unambiguous monthly + arrears grid."""
    for row in rows:
        amounts = {k.strip().lower(): _parse_amount(v) for k, v in row.columns.items()}
        if not amounts or amounts.keys() - {"rate", "monthly", "this month", "arrear", "arrears", "total"}:
            continue
        month = amounts.get("monthly", amounts.get("this month"))
        arrears = amounts.get("arrear", amounts.get("arrears"))
        total = amounts.get("total")
        if month is not None and arrears is not None and total is not None:
            if abs(round((month + arrears - total) * 100)) > payslip_gate.TOLERANCE_PAISE:
                return ["monthly_plus_arrears_mismatch"]
    return []


def _aligned_net(rows: List[Row], page: int):
    """Look directly below a net column heading, stopping at the next field."""
    for i, row in enumerate(rows):
        if row.page != page:
            break
        for label, x in zip(row.cells, row.xs):
            if not _NET_PAY_LABEL.fullmatch(label.strip(" :")):
                continue
            height = max(row.y1 - row.y0, 1)
            right = min((v for v in row.xs if v > x), default=x + len(label) * height)
            for body in rows[i+1:]:
                if body.page != page or body.y0 - row.y1 > 4 * height:
                    break
                cells = [c for c, pos in zip(body.cells, body.xs) if x - height <= pos < right]
                if not cells:
                    continue
                amount = _parse_amount(cells[0]) if len(cells) == 1 else None
                if amount is not None and amount > 0:
                    return _amount_dict(amount, label, "aligned_net_column")
                break
    return None


def _horizontal_summary(rows: List[Row]):
    """Use a component strip only when the row sum corroborates the final total."""
    for i, header in enumerate(rows[:-1]):
        values = rows[i+1]
        if (len(header.cells) < 3 or len(header.xs) != len(header.cells)
                or header.page != values.page or len(values.xs) != len(values.cells)
                or not re.fullmatch(r"(?:gross(?: pay| salary)?|total(?: earnings?)?)", header.cells[-1], re.I)
                or any(_parse_amount(c) is not None for c in header.cells)):
            continue
        numbers = [_parse_amount(c) for c in values.cells]
        if len(numbers) < 3 or None in numbers or numbers[-1] <= 0:
            continue
        gross = numbers[-1]
        if abs(round((sum(numbers[:-1]) - gross) * 100)) > payslip_gate.TOLERANCE_PAISE:
            continue
        # Unlabelled zero slots may occur between labelled components.
        columns = {}
        for x, amount in zip(values.xs, numbers):
            if amount == 0:
                continue
            idx = min(range(len(header.xs)), key=lambda k: abs(header.xs[k] - x))
            if idx in columns:
                columns.clear()
                break
            columns[idx] = amount
        if columns.pop(len(header.cells)-1, None) != gross or len(columns) < 2:
            continue
        net = _aligned_net(rows[i+2:], header.page)
        if net is None or net["value"] > gross:
            continue
        items = [{"raw_label": header.cells[k], "canonical_category": "horizontal_component",
                  "amount": _amount_dict(v, header.cells[k]), "frequency": "monthly",
                  "page": header.page} for k, v in columns.items()]
        return _amount_dict(gross, header.cells[-1], "horizontal_total"), net, items
    return None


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

    normalized = payable_rows(rows)
    for row in normalized:
        first = row.cells[0].strip() if row.cells else ""

        if _STOP_TABLE.match(first):
            section = None
            preferred_idx = None
            skip_indices = set()
            preferred_x = None
            skip_xs = ()
            continue

        # Detect Net Pay anywhere (usually below tables, sometimes inside summary),
        # including mono-font rows where "Net" and "Pay" are in adjacent cells.
        net_index = next((i for i, c in enumerate(row.cells) if _NET_PAY_LABEL.match(c)), None)
        net_span = 1
        if net_index is None and len(row.cells) >= 3:
            for i in range(len(row.cells) - 2):
                if _NET_PAY_LABEL.match(f"{row.cells[i]} {row.cells[i + 1]}"):
                    net_index = i
                    net_span = 2
                    break
        if net_index is not None:
            joined_label = " ".join(row.cells[net_index:net_index + net_span])
            net_row = Row(row.page, [joined_label, *row.cells[net_index + net_span:net_index + net_span + 1]])
            lbl, val = _row_label_and_amount(net_row, None, set())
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

        # A labelled summary remains useful even with a damaged section heading.
        if not has_section_headers and not (_TOTAL_EARN_LABEL.match(first) or _TOTAL_DED_LABEL.match(first)):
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
            "columns": row.columns,
            "amount": _amount_dict(val, lbl, "deterministic_rule", 0.95),
            "frequency": "monthly",
            "page": row.page,
        }
        if section == "earnings":
            earnings_items.append(entry)
        elif section == "deductions":
            deductions_items.append(entry)

    layout_reasons = column_conflicts(normalized)
    if net_pay is None:
        strip = _horizontal_summary(normalized)
        if strip is not None:
            strip_gross, net_pay, components = strip
            if gross is None:
                gross, earnings_items = strip_gross, components
            # A component total may represent contracted rather than paid salary.
            # Preserve competing figures and never auto-accept an ambiguous strip.
            layout_reasons.append("ambiguous_salary_total")
            # Preserve contradictory printed gross amounts for the reviewer.
            alternatives = set()
            for row in normalized:
                for match in re.finditer(r"\bgross(?:\s+(?:total|salary|pay))?\s*[:|]\s*([\d,.]+)", row.text(), re.I):
                    amount = _parse_amount(match.group(1))
                    if amount is not None and amount != gross["value"]:
                        alternatives.add(amount)
            gross["other_printed_amounts"] = sorted(alternatives)
            if total_deductions is None:
                total_deductions = _amount_dict(round(gross["value"] - net_pay["value"], 2),
                                                "Difference", "computed_from_gross_minus_net", 0.6)

    # Derive net pay only when gross and total_deductions were explicitly printed.
    if net_pay is None and gross is not None and total_deductions is not None:
        net_pay = _amount_dict(
            round(gross["value"] - total_deductions["value"], 2),
            "NET PAY",
            "computed_from_gross_minus_deductions",
            0.85,
        )

    month, year = _extract_period(normalized)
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
    gate.failures.extend(layout_reasons)
    identity = _extract_identity(rows)
    return DeterministicExtraction(statement, identity, gate.failures, gate.checks_run)
