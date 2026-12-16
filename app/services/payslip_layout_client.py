"""Optional CPU PP-DocLayoutV3 HTTP layout client for complex/borderless payslips.

Implements Section 14.2 contracts from `PaddlePaddle/PP-DocLayoutV3`:
- Exact 25-class label taxonomy
- Polygon-to-AABB normalization (`normalize_doclayout_bbox`)
- Critical payslip filter override keeping `header`, `doc_title`,
  `paragraph_title`, `text`, `footer`, `number`, and `aside_text`
- Hybrid Option A+C combination: `table` regions detected by PP-DocLayoutV3
  are further decomposed via OpenCV (`payslip_layout.split_nested_tables`)
  before VLM recognition, with graceful fallback to OpenCV when unreachable.
"""

from __future__ import annotations

import base64
import io
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx

from app.core.config import settings
from app.core.logging import logger
from app.services import payslip_layout
from app.services.payslip_layout import LayoutRegion, bbox_px_to_pt

PP_DOCLAYOUT_V3_LABELS: Tuple[str, ...] = (
    "abstract",
    "algorithm",
    "aside_text",
    "chart",
    "content",
    "display_formula",
    "doc_title",
    "figure_title",
    "footer",
    "footer_image",
    "footnote",
    "formula_number",
    "header",
    "header_image",
    "image",
    "inline_formula",
    "number",
    "paragraph_title",
    "reference",
    "reference_content",
    "seal",
    "table",
    "text",
    "vertical_text",
    "vision_footnote",
)

DISCARD_IMAGE_LABELS = frozenset({"image", "header_image", "footer_image"})
SEAL_LABELS = frozenset({"seal"})
TABLE_LABELS = frozenset({"table"})
TEXT_OCR_LABELS = frozenset({"header", "doc_title", "paragraph_title", "text", "footer", "number", "aside_text"})

# Tests inject httpx.BaseTransport here; production uses default HTTP transport.
_transport: Optional[httpx.BaseTransport] = None


class LayoutDetectorUnavailable(RuntimeError):
    """The optional PP-DocLayoutV3 service is unreachable or disabled."""


def normalize_doclayout_bbox(
    coords: Any,
    width: int,
    height: int,
) -> Optional[Tuple[int, int, int, int]]:
    """Normalize `[x0, y0, x1, y1]` or `[[x, y], ...]` polygons to clamped integer AABB bounds."""
    if not isinstance(coords, (list, tuple)) or not coords:
        return None
    if isinstance(coords[0], (list, tuple)):
        if not all(isinstance(pt, (list, tuple)) and len(pt) == 2 for pt in coords):
            return None
        xs = [pt[0] for pt in coords]
        ys = [pt[1] for pt in coords]
        raw = [min(xs), min(ys), max(xs), max(ys)]
    else:
        if len(coords) != 4:
            return None
        raw = list(coords)

    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) for v in raw):
        return None

    x0 = max(0, min(int(round(float(raw[0]))), width))
    y0 = max(0, min(int(round(float(raw[1]))), height))
    x1 = max(0, min(int(round(float(raw[2]))), width))
    y1 = max(0, min(int(round(float(raw[3]))), height))
    if x0 >= x1 or y0 >= y1:
        return None
    return (x0, y0, x1, y1)


def _merge_text_boxes(
    boxes: List[Tuple[int, int, int, int]],
    *,
    role: str,
    region_id: str,
    scale: float,
) -> Optional[LayoutRegion]:
    if not boxes:
        return None
    merged_px = (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )
    return LayoutRegion(
        region_id=region_id,
        parent_id=None,
        role=role,
        prompt="OCR:",
        bbox_px=merged_px,
        bbox_pt=bbox_px_to_pt(merged_px, scale),
        is_bordered=False,
    )


def filter_and_build_regions(
    raw_boxes: Sequence[Dict[str, Any]],
    pil_image: Any,
    *,
    scale: float = 1.0,
    max_regions: int = 4,
    max_depth: int = 3,
) -> List[LayoutRegion]:
    """Apply Section 14.2 payslip taxonomy filters and OpenCV nested-table decomposition."""
    w, h = pil_image.size
    grid = payslip_layout.extract_grid_lines(pil_image)

    top_text_boxes: List[Tuple[int, int, int, int]] = []
    bottom_text_boxes: List[Tuple[int, int, int, int]] = []
    table_regions: List[LayoutRegion] = []
    table_tops: List[int] = []

    valid_items: List[Tuple[str, Tuple[int, int, int, int]]] = []
    for item in raw_boxes:
        label = str(item.get("label") or item.get("block_label") or "").strip().lower()
        rect = normalize_doclayout_bbox(item.get("coordinate") or item.get("block_bbox"), w, h)
        if rect is None:
            continue
        if label in DISCARD_IMAGE_LABELS:
            continue
        if label in SEAL_LABELS:
            logger.debug(f"PP-DocLayoutV3 detected seal at {rect} (logged only, skipped OCR)")
            continue
        if label in TABLE_LABELS:
            table_tops.append(rect[1])
            valid_items.append((label, rect))
        elif label in TEXT_OCR_LABELS or label in PP_DOCLAYOUT_V3_LABELS:
            valid_items.append((label, rect))

    first_table_top = min(table_tops) if table_tops else int(h * 0.45)

    for idx, (label, rect) in enumerate(valid_items):
        if label in TABLE_LABELS:
            bh = rect[3] - rect[1]
            if grid.h_segments and bh >= int(h * 0.25):
                sub_regions = payslip_layout.split_nested_tables(
                    grid,
                    rect,
                    scale,
                    parent_id=f"dl-t{idx + 1}",
                    max_depth=max_depth,
                )
                if sub_regions:
                    table_regions.extend(sub_regions)
                    continue
            table_regions.append(
                LayoutRegion(
                    region_id=f"dl-t{idx + 1}",
                    parent_id=None,
                    role="salary_table" if not table_regions else "table",
                    prompt="Table Recognition:",
                    bbox_px=rect,
                    bbox_pt=bbox_px_to_pt(rect, scale),
                    is_bordered=False,
                )
            )
        else:
            if rect[1] <= max(first_table_top, int(h * 0.45)):
                top_text_boxes.append(rect)
            else:
                bottom_text_boxes.append(rect)

    regions: List[LayoutRegion] = []
    hdr_region = _merge_text_boxes(top_text_boxes, role="header", region_id="dl-hdr", scale=scale)
    if hdr_region is not None:
        regions.append(hdr_region)
    regions.extend(table_regions)
    tail_region = _merge_text_boxes(bottom_text_boxes, role="net_summary", region_id="dl-tail", scale=scale)
    if tail_region is not None:
        regions.append(tail_region)

    if not regions:
        return []
    return payslip_layout._select_budgeted_regions(regions, max_regions=max_regions, scale=scale)


def detect_regions_via_service(
    pil_image: Any,
    *,
    scale: float = 1.0,
    max_regions: int = 4,
    max_depth: int = 3,
    base_url: Optional[str] = None,
    timeout_s: Optional[float] = None,
) -> List[LayoutRegion]:
    """Query the optional CPU PP-DocLayoutV3 HTTP detector and return budgeted `LayoutRegion`s."""
    url = (base_url if base_url is not None else getattr(settings, "PAYSLIP_LAYOUT_DETECTOR_URL", "") or "").strip().rstrip("/")
    if not url:
        raise LayoutDetectorUnavailable("PAYSLIP_LAYOUT_DETECTOR_URL is not configured")

    eff_timeout = float(timeout_s if timeout_s is not None else getattr(settings, "PAYSLIP_LAYOUT_DETECTOR_TIMEOUT_S", 15.0) or 15.0)
    buf = io.BytesIO()
    pil_image.convert("RGB").save(buf, format="PNG")
    payload = {"image_base64": base64.b64encode(buf.getvalue()).decode("ascii")}

    try:
        with httpx.Client(base_url=url, timeout=eff_timeout, transport=_transport, trust_env=False) as client:
            resp = client.post("/detect", json=payload)
            resp.raise_for_status()
            body = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise LayoutDetectorUnavailable(f"PP-DocLayoutV3 detector unreachable ({type(exc).__name__})") from exc

    raw_boxes = (
        body.get("boxes")
        or ((body.get("res") or {}).get("layout_det_res") or {}).get("boxes")
        or []
    )
    if not isinstance(raw_boxes, list):
        return []
    return filter_and_build_regions(
        raw_boxes,
        pil_image,
        scale=scale,
        max_regions=max_regions,
        max_depth=max_depth,
    )
