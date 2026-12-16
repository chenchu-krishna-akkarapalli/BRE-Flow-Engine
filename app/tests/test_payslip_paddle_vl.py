"""Tests for PaddleOCR-VL-1.6 HTML/Markdown table parsing, pipeline wiring, and Tesseract fallback."""

import io
import json

import httpx
from PIL import Image, ImageDraw
import pytest

from app.core.config import settings
from app.services import payslip_llm, payslip_paddle_vl, payslip_reader, payslip_service


def _scanned_pdf_bytes(lines=("PAYSLIP FOR JANUARY 2026", "Net Pay 71315.00")) -> bytes:
    """Create a 1-page image-only PDF with < MIN_PAGE_CHARS text-layer chars."""
    img = Image.new("RGB", (600, 300), "white")
    draw = ImageDraw.Draw(img)
    y = 30
    for line in lines:
        draw.text((30, y), line, fill="black")
        y += 35
    buf = io.BytesIO()
    img.save(buf, format="PDF")
    return buf.getvalue()


def test_parse_vl_html_and_markdown_tables_preserves_columns():
    vl_output = """
    Aditya Birla Sun Life Insurance Company Limited
    Pay Slip for the month of January 2026
    Emp Name: Abhishek Rai | PAN: FPKPR0469Q
    <table>
      <tr><td colspan="5">Earnings</td><td colspan="2">Deductions</td></tr>
      <tr><td>Description</td><td>Rate</td><td>Monthly</td><td>Arrear</td><td>Total</td><td>Description</td><td>Amount</td></tr>
      <tr><td>BASIC SALARY</td><td>8750.00</td><td>8750.00</td><td>1129.00</td><td>9879.00</td><td>PF</td><td>2032.00</td></tr>
      <tr><td>REFERRAL ALLOWANCE</td><td></td><td>4000.00</td><td>0.00</td><td>4000.00</td><td>PROF. TAX</td><td>200.00</td></tr>
    </table>
    Net Pay: 71315.00
    """
    rows = payslip_paddle_vl.parse_vl_output_to_rows(vl_output, page=1)
    assert len(rows) >= 7
    header_row = next(r for r in rows if "Description" in r.cells and "Rate" in r.cells)
    referral_row = next(r for r in rows if r.cells[0] == "REFERRAL ALLOWANCE")
    basic_row = next(r for r in rows if r.cells[0] == "BASIC SALARY")
    # Blank Rate column on REFERRAL ALLOWANCE must NOT shift Total's x-coordinate!
    total_header_x = header_row.xs[header_row.cells.index("Total")]
    referral_total_idx = referral_row.cells.index("4000.00", 2)
    assert referral_row.xs[referral_total_idx] == total_header_x
    assert basic_row.xs[basic_row.cells.index("9879.00")] == total_header_x


def test_parse_vl_markdown_pipe_table():
    md = """
    | Description | Amount | YTD |
    | --- | --- | --- |
    | Basic Salary | 50,000.00 | 150,000.00 |
    | Gross Earnings | 50,000.00 | 150,000.00 |
    """
    rows = payslip_paddle_vl.parse_vl_output_to_rows(md, page=2)
    assert len(rows) == 3
    assert rows[0].page == 2
    assert rows[1].cells == ["Basic Salary", "50,000.00", "150,000.00"]


def test_parse_vl_otsl_tokens_preserves_side_by_side_and_net_pay():
    otsl = (
        "<fcel>PAYSLIP FOR THE MONTH OF FEBRUARY 2026<lcel><lcel><lcel><lcel><lcel><nl>"
        "<fcel>Earnings<lcel><fcel>Amount<fcel>YTD<fcel>Deductions<fcel>Amount<nl>"
        "<fcel>BASIC SALARY<lcel><fcel>64,584.00<fcel>654,174.00<fcel>PROVIDENT FUND<fcel>1,800.00<nl>"
        "<fcel>HOUSE RENT ALLOWANCE<lcel><fcel>32,292.00<fcel>327,087.00<fcel>INCOME TAX<fcel>9,135.00<nl>"
        "<fcel>Total Earnings<lcel><fcel>131,476.00<fcel>1,300,056.00<fcel>Total Deductions<fcel>10,935.00<nl>"
        "<fcel>Net Pay Rs. 120,541.00<lcel><lcel><lcel><lcel><lcel><nl>"
    )
    rows = payslip_paddle_vl.parse_vl_output_to_rows(otsl, page=1)
    head = next(r for r in rows if r.cells[0] == "Earnings")
    ded_head = next(r for r in rows if r.cells[0] == "Deductions")
    basic = next(r for r in rows if r.cells[0] == "BASIC SALARY")
    net = next(r for r in rows if r.cells[0] == "Net Pay")
    assert head.cells == ["Earnings", "Amount", "YTD"]
    assert ded_head.cells == ["Deductions", "Amount"]
    assert basic.xs[basic.cells.index("64,584.00")] == head.xs[head.cells.index("Amount")]
    assert net.cells == ["Net Pay", "120,541.00"]

    flat_rows = payslip_paddle_vl.parse_vl_output_to_rows(otsl, page=1, hierarchical=False)
    flat_head = next(r for r in flat_rows if r.cells[0] == "Earnings")
    assert flat_head.cells == ["Earnings", "Amount", "YTD", "Deductions", "Amount"]


@pytest.mark.asyncio
async def test_paddle_vl_end_to_end_solves_scanned_four_column_slip_without_llm(monkeypatch):
    vl_html = "\n".join([
        "Aditya Birla Sun Life Insurance Company Limited",
        "Pay Slip for the month of January 2026",
        "Emp Name : Abhishek Rai | PAN : FPKPR0469Q",
        "<table>",
        "<tr><td>Earnings</td><td></td><td></td><td></td><td></td><td>Deductions</td><td></td></tr>",
        "<tr><td>Description</td><td>Rate</td><td>Monthly</td><td>Arrear</td><td>Total</td><td>Description</td><td>Amount</td></tr>",
        "<tr><td>BASIC SALARY</td><td>8750.00</td><td>8750.00</td><td>1129.00</td><td>9879.00</td><td>PF</td><td>2032.00</td></tr>",
        "<tr><td>HOUSE RENT ALLOW</td><td>4375.00</td><td>4375.00</td><td>565.00</td><td>4940.00</td><td>PROF. TAX</td><td>200.00</td></tr>",
        "<tr><td>SPECIAL ALLOWANCE</td><td>9962.00</td><td>9962.00</td><td>1285.00</td><td>11247.00</td><td>GMC PREMIUM</td><td>744.00</td></tr>",
        "<tr><td>EDUCATION ALLOWANCE</td><td>200.00</td><td>200.00</td><td>26.00</td><td>226.00</td><td></td><td></td></tr>",
        "<tr><td>STATUTORY ADVANCE BONUS</td><td>1400.00</td><td>1400.00</td><td>181.00</td><td>1581.00</td><td></td><td></td></tr>",
        "<tr><td>REFERRAL ALLOWANCE</td><td></td><td>4000.00</td><td>0.00</td><td>4000.00</td><td></td><td></td></tr>",
        "<tr><td>OTHER ALLOWANCE</td><td></td><td>25000.00</td><td>0.00</td><td>25000.00</td><td></td><td></td></tr>",
        "<tr><td>INCENTIVE USM</td><td></td><td>17418.00</td><td>0.00</td><td>17418.00</td><td></td><td></td></tr>",
        "<tr><td>GROSS EARNINGS</td><td>24687.00</td><td>71105.00</td><td>3186.00</td><td>74291.00</td><td>GROSS DEDUCTIONS</td><td>2976.00</td></tr>",
        "</table>",
        "Net Pay : 71315.00 (SEVENTY ONE THOUSAND THREE HUNDRED FIFTEEN ONLY)",
        "Income Tax Worksheet for the Period April 2025 - March 2026",
        "Gross 377688.00",
    ])

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/chat/completions")
        body = json.loads(request.content)
        assert body["messages"][0]["content"][0]["type"] == "image_url"
        return httpx.Response(200, json={"choices": [{"message": {"content": vl_html}}]})

    async def fail_if_llm_called(*args, **kwargs):
        raise AssertionError("Ollama LLM should not be invoked when PaddleOCR-VL + Table Gate auto-accepts")

    monkeypatch.setattr(settings, "PAYSLIP_OCR_BACKEND", "paddle_vl")
    monkeypatch.setattr(settings, "PAYSLIP_PADDLE_VL_URL", "http://paddleocr-vl.local/v1")
    monkeypatch.setattr(payslip_paddle_vl, "_transport", httpx.MockTransport(handler))
    monkeypatch.setattr(payslip_llm, "_ask", fail_if_llm_called)

    pdf_bytes = _scanned_pdf_bytes()
    fields, status, _ = await payslip_service.extract_payslip_report(pdf_bytes, "application/pdf", "scan_ab.pdf")
    assert status == "SUCCESS"
    assert fields["textSource"] == "paddle_vl"
    assert fields["reviewRequired"] is False
    assert fields["grossSalary"] == 74291.0
    assert fields["netSalary"] == 71315.0


def test_paddle_vl_unavailable_falls_back_to_tesseract(monkeypatch):
    def failing_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="model warming up")

    monkeypatch.setattr(settings, "PAYSLIP_OCR_BACKEND", "paddle_vl")
    monkeypatch.setattr(settings, "PAYSLIP_PADDLE_VL_URL", "http://paddleocr-vl.local/v1")
    monkeypatch.setattr(payslip_paddle_vl, "_transport", httpx.MockTransport(failing_handler))

    if not payslip_reader.ocr_available():
        pytest.skip("Tesseract not installed on test runner")

    pdf_bytes = _scanned_pdf_bytes()
    res = payslip_reader.read_pdf(pdf_bytes)
    assert res.source == "ocr"
    assert res.ocr_fallback_reason is not None
    assert "503" in res.ocr_fallback_reason
    assert len(res.rows) >= 1


def test_banded_a4_scan_uses_dual_prompts_header_ocr_and_table_otsl(monkeypatch):
    # Render a full portrait page (w>=900, h>=1100) to verify two-band dispatch
    img = Image.new("RGB", (1000, 1400), "white")
    prompts_seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        txt_prompt = body["messages"][0]["content"][1]["text"]
        prompts_seen.append(txt_prompt)
        if txt_prompt == "OCR:":
            return httpx.Response(200, json={"choices": [{"message": {"content": "Pay Slip for January 2026\nEmp Name : Abhishek"}}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": "<fcel>Earnings<lcel><fcel>Amount<nl><fcel>Basic<lcel><fcel>50000.00<nl>"}}]})

    monkeypatch.setattr(settings, "PAYSLIP_PADDLE_VL_URL", "http://paddleocr-vl.local/v1")
    monkeypatch.setattr(payslip_paddle_vl, "_transport", httpx.MockTransport(handler))

    rows = payslip_paddle_vl.parse_page_image_sync(img, 1, page_width_pt=595.0)
    assert prompts_seen == ["OCR:", "Table Recognition:"]
    assert any("January 2026" in r.text() for r in rows)
    assert any(r.cells == ["Basic", "50000.00"] for r in rows)


def test_nested_html_table_preserves_parent_info_and_child_earnings():
    nested_html = """
    <table>
      <tr><td>Employee Name: Aarav Mehta</td><td>PAN: ABCDE1234F</td></tr>
      <tr><td colspan="2">
        <table>
          <tr><th>Earnings</th><th>Amount</th></tr>
          <tr><td>Basic Salary</td><td>50,000.00</td></tr>
          <tr><td>HRA</td><td>25,000.00</td></tr>
          <tr><td>Total Earnings</td><td>75,000.00</td></tr>
        </table>
      </td></tr>
      <tr><td>Net Pay</td><td>68,200.00</td></tr>
    </table>
    """
    structured = payslip_paddle_vl.parse_vl_output_structured(nested_html, page=1)
    assert len(structured.tables) == 1
    root = structured.tables[0]
    assert len(root.children) >= 1
    earnings = next(c for c in root.children if c.semantic_type == "earnings")
    assert any(r.cells[0].text == "Basic Salary" for r in earnings.rows)
    assert any("75,000.00" in [c.text for c in f.cells] for f in earnings.footers)

    rows = payslip_paddle_vl.parse_vl_output_to_rows(nested_html, page=1)
    assert any("Aarav Mehta" in r.text() for r in rows)
    assert any(r.cells == ["Basic Salary", "50,000.00"] for r in rows)
    net = next(r for r in rows if r.cells[0] == "Net Pay")
    assert net.cells == ["Net Pay", "68,200.00"]
    assert all(c == -1.0 for r in rows for c in r.confs)


def test_html_rowspan_colspan_caption_tfoot_and_br_subrows():
    complex_html = """
    <table>
      <caption>Earnings</caption>
      <thead>
        <tr><th rowspan="2">Component</th><th colspan="2">Monthly Breakup</th></tr>
        <tr><th>Fixed</th><th>Total</th></tr>
      </thead>
      <tfoot>
        <tr><td>Total Earnings</td><td>70,000.00</td><td>70,000.00</td></tr>
      </tfoot>
      <tbody>
        <tr><td>Basic<br>HRA</td><td>50,000.00<br>20,000.00</td><td>50,000.00<br>20,000.00</td></tr>
      </tbody>
    </table>
    """
    structured = payslip_paddle_vl.parse_vl_output_structured(complex_html, page=1)
    tbl = structured.tables[0]
    assert tbl.semantic_type == "earnings"
    assert [c.text for c in tbl.rows[0].cells[:3]] == ["Basic", "50,000.00", "50,000.00"]
    assert [c.text for c in tbl.rows[1].cells[:3]] == ["HRA", "20,000.00", "20,000.00"]
    assert tbl.footers[0].cells[0].text == "Total Earnings"


def test_narrow_crop_coordinates_stay_within_region_bounds():
    html_snippet = "<table><tr><th>Item</th><th>Amount</th></tr><tr><td>Basic</td><td>42000.00</td></tr></table>"
    rows = payslip_paddle_vl.parse_vl_output_to_rows(
        html_snippet,
        page=1,
        region_bbox_pt=(40.0, 200.0, 240.0, 500.0),
    )
    assert len(rows) == 2
    for r in rows:
        assert all(40.0 <= x <= 240.0 for x in r.xs)
        assert 200.0 <= r.y0 < r.y1 <= 500.0
        assert all(c == -1.0 for c in r.confs)


def test_overlapping_header_and_body_bands_deduplicate_and_prefer_table(monkeypatch):
    img = Image.new("RGB", (1000, 1400), "white")

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        prompt = body["messages"][0]["content"][1]["text"]
        if prompt == "OCR:":
            content = "\n".join([
                "ACME INDIA PVT LTD",
                "Payslip for Feb 2026",
                "Employee Name: Aarav Mehta",
                "Paid Days: 28",
            ])
            return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})
        table_html = """
        <table>
          <tr><td>Employee Name: Aarav Mehta</td><td>PAN: ABCDE1234F</td></tr>
          <tr><th>Earnings</th><th>Amount</th></tr>
          <tr><td>Basic Salary</td><td>60,000.00</td></tr>
          <tr><td>Total Earnings</td><td>60,000.00</td></tr>
        </table>
        """
        return httpx.Response(200, json={"choices": [{"message": {"content": table_html}, "finish_reason": "stop"}]})

    monkeypatch.setattr(settings, "PAYSLIP_PADDLE_VL_URL", "http://paddleocr-vl.local/v1")
    monkeypatch.setattr(payslip_paddle_vl, "_transport", httpx.MockTransport(handler))

    rows = payslip_paddle_vl.parse_page_image_sync(img, 1, page_width_pt=595.0)
    # "Paid Days: 28" is non-overlapping header; "Employee Name: Aarav Mehta" overlaps across header/body bands.
    aarav_rows = [r for r in rows if "Aarav Mehta" in r.text()]
    assert len(aarav_rows) == 1
    assert any(r.cells == ["Paid Days: 28"] for r in rows)


def test_truncated_response_sets_warning_and_flag(monkeypatch):
    img = Image.new("RGB", (600, 300), "white")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": "<table><tr><th>Earnings</th><th>Amount</th></tr><tr><td>Basic</td><td>50000.00</td>"},
                        "finish_reason": "length",
                    }
                ]
            },
        )

    monkeypatch.setattr(settings, "PAYSLIP_PADDLE_VL_URL", "http://paddleocr-vl.local/v1")
    monkeypatch.setattr(payslip_paddle_vl, "_transport", httpx.MockTransport(handler))

    res = payslip_paddle_vl.parse_vl_output_structured(
        "<table><tr><th>Earnings</th><th>Amount</th></tr><tr><td>Basic</td><td>50000.00</td>",
        page=1,
        truncated=True,
    )
    assert res.truncated is True
    assert "truncated_table_recognition" in res.warnings
    assert res.tables and res.tables[0].truncated is True

    rows = payslip_paddle_vl.parse_page_image_sync(img, 1)
    assert any(r.cells == ["Basic", "50000.00"] for r in rows)


def test_complex_multi_section_grid_builds_semantic_child_hierarchy():
    composite_html = """
    <table>
      <tr><td colspan="4">Employee Info</td></tr>
      <tr><td>Emp Code</td><td>E101</td><td>PAN</td><td>ABCDE1234F</td></tr>
      <tr><td colspan="4">Attendance Details</td></tr>
      <tr><td>Working Days</td><td>30</td><td>LOP Days</td><td>0</td></tr>
      <tr><td colspan="2">Earnings</td><td colspan="2">Deductions</td></tr>
      <tr><td>Description</td><td>Amount</td><td>Description</td><td>Amount</td></tr>
      <tr><td>Basic</td><td>50,000.00</td><td>PF</td><td>1,800.00</td></tr>
      <tr><td>Total Earnings</td><td>50,000.00</td><td>Total Deductions</td><td>1,800.00</td></tr>
      <tr><td colspan="2">Net Pay</td><td colspan="2">48,200.00</td></tr>
      <tr><td colspan="4">Employer Contribution</td></tr>
      <tr><td>Employer PF</td><td colspan="3">1,800.00</td></tr>
      <tr><td colspan="4">Income Tax Worksheet</td></tr>
      <tr><td>Annual Projection</td><td colspan="3">600,000.00</td></tr>
    </table>
    """
    structured = payslip_paddle_vl.parse_vl_output_structured(composite_html, page=1)
    assert len(structured.tables) == 1
    root = structured.tables[0]
    assert root.semantic_type == "main_payslip"
    child_types = [c.semantic_type for c in root.children]
    assert "employee_info" in child_types
    assert "attendance" in child_types
    assert "earnings" in child_types
    assert "deductions" in child_types
    assert "net_pay_summary" in child_types
    assert "employer_contributions" in child_types
    assert "tax_worksheet" in child_types

    projected = payslip_paddle_vl.parse_vl_output_to_rows(composite_html, page=1)
    net_idx = next(i for i, r in enumerate(projected) if r.cells[0] == "Net Pay")
    tax_idx = next(i for i, r in enumerate(projected) if "Annual Projection" in r.text())
    assert net_idx < tax_idx


def test_side_by_side_snaps_to_repeating_description_cols_when_colspan_shifts():
    # Simulates Jindal Stainless / VLM output where Earnings got colspan=4 (Deductions at col 4)
    # even though Row 1's second Description header starts at col 5 (Total sits at col 4).
    shifted_html = """
    <table>
      <tr><td colspan="4">Earnings</td><td colspan="3">Deductions</td></tr>
      <tr><td>Description</td><td>Rate</td><td>Monthly</td><td>Arrear</td><td>Total</td><td>Description</td><td>Amount</td></tr>
      <tr><td>Basic</td><td>40020.00</td><td>24528.00</td><td>0.00</td><td>24528.00</td><td>INCOME TAX</td><td>2490.00</td></tr>
      <tr><td>GROSS EARNINGS</td><td>93615.00</td><td>66381.00</td><td>0.00</td><td>66381.00</td><td>GROSS DEDUCTIONS</td><td>66381.00</td></tr>
    </table>
    """
    structured = payslip_paddle_vl.parse_vl_output_structured(shifted_html, page=1)
    root = structured.tables[0]
    earn = next(c for c in root.children if c.semantic_type == "earnings")
    ded = next(c for c in root.children if c.semantic_type == "deductions")
    assert [c.text for c in earn.headers[1].cells if not c.is_empty] == ["Description", "Rate", "Monthly", "Arrear", "Total"]
    assert [c.text for c in ded.headers[1].cells if not c.is_empty] == ["Description", "Amount"]
    assert any(f.cells[-1].text == "66381.00" for f in ded.footers)
