"""PaddleOCR-VL-1.6 (0.9B VLM) client for high-accuracy scanned payslip & table OCR.

Calls a local OpenAI-compatible llama.cpp / vLLM server running
`PaddlePaddle/PaddleOCR-VL-1.6-GGUF` behind a cross-process Redis inference lock.
Parses OTSL (<fcel>/<lcel>/<ecel>/<ucel>/<xcel>/<nl>), recursive nested HTML tables
(`<table>`, `<thead>`, `<tbody>`, `<tfoot>`, `<caption>`, `rowspan`, `colspan`, `<br>`),
Markdown tables, and fixed-width text into a hierarchical `TableNode` tree before
projecting cleanly back into positioned `Row` objects.
Raises `PaddleVLUnavailable` on transport/runtime failures so callers fall back
cleanly to OpenCV + Tesseract.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import html
from html.parser import HTMLParser
import io
import math
import re
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx

from app.core.config import settings
from app.core.logging import logger
from app.services import inference_lock, payslip_layout, payslip_layout_client
from app.services.payslip_reader import Row
from app.services.payslip_table_structure import (
    HierarchicalPageResult,
    LooseTextLine,
    TableCell,
    TableNode,
    deduplicate_tagged_rows,
    map_col_x_to_page_pt,
    project_to_rows,
    reconstruct_hierarchical_table,
)

# Official PaddleOCR-VL-1.6-GGUF clip.vision.image_max_pixels budget is 1,003,520
# (Spotting: allows up to 1,605,632). Matching these avoids silent server downscaling.
_MAX_IMAGE_PIXELS = 1_003_520
_HIGH_RES_BAND_PIXELS = 1_605_632
_SYNTH_X0 = 36.0
_DEFAULT_PAGE_WIDTH_PT = 595.0
_DEFAULT_PAGE_HEIGHT_PT = 842.0
_UNKNOWN_CONF = -1.0

_HEADER_PROMPT = "OCR:"
_OCR_PROMPT = "Table Recognition:"
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-+:?\s*\|)+\s*:?-+:?\s*\|?\s*$")
_LATEX_INLINE_RE = re.compile(r"\$([^$]+)\$")
_MULTI_SPACE_SPLIT_RE = re.compile(r"\s{2,}")
_OTSL_TAG_RE = re.compile(r"<(?:fcel|lcel|ecel|ucel|xcel|nl)>")
_NET_PAY_INLINE_RE = re.compile(
    r"^\s*((?:net\s*(?:pay|salary|amount)|take\s*home))\s*(?:[:=-]|\s)*(?:rs\.?|inr|₹)?\s*([\d,]+\.\d{1,2})(?:\s+(\([A-Za-z].*|ONLY\b.*))?\s*$",
    re.IGNORECASE,
)

# Tests inject httpx.BaseTransport here; production uses default network transport.
_transport: Optional[httpx.BaseTransport] = None


class PaddleVLUnavailable(RuntimeError):
    """The PaddleOCR-VL-1.6 server could not be reached or did not answer cleanly."""


def _clean_cell_text(raw: str) -> str:
    txt = html.unescape(raw)
    txt = _LATEX_INLINE_RE.sub(lambda m: m.group(1), txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt


@dataclass
class _PendingCell:
    raw_text: str
    colspan: int
    rowspan: int
    is_header: bool
    child_tables: List[TableNode] = field(default_factory=list)


@dataclass
class _HtmlTableFrame:
    frame_id: str
    parent_id: Optional[str]
    occupied: Dict[Tuple[int, int], TableCell] = field(default_factory=dict)
    tbody_rows: List[Tuple[int, List[TableCell]]] = field(default_factory=list)
    tfoot_rows: List[Tuple[int, List[TableCell]]] = field(default_factory=list)
    caption_parts: List[str] = field(default_factory=list)
    next_row_idx: int = 0
    in_caption: bool = False
    in_thead: bool = False
    in_tfoot: bool = False
    in_row: bool = False
    in_cell: bool = False
    cell_is_header: bool = False
    cell_colspan: int = 1
    cell_rowspan: int = 1
    cell_parts: List[str] = field(default_factory=list)
    cell_children: List[TableNode] = field(default_factory=list)
    row_pending_cells: List[_PendingCell] = field(default_factory=list)
    depth_overflow: bool = False

    def finalize_grid(self) -> List[List[TableCell]]:
        """Assemble ordered rows (`<caption>`, `<thead>`/`<tbody>`, `<tfoot>`) into a padded 2D grid."""
        combined_entries = list(self.tbody_rows) + list(self.tfoot_rows)
        if not combined_entries:
            caption_txt = _clean_cell_text("".join(self.caption_parts))
            if not caption_txt:
                return []
            return [[TableCell(row=0, col=0, colspan=1, rowspan=1, text=caption_txt, is_header=True)]]

        max_cols = max((len(r) for _, r in combined_entries), default=1)
        grid: List[List[TableCell]] = []
        caption_txt = _clean_cell_text("".join(self.caption_parts))
        if caption_txt:
            cap_row = [TableCell(row=0, col=0, colspan=max_cols, rowspan=1, text=caption_txt, is_header=True)]
            for c in range(1, max_cols):
                cap_row.append(TableCell(row=0, col=c, colspan=1, rowspan=1, text="", is_header=True, is_empty=True))
            grid.append(cap_row)

        for _, row_cells in combined_entries:
            out_r = len(grid)
            padded = list(row_cells)
            for c in padded:
                c.row = out_r
            while len(padded) < max_cols:
                padded.append(TableCell(row=out_r, col=len(padded), colspan=1, rowspan=1, text="", is_empty=True))
            grid.append(padded)
        return grid


class _RecursiveHtmlParser(HTMLParser):
    """Stack-based parser for mixed text, Markdown, and nested HTML tables with spans and `<br>` sub-rows."""

    def __init__(self, *, max_depth: int = 3, page: int = 1, source: str = "paddle_vl_ocr") -> None:
        super().__init__(convert_charrefs=False)
        self._max_depth = max(1, max_depth)
        self._page = page
        self._source = source
        self._table_seq = 0
        self._overflow_depth = 0
        self.blocks: List[Tuple[str, Any]] = []  # ("text", str) | ("table", grid, warnings)
        self._text_buf: List[str] = []
        self._stack: List[_HtmlTableFrame] = []

    def _flush_text(self) -> None:
        raw = "".join(self._text_buf)
        self._text_buf.clear()
        for line in raw.splitlines():
            if line.strip():
                self.blocks.append(("text", line))

    @staticmethod
    def _parse_span(attr_map: Dict[str, str], key: str) -> int:
        try:
            return max(int(attr_map.get(key) or 1), 1)
        except ValueError:
            return 1

    def _place_row_cells(self, frame: _HtmlTableFrame, items: List[_PendingCell]) -> None:
        r = frame.next_row_idx
        row_slots: Dict[int, TableCell] = {}

        # First materialize any rowspan continuations carried from earlier rows into row `r`.
        max_occupied_col = max((col for (row_i, col) in frame.occupied if row_i == r), default=-1)
        for col in range(max_occupied_col + 1):
            if (r, col) in frame.occupied:
                row_slots[col] = TableCell(
                    row=r, col=col, colspan=1, rowspan=1, text="", is_empty=True
                )

        col_cursor = 0
        for item in items:
            while (r, col_cursor) in frame.occupied or col_cursor in row_slots:
                col_cursor += 1
            cleaned = _clean_cell_text(item.raw_text)
            anchor = TableCell(
                row=r,
                col=col_cursor,
                colspan=item.colspan,
                rowspan=item.rowspan,
                text=cleaned,
                is_header=item.is_header,
                is_empty=not bool(cleaned),
                child_tables=list(item.child_tables),
            )
            row_slots[col_cursor] = anchor
            for dc in range(1, item.colspan):
                row_slots[col_cursor + dc] = TableCell(
                    row=r, col=col_cursor + dc, colspan=1, rowspan=1, text="", is_header=item.is_header, is_empty=True
                )
            for dr in range(item.rowspan):
                for dc in range(item.colspan):
                    if dr == 0 and dc == 0:
                        continue
                    frame.occupied[(r + dr, col_cursor + dc)] = anchor
            col_cursor += item.colspan

        if not row_slots:
            return
        max_col = max(row_slots)
        row_list = [
            row_slots.get(c, TableCell(row=r, col=c, colspan=1, rowspan=1, text="", is_empty=True))
            for c in range(max_col + 1)
        ]
        target = frame.tfoot_rows if frame.in_tfoot else frame.tbody_rows
        target.append((r, row_list))
        frame.next_row_idx += 1

    def _expand_br_subrows(self, pending: List[_PendingCell]) -> Optional[List[List[_PendingCell]]]:
        """Split a `<tr>` whose parallel columns use `<br>` for aligned items into multiple rows."""
        if not pending:
            return None
        if any(p.rowspan > 1 or p.child_tables for p in pending):
            return None
        split_cols: List[List[str]] = []
        counts: List[int] = []
        for p in pending:
            lines = [_clean_cell_text(part) for part in p.raw_text.split("\n")]
            lines = [ln for ln in lines if ln]
            split_cols.append(lines)
            if lines:
                counts.append(len(lines))
        if len(counts) < 2:
            return None
        k = counts[0]
        if k < 2 or any(cnt != k for cnt in counts):
            return None
        expanded: List[List[_PendingCell]] = []
        for idx in range(k):
            sub_row: List[_PendingCell] = []
            for p, lines in zip(pending, split_cols):
                txt = lines[idx] if lines else ""
                sub_row.append(
                    _PendingCell(
                        raw_text=txt,
                        colspan=p.colspan,
                        rowspan=1,
                        is_header=p.is_header,
                        child_tables=[],
                    )
                )
            expanded.append(sub_row)
        return expanded

    def _close_cell(self, frame: _HtmlTableFrame) -> None:
        if not frame.in_cell:
            return
        frame.row_pending_cells.append(
            _PendingCell(
                raw_text="".join(frame.cell_parts),
                colspan=frame.cell_colspan,
                rowspan=frame.cell_rowspan,
                is_header=frame.cell_is_header or frame.in_thead,
                child_tables=list(frame.cell_children),
            )
        )
        frame.in_cell = False
        frame.cell_parts = []
        frame.cell_children = []

    def _close_row(self, frame: _HtmlTableFrame) -> None:
        self._close_cell(frame)
        if not frame.in_row:
            return
        pending = frame.row_pending_cells
        frame.row_pending_cells = []
        frame.in_row = False
        if not pending:
            return
        subrows = self._expand_br_subrows(pending)
        if subrows is not None:
            for sr in subrows:
                self._place_row_cells(frame, sr)
        else:
            self._place_row_cells(frame, pending)

    def _close_table(self, *, truncated: bool = False) -> None:
        if not self._stack:
            return
        frame = self._stack.pop()
        self._close_row(frame)
        grid = frame.finalize_grid()
        warnings = ["shallow_depth"] if frame.depth_overflow else []
        if self._stack:
            parent = self._stack[-1]
            if grid:
                node = reconstruct_hierarchical_table(
                    grid,
                    table_id=frame.frame_id,
                    parent_id=parent.frame_id,
                    page=self._page,
                    source=self._source,
                    truncated=truncated,
                )
                node.warnings = list(dict.fromkeys(node.warnings + warnings))
                if parent.in_cell:
                    parent.cell_children.append(node)
                else:
                    # Nested <table> placed directly inside <table>/<tr> without wrapping <td>
                    if not parent.in_row:
                        parent.in_row = True
                    parent.row_pending_cells.append(
                        _PendingCell(raw_text="", colspan=1, rowspan=1, is_header=False, child_tables=[node])
                    )
        else:
            if grid:
                self.blocks.append(("table", grid, warnings))

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "table":
            if not self._stack:
                self._flush_text()
            elif len(self._stack) >= self._max_depth:
                self._overflow_depth += 1
                self._stack[-1].depth_overflow = True
                return
            self._table_seq += 1
            parent_id = self._stack[-1].frame_id if self._stack else None
            self._stack.append(_HtmlTableFrame(frame_id=f"t{self._table_seq}", parent_id=parent_id))
            return

        if not self._stack:
            if t == "br":
                self._text_buf.append("\n")
            return

        if self._overflow_depth > 0:
            if t == "br" and self._stack[-1].in_cell:
                self._stack[-1].cell_parts.append("\n")
            return

        frame = self._stack[-1]
        if t == "caption":
            frame.in_caption = True
        elif t == "thead":
            frame.in_thead = True
        elif t == "tfoot":
            frame.in_tfoot = True
        elif t == "tr":
            if frame.in_row:
                self._close_row(frame)
            frame.in_row = True
            frame.row_pending_cells = []
        elif t in ("td", "th"):
            if frame.in_cell:
                self._close_cell(frame)
            if not frame.in_row:
                frame.in_row = True
                frame.row_pending_cells = []
            frame.in_cell = True
            frame.cell_is_header = t == "th" or frame.in_thead
            frame.cell_colspan = self._parse_span(attr_map, "colspan")
            frame.cell_rowspan = self._parse_span(attr_map, "rowspan")
            frame.cell_parts = []
            frame.cell_children = []
        elif t == "br":
            if frame.in_cell:
                frame.cell_parts.append("\n")
            elif frame.in_caption:
                frame.caption_parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "table":
            if self._overflow_depth > 0:
                self._overflow_depth -= 1
                return
            self._close_table(truncated=False)
            return

        if not self._stack or self._overflow_depth > 0:
            return

        frame = self._stack[-1]
        if t == "caption":
            frame.in_caption = False
        elif t == "thead":
            frame.in_thead = False
        elif t == "tfoot":
            frame.in_tfoot = False
        elif t in ("td", "th"):
            self._close_cell(frame)
        elif t == "tr":
            self._close_row(frame)

    def handle_data(self, data: str) -> None:
        if self._stack:
            frame = self._stack[-1]
            if frame.in_cell:
                frame.cell_parts.append(data)
            elif frame.in_caption:
                frame.caption_parts.append(data)
            elif self._overflow_depth > 0:
                frame.cell_parts.append(data)
        else:
            self._text_buf.append(data)

    def handle_entityref(self, name: str) -> None:
        self.handle_data(html.unescape(f"&{name};"))

    def handle_charref(self, name: str) -> None:
        self.handle_data(html.unescape(f"&#{name};"))

    def close(self) -> None:
        super().close()
        self._overflow_depth = 0
        while self._stack:
            self._close_table(truncated=True)
        self._flush_text()


def _parse_otsl_blocks(text: str) -> List[Tuple[str, Any]]:
    """Parse PaddleOCR-VL OTSL tokens (<fcel>, <lcel>, <ecel>, <ucel>, <xcel>, <nl>) into text and 2D grids."""
    blocks: List[Tuple[str, Any]] = []
    grid: List[List[TableCell]] = []
    anchor_map: Dict[Tuple[int, int], TableCell] = {}

    def flush_grid() -> None:
        nonlocal grid, anchor_map
        if not grid:
            return
        max_cols = max((len(r) for r in grid), default=1)
        for r_idx, row in enumerate(grid):
            while len(row) < max_cols:
                row.append(TableCell(row=r_idx, col=len(row), colspan=1, rowspan=1, text="", is_empty=True))
        blocks.append(("table", grid, []))
        grid = []
        anchor_map = {}

    for raw_line in text.split("<nl>"):
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        tokens = list(_OTSL_TAG_RE.finditer(raw_line))
        if not tokens:
            cleaned = _clean_cell_text(raw_line)
            if cleaned:
                flush_grid()
                blocks.append(("text", cleaned))
            continue

        r_idx = len(grid)
        row_cells: List[TableCell] = []
        for idx, match in enumerate(tokens):
            tag = match.group(0)
            start = match.end()
            end = tokens[idx + 1].start() if idx + 1 < len(tokens) else len(raw_line)
            content = _clean_cell_text(raw_line[start:end])
            c_idx = idx

            if tag == "<fcel>":
                cell = TableCell(
                    row=r_idx, col=c_idx, colspan=1, rowspan=1, text=content, is_empty=not bool(content)
                )
                row_cells.append(cell)
                anchor_map[(r_idx, c_idx)] = cell
            elif tag == "<ecel>":
                row_cells.append(TableCell(row=r_idx, col=c_idx, colspan=1, rowspan=1, text="", is_empty=True))
            elif tag == "<lcel>":
                left_anchor = anchor_map.get((r_idx, c_idx - 1))
                if left_anchor is not None:
                    left_anchor.colspan += 1
                    if content:
                        left_anchor.text = f"{left_anchor.text} {content}".strip()
                        left_anchor.is_empty = False
                    anchor_map[(r_idx, c_idx)] = left_anchor
                elif content:
                    cell = TableCell(row=r_idx, col=c_idx, colspan=1, rowspan=1, text=content, is_empty=False)
                    row_cells.append(cell)
                    anchor_map[(r_idx, c_idx)] = cell
                    continue
                row_cells.append(TableCell(row=r_idx, col=c_idx, colspan=1, rowspan=1, text="", is_empty=True))
            elif tag == "<ucel>":
                up_anchor = anchor_map.get((r_idx - 1, c_idx))
                if up_anchor is not None:
                    if up_anchor.row == r_idx - 1 or up_anchor.col == c_idx:
                        up_anchor.rowspan = max(up_anchor.rowspan, r_idx - up_anchor.row + 1)
                    if content:
                        up_anchor.text = f"{up_anchor.text} {content}".strip()
                        up_anchor.is_empty = False
                    anchor_map[(r_idx, c_idx)] = up_anchor
                row_cells.append(TableCell(row=r_idx, col=c_idx, colspan=1, rowspan=1, text="", is_empty=True))
            elif tag == "<xcel>":
                anchor = anchor_map.get((r_idx, c_idx - 1)) or anchor_map.get((r_idx - 1, c_idx))
                if anchor is not None:
                    anchor.colspan = max(anchor.colspan, c_idx - anchor.col + 1)
                    anchor.rowspan = max(anchor.rowspan, r_idx - anchor.row + 1)
                    if content:
                        anchor.text = f"{anchor.text} {content}".strip()
                        anchor.is_empty = False
                    anchor_map[(r_idx, c_idx)] = anchor
                row_cells.append(TableCell(row=r_idx, col=c_idx, colspan=1, rowspan=1, text="", is_empty=True))

        if row_cells:
            grid.append(row_cells)

    flush_grid()
    return blocks


def _markdown_row_to_grid(lines: List[str]) -> List[List[TableCell]]:
    grid: List[List[TableCell]] = []
    max_cols = 1
    parsed_rows: List[List[str]] = []
    for ln in lines:
        stripped = ln.strip()
        if _TABLE_SEP_RE.match(stripped):
            continue
        parts = [_clean_cell_text(p) for p in stripped[1:-1].split("|")]
        max_cols = max(max_cols, len(parts))
        parsed_rows.append(parts)
    for r_idx, parts in enumerate(parsed_rows):
        row = [
            TableCell(
                row=r_idx,
                col=c_idx,
                colspan=1,
                rowspan=1,
                text=txt,
                is_header=(r_idx == 0),
                is_empty=not bool(txt),
            )
            for c_idx, txt in enumerate(parts)
        ]
        while len(row) < max_cols:
            row.append(TableCell(row=r_idx, col=len(row), colspan=1, rowspan=1, text="", is_empty=True))
        grid.append(row)
    return grid


def _group_markdown_and_text_blocks(raw_blocks: List[Tuple[str, Any]]) -> List[Tuple[str, Any]]:
    """Convert contiguous pipe-Markdown table lines inside text blocks into structured table grids."""
    grouped: List[Tuple[str, Any]] = []
    md_buf: List[str] = []

    def flush_md() -> None:
        nonlocal md_buf
        if not md_buf:
            return
        grid = _markdown_row_to_grid(md_buf)
        if grid:
            grouped.append(("table", grid, []))
        md_buf = []

    for blk in raw_blocks:
        if blk[0] != "text":
            flush_md()
            grouped.append(blk)
            continue
        line = str(blk[1])
        stripped = line.strip()
        is_md = _TABLE_SEP_RE.match(stripped) or (
            stripped.startswith("|") and stripped.endswith("|") and stripped.count("|") >= 2
        )
        if is_md:
            md_buf.append(line)
        else:
            flush_md()
            grouped.append(blk)
    flush_md()
    return grouped


def _split_aligned_line(raw_line: str, region_x0: float, region_x1: float) -> Optional[Tuple[List[str], List[float]]]:
    stripped = raw_line.rstrip()
    if not stripped.strip() or _TABLE_SEP_RE.match(stripped):
        return None
    cells_with_pos: List[Tuple[str, float]] = []
    cursor = 0
    line_len = max(len(stripped), 40)
    pad = min(4.0, max(region_x1 - region_x0, 1.0) * 0.03)
    usable = max((region_x1 - region_x0) - 2.0 * pad, 1.0)
    for part in _MULTI_SPACE_SPLIT_RE.split(stripped):
        pos = stripped.find(part, cursor)
        cursor = pos + len(part)
        cleaned = _clean_cell_text(part)
        if cleaned:
            phys_x = round(region_x0 + pad + (pos / float(line_len)) * usable, 2)
            cells_with_pos.append((cleaned, phys_x))
    if not cells_with_pos:
        return None
    return [c for c, _ in cells_with_pos], [x for _, x in cells_with_pos]


def _expand_net_pay_row(
    cells: List[str],
    xs: List[float],
    page: int,
    *,
    y0: float = 0.0,
    y1: float = 0.0,
) -> List[Row]:
    """Split a merged cell like 'Net Pay Rs. 120,541.00' into ['Net Pay', '120,541.00']."""
    if len(cells) == 1:
        m = _NET_PAY_INLINE_RE.match(cells[0])
        if m:
            label, amount, words = m.group(1).strip(), m.group(2).strip(), m.group(3)
            out = [
                Row(
                    page=page,
                    cells=[label, amount],
                    xs=[xs[0], round(xs[0] + 120.0, 2)],
                    y0=y0,
                    y1=y1,
                    confs=[_UNKNOWN_CONF, _UNKNOWN_CONF],
                )
            ]
            if words:
                out.append(Row(page=page, cells=[words.strip()], xs=[xs[0]], y0=y0, y1=y1, confs=[_UNKNOWN_CONF]))
            return out
    return [Row(page=page, cells=cells, xs=xs, y0=y0, y1=y1, confs=[_UNKNOWN_CONF] * len(cells))]


def _block_line_weight(blk: Tuple[str, Any]) -> int:
    if blk[0] == "table":
        return max(len(blk[1]), 1)
    return 1


def parse_vl_output_structured(
    text: str,
    page: int = 1,
    *,
    page_width_pt: float = _DEFAULT_PAGE_WIDTH_PT,
    page_height_pt: float = _DEFAULT_PAGE_HEIGHT_PT,
    region_bbox_pt: Optional[Tuple[float, float, float, float]] = None,
    col_edges_pt: Optional[Sequence[float]] = None,
    source: str = "paddle_vl_ocr",
    truncated: bool = False,
) -> HierarchicalPageResult:
    """Parse PaddleOCR-VL-1.6 output into a structured `HierarchicalPageResult` of `TableNode`s and loose lines."""
    if not text or not text.strip():
        return HierarchicalPageResult(page=page, truncated=truncated)

    rx0, ry0, rx1, ry1 = region_bbox_pt or (0.0, 0.0, float(page_width_pt), float(page_height_pt))
    if "<fcel>" in text or "<nl>" in text:
        blocks = _parse_otsl_blocks(text)
    else:
        max_depth = int(getattr(settings, "PAYSLIP_LAYOUT_MAX_DEPTH", 3) or 3)
        parser = _RecursiveHtmlParser(max_depth=max_depth, page=page, source=source)
        parser.feed(text)
        parser.close()
        blocks = _group_markdown_and_text_blocks(parser.blocks)

    if not blocks:
        return HierarchicalPageResult(page=page, truncated=truncated)

    total_weight = sum(_block_line_weight(b) for b in blocks)
    region_h = max(ry1 - ry0, 1.0)
    unit_h = region_h / max(total_weight, 1)

    tables: List[TableNode] = []
    loose_lines: List[LooseTextLine] = []
    warnings: List[str] = ["truncated_table_recognition"] if truncated else []
    cursor_weight = 0
    table_counter = 0

    for blk in blocks:
        w = _block_line_weight(blk)
        by0 = round(ry0 + cursor_weight * unit_h, 2)
        by1 = round(ry0 + (cursor_weight + w) * unit_h, 2)
        cursor_weight += w

        if blk[0] == "table":
            table_counter += 1
            grid: List[List[TableCell]] = blk[1]
            extra_warnings: List[str] = blk[2] if len(blk) > 2 else []
            node = reconstruct_hierarchical_table(
                grid,
                table_id=f"p{page}-t{table_counter}",
                page=page,
                source=source,
                bbox_pt=(rx0, by0, rx1, by1),
                truncated=truncated,
            )
            node.warnings = list(dict.fromkeys(node.warnings + extra_warnings))
            warnings.extend(node.warnings)
            tables.append(node)
        else:
            raw_line = str(blk[1])
            split = _split_aligned_line(raw_line, rx0, rx1)
            if split is None:
                continue
            cells, xs = split
            loose_lines.append(
                LooseTextLine(
                    page=page,
                    text=_clean_cell_text(raw_line),
                    cells=cells,
                    xs=xs,
                    y0=by0,
                    y1=round(by0 + max(unit_h * 0.85, 8.0), 2),
                    is_structured_table=False,
                )
            )

    if col_edges_pt and tables:
        _ = col_edges_pt  # Applied cleanly during projection via `project_to_rows`

    return HierarchicalPageResult(
        page=page,
        tables=tables,
        loose_lines=loose_lines,
        warnings=list(dict.fromkeys(warnings)),
        truncated=truncated,
    )


def _legacy_parse_vl_output_to_rows(
    text: str,
    page: int = 1,
    *,
    page_width_pt: float = _DEFAULT_PAGE_WIDTH_PT,
    col_edges_pt: Optional[Sequence[float]] = None,
) -> List[Row]:
    """Legacy flat parser path used when `PAYSLIP_HIERARCHICAL_TABLES_ENABLED=False` or shadow-comparing."""
    if not text or not text.strip():
        return []
    blocks = (
        _parse_otsl_blocks(text)
        if ("<fcel>" in text or "<nl>" in text)
        else _group_markdown_and_text_blocks(
            _flat_html_blocks(text, page=page)
        )
    )
    rows: List[Row] = []
    for blk in blocks:
        if blk[0] == "table":
            grid: List[List[TableCell]] = blk[1]
            total_cols = max((len(r) for r in grid), default=2)
            for row_cells in grid:
                non_empty = [c for c in row_cells if not c.is_empty and c.text]
                if not non_empty:
                    continue
                cells = [c.text for c in non_empty]
                xs = [
                    map_col_x_to_page_pt(c.col, max(total_cols, 2), 0.0, page_width_pt, col_edges_pt)
                    for c in non_empty
                ]
                rows.extend(_expand_net_pay_row(cells, xs, page))
        else:
            split = _split_aligned_line(str(blk[1]), 0.0, page_width_pt)
            if split:
                rows.extend(_expand_net_pay_row(split[0], split[1], page))
    return rows


def _flat_html_blocks(text: str, *, page: int) -> List[Tuple[str, Any]]:
    parser = _RecursiveHtmlParser(max_depth=1, page=page, source="paddle_vl_legacy")
    parser.feed(text)
    parser.close()
    return parser.blocks


def _expand_projected_net_pay(rows: List[Row]) -> List[Row]:
    out: List[Row] = []
    for row in rows:
        out.extend(_expand_net_pay_row(row.cells, row.xs, row.page, y0=row.y0, y1=row.y1))
    return out


def parse_vl_output_to_rows(
    text: str,
    page: int = 1,
    *,
    page_width_pt: float = _DEFAULT_PAGE_WIDTH_PT,
    page_height_pt: float = _DEFAULT_PAGE_HEIGHT_PT,
    region_bbox_pt: Optional[Tuple[float, float, float, float]] = None,
    col_edges_pt: Optional[Sequence[float]] = None,
    hierarchical: Optional[bool] = None,
    truncated: bool = False,
) -> List[Row]:
    """Convert PaddleOCR-VL-1.6 OTSL / HTML / Markdown / aligned text into positioned `Row` objects."""
    if not text or not text.strip():
        return []

    use_hier = (
        bool(getattr(settings, "PAYSLIP_HIERARCHICAL_TABLES_ENABLED", True))
        if hierarchical is None
        else hierarchical
    )
    if not use_hier:
        legacy_rows = _legacy_parse_vl_output_to_rows(
            text, page=page, page_width_pt=page_width_pt, col_edges_pt=col_edges_pt
        )
        if bool(getattr(settings, "PAYSLIP_LAYOUT_SHADOW_MODE", False)):
            structured = parse_vl_output_structured(
                text,
                page=page,
                page_width_pt=page_width_pt,
                page_height_pt=page_height_pt,
                region_bbox_pt=region_bbox_pt,
                col_edges_pt=col_edges_pt,
                truncated=truncated,
            )
            hier_rows = _expand_projected_net_pay(project_to_rows(structured, local_col_edges_pt=col_edges_pt))
            logger.debug(
                f"Shadow hierarchy check page={page}: legacy_rows={len(legacy_rows)} "
                f"hier_rows={len(hier_rows)} tables={len(structured.tables)} warnings={structured.warnings}"
            )
        return legacy_rows

    structured = parse_vl_output_structured(
        text,
        page=page,
        page_width_pt=page_width_pt,
        page_height_pt=page_height_pt,
        region_bbox_pt=region_bbox_pt,
        col_edges_pt=col_edges_pt,
        truncated=truncated,
    )
    rows = project_to_rows(structured, local_col_edges_pt=col_edges_pt)
    return _expand_projected_net_pay(rows)


def _encode_page_png_base64(pil_image: Any, max_pixels: int = _MAX_IMAGE_PIXELS) -> str:
    img = pil_image.convert("RGB")
    w, h = img.size
    pixels = w * h
    if pixels > max_pixels:
        scale = math.sqrt(max_pixels / float(pixels))
        new_size = (max(1, int(round(w * scale))), max(1, int(round(h * scale))))
        img = img.resize(new_size)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _query_vl_sync(
    pil_image: Any,
    prompt: str,
    *,
    max_pixels: int,
    base_url: str,
    model_name: str,
    timeout_s: float,
) -> Tuple[str, bool]:
    b64 = _encode_page_png_base64(pil_image, max_pixels=max_pixels)
    payload = {
        "model": model_name,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                    {"type": "text", "text": prompt},
                ],
            }
        ],
        "temperature": 0.0,
        "max_tokens": 4096,
        "stream": False,
    }
    try:
        with inference_lock.acquire_sync("paddle_vl", ttl_s=timeout_s + 15.0, wait_s=timeout_s + 30.0):
            with httpx.Client(
                base_url=base_url,
                timeout=timeout_s,
                transport=_transport,
                trust_env=False,
            ) as client:
                resp = client.post("/chat/completions", json=payload)
                resp.raise_for_status()
                body = resp.json()
    except httpx.TimeoutException as exc:
        raise PaddleVLUnavailable(f"PaddleOCR-VL-1.6 timed out after {timeout_s:.0f}s") from exc
    except httpx.HTTPStatusError as exc:
        raise PaddleVLUnavailable(f"PaddleOCR-VL-1.6 returned HTTP {exc.response.status_code}") from exc
    except (httpx.TransportError, ValueError) as exc:
        raise PaddleVLUnavailable(f"PaddleOCR-VL-1.6 server unreachable ({type(exc).__name__})") from exc

    choices = body.get("choices") or []
    if not choices:
        return "", False
    first = choices[0] or {}
    content = str(((first.get("message") or {}).get("content") or ""))
    truncated = str(first.get("finish_reason") or "").lower() == "length"
    if truncated:
        logger.warning(f"PaddleOCR-VL-1.6 response truncated (finish_reason=length) for prompt={prompt!r}")
    return content, truncated


def _tag_structured_rows(
    result: HierarchicalPageResult,
    *,
    col_edges_pt: Optional[Sequence[float]] = None,
) -> List[Tuple[Row, bool]]:
    """Project `HierarchicalPageResult` into `(Row, is_structured_table)` tuples preserving overlap priority."""
    loose_norms = {
        re.sub(r"[^a-z0-9.]+", "", ln.text.lower())
        for ln in result.loose_lines
        if ln.text.strip()
    }
    projected = _expand_projected_net_pay(project_to_rows(result, local_col_edges_pt=col_edges_pt))
    tagged: List[Tuple[Row, bool]] = []
    for row in projected:
        norm = re.sub(r"[^a-z0-9.]+", "", row.text().lower())
        is_tbl = bool(result.tables) and (norm not in loose_norms)
        tagged.append((row, is_tbl))
    return tagged


def _hierarchy_snapshot(res: HierarchicalPageResult) -> Dict[str, Any]:
    """Build compact debug metadata snapshot when `PAYSLIP_LAYOUT_DEBUG_JSON=True`."""
    def _tbl(node: TableNode) -> Dict[str, Any]:
        return {
            "id": node.table_id,
            "semanticType": node.semantic_type,
            "bboxPt": node.bbox_pt,
            "warnings": node.warnings,
            "headers": len(node.headers),
            "rows": len(node.rows),
            "footers": len(node.footers),
            "children": [_tbl(c) for c in node.children],
        }
    return {
        "page": res.page,
        "truncated": res.truncated,
        "warnings": res.warnings,
        "tables": [_tbl(t) for t in res.tables],
    }


def _run_regions_sync(
    pil_image: Any,
    regions: Sequence[payslip_layout.LayoutRegion],
    *,
    page_num: int,
    page_width_pt: float,
    page_height_pt: float,
    max_pixels: int,
    base_url: str,
    model_name: str,
    timeout_s: float,
    deadline: float,
    calls_used: int = 0,
    max_calls: int = 4,
) -> Tuple[List[Tuple[Row, bool]], int, List[str], bool, List[HierarchicalPageResult]]:
    """Query PaddleOCR-VL-1.6 across segmented regions within page call & deadline budgets."""
    tagged: List[Tuple[Row, bool]] = []
    warnings: List[str] = []
    results: List[HierarchicalPageResult] = []
    any_table_truncated = False
    calls = calls_used
    for region in regions:
        warnings.extend(region.warnings)
        if calls >= max_calls:
            logger.debug(f"Page {page_num} hit VLM region call cap ({max_calls}); skipping remaining regions")
            break
        remaining = deadline - time.monotonic()
        if remaining < 12.0:
            logger.warning(f"Page {page_num} OCR budget <12s remaining ({remaining:.1f}s); stopping extra region calls")
            break
        crop = pil_image.crop(region.bbox_px)
        content, truncated = _query_vl_sync(
            crop,
            region.prompt,
            max_pixels=max_pixels,
            base_url=base_url,
            model_name=model_name,
            timeout_s=min(timeout_s, max(remaining, 12.0)),
        )
        calls += 1
        src = "paddle_vl_ocr" if region.prompt == _HEADER_PROMPT else "paddle_vl_table"
        res = parse_vl_output_structured(
            content,
            page=page_num,
            page_width_pt=page_width_pt,
            page_height_pt=page_height_pt,
            region_bbox_pt=region.bbox_pt,
            col_edges_pt=region.col_edges_pt or None,
            source=src,
            truncated=truncated,
        )
        results.append(res)
        if truncated and region.prompt == _OCR_PROMPT:
            any_table_truncated = True
        warnings.extend(res.warnings)
        tagged.extend(_tag_structured_rows(res, col_edges_pt=region.col_edges_pt or None))
    return tagged, calls, list(dict.fromkeys(warnings)), any_table_truncated, results


def parse_page_image_sync(
    pil_image: Any,
    page_num: int,
    *,
    page_width_pt: float = _DEFAULT_PAGE_WIDTH_PT,
    page_height_pt: float = _DEFAULT_PAGE_HEIGHT_PT,
    col_edges_pt: Optional[Sequence[float]] = None,
    high_res: bool = False,
    scale: Optional[float] = None,
    region_ocr: Optional[bool] = None,
    out_warnings: Optional[List[str]] = None,
    out_debug: Optional[List[Dict[str, Any]]] = None,
) -> List[Row]:
    """Run OpenCV layout-segmented or dual-prompt OCR + hierarchical table parsing on one page."""
    base_url = (getattr(settings, "PAYSLIP_PADDLE_VL_URL", "") or "").strip().rstrip("/")
    if not base_url:
        raise PaddleVLUnavailable("PAYSLIP_PADDLE_VL_URL is not configured")

    timeout_s = float(getattr(settings, "PAYSLIP_PADDLE_VL_TIMEOUT_S", 45.0) or 45.0)
    page_budget_s = float(getattr(settings, "PAYSLIP_OCR_TIMEOUT_S", 180.0) or 180.0)
    model_name = getattr(settings, "PAYSLIP_PADDLE_VL_MODEL", "PaddleOCR-VL-1.6") or "PaddleOCR-VL-1.6"
    max_pixels = _HIGH_RES_BAND_PIXELS if high_res else _MAX_IMAGE_PIXELS
    use_hier = bool(getattr(settings, "PAYSLIP_HIERARCHICAL_TABLES_ENABLED", True))
    use_region_ocr = (
        bool(getattr(settings, "PAYSLIP_LAYOUT_REGION_OCR_ENABLED", False))
        if region_ocr is None
        else region_ocr
    )
    layout_backend = (getattr(settings, "PAYSLIP_LAYOUT_BACKEND", "opencv") or "opencv").lower()
    max_regions = max(1, min(int(getattr(settings, "PAYSLIP_LAYOUT_MAX_REGIONS_PER_PAGE", 4) or 4), 4))
    max_depth = int(getattr(settings, "PAYSLIP_LAYOUT_MAX_DEPTH", 3) or 3)
    debug_json = bool(getattr(settings, "PAYSLIP_LAYOUT_DEBUG_JSON", False))
    deadline = time.monotonic() + page_budget_s

    w, h = pil_image.size
    eff_scale = scale or (w / max(page_width_pt, 1.0))

    if not use_hier:
        flat_rows: List[Row] = []
        if w >= 900 and h >= 1100:
            header_crop = pil_image.crop((0, 0, w, int(h * 0.44)))
            body_crop = pil_image.crop((0, int(h * 0.20), w, h))
            header_text, _ = _query_vl_sync(
                header_crop, _HEADER_PROMPT, max_pixels=max_pixels,
                base_url=base_url, model_name=model_name, timeout_s=timeout_s,
            )
            flat_rows.extend(
                parse_vl_output_to_rows(header_text, page=page_num, page_width_pt=page_width_pt, hierarchical=False)
            )
            body_text, body_trunc = _query_vl_sync(
                body_crop, _OCR_PROMPT, max_pixels=max_pixels,
                base_url=base_url, model_name=model_name, timeout_s=timeout_s,
            )
            flat_rows.extend(
                parse_vl_output_to_rows(
                    body_text, page=page_num, page_width_pt=page_width_pt, col_edges_pt=col_edges_pt,
                    hierarchical=False, truncated=body_trunc,
                )
            )
            if body_trunc and out_warnings is not None:
                out_warnings.append("truncated_table_recognition")
        else:
            content, trunc = _query_vl_sync(
                pil_image, _OCR_PROMPT, max_pixels=max_pixels,
                base_url=base_url, model_name=model_name, timeout_s=timeout_s,
            )
            flat_rows.extend(
                parse_vl_output_to_rows(
                    content, page=page_num, page_width_pt=page_width_pt, col_edges_pt=col_edges_pt,
                    hierarchical=False, truncated=trunc,
                )
            )
            if trunc and out_warnings is not None:
                out_warnings.append("truncated_table_recognition")
        if not flat_rows:
            raise PaddleVLUnavailable("PaddleOCR-VL-1.6 returned no parseable rows")
        return flat_rows

    page_warnings: List[str] = []
    if use_region_ocr and layout_backend in ("opencv", "pp_doclayout_v3"):
        detected_regions: List[payslip_layout.LayoutRegion] = []
        if layout_backend == "pp_doclayout_v3":
            try:
                detected_regions = payslip_layout_client.detect_regions_via_service(
                    pil_image, scale=eff_scale, max_regions=max_regions, max_depth=max_depth
                )
            except payslip_layout_client.LayoutDetectorUnavailable as exc:
                logger.warning(f"PP-DocLayoutV3 detector unavailable ({exc}); falling back to OpenCV")
        if not detected_regions:
            detected_regions = payslip_layout.detect_layout_regions(
                pil_image, scale=eff_scale, max_regions=max_regions, max_depth=max_depth
            )
        if len(detected_regions) >= 2:
            tagged_regions, calls_used, reg_warnings, _, reg_results = _run_regions_sync(
                pil_image,
                detected_regions,
                page_num=page_num,
                page_width_pt=page_width_pt,
                page_height_pt=page_height_pt,
                max_pixels=max_pixels,
                base_url=base_url,
                model_name=model_name,
                timeout_s=timeout_s,
                deadline=deadline,
                max_calls=max_regions,
            )
            rows, dedup_warnings = deduplicate_tagged_rows(
                tagged_regions,
                overlap_band_pt=(page_height_pt * 0.15, page_height_pt * 0.48),
            )
            if rows:
                if out_warnings is not None:
                    out_warnings.extend(dict.fromkeys(reg_warnings + dedup_warnings))
                if debug_json and out_debug is not None:
                    out_debug.extend(_hierarchy_snapshot(r) for r in reg_results)
                logger.debug(
                    f"PaddleOCR-VL-1.6 region-OCR parsed {len(rows)} rows across {calls_used} regions on page {page_num}"
                )
                return rows

    tagged_rows: List[Tuple[Row, bool]] = []
    calls_made = 0
    debug_results: List[HierarchicalPageResult] = []
    if w >= 900 and h >= 1100:
        header_crop = pil_image.crop((0, 0, w, int(h * 0.44)))
        body_crop = pil_image.crop((0, int(h * 0.20), w, h))

        header_text, header_trunc = _query_vl_sync(
            header_crop, _HEADER_PROMPT, max_pixels=max_pixels,
            base_url=base_url, model_name=model_name, timeout_s=timeout_s,
        )
        calls_made += 1
        header_res = parse_vl_output_structured(
            header_text,
            page=page_num,
            page_width_pt=page_width_pt,
            page_height_pt=page_height_pt,
            region_bbox_pt=(0.0, 0.0, page_width_pt, page_height_pt * 0.44),
            source="paddle_vl_ocr",
            truncated=header_trunc,
        )
        debug_results.append(header_res)
        # Keep non-truncation structural warnings from OCR header; only propagate truncation on tables.
        page_warnings.extend([w_code for w_code in header_res.warnings if w_code != "truncated_table_recognition"])
        tagged_rows.extend(_tag_structured_rows(header_res))

        body_text, body_trunc = _query_vl_sync(
            body_crop, _OCR_PROMPT, max_pixels=max_pixels,
            base_url=base_url, model_name=model_name, timeout_s=timeout_s,
        )
        calls_made += 1
        body_res = parse_vl_output_structured(
            body_text,
            page=page_num,
            page_width_pt=page_width_pt,
            page_height_pt=page_height_pt,
            region_bbox_pt=(0.0, page_height_pt * 0.20, page_width_pt, page_height_pt),
            col_edges_pt=col_edges_pt,
            source="paddle_vl_table",
            truncated=body_trunc,
        )
        debug_results.append(body_res)
        tagged_rows.extend(_tag_structured_rows(body_res, col_edges_pt=col_edges_pt))

        recovered_cleanly = False
        if body_trunc and calls_made < max_regions and (deadline - time.monotonic()) >= 12.0:
            recovery_regions = [
                reg
                for reg in payslip_layout.detect_layout_regions(
                    pil_image, scale=eff_scale, max_regions=max_regions, max_depth=max_depth
                )
                if reg.role in ("earnings_child", "deductions_child", "salary_table", "table")
            ]
            if recovery_regions:
                rec_tagged, _, rec_warnings, rec_trunc, rec_res = _run_regions_sync(
                    pil_image,
                    recovery_regions,
                    page_num=page_num,
                    page_width_pt=page_width_pt,
                    page_height_pt=page_height_pt,
                    max_pixels=max_pixels,
                    base_url=base_url,
                    model_name=model_name,
                    timeout_s=timeout_s,
                    deadline=deadline,
                    calls_used=calls_made,
                    max_calls=max_regions,
                )
                debug_results.extend(rec_res)
                if rec_tagged:
                    tagged_rows.extend(rec_tagged)
                    page_warnings.extend(rec_warnings)
                    recovered_cleanly = not rec_trunc

        for w_code in body_res.warnings:
            if w_code == "truncated_table_recognition" and recovered_cleanly:
                continue
            page_warnings.append(w_code)

        rows, dedup_warnings = deduplicate_tagged_rows(
            tagged_rows,
            overlap_band_pt=(page_height_pt * 0.15, page_height_pt * 0.48),
        )
        page_warnings.extend(dedup_warnings)
    else:
        content, trunc = _query_vl_sync(
            pil_image, _OCR_PROMPT, max_pixels=max_pixels,
            base_url=base_url, model_name=model_name, timeout_s=timeout_s,
        )
        res = parse_vl_output_structured(
            content,
            page=page_num,
            page_width_pt=page_width_pt,
            page_height_pt=page_height_pt,
            region_bbox_pt=(0.0, 0.0, page_width_pt, page_height_pt),
            col_edges_pt=col_edges_pt,
            source="paddle_vl_table",
            truncated=trunc,
        )
        debug_results.append(res)
        page_warnings.extend(res.warnings)
        rows = _expand_projected_net_pay(project_to_rows(res, local_col_edges_pt=col_edges_pt))

    if not rows:
        raise PaddleVLUnavailable("PaddleOCR-VL-1.6 returned no parseable rows")
    if out_warnings is not None:
        out_warnings.extend(dict.fromkeys(page_warnings))
    if debug_json and out_debug is not None:
        out_debug.extend(_hierarchy_snapshot(r) for r in debug_results)
    logger.debug(f"PaddleOCR-VL-1.6 parsed {len(rows)} rows on page {page_num} (high_res={high_res})")
    return rows
