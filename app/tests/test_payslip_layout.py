"""Unit & integration tests for OpenCV physical child table detection and Phase 2 region budgets."""

import json

import httpx
from PIL import Image, ImageDraw

from app.core.config import settings
from app.services import payslip_layout, payslip_paddle_vl, payslip_reader


def _make_bordered_payslip_image(width: int = 1200, height: int = 1600) -> Image.Image:
    """Create a synthetic scanned payslip image with an outer nested table, stacked bands, and side-by-side split."""
    img = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(img)

    # Top borderless header metadata above the main table
    draw.text((80, 45), "ACME TECHNOLOGIES INDIA PVT LTD", fill="black")
    draw.text((80, 85), "Payslip for February 2026   PAN: ABCDE1234F", fill="black")

    # Outer bordered table spanning ~70% of page height (y=180..1300)
    ox0, oy0, ox1, oy1 = 60, 180, width - 60, 1300
    draw.rectangle((ox0, oy0, ox1, oy1), outline="black", width=3)

    # Stacked full-width horizontal band separators
    # Band 1 (Employee Info): y=180..360
    draw.line((ox0, 360, ox1, 360), fill="black", width=3)
    draw.text((90, 220), "Emp Name: Aarav Mehta", fill="black")
    draw.text((640, 220), "Paid Days: 28", fill="black")

    # Band 2 (Primary Salary Table with Earnings | Deductions vertical split): y=360..1080
    draw.line((ox0, 1080, ox1, 1080), fill="black", width=3)
    split_x = width // 2
    draw.line((split_x, 360, split_x, 1080), fill="black", width=3)
    # Additional vertical column lines inside Earnings & Deductions
    draw.line((split_x - 160, 360, split_x - 160, 1080), fill="black", width=2)
    draw.line((ox1 - 180, 360, ox1 - 180, 1080), fill="black", width=2)
    # Sub-header separator inside salary table
    draw.line((ox0, 440, ox1, 440), fill="black", width=2)
    draw.text((90, 390), "Earnings", fill="black")
    draw.text((split_x - 140, 390), "Amount", fill="black")
    draw.text((split_x + 30, 390), "Deductions", fill="black")
    draw.text((ox1 - 150, 390), "Amount", fill="black")
    draw.text((90, 500), "Basic Salary", fill="black")
    draw.text((split_x - 140, 500), "50000.00", fill="black")
    draw.text((split_x + 30, 500), "PF", fill="black")
    draw.text((ox1 - 150, 500), "1800.00", fill="black")

    # Band 3 (Net Pay Summary inside outer box): y=1080..1200
    draw.line((ox0, 1200, ox1, 1200), fill="black", width=3)
    draw.text((90, 1125), "Net Pay: 48200.00", fill="black")

    # Band 4 (Trailing Tax Worksheet snippet): y=1200..1300
    draw.text((90, 1240), "Income Tax Worksheet Projection: 600000.00", fill="black")
    return img


def test_extract_grid_lines_and_table_cells_from_bordered_scan():
    img = _make_bordered_payslip_image()
    grid = payslip_layout.extract_grid_lines(img)
    assert len(grid.h_segments) >= 4
    assert len(grid.v_segments) >= 3
    cells = payslip_layout.detect_table_cells(grid.h_mask, grid.v_mask, (60, 360, 1140, 1080))
    assert len(cells) >= 4


def test_map_region_coordinates_converts_local_px_to_page_px_and_pt():
    page_px, page_pt = payslip_layout.map_region_coordinates(
        (20, 40, 220, 140),
        (100, 300, 900, 1100),
        scale=2.0,
    )
    assert page_px == (120, 340, 320, 440)
    assert page_pt == (60.0, 170.0, 160.0, 220.0)


def test_detect_layout_regions_splits_nested_table_into_earnings_and_deductions_within_budget():
    img = _make_bordered_payslip_image()
    regions = payslip_layout.detect_layout_regions(img, scale=2.0, max_regions=4, max_depth=3)
    assert 2 <= len(regions) <= 4
    roles = [r.role for r in regions]
    assert "earnings_child" in roles
    assert "deductions_child" in roles

    earn = next(r for r in regions if r.role == "earnings_child")
    ded = next(r for r in regions if r.role == "deductions_child")
    assert earn.bbox_px[2] <= ded.bbox_px[0] + 20
    assert earn.prompt == "Table Recognition:"
    assert ded.prompt == "Table Recognition:"
    assert all(earn.bbox_pt[0] <= x <= earn.bbox_pt[2] for x in earn.col_edges_pt)


def test_detect_section_boundaries_finds_horizontal_rule_whitespace_valley():
    # Borderless horizontal-ruled slip with central whitespace valley separating Earnings & Deductions
    w, h = 1000, 900
    img = Image.new("RGB", (w, h), "white")
    draw = ImageDraw.Draw(img)
    draw.line((40, 80, 960, 80), fill="black", width=3)
    draw.line((40, 140, 960, 140), fill="black", width=2)
    draw.line((40, 680, 960, 680), fill="black", width=3)
    for y in range(180, 620, 50):
        draw.rectangle((60, y, 360, y + 20), fill="black")
        draw.rectangle((580, y, 910, y + 20), fill="black")
    grid = payslip_layout.extract_grid_lines(img)
    bounds = payslip_layout.detect_section_boundaries(grid, (40, 80, 960, 680))
    assert bounds.has_vertical_split is True
    assert bounds.vertical_split_x is not None
    assert 380 <= bounds.vertical_split_x <= 580


def test_detect_page_columns_accepts_region_bbox_px():
    img = _make_bordered_payslip_image()
    w_pt, col_edges = payslip_reader.detect_page_columns(img, 2.0, region_bbox_px=(60, 360, 600, 1080))
    assert w_pt == 270.0
    assert len(col_edges) >= 1
    assert all(30.0 <= x <= 300.0 for x in col_edges)


def test_region_ocr_enabled_queries_child_crops_within_budget(monkeypatch):
    img = _make_bordered_payslip_image()
    calls_seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        prompt = body["messages"][0]["content"][1]["text"]
        calls_seen.append(prompt)
        if prompt == "OCR:":
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "Emp Name: Aarav Mehta\nNet Pay Rs. 48,200.00"}, "finish_reason": "stop"}]},
            )
        if len([p for p in calls_seen if p == "Table Recognition:"]) == 1:
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "<table><tr><th>Earnings</th><th>Amount</th></tr><tr><td>Basic Salary</td><td>50,000.00</td></tr><tr><td>Total Earnings</td><td>50,000.00</td></tr></table>"}, "finish_reason": "stop"}]},
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "<table><tr><th>Deductions</th><th>Amount</th></tr><tr><td>PF</td><td>1,800.00</td></tr><tr><td>Total Deductions</td><td>1,800.00</td></tr></table>"}, "finish_reason": "stop"}]},
        )

    monkeypatch.setattr(settings, "PAYSLIP_PADDLE_VL_URL", "http://paddleocr-vl.local/v1")
    monkeypatch.setattr(settings, "PAYSLIP_LAYOUT_REGION_OCR_ENABLED", True)
    monkeypatch.setattr(settings, "PAYSLIP_LAYOUT_MAX_REGIONS_PER_PAGE", 4)
    monkeypatch.setattr(payslip_paddle_vl, "_transport", httpx.MockTransport(handler))

    rows = payslip_paddle_vl.parse_page_image_sync(img, 1, page_width_pt=600.0, page_height_pt=800.0, scale=2.0)
    assert 2 <= len(calls_seen) <= 4
    assert any(r.cells == ["Basic Salary", "50,000.00"] for r in rows)
    assert any(r.cells == ["PF", "1,800.00"] for r in rows)
    assert all(0.0 <= x <= 600.0 for r in rows for x in r.xs)


def test_truncated_body_crop_triggers_targeted_child_region_recovery(monkeypatch):
    img = _make_bordered_payslip_image()
    calls_seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        prompt = body["messages"][0]["content"][1]["text"]
        calls_seen.append(prompt)
        idx = len(calls_seen)
        if idx == 1:
            return httpx.Response(200, json={"choices": [{"message": {"content": "Emp Name: Aarav Mehta"}, "finish_reason": "stop"}]})
        if idx == 2:
            # Simulated length-truncated full-body Table Recognition missing Deductions
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "<table><tr><th>Earnings</th><th>Amount</th></tr><tr><td>Basic</td><td>50,000.00</td>"}, "finish_reason": "length"}]},
            )
        # Child-region recovery calls fill in untruncated Deductions within remaining budget
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "<table><tr><th>Deductions</th><th>Amount</th></tr><tr><td>PF</td><td>1,800.00</td></tr></table>"}, "finish_reason": "stop"}]},
        )

    monkeypatch.setattr(settings, "PAYSLIP_PADDLE_VL_URL", "http://paddleocr-vl.local/v1")
    monkeypatch.setattr(settings, "PAYSLIP_LAYOUT_REGION_OCR_ENABLED", False)
    monkeypatch.setattr(settings, "PAYSLIP_LAYOUT_MAX_REGIONS_PER_PAGE", 4)
    monkeypatch.setattr(payslip_paddle_vl, "_transport", httpx.MockTransport(handler))

    rows = payslip_paddle_vl.parse_page_image_sync(img, 1, page_width_pt=600.0, page_height_pt=800.0, scale=2.0)
    assert 3 <= len(calls_seen) <= 4
    assert any(r.cells == ["PF", "1,800.00"] for r in rows)
