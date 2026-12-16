"""OpenCV physical child table & region detector for multi-band/nested payslips.

Implements Section 14.8 morphological line extraction, outer/inner grid tree
decomposition, horizontal band splitting, vertical side-by-side splitter
detection (ruled lines + whitespace valleys), coordinate mapping, and strict
per-page region budget enforcement without external GPU weights.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, List, Optional, Sequence, Tuple

try:
    import cv2  # type: ignore
    import numpy as np  # type: ignore
except ImportError:  # pragma: no cover - optional in stripped unit environments
    cv2 = None
    np = None


@dataclass(slots=True)
class GridLines:
    """Extracted morphological ink mask and horizontal/vertical table line segments."""

    width: int
    height: int
    ink_mask: Any
    h_mask: Any
    v_mask: Any
    h_segments: List[Tuple[int, int, int, int]] = field(default_factory=list)
    v_segments: List[Tuple[int, int, int, int]] = field(default_factory=list)


@dataclass(slots=True)
class LayoutRegion:
    """One physical region crop mapped into full-page pixel and PDF point coordinates."""

    region_id: str
    parent_id: Optional[str]
    role: str  # "header" | "attendance" | "salary_table" | "earnings_child" | "deductions_child" | "net_summary" | "tax_worksheet" | "table"
    prompt: str  # "OCR:" | "Table Recognition:"
    bbox_px: Tuple[int, int, int, int]
    bbox_pt: Tuple[float, float, float, float]
    col_edges_pt: List[float] = field(default_factory=list)
    is_bordered: bool = False
    has_vertical_split: bool = False
    ambiguous_split: bool = False
    warnings: List[str] = field(default_factory=list)
    children: List["LayoutRegion"] = field(default_factory=list)


@dataclass(slots=True)
class SectionBoundaries:
    """Detected internal horizontal separators, vertical splitters, and column boundaries."""

    horizontal_ys: List[int] = field(default_factory=list)
    vertical_split_x: Optional[int] = None
    col_edges_px: List[int] = field(default_factory=list)
    has_vertical_split: bool = False
    ambiguous_split: bool = False
    warnings: List[str] = field(default_factory=list)


def bbox_px_to_pt(bbox_px: Tuple[int, int, int, int], scale: float) -> Tuple[float, float, float, float]:
    """Convert `(x0, y0, x1, y1)` pixel box to rounded PDF points."""
    safe_scale = max(float(scale or 1.0), 0.1)
    x0, y0, x1, y1 = bbox_px
    return (
        round(x0 / safe_scale, 2),
        round(y0 / safe_scale, 2),
        round(x1 / safe_scale, 2),
        round(y1 / safe_scale, 2),
    )


def map_region_coordinates(
    local_bbox_px: Tuple[int, int, int, int],
    region_bbox_px: Tuple[int, int, int, int],
    scale: float,
) -> Tuple[Tuple[int, int, int, int], Tuple[float, float, float, float]]:
    """Map crop-local `(x0, y0, x1, y1)` pixels into full-page pixel and PDF point coordinates."""
    rx0, ry0, rx1, ry1 = region_bbox_px
    lx0, ly0, lx1, ly1 = local_bbox_px
    gx0 = max(rx0, min(rx0 + lx0, rx1))
    gy0 = max(ry0, min(ry0 + ly0, ry1))
    gx1 = max(gx0, min(rx0 + lx1, rx1))
    gy1 = max(gy0, min(ry0 + ly1, ry1))
    page_px = (gx0, gy0, gx1, gy1)
    return page_px, bbox_px_to_pt(page_px, scale)


def _merge_segments_1d(
    segments: List[Tuple[int, int, int, int]],
    *,
    horizontal: bool,
    axis_tol: int = 4,
) -> List[Tuple[int, int, int, int]]:
    if not segments:
        return []
    key_idx = 1 if horizontal else 0
    sorted_segs = sorted(segments, key=lambda s: (s[key_idx], s[0], s[1]))
    merged: List[Tuple[int, int, int, int]] = [sorted_segs[0]]
    for x0, y0, x1, y1 in sorted_segs[1:]:
        px0, py0, px1, py1 = merged[-1]
        if horizontal:
            same_track = abs(((y0 + y1) // 2) - ((py0 + py1) // 2)) <= axis_tol
            overlaps_or_close = x0 <= px1 + 12 and x1 >= px0 - 12
            if same_track and overlaps_or_close:
                merged[-1] = (min(px0, x0), min(py0, y0), max(px1, x1), max(py1, y1))
                continue
        else:
            same_track = abs(((x0 + x1) // 2) - ((px0 + px1) // 2)) <= axis_tol
            overlaps_or_close = y0 <= py1 + 12 and y1 >= py0 - 12
            if same_track and overlaps_or_close:
                merged[-1] = (min(px0, x0), min(py0, y0), max(px1, x1), max(py1, y1))
                continue
        merged.append((x0, y0, x1, y1))
    return merged


def _to_gray_array(image_or_gray: Any) -> Optional[Any]:
    if np is None or cv2 is None or image_or_gray is None:
        return None
    if isinstance(image_or_gray, np.ndarray):
        if image_or_gray.ndim == 2:
            return image_or_gray
        return cv2.cvtColor(image_or_gray, cv2.COLOR_RGB2GRAY)
    return np.array(image_or_gray.convert("L"))


def extract_grid_lines(image_or_gray: Any) -> GridLines:
    """Extract adaptive ink mask and horizontal/vertical grid rule lines via OpenCV morphology."""
    gray = _to_gray_array(image_or_gray)
    if gray is None or cv2 is None or np is None:
        return GridLines(width=0, height=0, ink_mask=None, h_mask=None, v_mask=None)

    h, w = gray.shape[:2]
    if h < 120 or w < 120:
        empty = np.zeros_like(gray)
        return GridLines(width=w, height=h, ink_mask=empty, h_mask=empty, v_mask=empty)

    ink = cv2.adaptiveThreshold(
        gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 31, 12
    )
    h_k = cv2.getStructuringElement(cv2.MORPH_RECT, (max(w // 22, 40), 1))
    v_k = cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(h // 45, 30)))
    h_mask = cv2.morphologyEx(ink, cv2.MORPH_OPEN, h_k)
    v_mask = cv2.morphologyEx(ink, cv2.MORPH_OPEN, v_k)

    min_h_run = max(int(w * 0.25), 60)
    min_v_run = max(int(h * 0.08), 30)

    raw_h: List[Tuple[int, int, int, int]] = []
    n_h, _, stats_h, _ = cv2.connectedComponentsWithStats(h_mask, connectivity=8)
    for i in range(1, n_h):
        x, y, bw, bh, _ = [int(v) for v in stats_h[i]]
        if bw >= min_h_run:
            raw_h.append((x, y, x + bw, y + bh))

    raw_v: List[Tuple[int, int, int, int]] = []
    n_v, _, stats_v, _ = cv2.connectedComponentsWithStats(v_mask, connectivity=8)
    for i in range(1, n_v):
        x, y, bw, bh, _ = [int(v) for v in stats_v[i]]
        if bh >= min_v_run:
            raw_v.append((x, y, x + bw, y + bh))

    return GridLines(
        width=w,
        height=h,
        ink_mask=ink,
        h_mask=h_mask,
        v_mask=v_mask,
        h_segments=_merge_segments_1d(raw_h, horizontal=True),
        v_segments=_merge_segments_1d(raw_v, horizontal=False),
    )


def detect_table_cells(
    h_mask: Any,
    v_mask: Any,
    region_bbox_px: Tuple[int, int, int, int],
) -> List[Tuple[int, int, int, int]]:
    """Detect enclosed rectangular table cells inside `region_bbox_px` via grid contours."""
    if cv2 is None or np is None or h_mask is None or v_mask is None:
        return []
    rx0, ry0, rx1, ry1 = region_bbox_px
    rw, rh = rx1 - rx0, ry1 - ry0
    if rw < 40 or rh < 24:
        return []

    roi_grid = cv2.bitwise_or(h_mask[ry0:ry1, rx0:rx1], v_mask[ry0:ry1, rx0:rx1])
    closed = cv2.morphologyEx(roi_grid, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    contours, _ = cv2.findContours(closed, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)

    roi_area = float(rw * rh)
    cells: List[Tuple[int, int, int, int]] = []
    seen: set[Tuple[int, int, int, int]] = set()
    for cnt in contours:
        x, y, cw, ch = cv2.boundingRect(cnt)
        area = float(cw * ch)
        if cw < 24 or ch < 14 or area >= 0.90 * roi_area:
            continue
        box = (rx0 + x, ry0 + y, rx0 + x + cw, ry0 + y + ch)
        if box not in seen:
            seen.add(box)
            cells.append(box)

    cells.sort(key=lambda b: (b[1], b[0]))
    return cells


def detect_section_boundaries(
    grid: GridLines,
    band_bbox_px: Tuple[int, int, int, int],
) -> SectionBoundaries:
    """Identify full-width horizontal separators, central vertical splits, and column x-edges."""
    bx0, by0, bx1, by1 = band_bbox_px
    bw = max(bx1 - bx0, 1)
    bh = max(by1 - by0, 1)
    if grid.ink_mask is None or np is None:
        return SectionBoundaries()

    # 1. Full-width horizontal lines splitting stacked child sections inside this band.
    h_ys: List[int] = []
    for hx0, hy0, hx1, hy1 in grid.h_segments:
        ym = (hy0 + hy1) // 2
        if not (by0 + 18 <= ym <= by1 - 18):
            continue
        overlap_w = max(0, min(hx1, bx1) - max(hx0, bx0))
        if overlap_w >= int(bw * 0.85):
            if not h_ys or ym - h_ys[-1] >= 22:
                h_ys.append(ym)

    # 2. Internal vertical column edges overlapping this band meaningfully (>= 25% band height).
    col_xs: List[int] = []
    central_ruled: List[Tuple[int, int]] = []  # (x_mid, overlap_h)
    c_low = bx0 + int(bw * 0.35)
    c_high = bx0 + int(bw * 0.65)
    for vx0, vy0, vx1, vy1 in grid.v_segments:
        xm = (vx0 + vx1) // 2
        if not (bx0 <= xm <= bx1):
            continue
        overlap_h = max(0, min(vy1, by1) - max(vy0, by0))
        if overlap_h >= max(int(bh * 0.25), 24):
            if not col_xs or xm - col_xs[-1] > 8:
                col_xs.append(xm)
        if c_low <= xm <= c_high and overlap_h >= int(bh * 0.70):
            central_ruled.append((xm, overlap_h))

    warnings: List[str] = []
    vertical_split_x: Optional[int] = None
    ambiguous = False

    if central_ruled:
        # Prefer the full-height central divider closest to 50% of band width (ignoring side Amount column borders).
        mid_x = bx0 + bw * 0.50
        best_x, best_h = min(central_ruled, key=lambda item: (-item[1], abs(item[0] - mid_x)))
        # Only treat as ambiguous if another comparable full-height divider ALSO sits near the central 42%-58% zone.
        c42, c58 = bx0 + int(bw * 0.42), bx0 + int(bw * 0.58)
        competing = [
            c for c in central_ruled
            if abs(c[0] - best_x) > 16 and c42 <= c[0] <= c58 and c[1] >= int(best_h * 0.90)
        ]
        if competing:
            ambiguous = True
            warnings.append("ambiguous_child_table_boundary")
        # Check non-rule text ink strictly crossing best_x (dilate rule masks by 3x3 to ignore threshold halos).
        x_l, x_r = max(0, best_x - 1), min(grid.width, best_x + 2)
        if cv2 is not None and x_r > x_l:
            rule_slice = cv2.bitwise_or(grid.h_mask[by0:by1, x_l:x_r], grid.v_mask[by0:by1, x_l:x_r])
            rule_slice = cv2.dilate(rule_slice, np.ones((3, 3), np.uint8))
            text_only = cv2.subtract(grid.ink_mask[by0:by1, x_l:x_r], rule_slice)
            row_hits = int(((text_only > 0).sum(axis=1) > 0).sum())
            if row_hits > max(int(bh * 0.15), 12):
                ambiguous = True
                warnings.append("ambiguous_child_table_boundary")
            elif not ambiguous:
                vertical_split_x = best_x
        elif not ambiguous:
            vertical_split_x = best_x
    elif bh >= 70 and bw >= 200 and cv2 is not None:
        # 3. Fallback vertical whitespace valley detection (>= 2.5% band width gap in central 35%-65%).
        rules_roi = cv2.dilate(
            cv2.bitwise_or(grid.h_mask[by0:by1, bx0:bx1], grid.v_mask[by0:by1, bx0:bx1]),
            np.ones((3, 3), np.uint8),
        )
        roi_text = cv2.subtract(grid.ink_mask[by0:by1, bx0:bx1], rules_roi)
        col_sums = (roi_text > 0).sum(axis=0)
        low_thresh = max(int(bh * 0.01), 1)
        rel_l = int(bw * 0.35)
        rel_r = int(bw * 0.65)
        min_gap = max(int(bw * 0.025), 10)
        valley_cols = np.flatnonzero(col_sums[rel_l:rel_r] <= low_thresh)
        if valley_cols.size >= min_gap:
            runs = np.split(valley_cols, np.where(np.diff(valley_cols) > 2)[0] + 1)
            wide_runs = sorted((g for g in runs if g.size >= min_gap), key=lambda g: g.size, reverse=True)
            if wide_runs:
                best_run = wide_runs[0]
                has_competing = len(wide_runs) >= 2 and wide_runs[1].size >= int(best_run.size * 0.65)
                if has_competing:
                    ambiguous = True
                    warnings.append("ambiguous_child_table_boundary")
                else:
                    xm = bx0 + rel_l + int(np.mean(best_run))
                    min_side_cols = max(int(bw * 0.015), 10)
                    left_ink = int((col_sums[: xm - bx0] > low_thresh).sum())
                    right_ink = int((col_sums[xm - bx0 :] > low_thresh).sum())
                    if left_ink >= min_side_cols and right_ink >= min_side_cols:
                        vertical_split_x = xm

    col_edges = sorted({bx0, *col_xs, bx1})
    return SectionBoundaries(
        horizontal_ys=h_ys,
        vertical_split_x=vertical_split_x,
        col_edges_px=col_edges,
        has_vertical_split=vertical_split_x is not None,
        ambiguous_split=ambiguous,
        warnings=list(dict.fromkeys(warnings)),
    )


def _pad_box_px(box: Tuple[int, int, int, int], width: int, height: int, pad: int = 8) -> Tuple[int, int, int, int]:
    x0, y0, x1, y1 = box
    return (max(0, x0 - pad), max(0, y0 - pad), min(width, x1 + pad), min(height, y1 + pad))


def _ink_density(grid: GridLines, box_px: Tuple[int, int, int, int]) -> float:
    if grid.ink_mask is None:
        return 0.0
    x0, y0, x1, y1 = box_px
    roi = grid.ink_mask[y0:y1, x0:x1]
    if roi.size == 0:
        return 0.0
    return float((roi > 0).sum()) / float(roi.size)


def split_nested_tables(
    grid: GridLines,
    outer_bbox_px: Tuple[int, int, int, int],
    scale: float,
    *,
    parent_id: str = "t1",
    max_depth: int = 3,
    _depth: int = 1,
) -> List[LayoutRegion]:
    """Recursively segment an outer bordered table into vertical bands and side-by-side children."""
    ox0, oy0, ox1, oy1 = outer_bbox_px
    bounds = detect_section_boundaries(grid, outer_bbox_px)
    y_cuts = [oy0, *bounds.horizontal_ys, oy1]

    # Collect raw vertical bands with meaningful ink and height.
    raw_bands: List[Tuple[int, int, int, int]] = []
    min_band_h = max(int(grid.height * 0.035), 28)
    for idx in range(len(y_cuts) - 1):
        by0, by1 = y_cuts[idx], y_cuts[idx + 1]
        if by1 - by0 < min_band_h:
            if raw_bands:
                px0, py0, px1, _ = raw_bands[-1]
                raw_bands[-1] = (px0, py0, px1, by1)
            continue
        band = (ox0, by0, ox1, by1)
        if _ink_density(grid, band) >= 0.004:
            raw_bands.append(band)

    if not raw_bands:
        raw_bands = [outer_bbox_px]

    # Identify richest multi-column band as primary salary table candidate.
    # Penalize oversized lower-half tax worksheets when an earlier multi-column band already exists.
    band_v_counts = [
        sum(1 for vx0, vy0, vx1, vy1 in grid.v_segments if min(vy1, b[3]) - max(vy0, b[1]) >= int((b[3] - b[1]) * 0.4))
        for b in raw_bands
    ]
    has_upper_grid = any(
        band_v_counts[i] >= 3
        and (raw_bands[i][3] - raw_bands[i][1]) >= int(grid.height * 0.06)
        and ((raw_bands[i][1] + raw_bands[i][3]) * 0.5) < grid.height * 0.48
        for i in range(len(raw_bands))
    )

    def _band_score(idx: int) -> float:
        bh_i = raw_bands[idx][3] - raw_bands[idx][1]
        y_mid_i = (raw_bands[idx][1] + raw_bands[idx][3]) * 0.5
        pos_w = 0.25 if (has_upper_grid and y_mid_i >= grid.height * 0.48) else 1.0
        return float(bh_i * (1 + band_v_counts[idx])) * pos_w

    primary_idx = max(range(len(raw_bands)), key=_band_score)

    regions: List[LayoutRegion] = []
    for idx, band in enumerate(raw_bands):
        bx0, by0, bx1, by1 = band
        bh = by1 - by0
        rid = f"{parent_id}-b{idx + 1}"
        band_bounds = detect_section_boundaries(grid, band)
        band_col_edges_pt = [round(x / max(scale, 0.1), 2) for x in band_bounds.col_edges_px]

        if idx < primary_idx and bh <= int(grid.height * 0.22) and (idx == 0 or band_v_counts[idx] <= 3):
            role = "header" if idx == 0 else "attendance"
            prompt = "OCR:"
        elif idx == primary_idx:
            role = "salary_table"
            prompt = "Table Recognition:"
        elif idx == primary_idx + 1 and bh <= int(grid.height * 0.12) and band_v_counts[idx] <= 2:
            role = "net_summary"
            prompt = "OCR:"
        elif idx > primary_idx:
            role = "tax_worksheet"
            prompt = "Table Recognition:"
        else:
            role = "table"
            prompt = "Table Recognition:"

        band_box_padded = _pad_box_px(band, grid.width, grid.height, pad=6)
        region = LayoutRegion(
            region_id=rid,
            parent_id=parent_id,
            role=role,
            prompt=prompt,
            bbox_px=band_box_padded,
            bbox_pt=bbox_px_to_pt(band_box_padded, scale),
            col_edges_pt=band_col_edges_pt,
            is_bordered=True,
            has_vertical_split=band_bounds.has_vertical_split,
            ambiguous_split=band_bounds.ambiguous_split,
            warnings=list(band_bounds.warnings),
        )

        # Side-by-side Earnings / Deductions child split on primary salary table band.
        if (
            _depth < max_depth
            and role == "salary_table"
            and band_bounds.vertical_split_x is not None
            and not band_bounds.ambiguous_split
        ):
            sx = band_bounds.vertical_split_x
            if (sx - bx0) >= 80 and (bx1 - sx) >= 80:
                left_box = _pad_box_px((bx0, by0, sx, by1), grid.width, grid.height, pad=6)
                right_box = _pad_box_px((sx, by0, bx1, by1), grid.width, grid.height, pad=6)
                left_cols = [round(x / max(scale, 0.1), 2) for x in sorted({bx0, *[c for c in band_bounds.col_edges_px if bx0 <= c <= sx], sx})]
                right_cols = [round(x / max(scale, 0.1), 2) for x in sorted({sx, *[c for c in band_bounds.col_edges_px if sx <= c <= bx1], bx1})]
                region.children = [
                    LayoutRegion(
                        region_id=f"{rid}-left",
                        parent_id=rid,
                        role="earnings_child",
                        prompt="Table Recognition:",
                        bbox_px=left_box,
                        bbox_pt=bbox_px_to_pt(left_box, scale),
                        col_edges_pt=left_cols,
                        is_bordered=True,
                    ),
                    LayoutRegion(
                        region_id=f"{rid}-right",
                        parent_id=rid,
                        role="deductions_child",
                        prompt="Table Recognition:",
                        bbox_px=right_box,
                        bbox_pt=bbox_px_to_pt(right_box, scale),
                        col_edges_pt=right_cols,
                        is_bordered=True,
                    ),
                ]
        regions.append(region)

    return regions


def _select_budgeted_regions(
    regions: List[LayoutRegion],
    max_regions: int,
    *,
    scale: float = 1.0,
) -> List[LayoutRegion]:
    """Merge adjacent headers, expand priority child regions, and bound calls `<= max_regions`."""
    budget = max(1, min(int(max_regions), 4))
    merged_headers: List[LayoutRegion] = []
    for reg in regions:
        if (
            merged_headers
            and merged_headers[-1].role == "header"
            and reg.role == "header"
            and not reg.children
            and not merged_headers[-1].children
        ):
            prev = merged_headers[-1]
            comb_px = (
                min(prev.bbox_px[0], reg.bbox_px[0]),
                min(prev.bbox_px[1], reg.bbox_px[1]),
                max(prev.bbox_px[2], reg.bbox_px[2]),
                max(prev.bbox_px[3], reg.bbox_px[3]),
            )
            merged_headers[-1] = LayoutRegion(
                region_id=prev.region_id,
                parent_id=prev.parent_id,
                role="header",
                prompt="OCR:",
                bbox_px=comb_px,
                bbox_pt=bbox_px_to_pt(comb_px, scale),
                col_edges_pt=sorted({*prev.col_edges_pt, *reg.col_edges_pt}),
                is_bordered=prev.is_bordered or reg.is_bordered,
            )
        else:
            merged_headers.append(reg)

    expanded: List[LayoutRegion] = []
    for reg in merged_headers:
        if reg.children and len(reg.children) <= budget:
            expanded.extend(reg.children)
        else:
            expanded.append(reg)

    if len(expanded) <= budget:
        return expanded

    # Priority order keeps header metadata, main/child salary tables, and net pay summary ahead of tax worksheets.
    priority = {
        "header": 0,
        "earnings_child": 1,
        "deductions_child": 2,
        "salary_table": 1,
        "net_summary": 3,
        "attendance": 4,
        "table": 5,
        "tax_worksheet": 6,
    }
    ordered = sorted(enumerate(expanded), key=lambda item: (priority.get(item[1].role, 5), item[0]))
    chosen_indices = sorted(idx for idx, _ in ordered[:budget])
    return [expanded[idx] for idx in chosen_indices]


def detect_layout_regions(
    pil_image: Any,
    *,
    scale: float = 1.0,
    max_regions: int = 4,
    max_depth: int = 3,
) -> List[LayoutRegion]:
    """Detect hierarchical payslip regions (Header, Salary/Child Tables, Net Summary) on a page."""
    if cv2 is None or np is None or pil_image is None:
        return []

    grid = extract_grid_lines(pil_image)
    if grid.width < 200 or grid.height < 200 or not grid.h_segments:
        return []

    combined = cv2.bitwise_or(grid.h_mask, grid.v_mask)
    closed = cv2.morphologyEx(combined, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    contours, hierarchy = cv2.findContours(closed, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)
    if not contours or hierarchy is None:
        return []

    # Collect top-level outer bordered boxes spanning significant width & height.
    outer_boxes: List[Tuple[int, int, int, int]] = []
    hier = hierarchy[0]
    for i, cnt in enumerate(contours):
        parent_idx = int(hier[i][3])
        if parent_idx != -1:
            continue
        x, y, cw, ch = cv2.boundingRect(cnt)
        if cw >= int(grid.width * 0.45) and ch >= int(grid.height * 0.25):
            outer_boxes.append((x, y, x + cw, y + ch))

    if not outer_boxes:
        wide_h = [s for s in grid.h_segments if (s[2] - s[0]) >= int(grid.width * 0.45)]
        if len(wide_h) >= 3:
            min_hx0 = min(s[0] for s in wide_h)
            min_hy0 = min(s[1] for s in wide_h)
            max_hx1 = max(s[2] for s in wide_h)
            max_hy1 = max(s[3] for s in wide_h)
            if (max_hy1 - min_hy0) >= int(grid.height * 0.25):
                outer_boxes.append((min_hx0, min_hy0, max_hx1, max_hy1))

    if not outer_boxes:
        return []

    outer_boxes.sort(key=lambda b: b[1])
    regions: List[LayoutRegion] = []

    # Capture borderless top header block above the first outer bordered table when present.
    first_top = outer_boxes[0][1]
    if first_top >= int(grid.height * 0.08):
        hdr_box = (0, 0, grid.width, min(first_top + 12, int(grid.height * 0.44)))
        if _ink_density(grid, hdr_box) >= 0.004:
            regions.append(
                LayoutRegion(
                    region_id="p-hdr",
                    parent_id=None,
                    role="header",
                    prompt="OCR:",
                    bbox_px=hdr_box,
                    bbox_pt=bbox_px_to_pt(hdr_box, scale),
                    is_bordered=False,
                )
            )

    for idx, outer_box in enumerate(outer_boxes):
        children = split_nested_tables(
            grid,
            outer_box,
            scale,
            parent_id=f"outer-{idx + 1}",
            max_depth=max_depth,
        )
        regions.extend(children)

    # Capture trailing borderless summary below the final outer table when concise and non-empty.
    last_bottom = outer_boxes[-1][3]
    if grid.height - last_bottom >= int(grid.height * 0.05) and not any(r.role == "net_summary" for r in regions):
        tail_box = (0, max(0, last_bottom - 8), grid.width, min(grid.height, last_bottom + int(grid.height * 0.16)))
        if _ink_density(grid, tail_box) >= 0.004:
            regions.append(
                LayoutRegion(
                    region_id="p-tail",
                    parent_id=None,
                    role="net_summary",
                    prompt="OCR:",
                    bbox_px=tail_box,
                    bbox_pt=bbox_px_to_pt(tail_box, scale),
                    is_bordered=False,
                )
            )

    if len(regions) <= 1 and not any(r.children for r in regions):
        return []

    return _select_budgeted_regions(regions, max_regions=max_regions, scale=scale)
