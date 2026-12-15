"""Tests for 3-payslip aggregation, cross-slip validation, and batch API."""

import io
import json
from pathlib import Path

import pypdfium2 as pdfium
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import payslip_aggregator, payslip_llm

client = TestClient(app)
SAMPLES = Path(__file__).resolve().parents[2] / "cibil-pdf-scrapper" / "payslip-test"


def _slip(
    filename: str,
    month: str,
    year: int,
    gross: float,
    net: float,
    *,
    file_hash: str,
    pan: str = "ABCDE1234F",
    name: str = "Ravi Kumar",
    employer: str = "ACME LTD",
    review_required: bool = False,
    reasons=None,
):
    return {
        "filename": filename,
        "extraction_status": "SUCCESS",
        "message": "Payslip report parsed successfully.",
        "extracted": {
            "grossSalary": gross,
            "netSalary": net,
            "employerName": employer,
            "applicantName": name,
            "panNumber": pan,
            "salaryPaymentMethod": "Bank Account",
            "reviewRequired": review_required,
            "reviewReasons": reasons or [],
            "extractionSource": "deterministic",
            "textSource": "pdf_text",
            "extractionConfidence": 1.0,
            "payPeriod": {"period_type": "monthly", "month": month, "year": year},
            "fileHash": file_hash,
            "transparentBreakdown": {
                "monthlyNetSalary": net,
                "totalDeductions": round(gross - net, 2),
                "employeeMetadata": {"employerName": employer, "applicantName": name, "panNumber": pan},
            },
        },
    }


def test_aggregator_computes_exact_three_month_averages():
    slips = [
        _slip("mar.pdf", "March", 2026, 52000.0, 48000.0, file_hash="h3"),
        _slip("jan.pdf", "January", 2026, 50000.0, 46000.0, file_hash="h1"),
        _slip("feb.pdf", "February", 2026, 51000.0, 47000.0, file_hash="h2"),
    ]
    res = payslip_aggregator.aggregate_payslips(slips)
    assert res["reviewRequired"] is False
    assert res["reviewReasons"] == []
    assert res["slipCount"] == 3
    assert res["averageGrossSalary"] == 51000.0
    assert res["averageNetSalary"] == 47000.0
    assert res["annualGrossProjection"] == 612000.0
    assert (res["minGrossSalary"], res["maxGrossSalary"]) == (50000.0, 52000.0)
    assert [m["payPeriod"] for m in res["monthBreakdown"]] == ["January 2026", "February 2026", "March 2026"]


def test_aggregator_flags_duplicate_document_and_period():
    slips = [
        _slip("jan1.pdf", "January", 2026, 50000.0, 46000.0, file_hash="same"),
        _slip("jan2.pdf", "January", 2026, 50000.0, 46000.0, file_hash="same"),
        _slip("feb.pdf", "February", 2026, 50000.0, 46000.0, file_hash="h2"),
    ]
    res = payslip_aggregator.aggregate_payslips(slips)
    assert res["reviewRequired"] is True
    assert "duplicate_document" in res["reviewReasons"]
    assert "duplicate_pay_period" in res["reviewReasons"]


def test_aggregator_flags_identity_employer_variance_and_short_count():
    slips = [
        _slip("jan.pdf", "January", 2026, 40000.0, 36000.0, file_hash="h1", pan="ABCDE1234F", employer="ACME LTD"),
        _slip("feb.pdf", "February", 2026, 70000.0, 62000.0, file_hash="h2", pan="ZZZZZ9999Z", employer="BETA CORP"),
    ]
    res = payslip_aggregator.aggregate_payslips(slips)
    assert res["reviewRequired"] is True
    for expected in ("insufficient_payslips", "employee_mismatch", "employer_changed", "high_salary_variance"):
        assert expected in res["reviewReasons"]


def test_batch_endpoint_rejects_invalid_counts_and_types():
    resp_many = client.post(
        "/api/v1/onboarding/documents/payslip/extract-batch",
        files=[("files", (f"p{i}.pdf", b"%PDF-1.4...", "application/pdf")) for i in range(4)],
        headers={"X-Tenant-ID": "tenant_alpha"},
    )
    assert resp_many.status_code == 422

    resp_txt = client.post(
        "/api/v1/onboarding/documents/payslip/extract-batch",
        files=[("files", ("note.txt", b"hello", "text/plain"))],
        headers={"X-Tenant-ID": "tenant_alpha"},
    )
    assert resp_txt.status_code == 422


@pytest.mark.skipif(not (SAMPLES / "Pay Slip_Z33287_May-26.pdf").exists(), reason="sample corpus not present")
def test_batch_endpoint_averages_three_real_payslips_without_llm(monkeypatch):
    async def fail_if_called(*args, **kwargs):
        raise AssertionError("LLM should not be invoked for deterministic Zomato payslips")

    monkeypatch.setattr(payslip_llm, "_ask", fail_if_called)

    names = ["Pay Slip_Z33287_Feb-26.pdf", "Pay Slip_Z33287_Mar-26.pdf", "Pay Slip_Z33287_May-26.pdf"]
    upload_files = [("files", (n, (SAMPLES / n).read_bytes(), "application/pdf")) for n in names]
    resp = client.post(
        "/api/v1/onboarding/documents/payslip/extract-batch",
        files=upload_files,
        headers={"X-Tenant-ID": "tenant_alpha"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["slipCount"] == 3
    assert body["reviewRequired"] is False
    # (131476 + 127367 + 127367) / 3 = 128736.67 ; (120541 + 117074 + 117072) / 3 = 118229.0
    assert body["averageGrossSalary"] == 128736.67
    assert body["averageNetSalary"] == 118229.0
    assert [m["payPeriod"] for m in body["monthBreakdown"]] == ["February 2026", "March 2026", "May 2026"]


@pytest.mark.skipif(not (SAMPLES / "Pay Slip_Z33287_May-26.pdf").exists(), reason="sample corpus not present")
def test_batch_stream_endpoint_emits_live_events(monkeypatch):
    async def fail_if_called(*args, **kwargs):
        raise AssertionError("LLM should not be invoked for deterministic Zomato payslips")

    monkeypatch.setattr(payslip_llm, "_ask", fail_if_called)

    names = ["Pay Slip_Z33287_Feb-26.pdf", "Pay Slip_Z33287_Mar-26.pdf", "Pay Slip_Z33287_May-26.pdf"]
    upload_files = [("files", (n, (SAMPLES / n).read_bytes(), "application/pdf")) for n in names]
    with client.stream(
        "POST",
        "/api/v1/onboarding/documents/payslip/extract-batch/stream",
        files=upload_files,
        headers={"X-Tenant-ID": "tenant_alpha"},
    ) as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        events = []
        for line in resp.iter_lines():
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))

    step_keys = {e["stepKey"] for e in events if e.get("type") == "step"}
    assert {"validate_pdf", "firewall", "rust_engine", "aggregator"}.issubset(step_keys)
    results = [e for e in events if e.get("type") == "result"]
    assert len(results) == 1
    payload = results[0]["payload"]
    assert payload["slipCount"] == 3
    assert payload["averageGrossSalary"] == 128736.67
    assert payload["averageNetSalary"] == 118229.0
