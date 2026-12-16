"""Hierarchical payslip table model, grid reconstruction, and compatibility projection.

Transforms raw recursive HTML / span-aware OTSL grids into a structured
`PayslipPageHierarchy` tree of `TableNode`s (separating nested and side-by-side
child tables, sub-headings, child column headers, and footers), runs deterministic
semantic classification and structural checks, deduplicates overlapping bands, and
projects back to positioned `Row` objects for `payslip_rust` and `payslip_deterministic`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.services.payslip_reader import Row

_DEFAULT_PAGE_WIDTH_PT = 595.0
_DEFAULT_PAGE_HEIGHT_PT = 842.0
_UNKNOWN_CONF = -1.0

_AMOUNT_RE = re.compile(r"(?:rs\.?|inr|₹)?\s*-?\d[\d,]*(?:\.\d{1,2})?", re.IGNORECASE)
_HAS_DIGIT = re.compile(r"\d")

_EARNINGS_HEAD_RE = re.compile(r"^\s*(?:earnings?|emoluments?|income)\b(?!\s+tax)", re.IGNORECASE)
_DEDUCTIONS_HEAD_RE = re.compile(r"^\s*(?:deductions?|recover(?:y|ies)|statutory\s+deductions?)\b", re.IGNORECASE)
_EMPLOYER_CONTRIB_RE = re.compile(
    r"\bemployer(?:'?s)?\b|\ber\.?\s*(?:pf|epf|nps|esi|contrib)|\bcompany\s+contrib",
    re.IGNORECASE,
)
_TAX_WORKSHEET_RE = re.compile(
    r"\b(?:income\s+tax\s+worksheet|tax\s+working|chapter\s+vi-?a|taxable\s+hra|"
    r"tds\s+deducted\s+monthly|annual\s+projection|tax\s+calculation)\b",
    re.IGNORECASE,
)
_ATTENDANCE_HEAD_RE = re.compile(
    r"\b(?:attendance|working\s+days?|paid\s+days?|payable\s+days?|lop\b|lwp\b|leave\s+detail|arrear\s+days?)\b",
    re.IGNORECASE,
)
_EMP_INFO_RE = re.compile(
    r"\b(?:emp(?:loyee)?\s*(?:info|detail|name|code|id)|pan\b|uan\b|designation|"
    r"department|bank\s*a/?c|doj\b|date\s+of\s+joining|pay\s*slip|salary\s*slip)\b",
    re.IGNORECASE,
)
_COL_HEADER_TOKEN_RE = re.compile(
    r"\b(?:description|component|particulars|item|rate|base|monthly|actual|earned|"
    r"payable|current|amount|rupees|inr|rs\.?|total|arrear|ytd|cumulative)\b",
    re.IGNORECASE,
)
_EARNINGS_FOOTER_RE = re.compile(
    r"^\s*(?:total\s+earnings?|gross\s+(?:earnings?|salary|pay|income)|total\s+gross)\b",
    re.IGNORECASE,
)
_DEDUCTIONS_FOOTER_RE = re.compile(
    r"^\s*(?:total\s+deductions?|gross\s+deductions?|total\s+recover(?:y|ies)|deductions?\s+total)\b",
    re.IGNORECASE,
)
_NET_PAY_RE = re.compile(
    r"^\s*(?:net\s*(?:pay(?:able|ment)?|salary|amount|earnings?)|take\s*home|amount\s+payable)\b",
    re.IGNORECASE,
)
_SUBTOTAL_RE = re.compile(r"^\s*(?:sub\s*total|subtotal)\b", re.IGNORECASE)
_GENERIC_TOTAL_RE = re.compile(r"^\s*total\s*$", re.IGNORECASE)
_DESC_COL_RE = re.compile(r"\b(?:description|component|particulars|item)\b", re.IGNORECASE)
_PAYABLE_COL_RE = re.compile(r"\b(?:payable|total|monthly|earned|current|amount)\b", re.IGNORECASE)
_NON_PAYABLE_COL_RE = re.compile(r"\b(?:ytd|annual|ctc|cumulative|rate|base)\b", re.IGNORECASE)


@dataclass(slots=True)
class TableCell:
    row: int
    col: int
    colspan: int
    rowspan: int
    text: str
    is_header: bool = False
    is_empty: bool = False
    bbox_pt: Optional[Tuple[float, float, float, float]] = None
    ocr_conf: float = _UNKNOWN_CONF
    child_tables: List["TableNode"] = field(default_factory=list)


@dataclass(slots=True)
class TableRowNode:
    row_id: str
    row_index: int
    role: str  # "section_heading" | "column_header" | "item" | "subtotal" | "footer"
    cells: List[TableCell]
    bbox_pt: Optional[Tuple[float, float, float, float]] = None


@dataclass(slots=True)
class TableNode:
    table_id: str
    parent_id: Optional[str]
    semantic_type: str
    bbox_pt: Tuple[float, float, float, float]
    page: int
    source: str
    confidence_source: str = "unknown"
    headers: List[TableRowNode] = field(default_factory=list)
    rows: List[TableRowNode] = field(default_factory=list)
    footers: List[TableRowNode] = field(default_factory=list)
    children: List["TableNode"] = field(default_factory=list)
    truncated: bool = False
    warnings: List[str] = field(default_factory=list)
    is_structured_projection: bool = True

    def all_row_nodes(self) -> List[TableRowNode]:
        return [*self.headers, *self.rows, *self.footers]


@dataclass(slots=True)
class LooseTextLine:
    page: int
    text: str
    cells: List[str]
    xs: List[float]
    y0: float
    y1: float
    is_structured_table: bool = False


@dataclass(slots=True)
class HierarchicalPageResult:
    page: int
    tables: List[TableNode] = field(default_factory=list)
    loose_lines: List[LooseTextLine] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    truncated: bool = False


def map_col_x_to_page_pt(
    col_idx: int,
    total_cols: int,
    region_x0: float,
    region_x1: float,
    local_col_edges_pt: Optional[Sequence[float]] = None,
) -> float:
    """Map column index to PDF x-coordinates strictly inside [region_x0, region_x1]."""
    region_w = max(region_x1 - region_x0, 1.0)
    if local_col_edges_pt and len(local_col_edges_pt) >= total_cols + 1 and 0 <= col_idx < len(local_col_edges_pt) - 1:
        x = min(max(float(local_col_edges_pt[col_idx]) + 2.0, region_x0), region_x1 - 1.0)
        return round(x, 2)
    pad = min(4.0, region_w * 0.03)
    usable = max(region_w - 2.0 * pad, 1.0)
    step = usable / max(total_cols, 1)
    return round(region_x0 + pad + col_idx * step, 2)


def _row_text(cells: Sequence[TableCell]) -> str:
    return " | ".join(c.text for c in cells if not c.is_empty and c.text)


def _classify_row_role(cells: Sequence[TableCell]) -> str:
    non_empty = [c for c in cells if not c.is_empty and c.text]
    if not non_empty:
        return "item"
    first = non_empty[0].text.strip()
    joined = _row_text(non_empty)
    has_num = bool(_HAS_DIGIT.search(joined))

    if _NET_PAY_RE.match(first) or _EARNINGS_FOOTER_RE.match(first) or _DEDUCTIONS_FOOTER_RE.match(first):
        if has_num:
            return "footer"
    if any(_NET_PAY_RE.match(c.text.strip()) for c in non_empty) and has_num:
        return "footer"
    if _GENERIC_TOTAL_RE.match(first) and has_num:
        return "footer"
    if _SUBTOTAL_RE.match(first) and has_num:
        return "subtotal"

    # Section heading vs column header: column headers match >= 2 column role names without numeric amounts.
    col_hits = sum(1 for c in non_empty if _COL_HEADER_TOKEN_RE.search(c.text))
    has_sec_kw = any(
        _EARNINGS_HEAD_RE.match(c.text) or _DEDUCTIONS_HEAD_RE.match(c.text)
        or _TAX_WORKSHEET_RE.search(c.text) or _ATTENDANCE_HEAD_RE.search(c.text)
        for c in non_empty
    )
    if col_hits >= 2 and not has_num and not (has_sec_kw and not any(_DESC_COL_RE.search(c.text) for c in non_empty)):
        return "column_header"

    if col_hits >= 1 and len(non_empty) >= 2 and not has_num and all(c.is_header for c in non_empty) and not has_sec_kw:
        return "column_header"

    if not has_num and (
        has_sec_kw
        or all(c.is_header for c in non_empty)
        or (len(non_empty) == 1 and non_empty[0].colspan >= 2)
    ):
        return "section_heading"

    return "item"


def _row_col_span(row: Sequence[TableCell]) -> Tuple[int, int]:
    if not row:
        return (0, 1)
    min_c = min(c.col for c in row)
    max_c = max(c.col + c.colspan for c in row)
    return (min_c, max(max_c, min_c + 1))


def _slice_row_cells(cells: Sequence[TableCell], c_start: int, c_end: int) -> List[TableCell]:
    return [c for c in cells if c_start <= c.col < c_end]


def _detect_side_by_side_splits(
    grid: List[List[TableCell]],
    start_r: int,
    total_cols: int,
) -> Optional[Tuple[int, List[Tuple[int, int]]]]:
    """If rows starting at `start_r` host side-by-side sibling tables, return (end_r_inclusive, col_intervals)."""
    if start_r >= len(grid) or total_cols < 4:
        return None
    row0 = [c for c in grid[start_r] if not c.is_empty and c.text]
    if len(row0) < 2:
        return None

    # Pattern 1: explicit Earnings & Deductions (or Employee/Employment Info) headings on the same row.
    earn_c = next((c.col for c in row0 if _EARNINGS_HEAD_RE.match(c.text)), None)
    ded_c = next((c.col for c in row0 if _DEDUCTIONS_HEAD_RE.match(c.text)), None)
    split_cols: List[int] = []
    if earn_c is not None and ded_c is not None and earn_c < ded_c:
        split_cols = [earn_c, ded_c]
        # When row0's VLM colspan banner misaligns Deductions onto Earnings' Total column,
        # snap to the true repeating Description/Component columns on row start_r + 1.
        if start_r + 1 < len(grid):
            next_row = [c for c in grid[start_r + 1] if not c.is_empty and c.text]
            next_desc = [c.col for c in next_row if _DESC_COL_RE.search(c.text)]
            if len(next_desc) >= 2 and next_desc[0] <= earn_c + 1:
                split_cols = next_desc
    else:
        # Pattern 2: repeating Description / Particulars / Component label columns cleanly starting sibling grids.
        desc_cols = [c.col for c in row0 if _DESC_COL_RE.search(c.text)]
        if len(desc_cols) >= 2:
            split_cols = desc_cols

    if len(split_cols) < 2:
        return None

    # Find the vertical extent down through matching footer row (Gross/Total Earnings/Deductions),
    # stopping before any Net Pay banner or Tax Worksheet.
    end_r = len(grid) - 1
    saw_footer = False
    for r in range(start_r + 1, len(grid)):
        r_cells = [c for c in grid[r] if not c.is_empty and c.text]
        r_text = _row_text(r_cells)
        if _TAX_WORKSHEET_RE.search(r_text) or any(_NET_PAY_RE.match(c.text) for c in r_cells):
            end_r = r - 1
            break
        r_role = _classify_row_role(grid[r])
        has_num = any(_HAS_DIGIT.search(c.text) for c in r_cells)
        if r_role not in ("column_header", "section_heading") and has_num and any(
            _EARNINGS_FOOTER_RE.match(c.text) or _DEDUCTIONS_FOOTER_RE.match(c.text) or _GENERIC_TOTAL_RE.match(c.text)
            for c in r_cells
        ):
            end_r = r
            saw_footer = True
            break

    if end_r < start_r:
        return None
    if not saw_footer and end_r - start_r > 30:
        return None

    intervals: List[Tuple[int, int]] = []
    bounds = sorted(split_cols)
    if bounds[0] > 0:
        bounds[0] = 0
    for idx, sc in enumerate(bounds):
        ec = bounds[idx + 1] if idx + 1 < len(bounds) else total_cols
        if sc < ec:
            intervals.append((sc, ec))
    return (end_r, intervals) if len(intervals) >= 2 else None


def _build_leaf_node(
    table_id: str,
    parent_id: Optional[str],
    row_slices: List[Tuple[int, List[TableCell]]],
    col_interval: Tuple[int, int],
    *,
    bbox_pt: Tuple[float, float, float, float],
    page: int,
    source: str,
    truncated: bool = False,
) -> TableNode:
    c_start, _ = col_interval
    headers: List[TableRowNode] = []
    body: List[TableRowNode] = []
    footers: List[TableRowNode] = []
    nested_children: List[TableNode] = []
    warnings: List[str] = []

    for rel_idx, (orig_r, cells) in enumerate(row_slices):
        # Collect nested child tables embedded in any cell of this row.
        for cell in cells:
            if cell.child_tables:
                for ct in cell.child_tables:
                    ct.parent_id = table_id
                    nested_children.append(ct)
            if cell.colspan > 1 or cell.rowspan > 1:
                if len(_AMOUNT_RE.findall(cell.text)) >= 2 and not _NET_PAY_RE.search(cell.text):
                    warnings.append("unresolved_merged_cell")

        role = _classify_row_role(cells)
        non_empty = [c for c in cells if not c.is_empty and c.text]
        if not non_empty and not any(c.child_tables for c in cells):
            continue

        row_node = TableRowNode(
            row_id=f"{table_id}-r{rel_idx}",
            row_index=orig_r,
            role=role,
            cells=list(cells),
        )
        if role in ("section_heading", "column_header") and not body and not footers:
            headers.append(row_node)
        elif role == "footer":
            footers.append(row_node)
        else:
            body.append(row_node)

    semantic = _classify_semantic_type(headers, body, footers)
    if semantic in ("earnings", "deductions"):
        non_empty_headers = [c.text for h in headers for c in h.cells if not c.is_empty and c.text]
        has_amt_hdr = any(_PAYABLE_COL_RE.search(t) for t in non_empty_headers)
        has_non_payable = any(_NON_PAYABLE_COL_RE.search(t) for t in non_empty_headers)
        if has_non_payable and not has_amt_hdr and len(body) >= 1:
            warnings.append("unresolved_payable_column")
        if semantic == "earnings" and headers and not body:
            warnings.append("incomplete_child_table")

    if truncated:
        warnings.append("truncated_table_recognition")

    node = TableNode(
        table_id=table_id,
        parent_id=parent_id,
        semantic_type=semantic,
        bbox_pt=bbox_pt,
        page=page,
        source=source,
        confidence_source="unknown",
        headers=headers,
        rows=body,
        footers=footers,
        children=nested_children,
        truncated=truncated,
        warnings=list(dict.fromkeys(warnings)),
    )
    # Strip unused c_start local offset marker if needed upstream; cells preserve original col coords.
    _ = c_start
    return node


def _classify_semantic_type(
    headers: Sequence[TableRowNode],
    body: Sequence[TableRowNode],
    footers: Sequence[TableRowNode],
) -> str:
    head_text = " ".join(_row_text(h.cells) for h in headers)
    foot_text = " ".join(_row_text(f.cells) for f in footers)
    body_text = " ".join(_row_text(r.cells) for r in body[:6])
    combined = f"{head_text} {foot_text}".strip()

    if _EMPLOYER_CONTRIB_RE.search(head_text) or _EMPLOYER_CONTRIB_RE.search(foot_text):
        return "employer_contributions"
    if _TAX_WORKSHEET_RE.search(combined) or _TAX_WORKSHEET_RE.search(body_text):
        return "tax_worksheet"
    if any(_NET_PAY_RE.match(c.text) for f in footers for c in f.cells if not c.is_empty) and not body:
        return "net_pay_summary"
    if _ATTENDANCE_HEAD_RE.search(head_text) and not (_EARNINGS_FOOTER_RE.search(foot_text) or _DEDUCTIONS_FOOTER_RE.search(foot_text)):
        return "attendance"
    if _EARNINGS_HEAD_RE.search(head_text) or _EARNINGS_FOOTER_RE.search(foot_text):
        return "earnings"
    if _DEDUCTIONS_HEAD_RE.search(head_text) or _DEDUCTIONS_FOOTER_RE.search(foot_text):
        return "deductions"
    if _NET_PAY_RE.search(combined) and len(body) <= 1:
        return "net_pay_summary"
    if _EMP_INFO_RE.search(head_text) or _EMP_INFO_RE.search(body_text):
        return "employee_info"
    return "unknown"


def _carry_shared_footer_label(
    full_row: Sequence[TableCell],
    interval: Tuple[int, int],
    sliced: List[TableCell],
) -> List[TableCell]:
    """Carry a shared left-side 'Total' label onto a numeric right-side child footer lacking a label."""
    if not sliced or not full_row:
        return sliced
    non_empty = [c for c in sliced if not c.is_empty and c.text]
    if not non_empty:
        return sliced
    has_letter = any(re.search(r"[A-Za-z]{2,}", c.text) for c in non_empty)
    if has_letter:
        return sliced
    left_label = next(
        (c for c in full_row if c.col < interval[0] and not c.is_empty and re.search(r"\b(?:total|gross)\b", c.text, re.I)),
        None,
    )
    if left_label is not None:
        synthetic = TableCell(
            row=non_empty[0].row,
            col=interval[0],
            colspan=1,
            rowspan=1,
            text="Total Deductions",
            is_header=False,
            is_empty=False,
        )
        return [synthetic, *sliced]
    return sliced


def _sub_bbox(
    parent_bbox: Tuple[float, float, float, float],
    c_start: int,
    c_end: int,
    total_cols: int,
    r_start: int,
    r_end: int,
    total_rows: int,
) -> Tuple[float, float, float, float]:
    px0, py0, px1, py1 = parent_bbox
    pw = max(px1 - px0, 1.0)
    ph = max(py1 - py0, 1.0)
    tc = max(total_cols, 1)
    tr = max(total_rows, 1)
    x0 = px0 + (c_start / tc) * pw
    x1 = px0 + (c_end / tc) * pw
    y0 = py0 + (r_start / tr) * ph
    y1 = py0 + ((r_end + 1) / tr) * ph
    return (round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2))


def reconstruct_hierarchical_table(
    grid: List[List[TableCell]],
    *,
    table_id: str,
    page: int,
    source: str,
    bbox_pt: Tuple[float, float, float, float] = (36.0, 36.0, _DEFAULT_PAGE_WIDTH_PT - 36.0, _DEFAULT_PAGE_HEIGHT_PT - 36.0),
    truncated: bool = False,
    parent_id: Optional[str] = None,
) -> TableNode:
    """Decompose an HTML or OTSL table grid into semantic parent/child `TableNode` hierarchy."""
    total_rows = max(len(grid), 1)
    total_cols = max((max((c.col + c.colspan for c in r), default=1) for r in grid), default=1)

    children: List[TableNode] = []
    top_warnings: List[str] = ["truncated_table_recognition"] if truncated else []
    r = 0
    child_seq = 0

    def next_child_id() -> str:
        nonlocal child_seq
        child_seq += 1
        return f"{table_id}-c{child_seq}"

    pending_rows: List[Tuple[int, List[TableCell]]] = []
    pending_start_r = 0

    def flush_pending(end_r: int) -> None:
        nonlocal pending_rows
        if not pending_rows:
            return
        cid = next_child_id()
        cbox = _sub_bbox(bbox_pt, 0, total_cols, total_cols, pending_start_r, end_r, total_rows)
        node = _build_leaf_node(
            cid,
            table_id,
            pending_rows,
            (0, total_cols),
            bbox_pt=cbox,
            page=page,
            source=source,
        )
        if node.headers or node.rows or node.footers or node.children:
            children.append(node)
        pending_rows = []

    while r < len(grid):
        row_cells = grid[r]
        side_split = _detect_side_by_side_splits(grid, r, total_cols)
        if side_split is not None:
            flush_pending(r - 1)
            end_r, intervals = side_split
            for c_start, c_end in intervals:
                cid = next_child_id()
                cbox = _sub_bbox(bbox_pt, c_start, c_end, total_cols, r, end_r, total_rows)
                sliced_rows: List[Tuple[int, List[TableCell]]] = []
                for rr in range(r, end_r + 1):
                    part = _slice_row_cells(grid[rr], c_start, c_end)
                    if rr == r and not any(not c.is_empty and c.text for c in part):
                        overlap = next(
                            (c for c in grid[rr] if not c.is_empty and c.text and c.col < c_start < c.col + c.colspan),
                            None,
                        )
                        if overlap is not None:
                            part = [TableCell(row=overlap.row, col=c_start, colspan=c_end - c_start, rowspan=1, text=overlap.text, is_header=True)]
                    if rr == end_r and c_start > 0:
                        part = _carry_shared_footer_label(grid[rr], (c_start, c_end), part)
                    sliced_rows.append((rr, part))
                child_node = _build_leaf_node(
                    cid,
                    table_id,
                    sliced_rows,
                    (c_start, c_end),
                    bbox_pt=cbox,
                    page=page,
                    source=source,
                )
                if child_node.headers or child_node.rows or child_node.footers or child_node.children:
                    children.append(child_node)
            r = end_r + 1
            pending_start_r = r
            continue

        # Promote wrapper-only rows containing embedded nested <table>s directly as sibling child tables.
        has_text = any(not c.is_empty and c.text for c in row_cells)
        embedded = [ct for c in row_cells for ct in c.child_tables]
        if not has_text and embedded:
            flush_pending(r - 1)
            wrapper_bbox = _sub_bbox(bbox_pt, 0, total_cols, total_cols, r, r, total_rows)
            for idx, ct in enumerate(embedded):
                ct.parent_id = table_id
                ct.bbox_pt = _sub_bbox(wrapper_bbox, idx, idx + 1, len(embedded), 0, 0, 1)
                children.append(ct)
            r += 1
            pending_start_r = r
            continue

        role = _classify_row_role(row_cells)
        if role == "section_heading" and pending_rows:
            # Start a fresh child table when a new vertical section heading begins.
            flush_pending(r - 1)
            pending_start_r = r
        elif not pending_rows:
            pending_start_r = r

        pending_rows.append((r, row_cells))
        if role == "footer":
            flush_pending(r)
            pending_start_r = r + 1
        r += 1

    flush_pending(len(grid) - 1)

    # Check page-level conflicts across sibling children (multiple different Net Pays, etc.)
    net_vals: List[float] = []
    region_totals: Dict[str, List[float]] = {"earnings": [], "deductions": []}
    for ch in children:
        if ch.semantic_type == "net_pay_summary":
            for f in ch.footers:
                nums = _AMOUNT_RE.findall(_row_text(f.cells))
                if nums:
                    try:
                        net_vals.append(float(re.sub(r"[^\d.-]", "", nums[-1])))
                    except ValueError:
                        pass
        elif ch.semantic_type in region_totals:
            for f in ch.footers:
                nums = _AMOUNT_RE.findall(_row_text(f.cells))
                if nums:
                    try:
                        region_totals[ch.semantic_type].append(float(re.sub(r"[^\d.-]", "", nums[-1])))
                    except ValueError:
                        pass
        top_warnings.extend(ch.warnings)
    if len(net_vals) >= 2 and max(net_vals) - min(net_vals) > 1.0:
        top_warnings.append("multiple_net_pay_candidates")
    for vals in region_totals.values():
        if len(vals) >= 2 and max(vals) - min(vals) > 1.0:
            top_warnings.append("conflicting_region_totals")
            break

    # If everything collapsed into a single trivial leaf with no nesting or splits, promote its content cleanly.
    if len(children) == 1 and not children[0].children:
        only = children[0]
        only.table_id = table_id
        only.parent_id = parent_id
        only.bbox_pt = bbox_pt
        only.truncated = truncated
        only.warnings = list(dict.fromkeys(only.warnings + top_warnings))
        return only

    return TableNode(
        table_id=table_id,
        parent_id=parent_id,
        semantic_type="main_payslip",
        bbox_pt=bbox_pt,
        page=page,
        source=source,
        confidence_source="unknown",
        children=children,
        truncated=truncated,
        warnings=list(dict.fromkeys(top_warnings)),
    )


def _iter_leaf_tables(node: TableNode) -> List[TableNode]:
    """Flatten child tables in deterministic payroll order, keeping Tax Worksheet after Net Summary."""
    if not node.children:
        return [node]
    leaves: List[TableNode] = []
    if node.headers or node.rows or node.footers:
        leaves.append(
            TableNode(
                table_id=node.table_id,
                parent_id=node.parent_id,
                semantic_type=node.semantic_type,
                bbox_pt=node.bbox_pt,
                page=node.page,
                source=node.source,
                confidence_source=node.confidence_source,
                headers=node.headers,
                rows=node.rows,
                footers=node.footers,
                children=[],
                truncated=node.truncated,
                warnings=node.warnings,
            )
        )
    for child in node.children:
        leaves.extend(_iter_leaf_tables(child))

    # Deterministic priority preserves Net Pay Summary before trailing Tax Worksheet / Employer sections
    # so `payable_rows()` never truncates Net Pay on early worksheet rows.
    order = {
        "employee_info": 0,
        "attendance": 1,
        "earnings": 2,
        "deductions": 3,
        "unknown": 4,
        "net_pay_summary": 5,
        "employer_contributions": 6,
        "tax_worksheet": 7,
        "annual_or_ytd": 8,
    }
    return sorted(leaves, key=lambda t: order.get(t.semantic_type, 4))


def _project_table_rows(
    node: TableNode,
    *,
    local_col_edges_pt: Optional[Sequence[float]] = None,
) -> List[Tuple[Row, bool]]:
    """Project one leaf `TableNode` into positioned `Row` objects anchored inside `node.bbox_pt`."""
    all_nodes = node.all_row_nodes()
    if not all_nodes:
        return []

    min_c = min((c.col for rn in all_nodes for c in rn.cells), default=0)
    max_c = max((c.col + c.colspan for rn in all_nodes for c in rn.cells), default=min_c + 1)
    span_cols = max(max_c - min_c, 1)
    bx0, by0, bx1, by1 = node.bbox_pt
    row_count = max(len(all_nodes), 1)
    row_h = max(by1 - by0, float(row_count)) / row_count

    out: List[Tuple[Row, bool]] = []
    for idx, rnode in enumerate(all_nodes):
        non_empty = [c for c in rnode.cells if not c.is_empty and c.text]
        if not non_empty:
            continue
        cells = [c.text for c in non_empty]
        xs = [
            map_col_x_to_page_pt(
                c.col - min_c,
                span_cols,
                bx0,
                bx1,
                local_col_edges_pt=local_col_edges_pt if min_c == 0 else None,
            )
            for c in non_empty
        ]
        y0 = round(by0 + idx * row_h, 2)
        y1 = round(y0 + row_h * 0.85, 2)
        confs = [c.ocr_conf for c in non_empty]
        out.append((Row(page=node.page, cells=cells, xs=xs, y0=y0, y1=y1, confs=confs), True))
    return out


def deduplicate_tagged_rows(
    tagged: List[Tuple[Row, bool]],
    *,
    overlap_band_pt: Optional[Tuple[float, float]] = None,
) -> Tuple[List[Row], List[str]]:
    """Remove duplicate rows from overlapping header/body bands, preferring structured table rows."""
    kept: List[Tuple[Row, bool, str, set[str]]] = []
    warnings: List[str] = []

    def _norm(txt: str) -> str:
        return re.sub(r"[^a-z0-9.]+", "", txt.lower())

    def _cell_norms(r: Row) -> set[str]:
        return {cn for cn in (_norm(c) for c in r.cells) if cn}

    def _component_sig(r: Row) -> Optional[Tuple[str, float]]:
        if len(r.cells) < 2:
            return None
        lbl = re.sub(r"[^a-z]+", "", r.cells[0].lower())
        if len(lbl) < 4 or lbl in {"total", "subtotal", "gross", "netpay", "net", "earnings", "deductions", "amount"}:
            return None
        for cell in reversed(r.cells[1:]):
            nums = _AMOUNT_RE.findall(cell)
            if nums:
                try:
                    return lbl, float(re.sub(r"[^\d.-]", "", nums[-1]))
                except ValueError:
                    pass
        return None

    for row, is_table in tagged:
        norm = _norm(row.text())
        if not norm:
            continue
        cnorms = _cell_norms(row)
        sig = _component_sig(row)
        matched_idx: Optional[int] = None
        for idx, (prev_row, prev_is_tbl, prev_norm, prev_cnorms) in enumerate(kept):
            if prev_row.page != row.page:
                continue
            y_close = abs(prev_row.y0 - row.y0) <= 24.0 or (prev_row.y0 == 0.0 and row.y0 == 0.0)
            in_overlap = bool(
                overlap_band_pt
                and overlap_band_pt[0] <= prev_row.y0 <= overlap_band_pt[1]
                and overlap_band_pt[0] <= row.y0 <= overlap_band_pt[1]
            )
            if not (y_close or in_overlap):
                continue
            if sig is not None:
                prev_sig = _component_sig(prev_row)
                if prev_sig is not None and prev_sig[0] == sig[0] and abs(prev_sig[1] - sig[1]) > 1.0:
                    if "overlapping_salary_components" not in warnings:
                        warnings.append("overlapping_salary_components")
            exact = prev_norm == norm
            subset_superseded = (
                in_overlap
                and prev_is_tbl != is_table
                and (
                    (is_table and len(prev_norm) >= 12 and prev_cnorms and prev_cnorms.issubset(cnorms))
                    or (prev_is_tbl and len(norm) >= 12 and cnorms and cnorms.issubset(prev_cnorms))
                )
            )
            if exact or subset_superseded:
                matched_idx = idx
                break
        if matched_idx is None:
            kept.append((row, is_table, norm, cnorms))
        elif is_table and not kept[matched_idx][1]:
            # Structured table evidence supersedes plain-text line in overlap band.
            kept[matched_idx] = (row, True, norm, cnorms)

    return [r for r, _, _, _ in kept], list(dict.fromkeys(warnings))


def project_to_rows(
    result: HierarchicalPageResult,
    *,
    local_col_edges_pt: Optional[Sequence[float]] = None,
) -> List[Row]:
    """Project a hierarchical page result back into compatible `List[Row]` in non-interleaved reading order."""
    items: List[Tuple[float, int, int, Row, bool]] = []
    block_seq = 0

    for line in result.loose_lines:
        block_seq += 1
        row = Row(
            page=line.page,
            cells=list(line.cells),
            xs=list(line.xs),
            y0=line.y0,
            y1=line.y1,
            confs=[_UNKNOWN_CONF] * len(line.cells),
        )
        items.append((line.y0, block_seq, 0, row, line.is_structured_table))

    for root in result.tables:
        for leaf in _iter_leaf_tables(root):
            block_seq += 1
            edges = local_col_edges_pt if leaf is root else None
            leaf_top_y = float(leaf.bbox_pt[1])
            for row_idx, (row, is_tbl) in enumerate(_project_table_rows(leaf, local_col_edges_pt=edges)):
                items.append((leaf_top_y, block_seq, row_idx, row, is_tbl))

    items.sort(key=lambda item: (item[0], item[1], item[2]))
    deduped, _ = deduplicate_tagged_rows([(row, is_tbl) for _, _, _, row, is_tbl in items])
    return deduped
