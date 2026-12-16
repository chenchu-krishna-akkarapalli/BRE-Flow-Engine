"""Multi-payslip page classifier & splitter.

Splits multi-month PDFs (e.g. a 4-page or 6-month combined salary statement)
into individual monthly slip PDFs while keeping multi-page continuations (such as
an Income Tax Worksheet on page 2) grouped with their parent slip.
"""

from __future__ import annotations

import hashlib
import io
import re
from typing import List, Optional, Tuple

import pypdfium2 as pdfium

from app.services import payslip_deterministic, payslip_reader
from app.services.payslip_reader import Row, _PDFIUM_LOCK

_MAX_SLIPS_PER_FILE = 6

_BANNER_RE = re.compile(
    r"\b(?:pay\s*slip|salary\s*slip|payslip\s+for|emoluments|pay\s+statement)\b",
    re.IGNORECASE,
)
_EARNINGS_RE = re.compile(r"\b(?:earnings?|emoluments?|gross\s+(?:pay|earnings?|salary))\b", re.IGNORECASE)
_SUMMARY_RE = re.compile(r"\b(?:net\s*(?:pay|salary|payable|amount)|take\s*home)\b", re.IGNORECASE)
_CONTINUATION_RE = re.compile(
    r"\b(?:income\s+tax\s+worksheet|tax\s+working|form\s*16|year\s+to\s+date\s+summary|"
    r"deduction\s+under\s+chapter\s+vi-a)\b",
    re.IGNORECASE,
)


def _page_signals(page: "pdfium.PdfPage", page_num: int, use_ocr_probe: bool = True) -> Tuple[bool, bool, bool, Optional[Tuple[str, int]]]:
    """Return (has_banner, has_summary, is_continuation_only, period_tuple)."""
    textpage = page.get_textpage()
    try:
        char_count = textpage.count_chars()
        raw_text = textpage.get_text_range(0, char_count) if char_count > 0 else ""
    finally:
        textpage.close()

    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    if len(raw_text.strip()) < payslip_reader.MIN_PAGE_CHARS and use_ocr_probe and payslip_reader.ocr_available():
        # Lightweight 140 DPI probe for multi-page scans so combined PDFs split cleanly
        # before expensive VLM/LLM extraction.
        try:
            w, h = page.get_size()
            scale = min(140.0 / 72.0, 2200.0 / max(w, h, 1.0))
            pil_img = page.render(scale=scale).to_pil()
            import pytesseract

            probe_text = pytesseract.image_to_string(pil_img.convert("L"), lang="eng", config="--oem 1 --psm 6")
            lines = [ln.strip() for ln in probe_text.splitlines() if ln.strip()]
        except Exception:
            lines = []

    if not lines:
        return False, False, False, None

    joined = "\n".join(lines)
    rows = [Row(page=page_num, cells=[ln], xs=[40.0]) for ln in lines]
    period = payslip_deterministic.extract_salary_period(rows)
    period_tuple = period if (period[0] and period[1]) else None

    has_banner = bool(_BANNER_RE.search(joined)) or (bool(_EARNINGS_RE.search(joined)) and bool(_SUMMARY_RE.search(joined)))
    has_summary = bool(_SUMMARY_RE.search(joined))
    is_cont = bool(_CONTINUATION_RE.search(joined)) and not (bool(_EARNINGS_RE.search(joined)) and has_summary)
    return has_banner, has_summary, is_cont, period_tuple


def plan_page_groups(
    signals: List[Tuple[bool, bool, bool, Optional[Tuple[str, int]]]]
) -> List[List[int]]:
    """Group 1-based page numbers into logical individual payslips."""
    if len(signals) <= 1:
        return [[1]] if signals else []

    groups: List[List[int]] = [[1]]
    current_has_summary = signals[0][1]
    current_period = signals[0][3]

    for idx in range(1, len(signals)):
        page_num = idx + 1
        has_banner, has_summary, is_cont, period = signals[idx]

        starts_new = False
        if not is_cont and current_has_summary:
            if has_banner:
                starts_new = True
            elif period is not None and current_period is not None and period != current_period:
                starts_new = True

        if starts_new and len(groups) < _MAX_SLIPS_PER_FILE:
            groups.append([page_num])
            current_has_summary = has_summary
            current_period = period
        else:
            groups[-1].append(page_num)
            current_has_summary = current_has_summary or has_summary
            if current_period is None and period is not None:
                current_period = period

    return groups


def split_payslips(data: bytes, filename: str) -> List[Tuple[bytes, str, str]]:
    """Split a multi-payslip PDF into (pdf_bytes, sha256_hash, display_name) slices.

    Single-page or continuation-only multi-page PDFs return a single slice with
    original bytes and filename untouched.
    """
    orig_hash = hashlib.sha256(data).hexdigest()
    try:
        with _PDFIUM_LOCK:
            pdf = pdfium.PdfDocument(data)
            try:
                page_count = len(pdf)
                if page_count <= 1:
                    return [(data, orig_hash, filename)]

                signals = [_page_signals(pdf[i], i + 1) for i in range(page_count)]
                groups = plan_page_groups(signals)
                if len(groups) <= 1:
                    return [(data, orig_hash, filename)]

                slices: List[Tuple[bytes, str, str]] = []
                for grp in groups:
                    dest = pdfium.PdfDocument.new()
                    try:
                        dest.import_pages(pdf, pages=[p - 1 for p in grp])
                        buf = io.BytesIO()
                        dest.save(buf)
                        slice_bytes = buf.getvalue()
                    finally:
                        dest.close()
                    pg_label = f"Pg {grp[0]}" if len(grp) == 1 else f"Pg {grp[0]}-{grp[-1]}"
                    slices.append((
                        slice_bytes,
                        hashlib.sha256(slice_bytes).hexdigest(),
                        f"{filename} ({pg_label})",
                    ))
                return slices
            finally:
                pdf.close()
    except Exception:
        return [(data, orig_hash, filename)]
