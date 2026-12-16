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

    # Full aligned evidence retained even when consumers see just the payable column.
    columns: dict[str, str] = field(default_factory=dict)

    def text(self) -> str:
        return " | ".join(self.cells)


@dataclass
class PdfText:
    rows: List[Row]
    pages: int
    source: str  # "pdf_text", "ocr", "paddle_vl" or "mixed"
    low_confidence_digits: List[str]
    ocr_fallback_reason: Optional[str] = None
    structural_warnings: List[str] = field(default_factory=list)
    hierarchy_debug: List[dict] = field(default_factory=list)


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


def _clean_ruled_page(gray):
    """Estimate skew from long rules. Remove ink from borders, never crop whole columns away."""
    h, w = gray.shape
    if min(h, w) < 200:
        return None
    def mask(img):
        return cv2.threshold(img, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)[1]

    ink = mask(gray)
    # A short opening suppresses characters while retaining sloping table rules.
    runs = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((1, w // 50), np.uint8))
    contours, _ = cv2.findContours(runs, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    angles = []
    for contour in contours:
        _, _, width, height = cv2.boundingRect(contour)
        if width > w / 4 and height < width / 10:
            dx, dy, _, _ = cv2.fitLine(contour, cv2.DIST_L2, 0, 0.01, 0.01).ravel()
            angles.append(np.degrees(np.arctan2(dy, dx)))
    if len(angles) < 2:
        return None
    angle = float(np.median(angles))
    matrix = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1)
    gray = cv2.warpAffine(gray, matrix, (w, h), borderValue=255)
    ink = mask(gray)
    horizontal = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((1, w // 17), np.uint8))
    vertical = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((h // 50, 1), np.uint8))
    gray[cv2.dilate(horizontal | vertical, np.ones((3, 3), np.uint8)) > 0] = 255
    return gray, horizontal, vertical


def _recover_summary(grid, glyphs, scale, number):
    """Retry an omitted ruled summary immediately above net, one cell at a time."""
    image, horizontal, vertical = grid
    rows = group_rows(glyphs)
    net = next((r for r in rows if re.match(r"^\s*(net\s*(pay|salary|amount)|take\s*home)", r.text(), re.I)), None)
    if net is None:
        return [], []
    def centers(profile):
        pixels = np.flatnonzero(profile)
        return [int(np.mean(g)) for g in np.split(pixels, np.where(np.diff(pixels) > 1)[0] + 1) if g.size]

    borders = centers((horizontal[:int(net.y0 * scale)] > 0).sum(axis=1) > image.shape[1] / 3)
    if len(borders) < 2:
        return [], []
    top, bottom = borders[-2:]
    if bottom - top > (net.y1 - net.y0) * scale * 4:
        return [], []
    if any(top < g.cy * scale < bottom for g in glyphs):
        return [], []
    xs = centers((vertical[top:bottom] > 0).sum(axis=0) > (bottom - top) / 2)
    if not 3 <= len(xs) <= 16:
        return [], []
    retry, doubtful = [], []
    for left, right in zip(xs, xs[1:]):
        crop = image[top:bottom, left:right]
        if not np.any(crop < 128):
            continue
        words, low = _run_tesseract_crop(crop, left, top, scale, number)
        retry.extend(words)
        doubtful.extend(low)
    if any(_TOTAL_CELL.match(r.cells[0]) and _DIGIT.search(r.text()) for r in group_rows(retry)):
        return retry, doubtful
    return [], []


def _ocr_tesseract(pil_image, scale: float, number: int) -> Tuple[List[Glyph], List[str]]:
    gray = pil_image.convert("L")
    if cv2 is not None and np is not None:
        cleaned = _clean_ruled_page(np.array(gray))
        if cleaned is not None:
            glyphs, doubtful = _run_tesseract_crop(cleaned[0], 0, 0, scale, number)
            if glyphs:
                retry, low = _recover_summary(cleaned, glyphs, scale, number)
                return glyphs + retry, doubtful + low

    image = _preprocess_scan(gray)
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
            # A formatted amount (decimal or comma-grouped integer) followed by an alphabetic label
            # can be two abutting table cells even without a full character gap.
            next_label = (not g.ocr and g.text.isalpha() and
                          re.fullmatch(r"(?:\d{1,3}(?:,\d{2,3})+|\d[\d,]*\.\d{1,2})", text.strip()))
            if gap > cell_gap * height or shifted or next_label:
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


_EARNINGS_HEAD = re.compile(r"^\s*(?:earnings?|emoluments?)\b", re.IGNORECASE)
_DEDUCTIONS_HEAD = re.compile(r"^\s*(?:deductions?|recoveries)\b", re.IGNORECASE)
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


_INLINE_PAIR = re.compile(r"^(.+?):\s*(?:rs\.?|inr|₹)?\s*(-?[\d,]+(?:\.\d{1,2})?)$", re.I)


def expand_inline_grid(rows: List[Row]) -> List[Row]:
    """Turn parallel key/value columns into rows, joining wrapped labels by x."""
    out = []
    active = False
    pending = {}
    page = None
    for row in rows:
        if row.page != page:
            pending.clear()
            page = row.page
        if len(row.cells) == 1 and re.fullmatch(r"(?:earnings?|deductions?)\s*:?", row.cells[0], re.I):
            active = True
            pending.clear()
            out.append(row)
            continue
        if not active or len(row.xs) != len(row.cells):
            out.append(row)
            continue
        pairs = []
        fragments = {}
        j = 0
        while j < len(row.cells):
            cell, x = row.cells[j], row.xs[j]
            if cell.endswith(":") and j + 1 < len(row.cells) and re.fullmatch(r"[\d,.]+", row.cells[j+1]):
                j += 1
                cell += row.cells[j]
            near = min(pending, key=lambda k: abs(k-x), default=None)
            if near is not None and abs(near-x) < max(2, row.y1-row.y0) and row.y0-pending[near][1] < 2*(row.y1-row.y0):
                cell = pending[near][0] + " " + cell
            match = _INLINE_PAIR.fullmatch(cell)
            if match:
                label, amount = match.groups()
                pairs.append(Row(row.page, [label.strip(), amount], [x, x], row.y0, row.y1))
            elif re.fullmatch(r"[a-zA-Z. ]+", cell):
                fragments[x] = (cell, row.y1)
            j += 1
        pending = fragments
        if pairs:
            out.extend(pairs)
            if any(re.match(r"net\s*(?:pay|salary)", pair.cells[0], re.I) for pair in pairs):
                active = False
        else:
            out.append(row)
    return out


def _join_offset_amounts(rows: List[Row]) -> List[Row]:
    """Attach a slightly offset numeric cell to an adjacent standalone label."""
    joined = []
    for row in rows:
        prev = joined[-1] if joined else None
        if (prev and prev.page == row.page and len(prev.cells) == len(row.cells) == 1
                and prev.xs and row.xs and prev.xs[0] < row.xs[0]
                and row.y0 < prev.y1 and _HAS_LETTER.search(prev.cells[0])
                and re.fullmatch(r"[\d,]+\.\d{2}", row.cells[0])):
            joined[-1] = Row(row.page, prev.cells + row.cells, prev.xs + row.xs,
                             prev.y0, max(prev.y1, row.y1), prev.confs + row.confs)
        else:
            joined.append(row)
    return joined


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
        earn = row.xs[0] if row.xs and _EARNINGS_HEAD.match(row.cells[0]) else None
        ded = next((x for c, x in zip(row.cells, row.xs) if _DEDUCTIONS_HEAD.match(c)), None)
        # A damaged group heading can still be located by two description
        # columns followed by an explicit pair of earnings/deduction totals.
        if (earn is None or ded is None) and i + 1 < len(rows) and not _DIGIT.search(row.text()):
            header = rows[i + 1]
            labels = [x for c, x in zip(header.cells, header.xs)
                      if re.search(r"\b(description|particulars|component)\b", c, re.I)]
            if len(labels) == 2 and header.page == row.page:
                for following in rows[i + 2:]:
                    if following.page != row.page or re.search(r"net\s*pay|tax worksheet", following.text(), re.I):
                        break
                    if re.search(r"(gross|total)\s+earnings?.*(gross|total)\s+deductions?", following.text(), re.I):
                        earn, ded = labels
                        row = Row(row.page, ["Earnings", "Deductions"], labels, row.y0, row.y1)
                        break
        if earn is None or ded is None:
            out.append(row)
            i += 1
            continue
        end = next(
            (j for j in range(i + 1, len(rows))
             if rows[j].page == row.page and _DIGIT.search(rows[j].text())
             and any(_TOTAL_CELL.match(c) for c in rows[j].cells)),
            None,
        )
        if earn >= ded or end is None:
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
        # Employer contributions are a separate zone, not employee deductions.
        contribution = next((x for c, x in zip(row.cells, row.xs)
                             if x > ded and re.match(r"(?:employer\s+)?contributions?\b", c, re.I)), None)
        limit = float("inf")
        if contribution is not None:
            limit = min([contribution] + [
                x for x in (_label_after_amount(body, ded) for body in rows[i+1:end+1]) if x is not None
            ])
        left: List[Row] = []
        right: List[Row] = []
        # The header row is split too: each block keeps its own "Amount | YTD" columns.
        for body in [row, *rows[i + 1: end + 1]]:
            parts = [
                [(c, x) for c, x in zip(body.cells, body.xs) if x < boundary],
                [(c, x) for c, x in zip(body.cells, body.xs) if boundary <= x < limit],
            ]
            # One "Total" label often serves both columns; carry it over so the
            # deductions total is not left as a bare number.
            if body is rows[end] and parts[0] and parts[1] and not any(_HAS_LETTER.search(c) for c, _ in parts[1]):
                parts[1].insert(0, (parts[0][0][0], boundary))
            for side, part in zip((left, right), parts):
                if part:
                    xs = [x for _, x in part]
                    confs = [conf for x, conf in zip(body.xs, body.confs) if x in xs]
                    side.append(Row(body.page, [c for c, _ in part], xs, body.y0, body.y1,
                                    confs if len(confs) == len(xs) else []))
        out += left + right
        i = end + 1
    return out


def detect_page_columns(
    pil_image,
    scale: float,
    region_bbox_px: Optional[Tuple[int, int, int, int]] = None,
) -> Tuple[float, List[float]]:
    """Estimate page/region width in PDF points and major vertical column boundaries from a scan."""
    w_px, h_px = pil_image.size
    safe_scale = max(scale, 0.1)
    page_w_pt = w_px / safe_scale
    if cv2 is None or np is None:
        return page_w_pt, []
    try:
        gray = np.array(pil_image.convert("L"))
        if region_bbox_px is not None:
            rx0, ry0, rx1, ry1 = region_bbox_px
            rx0, ry0 = max(0, rx0), max(0, ry0)
            rx1, ry1 = min(w_px, rx1), min(h_px, ry1)
            gray = gray[ry0:ry1, rx0:rx1]
            x_offset_px = rx0
            page_w_pt = max(rx1 - rx0, 1) / safe_scale
        else:
            x_offset_px = 0
        h, w = gray.shape[:2]
        if h < 120 or w < 200:
            return page_w_pt, []
        _, ink = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
        # Detect vertical table border lines spanning at least 12% of region height.
        vertical = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((max(h // 10, 25), 1), np.uint8))
        profile = (vertical > 0).sum(axis=0) > max(h // 12, 20)
        pixels = np.flatnonzero(profile)
        if pixels.size == 0:
            return page_w_pt, []
        xs_px = [int(np.mean(g)) + x_offset_px for g in np.split(pixels, np.where(np.diff(pixels) > 3)[0] + 1) if g.size]
        return page_w_pt, [round(x / safe_scale, 2) for x in xs_px]
    except Exception:
        return page_w_pt, []


def read_pdf(
    data: bytes,
    *,
    force_ocr_backend: Optional[str] = None,
    dpi: int = DPI,
    high_res: bool = False,
) -> PdfText:
    """Blocking (pdfium, PaddleOCR-VL-1.6, and Tesseract): call from a worker thread."""
    glyphs: List[Glyph] = []
    vl_rows: List[Row] = []
    doubtful: List[str] = []
    kinds = set()
    ocr_jobs: List[Tuple[int, object, float]] = []
    fallback_reason: Optional[str] = None
    structural_warnings: List[str] = []
    hierarchy_debug: List[dict] = []
    backend = (force_ocr_backend or getattr(settings, "PAYSLIP_OCR_BACKEND", "tesseract") or "tesseract").lower()

    with _PDFIUM_LOCK:
        pdf = pdfium.PdfDocument(data)
        try:
            page_count = len(pdf)
            for index in range(page_count):
                page = pdf[index]
                try:
                    page_glyphs = _text_layer(page, index + 1)
                    if len(page_glyphs) < MIN_PAGE_CHARS:
                        if backend != "paddle_vl" and not ocr_available():
                            raise OcrUnavailable()
                        width, height = page.get_size()
                        scale = min(dpi / 72.0, MAX_SIDE_PX / max(width, height, 1.0))
                        pil_img = page.render(scale=scale).to_pil()
                        if high_res:
                            pil_img = _preprocess_scan(pil_img)
                        ocr_jobs.append((index + 1, pil_img, scale))
                    else:
                        kinds.add("pdf_text")
                        glyphs += page_glyphs
                finally:
                    page.close()
        finally:
            pdf.close()

    for page_num, pil_img, scale in ocr_jobs:
        if backend == "paddle_vl":
            from app.services import payslip_paddle_vl

            try:
                page_w_pt, col_edges_pt = detect_page_columns(pil_img, scale)
                page_h_pt = round(pil_img.size[1] / max(scale, 0.1), 2)
                page_warnings: List[str] = []
                page_debug: List[dict] = []
                page_rows = payslip_paddle_vl.parse_page_image_sync(
                    pil_img,
                    page_num,
                    page_width_pt=page_w_pt,
                    page_height_pt=page_h_pt,
                    col_edges_pt=col_edges_pt,
                    high_res=high_res,
                    scale=scale,
                    out_warnings=page_warnings,
                    out_debug=page_debug,
                )
                vl_rows.extend(page_rows)
                structural_warnings.extend(page_warnings)
                hierarchy_debug.extend(page_debug)
                kinds.add("paddle_vl")
                continue
            except payslip_paddle_vl.PaddleVLUnavailable as exc:
                fallback_reason = str(exc)
                _log.warning(f"PaddleOCR-VL-1.6 fallback on page {page_num}: {exc}")
                if not ocr_available():
                    raise OcrUnavailable() from exc

        page_glyphs, page_doubtful = _ocr(pil_img, scale, page_num)
        doubtful += page_doubtful
        kinds.add("ocr")
        glyphs += page_glyphs

    source = kinds.pop() if len(kinds) == 1 else ("mixed" if kinds else "pdf_text")
    rows = _join_offset_amounts(group_rows(glyphs)) if glyphs else []
    if vl_rows:
        rows = sorted(rows + vl_rows, key=lambda r: r.page)
    for row in rows:
        # OCR often joins a printed amount to its spelling on the same line.
        if re.search(r"\b(net\s*(pay|salary|amount)|take\s*home)\b", row.text(), re.I):
            for i, cell in enumerate(row.cells):
                match = re.fullmatch(r"(.+?\d)\s+(\([A-Za-z].*)", cell)
                if match:
                    row.cells[i:i+1] = match.groups()
                    row.xs.insert(i+1, row.xs[i])
                    if row.confs and i < len(row.confs):
                        row.confs.insert(i+1, row.confs[i])
                    break
    return PdfText(
        split_side_by_side(rows),
        page_count,
        source,
        doubtful,
        ocr_fallback_reason=fallback_reason,
        structural_warnings=list(dict.fromkeys(structural_warnings)),
        hierarchy_debug=hierarchy_debug,
    )


class OcrUnavailable(RuntimeError):
    """A page is a scan and Tesseract is not installed on this host."""


_ORIGINAL_READ_PDF = read_pdf
