"""Payslip PDF -> rows of table cells, read entirely on this host.

Pages with a text layer are read from pdfium's character boxes; scanned pages are
rendered and OCR'd with Tesseract. Both become rows like
"Basic Salary | 71,900.00 | Ee PF contribution | 1,800.00": glyphs on one baseline
form a row, and a column-wide gap starts a new cell, so the model sees the table.
"""

import logging
import re
import shutil
import threading
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

import pypdfium2 as pdfium
import pytesseract

from app.core.config import settings

try:
    import cv2
    import numpy as np
except ImportError:  # pragma: no cover - optional runtime enhancement
    cv2 = None  # type: ignore[assignment]
    np = None  # type: ignore[assignment]

_log = logging.getLogger(__name__)
# PDFium's underlying C++ library is not thread-safe across concurrent threads.
_PDFIUM_LOCK = threading.Lock()

DPI = 300
# Huge page boxes would otherwise render to images Tesseract takes minutes over.
MAX_SIDE_PX = 7000
# Gaps measured in glyph heights: wider than the cell gap starts a new cell, wider
# than SPACE_GAP is a word break inside one. Text-layer boxes span the font height
# (word spaces ~0.25, adjacent columns from ~0.9); OCR boxes hug the ink, so OCR
# needs a wider gap before calling it a column.
CELL_GAP_TEXT = 0.7
CELL_GAP_OCR = 1.2
SPACE_GAP = 0.15
# Glyph centres within this fraction of the glyph height share a row. Some slips
# bottom-align labels and top-align values in one cell (~0.56 apart); real rows sit
# at least ~1.15 apart.
ROW_TOLERANCE = 0.65
BASELINE_SHIFT = 0.3
# A page with fewer real characters than this is a scan (or a stamp) and gets OCR.
MIN_PAGE_CHARS = 20
# Below this Tesseract word confidence a digit is reported as unreliable.
DIGIT_MIN_CONF = 80.0
TESS_CONFIG = "--oem 1 --psm 6"

_DIGIT = re.compile(r"\d")
_RULE_CHARS = frozenset("|¦│┃║")
_HAS_WORD = re.compile(r"[^\W_]")
_HAS_LETTER = re.compile(r"[^\W\d_]")


@dataclass
class Glyph:
    """A character (text layer) or word (OCR) in PDF points, top-left origin."""

    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    page: int
    ocr: bool = False
    conf: float = 100.0

    @property
    def height(self) -> float:
        return max(self.y1 - self.y0, 1.0)

    @property
    def cy(self) -> float:
        return (self.y0 + self.y1) / 2


@dataclass
class Row:
    page: int
    cells: List[str] = field(default_factory=list)
    # Left edge of each cell in PDF points, index-aligned with `cells`.
    xs: List[float] = field(default_factory=list)
    # Vertical span in PDF points and per-cell OCR confidence (100.0 for text layer).
    y0: float = 0.0
    y1: float = 0.0
    confs: List[float] = field(default_factory=list)

    def text(self) -> str:
        return " | ".join(self.cells)


@dataclass
class PdfText:
    rows: List[Row]
    pages: int
    source: str  # "pdf_text", "ocr" or "mixed"
    low_confidence_digits: List[str]


def ocr_available() -> bool:
    return shutil.which(pytesseract.pytesseract.tesseract_cmd) is not None or shutil.which("tesseract") is not None


def _text_layer(page: "pdfium.PdfPage", number: int) -> List[Glyph]:
    _, height = page.get_size()
    textpage = page.get_textpage()
    try:
        glyphs = []
        for i in range(textpage.count_chars()):
            char = textpage.get_text_range(i, 1)
            # Text-drawn table borders ("|Basic Salary | | 50,500.00 |") would read as
            # empty cells and blur where one column ends; the gap they leave still
            # splits the cell, as on OCR'd pages.
            if not char.strip() or char in _RULE_CHARS:
                continue
            # Loose boxes span the font's full height, so every glyph on a line
            # shares one centre regardless of its shape ("e" vs "L").
            left, bottom, right, top = textpage.get_charbox(i, loose=True)
            glyphs.append(Glyph(char, left, height - top, right, height - bottom, number))
        return glyphs
    finally:
        textpage.close()


def _preprocess_scan(pil_image):
    """Apply lightweight OpenCV deskew & contrast normalization for noisy scans."""
    if cv2 is None or np is None:
        return pil_image
    gray = np.array(pil_image)
    if gray.ndim == 3:
        gray = cv2.cvtColor(gray, cv2.COLOR_RGB2GRAY)

    _, thresh = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    coords = np.column_stack(np.where(thresh > 0))
    if len(coords) >= 200:
        angle = cv2.minAreaRect(coords)[-1]
        if angle < -45:
            angle = -(90 + angle)
        else:
            angle = -angle
        if 0.3 < abs(angle) < 10.0:
            h, w = gray.shape[:2]
            mat = cv2.getRotationMatrix2D((w // 2, h // 2), angle, 1.0)
            gray = cv2.warpAffine(gray, mat, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)

    clahe = cv2.createCLAHE(clipLimit=1.5, tileGridSize=(8, 8))
    enhanced = clahe.apply(gray)
    from PIL import Image
    return Image.fromarray(enhanced)


def _run_tesseract_crop(img_gray_np, x_off: int, y_off: int, scale: float, number: int) -> Tuple[List[Glyph], List[str]]:
    data = pytesseract.image_to_data(img_gray_np, lang="eng", config=TESS_CONFIG, output_type=pytesseract.Output.DICT)
    glyphs, doubtful = [], []
    for i, text in enumerate(data["text"]):
        conf = float(data["conf"][i])
        if conf < 0 or not any(c.isalnum() for c in text):
            continue
        x = data["left"][i] + x_off
        y = data["top"][i] + y_off
        w, h = data["width"][i], data["height"][i]
        glyphs.append(Glyph(text.strip(), x / scale, y / scale, (x + w) / scale, (y + h) / scale, number, ocr=True, conf=conf))
        if _DIGIT.search(text) and conf < DIGIT_MIN_CONF:
            doubtful.append(text.strip())
    return glyphs, doubtful


def _detect_table_column_crops(gray_np) -> Optional[Tuple[int, int, List[Tuple[int, int]]]]:
    """Detect strong vertical table dividers so multi-column scans OCR cleanly per column."""
    if cv2 is None or np is None:
        return None
    h, w = gray_np.shape[:2]
    if h < 200 or w < 200:
        return None
    _, inv = cv2.threshold(gray_np, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    vert_len = max(h // 8, 80)
    vert_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, vert_len))
    vert_lines = cv2.morphologyEx(inv, cv2.MORPH_OPEN, vert_kernel, iterations=1)
    # Collapse vertical line mask to 1D x-profile; strong dividers span >= 15% of page height.
    col_sums = (vert_lines > 0).sum(axis=0)
    xs = np.where(col_sums >= max(h * 0.15, 100))[0]
    if len(xs) == 0:
        return None

    # Group contiguous divider x-pixels into single divider positions, ignore outer page margins.
    dividers: List[int] = []
    start_x = int(xs[0])
    prev_x = int(xs[0])
    for val in xs[1:]:
        iv = int(val)
        if iv - prev_x <= 6:
            prev_x = iv
        else:
            mid = (start_x + prev_x) // 2
            if w * 0.12 < mid < w * 0.88:
                dividers.append(mid)
            start_x = prev_x = iv
    mid = (start_x + prev_x) // 2
    if w * 0.12 < mid < w * 0.88:
        dividers.append(mid)

    # Need at least 1 internal vertical divider splitting the table into 2-4 wide columns.
    if not dividers or len(dividers) > 3:
        return None
    bounds = [0] + dividers + [w]
    cols = [(a, b) for a, b in zip(bounds, bounds[1:]) if (b - a) >= w * 0.16]
    if len(cols) < 2:
        return None

    # Find vertical span [y_top, y_bot] covered by the internal dividers.
    ys_all = []
    for d in dividers:
        ys_d = np.where(vert_lines[:, max(d - 3, 0): min(d + 4, w)] > 0)[0]
        if len(ys_d):
            ys_all.extend([int(ys_d.min()), int(ys_d.max())])
    if not ys_all:
        return None
    y_top = max(min(ys_all) - 4, 0)
    y_bot = min(max(ys_all) + 4, h)
    if y_bot - y_top < h * 0.12:
        return None
    return y_top, y_bot, cols


def _ocr_tesseract(pil_image, scale: float, number: int) -> Tuple[List[Glyph], List[str]]:
    enhanced = _preprocess_scan(pil_image.convert("L"))
    if cv2 is not None and np is not None:
        gray_np = np.array(enhanced)
        table_box = _detect_table_column_crops(gray_np)
        if table_box is not None:
            y_top, y_bot, cols = table_box
            glyphs, doubtful = [], []
            if y_top > 20:
                g, d = _run_tesseract_crop(gray_np[:y_top, :], 0, 0, scale, number)
                glyphs += g
                doubtful += d
            for cx0, cx1 in cols:
                pad_l = 2 if cx0 > 0 else 0
                pad_r = 2 if cx1 < gray_np.shape[1] else 0
                crop = gray_np[y_top:y_bot, cx0 + pad_l: cx1 - pad_r]
                if crop.size > 0:
                    g, d = _run_tesseract_crop(crop, cx0 + pad_l, y_top, scale, number)
                    glyphs += g
                    doubtful += d
            if y_bot < gray_np.shape[0] - 20:
                g, d = _run_tesseract_crop(gray_np[y_bot:, :], 0, y_bot, scale, number)
                glyphs += g
                doubtful += d
            if glyphs:
                return glyphs, doubtful

    image = enhanced
    data = pytesseract.image_to_data(image, lang="eng", config=TESS_CONFIG, output_type=pytesseract.Output.DICT)
    glyphs, doubtful = [], []
    for i, text in enumerate(data["text"]):
        conf = float(data["conf"][i])
        # Table rules read as "|" or "�"; kept, they fuse neighbouring cells.
        if conf < 0 or not any(c.isalnum() for c in text):
            continue
        x, y, w, h = data["left"][i], data["top"][i], data["width"][i], data["height"][i]
        glyphs.append(Glyph(text.strip(), x / scale, y / scale, (x + w) / scale, (y + h) / scale, number, ocr=True, conf=conf))
        if _DIGIT.search(text) and conf < DIGIT_MIN_CONF:
            doubtful.append(text.strip())
    return glyphs, doubtful


def _ocr(pil_image, scale: float, number: int) -> Tuple[List[Glyph], List[str]]:
    backend = (getattr(settings, "PAYSLIP_OCR_BACKEND", "tesseract") or "tesseract").lower()
    if backend == "paddle":
        try:
            from paddleocr import PaddleOCR  # type: ignore  # pragma: no cover
            image = np.array(_preprocess_scan(pil_image.convert("RGB")))
            engine = PaddleOCR(use_angle_cls=True, lang="en", show_log=False)
            result = engine.ocr(image, cls=True) or []
            glyphs, doubtful = [], []
            for block in result:
                for line in block or []:
                    box, (txt, conf) = line[0], line[1]
                    if not txt or not any(c.isalnum() for c in txt):
                        continue
                    xs_b = [pt[0] for pt in box]
                    ys_b = [pt[1] for pt in box]
                    conf_pct = float(conf) * 100.0
                    glyphs.append(Glyph(
                        txt.strip(), min(xs_b) / scale, min(ys_b) / scale,
                        max(xs_b) / scale, max(ys_b) / scale, number, ocr=True, conf=conf_pct,
                    ))
                    if _DIGIT.search(txt) and conf_pct < DIGIT_MIN_CONF:
                        doubtful.append(txt.strip())
            return glyphs, doubtful
        except ImportError:
            _log.warning("PAYSLIP_OCR_BACKEND=paddle requested, but paddleocr is not installed; falling back to Tesseract.")
    return _ocr_tesseract(pil_image, scale, number)


def group_rows(glyphs: List[Glyph]) -> List[Row]:
    """Glyphs -> rows by baseline, split into cells at column-wide gaps."""
    ordered = sorted(glyphs, key=lambda g: (g.page, g.cy, g.x0))
    lines: List[List[Glyph]] = []
    for g in ordered:
        current = lines[-1] if lines else None
        if (
            current
            and current[0].page == g.page
            and abs(current[0].cy - g.cy) <= ROW_TOLERANCE * min(current[0].height, g.height)
        ):
            current.append(g)
        else:
            lines.append([g])

    rows = []
    for line in lines:
        line.sort(key=lambda g: g.x0)
        cells, text, x, cell_confs = [], line[0].text, line[0].x0, [line[0].conf]
        for prev, g in zip(line, line[1:]):
            gap = g.x0 - prev.x1
            height = min(prev.height, g.height)
            cell_gap = CELL_GAP_OCR if g.ocr else CELL_GAP_TEXT
            # Words of one phrase share a baseline; a shifted one is another cell's
            # text (a top-aligned "Amount" beside a bottom-aligned "Deductions").
            shifted = abs(g.cy - prev.cy) > BASELINE_SHIFT * height
            if gap > cell_gap * height or shifted:
                cells.append((text, x, min(cell_confs)))
                text, x, cell_confs = g.text, g.x0, [g.conf]
            else:
                text += (" " if gap > SPACE_GAP * height else "") + g.text
                cell_confs.append(g.conf)
        cells.append((text, x, min(cell_confs)))
        # Rule lines ("--------", "=====") carry no letters or digits.
        kept = [(t.strip(), cx, cconf) for t, cx, cconf in cells if _HAS_WORD.search(t)]
        row_y0 = min(g.y0 for g in line)
        row_y1 = max(g.y1 for g in line)
        rows.append(Row(
            line[0].page,
            [t for t, _, _ in kept],
            [cx for _, cx, _ in kept],
            y0=row_y0,
            y1=row_y1,
            confs=[cconf for _, _, cconf in kept],
        ))
    return [r for r in rows if r.cells]


_EARNINGS_HEAD = re.compile(r"^\s*earnings?\b", re.IGNORECASE)
_DEDUCTIONS_HEAD = re.compile(r"^\s*deductions?\b", re.IGNORECASE)
# Ends the table: "Total", "Total Earnings", "Gross Earnings" - not "Gross up on ...".
_TOTAL_CELL = re.compile(r"^\s*(total|gross\s+(earnings?|salary|pay|deductions?))\b", re.IGNORECASE)


def _label_after_amount(row: Row, earn: float) -> Optional[float]:
    """Left edge of the first text cell that follows an amount in this row, if any."""
    seen_amount = False
    for cell, x in zip(row.cells, row.xs):
        if _HAS_LETTER.search(cell):
            if seen_amount and x > earn:
                return x
        elif _DIGIT.search(cell):
            seen_amount = True
    return None


def split_side_by_side(rows: List[Row]) -> List[Row]:
    """Re-emit an Earnings | Deductions table as two blocks, one per column.

    A small model reading "Basic | 50,500.00 | EE GPF | 7,575.00" as one row tends to
    file the deduction under earnings. When a header row has both an Earnings and a
    Deductions cell, every cell up to the table's Total row is assigned to the side
    of the header it sits under. Values and labels are unchanged, so grounding holds.
    """
    out: List[Row] = []
    i = 0
    while i < len(rows):
        row = rows[i]
        # A table header starts with its Earnings cell; a summary row that merely
        # mentions both ("Bank | Earnings | Deductions | Net") is not one.
        earn = row.xs[0] if _EARNINGS_HEAD.match(row.cells[0]) else None
        ded = next((x for c, x in zip(row.cells, row.xs) if _DEDUCTIONS_HEAD.match(c)), None)
        end = next(
            (j for j in range(i + 1, len(rows))
             if rows[j].page == row.page and any(_TOTAL_CELL.match(c) for c in rows[j].cells)),
            None,
        )
        if earn is None or ded is None or earn >= ded or end is None:
            out.append(row)
            i += 1
            continue
        # Cells left of the midpoint between the two headers belong to earnings; a
        # value right-aligned under "Amount" still lands on its own side.
        boundary = ded - (ded - earn) * 0.05
        # A centred "Deductions" heading sits right of its own label column
        # ("Basic | 13,260 | Provident Fund | 1,800" under "Earnings   Deductions").
        # A label that follows an earnings amount on the same row is where the
        # deductions side really starts; cut there so label and amount stay together.
        boundary = min([boundary] + [
            x for x in (_label_after_amount(body, earn) for body in rows[i + 1: end + 1]) if x is not None
        ])
        left: List[Row] = []
        right: List[Row] = []
        # The header row is split too: each block keeps its own "Amount | YTD" columns.
        for body in rows[i: end + 1]:
            parts = [
                [(c, x) for c, x in zip(body.cells, body.xs) if x < boundary],
                [(c, x) for c, x in zip(body.cells, body.xs) if x >= boundary],
            ]
            # One "Total" label often serves both columns; carry it over so the
            # deductions total is not left as a bare number.
            if body is rows[end] and parts[0] and parts[1] and not any(_HAS_LETTER.search(c) for c, _ in parts[1]):
                parts[1].insert(0, (parts[0][0][0], boundary))
            for side, part in zip((left, right), parts):
                if part:
                    side.append(Row(body.page, [c for c, _ in part], [x for _, x in part], y0=body.y0, y1=body.y1))
        out += left + right
        i = end + 1
    return out


def read_pdf(data: bytes) -> PdfText:
    """Blocking (pdfium and Tesseract): call it from a worker thread."""
    glyphs: List[Glyph] = []
    doubtful: List[str] = []
    kinds = set()
    ocr_jobs: List[Tuple[int, object, float]] = []

    with _PDFIUM_LOCK:
        pdf = pdfium.PdfDocument(data)
        try:
            page_count = len(pdf)
            for index in range(page_count):
                page = pdf[index]
                try:
                    page_glyphs = _text_layer(page, index + 1)
                    if len(page_glyphs) < MIN_PAGE_CHARS:
                        if not ocr_available():
                            raise OcrUnavailable()
                        width, height = page.get_size()
                        scale = min(DPI / 72.0, MAX_SIDE_PX / max(width, height, 1.0))
                        pil_img = page.render(scale=scale).to_pil()
                        ocr_jobs.append((index + 1, pil_img, scale))
                    else:
                        kinds.add("pdf_text")
                        glyphs += page_glyphs
                finally:
                    page.close()
        finally:
            pdf.close()

    for page_num, pil_img, scale in ocr_jobs:
        page_glyphs, page_doubtful = _ocr(pil_img, scale, page_num)
        doubtful += page_doubtful
        kinds.add("ocr")
        glyphs += page_glyphs

    source = kinds.pop() if len(kinds) == 1 else "mixed"
    return PdfText(split_side_by_side(group_rows(glyphs)), page_count, source, doubtful)


class OcrUnavailable(RuntimeError):
    """A page is a scan and Tesseract is not installed on this host."""


_ORIGINAL_READ_PDF = read_pdf
