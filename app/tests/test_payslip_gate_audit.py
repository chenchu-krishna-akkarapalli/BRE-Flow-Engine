"""Tests for the mandatory independent final arithmetic & period audit gate."""

import pytest

from app.services import payslip_gate


def test_audit_catches_april_scan_202_rupee_mismatch_and_forces_review():
    # Simulates an upstream candidate that reported reviewRequired=False despite
    # 112470 - 18147 = 94323 != 94525 (₹202 difference).
    spoofed = {
        "grossSalary": 112470.0,
        "netSalary": 94525.0,
        "reviewRequired": False,
        "reviewReasons": [],
        "extractionConfidence": 1.0,
        "payPeriod": {"period_type": "monthly", "month": "April", "year": 2026},
        "transparentBreakdown": {
            "totalDeductions": 18147.0,
            "amountSources": {"grossSalary": "printed", "netSalary": "printed", "totalDeductions": "printed"},
            "earningsBreakdown": [{"label": "Basic Pay", "amount": 112470.0}],
            "deductionsBreakdown": [{"label": "NPS & Tax", "amount": 18147.0}],
        },
    }
    audited = payslip_gate.audit_final_fields(spoofed)
    assert audited["reviewRequired"] is True
    assert "gross_minus_deductions_does_not_equal_net" in audited["reviewReasons"]
    assert audited["extractionConfidence"] < 1.0


def test_audit_catches_missing_deductions_and_period_without_losing_existing_reasons():
    fields = {
        "grossSalary": 50000.0,
        "netSalary": 48000.0,
        "reviewRequired": True,
        "reviewReasons": ["llm_ungrounded_deductions_item"],
        "payPeriod": None,
        "transparentBreakdown": {
            "totalDeductions": None,
            "earningsBreakdown": [{"label": "Basic", "amount": 50000.0}],
            "deductionsBreakdown": [],
        },
    }
    audited = payslip_gate.audit_final_fields(fields)
    assert audited["reviewRequired"] is True
    assert "llm_ungrounded_deductions_item" in audited["reviewReasons"]
    assert "total_deductions_missing" in audited["reviewReasons"]
    assert "period_missing" in audited["reviewReasons"]


def test_audit_passes_clean_reconciled_fields():
    clean = {
        "grossSalary": 74291.0,
        "netSalary": 71315.0,
        "reviewRequired": False,
        "reviewReasons": [],
        "extractionConfidence": 1.0,
        "payPeriod": {"period_type": "monthly", "month": "January", "year": 2026},
        "transparentBreakdown": {
            "totalDeductions": 2976.0,
            "amountSources": {"grossSalary": "rust_rule", "netSalary": "rust_rule", "totalDeductions": "rust_rule"},
            "earningsBreakdown": [
                {"label": "Basic", "amount": 9879.0},
                {"label": "HRA", "amount": 4940.0},
                {"label": "Other", "amount": 59472.0},
            ],
            "deductionsBreakdown": [{"label": "PF", "amount": 2032.0}, {"label": "PT", "amount": 200.0}, {"label": "GMC", "amount": 744.0}],
        },
    }
    audited = payslip_gate.audit_final_fields(clean)
    assert audited["reviewRequired"] is False
    assert audited["reviewReasons"] == []
    assert audited["extractionConfidence"] == 1.0


def test_audit_blocks_auto_accept_for_structural_review_reasons():
    for reason in sorted(payslip_gate.STRUCTURAL_BLOCKING_REASONS):
        payload = {
            "grossSalary": 50000.0,
            "netSalary": 48000.0,
            "reviewRequired": False,
            "reviewReasons": [reason],
            "extractionConfidence": 1.0,
            "payPeriod": {"period_type": "monthly", "month": "February", "year": 2026},
            "transparentBreakdown": {
                "totalDeductions": 2000.0,
                "amountSources": {"grossSalary": "printed", "netSalary": "printed", "totalDeductions": "printed"},
                "earningsBreakdown": [{"label": "Basic", "amount": 50000.0}],
                "deductionsBreakdown": [{"label": "PF", "amount": 2000.0}],
            },
        }
        audited = payslip_gate.audit_final_fields(payload)
        assert audited["reviewRequired"] is True
        assert reason in audited["reviewReasons"]
        assert audited["extractionConfidence"] < 1.0


def test_overlapping_salary_components_and_conflicting_region_totals():
    from app.services import payslip_paddle_vl
    from app.services.payslip_reader import Row
    from app.services.payslip_table_structure import deduplicate_tagged_rows

    tagged = [
        (Row(page=1, cells=["Basic Salary", "50,000.00"], xs=[40.0, 200.0], y0=200.0, y1=214.0), False),
        (Row(page=1, cells=["Basic Salary", "52,000.00"], xs=[40.0, 200.0], y0=220.0, y1=234.0), True),
    ]
    _, dedup_warnings = deduplicate_tagged_rows(tagged, overlap_band_pt=(120.0, 400.0))
    assert "overlapping_salary_components" in dedup_warnings

    html_conflict = """
    <table>
      <tr><td colspan="2">Earnings</td></tr>
      <tr><td>Basic</td><td>50,000.00</td></tr>
      <tr><td>Total Earnings</td><td>50,000.00</td></tr>
      <tr><td colspan="2">Earnings</td></tr>
      <tr><td>Basic</td><td>55,000.00</td></tr>
      <tr><td>Total Earnings</td><td>55,000.00</td></tr>
    </table>
    """
    structured = payslip_paddle_vl.parse_vl_output_structured(html_conflict, page=1)
    assert "conflicting_region_totals" in structured.warnings


@pytest.mark.asyncio
async def test_structural_warnings_propagate_from_vlm_through_service_and_debug_json(monkeypatch):
    import io
    import httpx
    from PIL import Image
    from app.core.config import settings
    from app.services import payslip_llm, payslip_paddle_vl, payslip_reader, payslip_service

    # Disable OCR retry so Tesseract fallback does not override the VLM structural warning under test.
    monkeypatch.setattr(payslip_reader, "ocr_available", lambda: False)
    monkeypatch.setattr(settings, "PAYSLIP_OCR_BACKEND", "paddle_vl")
    monkeypatch.setattr(settings, "PAYSLIP_PADDLE_VL_URL", "http://paddleocr-vl.local/v1")
    monkeypatch.setattr(settings, "PAYSLIP_LAYOUT_DEBUG_JSON", True)

    vl_html = "\n".join([
        "ACME INDIA PVT LTD",
        "Pay Slip for February 2026",
        "Emp Name: Aarav Mehta | PAN: ABCDE1234F",
        "<table>",
        "<tr><th>Earnings</th><th>Amount</th><th>Deductions</th><th>Amount</th></tr>",
        "<tr><td>Basic Salary</td><td>50,000.00</td><td>PF</td><td>2,000.00</td></tr>",
        "<tr><td>Total Earnings</td><td>50,000.00</td><td>Total Deductions</td><td>2,000.00</td></tr>",
        "</table>",
        "Net Pay: 48,000.00",
    ])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": vl_html}, "finish_reason": "length"}]},
        )

    async def fake_llm(*args, **kwargs):
        return {
            "employee": {"name": "Aarav Mehta", "pan": "ABCDE1234F", "uan": None, "bank_account": None},
            "employer": {"name": "ACME INDIA PVT LTD"},
            "pay_period": {"period_type": "monthly", "month": "February", "year": 2026},
            "earnings": [{"label": "Basic Salary", "amount": 50000.0}],
            "deductions": [{"label": "PF", "amount": 2000.0}],
            "summary": {"gross_salary": 50000.0, "total_deductions": 2000.0, "net_pay": 48000.0},
        }

    monkeypatch.setattr(payslip_paddle_vl, "_transport", httpx.MockTransport(handler))
    monkeypatch.setattr(payslip_llm, "_ask", fake_llm)

    img = Image.new("RGB", (600, 300), "white")
    buf = io.BytesIO()
    img.save(buf, format="PDF")
    fields, status, _ = await payslip_service.extract_payslip_report(buf.getvalue(), "application/pdf", "trunc_scan.pdf")
    assert status == "SUCCESS"
    assert fields["reviewRequired"] is True
    assert "truncated_table_recognition" in fields["reviewReasons"]
    assert "hierarchyDebug" in fields["transparentBreakdown"]
