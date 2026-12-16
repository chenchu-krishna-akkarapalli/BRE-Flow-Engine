"""Tests for optional CPU PP-DocLayoutV3 client, taxonomy filtering, Option A+C table split, and fallback."""

import json

import httpx
from PIL import Image, ImageDraw
import pytest

from app.core.config import settings
from app.services import payslip_layout_client, payslip_paddle_vl


def test_doclayout_25_class_taxonomy_and_polygon_bounds():
    assert len(payslip_layout_client.PP_DOCLAYOUT_V3_LABELS) == 25
    assert "table" in payslip_layout_client.PP_DOCLAYOUT_V3_LABELS
    assert "seal" in payslip_layout_client.PP_DOCLAYOUT_V3_LABELS

    # Polygon normalization clamps within image bounds
    rect = payslip_layout_client.normalize_doclayout_bbox(
        [[-5, 20], [410, 15], [405, 190], [10, 185]],
        width=400,
        height=600,
    )
    assert rect == (0, 15, 400, 190)

    # Rejects degenerate, inverted, or non-finite coordinates
    assert payslip_layout_client.normalize_doclayout_bbox([100, 20, 90, 50], 400, 600) is None
    assert payslip_layout_client.normalize_doclayout_bbox([float("nan"), 10, 50, 50], 400, 600) is None


def test_filter_keeps_payslip_text_labels_discards_images_and_splits_table():
    w, h = 1200, 1600
    img = Image.new("RGB", (w, h), "white")
    draw = ImageDraw.Draw(img)
    # Draw bordered outer table at y=300..1150 with central vertical divider + horizontal rules
    draw.rectangle((60, 300, 1140, 1150), outline="black", width=3)
    draw.line((60, 420, 1140, 420), fill="black", width=3)
    draw.line((60, 1020, 1140, 1020), fill="black", width=3)
    draw.line((600, 420, 600, 1020), fill="black", width=3)
    draw.text((100, 500), "Basic 50000.00", fill="black")
    draw.text((700, 500), "PF 1800.00", fill="black")

    raw_boxes = [
        {"label": "header_image", "coordinate": [40, 10, 180, 70]},  # visual noise -> discarded
        {"label": "header", "coordinate": [200, 20, 950, 90]},  # critical: MUST KEEP
        {"label": "doc_title", "coordinate": [200, 95, 950, 160]},  # critical: MUST KEEP
        {"label": "seal", "coordinate": [920, 1040, 1100, 1140]},  # seal -> logged, skipped OCR
        {"label": "table", "coordinate": [60, 300, 1140, 1150]},  # large table -> split children
        {"label": "footer", "coordinate": [80, 1200, 700, 1280]},  # net pay footer -> MUST KEEP
        {"label": "image", "coordinate": [800, 1200, 1000, 1300]},  # visual noise -> discarded
    ]

    regions = payslip_layout_client.filter_and_build_regions(raw_boxes, img, scale=2.0, max_regions=4, max_depth=3)
    roles = [r.role for r in regions]
    assert 2 <= len(regions) <= 4
    assert "header" in roles
    assert "earnings_child" in roles
    assert "deductions_child" in roles


def test_pp_doclayout_v3_backend_queries_service_and_falls_back_to_opencv(monkeypatch):
    w, h = 1000, 1400
    img = Image.new("RGB", (w, h), "white")
    detector_called = False
    vl_prompts = []

    def detector_handler(request: httpx.Request) -> httpx.Response:
        nonlocal detector_called
        detector_called = True
        assert request.url.path.endswith("/detect")
        return httpx.Response(503, text="cpu layout detector warming up")

    def vl_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        prompt = body["messages"][0]["content"][1]["text"]
        vl_prompts.append(prompt)
        if prompt == "OCR:":
            return httpx.Response(200, json={"choices": [{"message": {"content": "Emp Name: Abhishek"}, "finish_reason": "stop"}]})
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "<table><tr><th>Earnings</th><th>Amount</th></tr><tr><td>Basic</td><td>50,000.00</td></tr></table>"}, "finish_reason": "stop"}]},
        )

    monkeypatch.setattr(settings, "PAYSLIP_LAYOUT_BACKEND", "pp_doclayout_v3")
    monkeypatch.setattr(settings, "PAYSLIP_LAYOUT_REGION_OCR_ENABLED", True)
    monkeypatch.setattr(settings, "PAYSLIP_LAYOUT_DETECTOR_URL", "http://payslip-layout.local:8081")
    monkeypatch.setattr(settings, "PAYSLIP_PADDLE_VL_URL", "http://paddleocr-vl.local/v1")
    monkeypatch.setattr(payslip_layout_client, "_transport", httpx.MockTransport(detector_handler))
    monkeypatch.setattr(payslip_paddle_vl, "_transport", httpx.MockTransport(vl_handler))

    rows = payslip_paddle_vl.parse_page_image_sync(img, 1, page_width_pt=595.0, page_height_pt=842.0)
    assert detector_called is True
    assert vl_prompts == ["OCR:", "Table Recognition:"]
    assert any(r.cells == ["Basic", "50,000.00"] for r in rows)


def test_pp_doclayout_v3_service_drives_region_ocr_within_budget(monkeypatch):
    w, h = 1000, 1400
    img = Image.new("RGB", (w, h), "white")

    def detector_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "boxes": [
                    {"label": "doc_title", "coordinate": [50, 40, 900, 220]},
                    {"label": "table", "coordinate": [50, 260, 940, 1100]},
                    {"label": "footer", "coordinate": [50, 1150, 700, 1260]},
                ]
            },
        )

    def vl_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        prompt = body["messages"][0]["content"][1]["text"]
        if prompt == "OCR:":
            return httpx.Response(200, json={"choices": [{"message": {"content": "Net Pay Rs. 48,000.00"}, "finish_reason": "stop"}]})
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "<table><tr><th>Earnings</th><th>Amount</th></tr><tr><td>Basic</td><td>50,000.00</td></tr></table>"}, "finish_reason": "stop"}]},
        )

    monkeypatch.setattr(settings, "PAYSLIP_LAYOUT_BACKEND", "pp_doclayout_v3")
    monkeypatch.setattr(settings, "PAYSLIP_LAYOUT_REGION_OCR_ENABLED", True)
    monkeypatch.setattr(settings, "PAYSLIP_LAYOUT_DETECTOR_URL", "http://payslip-layout.local:8081")
    monkeypatch.setattr(settings, "PAYSLIP_PADDLE_VL_URL", "http://paddleocr-vl.local/v1")
    monkeypatch.setattr(payslip_layout_client, "_transport", httpx.MockTransport(detector_handler))
    monkeypatch.setattr(payslip_paddle_vl, "_transport", httpx.MockTransport(vl_handler))

    rows = payslip_paddle_vl.parse_page_image_sync(img, 1, page_width_pt=595.0, page_height_pt=842.0)
    assert any(r.cells == ["Basic", "50,000.00"] for r in rows)
    assert any(r.cells == ["Net Pay", "48,000.00"] for r in rows)
