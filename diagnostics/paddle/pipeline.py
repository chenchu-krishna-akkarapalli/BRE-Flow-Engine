"""CPU layout detection + the repository's private llama.cpp model endpoint."""
from functools import lru_cache
from math import isfinite

from app.services import payslip_deterministic, payslip_gate, payslip_service
from app.services.payslip_layout_client import DISCARD_IMAGE_LABELS, SEAL_LABELS
from app.services.payslip_paddle_vl import parse_vl_output_structured, parse_vl_output_to_rows
from app.services.payslip_reader import PdfText

MODEL = "PaddleOCR-VL-1.6"
URL = "http://paddleocr-vl:8080/v1"


@lru_cache(maxsize=1)
def engine():
    from paddleocr import PaddleOCRVL

    return PaddleOCRVL(
        pipeline_version="v1.6", device="cpu", cpu_threads=2, enable_mkldnn=False,
        layout_detection_model_dir="/home/inspector",
        use_layout_detection=True, use_doc_orientation_classify=False,
        use_doc_unwarping=False, use_queues=False,
        vl_rec_backend="llama-cpp-server", vl_rec_server_url=URL,
        vl_rec_api_model_name=MODEL, vl_rec_max_concurrency=1,
    )


def bounds(coords, width, height):
    if not isinstance(coords, list) or not coords:
        return None
    if isinstance(coords[0], list):
        if not all(isinstance(pt, list) and len(pt) == 2 for pt in coords):
            return None
        xs, ys = zip(*coords)
        coords = [min(xs), min(ys), max(xs), max(ys)]
    if len(coords) != 4 or not all(isinstance(v, (float, int)) and isfinite(v) for v in coords):
        return None
    x, y, right, bottom = coords
    rect = [max(0, x), max(0, y), min(width, right), min(height, bottom)]
    return rect if rect[0] < rect[2] and rect[1] < rect[3] else None


def normalize(raw, page, width, height, warnings):
    result = raw.get("res", raw)
    blocks = result.get("parsing_res_list", [])
    detections = (result.get("layout_det_res") or {}).get("boxes", [])
    # Merged regions may have no single matching layout confidence.
    scores = {(item.get("label"), tuple(rect)): item.get("score")
              for item in detections
              if (rect := bounds(item.get("coordinate"), width, height))}
    boxes = []
    for i, block in enumerate(blocks or detections):
        label = block.get("block_label") or block.get("label") or "unknown"
        rect = bounds(block.get("block_bbox", block.get("coordinate")), width, height)
        if not rect:
            warnings.append(f"Page {page}, region {i}: missing or invalid coordinates.")
            continue
        boxes.append(dict(
            id=f"p{page}-{i}", label=label, bbox=rect,
            score=block.get("score", scores.get((label, tuple(rect)))),
            content=block.get("block_content", ""), order=block.get("block_order"),
            raw_index=i, raw_list="parsing_res_list" if blocks else "boxes",
        ))
    if not blocks:
        warnings.append(f"Page {page}: no parsed blocks. Check raw layout detections.")
    return boxes


def _serialize_table_node(node, box_px, width_px):
    bx0, by0, bx1, by1 = box_px
    pw = max(bx1 - bx0, 1.0)
    ph = max(by1 - by0, 1.0)

    def _to_px(node_bbox):
        # Convert synthetic full-page points [0..595, 0..842] from standalone parser into block pixel coords.
        nx0, ny0, nx1, ny1 = node_bbox
        return [
            round(bx0 + (nx0 / 595.0) * pw, 1),
            round(by0 + (ny0 / 842.0) * ph, 1),
            round(bx0 + (nx1 / 595.0) * pw, 1),
            round(by0 + (ny1 / 842.0) * ph, 1),
        ]

    return {
        "id": node.table_id,
        "semantic_type": node.semantic_type,
        "bbox": _to_px(node.bbox_pt),
        "headers": [[c.text for c in h.cells if not c.is_empty] for h in node.headers],
        "rows": [[c.text for c in r.cells if not c.is_empty] for r in node.rows],
        "footers": [[c.text for c in f.cells if not c.is_empty] for f in node.footers],
        "warnings": list(node.warnings),
        "children": [_serialize_table_node(ch, box_px, width_px) for ch in node.children],
    }


def _collect_child_boxes(node_dict, page):
    out = []
    for ch in node_dict.get("children") or []:
        out.append({
            "id": f"p{page}-{ch['id']}",
            "label": ch["semantic_type"],
            "bbox": ch["bbox"],
            "score": None,
            "order": None,
            "is_child": True,
        })
        out.extend(_collect_child_boxes(ch, page))
    return out


def build_hierarchy_preview(boxes, page, width):
    """Reconstruct parent/child table trees and pixel child overlays from normalized blocks."""
    trees = []
    child_boxes = []
    for box in boxes:
        if (box.get("label") or "").lower() != "table":
            continue
        res = parse_vl_output_structured(box.get("content") or "", page=page)
        for tbl in res.tables:
            serialized = _serialize_table_node(tbl, box["bbox"], width)
            serialized["parent_box_id"] = box["id"]
            trees.append(serialized)
            child_boxes.extend(_collect_child_boxes(serialized, page))
    return trees, child_boxes


def compare(boxes, page, width):
    rows = []
    structural_warnings = []
    for box in boxes:
        label = (box.get("label") or "").lower()
        if label in DISCARD_IMAGE_LABELS or label in SEAL_LABELS:
            continue
        left, _, right, _ = box["bbox"]
        box_w_pt = 595 * (right - left) / max(width, 1)
        res = parse_vl_output_structured(box["content"] or "", page=page, page_width_pt=box_w_pt)
        structural_warnings.extend(res.warnings)
        cells = parse_vl_output_to_rows(box["content"] or "", page, page_width_pt=box_w_pt)
        for row in cells:
            row.xs = [x + 595 * left / max(width, 1) for x in row.xs]
        rows.extend(cells)
    det = payslip_deterministic.extract(rows)
    payload = payslip_service._as_payslip_data(
        PdfText(rows, 1, "paddle_vl", [], structural_warnings=list(dict.fromkeys(structural_warnings))),
        det,
        extraction_source="deterministic",
        file_hash="",
    )
    fields = payslip_gate.audit_final_fields(payslip_service.map_to_payslip_fields(payload))
    hierarchy, _ = build_hierarchy_preview(boxes, page, width)
    return {
        "scope": "Page only. No Rust PDF pass, Qwen, segmentation, aggregation or BRE.",
        "tolerance_paise": payslip_gate.TOLERANCE_PAISE,
        "reviewRequired": fields["reviewRequired"], "reviewReasons": fields["reviewReasons"],
        "payPeriod": fields.get("payPeriod"),
        "PayslipExtractedFields": {k: fields.get(k) for k in (
            "grossSalary", "netSalary", "applicantName", "employerName", "panNumber",
            "providentFund", "professionalTax", "incomeTax", "salaryPaymentMethod",
        )},
        "PayslipTransparentBreakdown": fields.get("transparentBreakdown"),
        "hierarchy": hierarchy,
    }
