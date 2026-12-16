"""Tests for deterministic spatial/alias extraction and hybrid LLM fallback."""

import io
from pathlib import Path

import pypdfium2 as pdfium
import pytest

from app.services import payslip_deterministic, payslip_llm, payslip_reader, payslip_service
from app.services.payslip_reader import Row

SAMPLES = Path(__file__).resolve().parents[2] / "cibil-pdf-scrapper" / "payslip-test"


def _blank_pdf() -> bytes:
    doc = pdfium.PdfDocument.new()
    doc.new_page(595, 842)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


MINIMAL_PDF = _blank_pdf()

SECTIONED_ROWS = [
    Row(1, ["ACME TECHNOLOGIES PVT LTD"]),
    Row(1, ["PAYSLIP FOR THE MONTH OF APRIL 2026"]),
    Row(1, ["Emp Name", "Ravi Kumar", "PAN", "ABCDE1234F"]),
    Row(1, ["Bank A/c No", "123456789012", "UAN", "100200300400"]),
    Row(1, ["Earnings", "Amount", "YTD"]),
    Row(1, ["Basic Salary", "40,000.00", "40,000.00"]),
    Row(1, ["HRA", "20,000.00", "20,000.00"]),
    Row(1, ["Total Earnings", "60,000.00", "60,000.00"]),
    Row(1, ["Deductions", "Amount", "YTD"]),
    Row(1, ["Provident Fund", "1,800.00", "1,800.00"]),
    Row(1, ["Professional Tax", "200.00", "200.00"]),
    Row(1, ["Total Deductions", "2,000.00", "2,000.00"]),
    Row(1, ["Net Pay", "Rs. 58,000.00"]),
]


def test_deterministic_extracts_sectioned_slip_ignoring_ytd():
    result = payslip_deterministic.extract(SECTIONED_ROWS)
    assert result.status == "auto_accept"
    assert result.reasons == []
    assert result.statement["period"] == {"period_type": "monthly", "month": "April", "year": 2026}
    assert result.statement["summary"]["gross_salary"]["value"] == 60000.0
    assert result.statement["summary"]["total_deductions"]["value"] == 2000.0
    assert result.statement["summary"]["net_pay"]["value"] == 58000.0
    assert result.identity["employee_name"] == "Ravi Kumar"
    assert result.identity["pan"] == "ABCDE1234F"
    assert result.identity["uan"] == "100200300400"
    assert result.identity["bank_account"] == "123456789012"


def test_deterministic_ignores_employer_contributions():
    rows = SECTIONED_ROWS[:11] + [
        Row(1, ["Employer PF Contribution", "1,800.00", "1,800.00"]),
        *SECTIONED_ROWS[11:],
    ]
    result = payslip_deterministic.extract(rows)
    assert result.status == "auto_accept"
    assert len(result.statement["deductions"]["items"]) == 2


@pytest.mark.asyncio
async def test_hybrid_skips_llm_when_deterministic_auto_accepts(monkeypatch):
    monkeypatch.setattr(
        payslip_reader,
        "read_pdf",
        lambda data: payslip_reader.PdfText(SECTIONED_ROWS, 1, "pdf_text", []),
    )

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("LLM should not be called when deterministic extraction auto-accepts")

    monkeypatch.setattr(payslip_llm, "_ask", fail_if_called)

    fields, status, _ = await payslip_service.extract_payslip_report(MINIMAL_PDF, "application/pdf", "april.pdf")
    assert status == "SUCCESS"
    assert fields["reviewRequired"] is False
    assert fields["extractionSource"] == "deterministic"
    assert (fields["grossSalary"], fields["netSalary"]) == (60000.0, 58000.0)
    assert fields["payPeriod"] == {"period_type": "monthly", "month": "April", "year": 2026}


@pytest.mark.asyncio
async def test_hybrid_falls_back_to_llm_when_deterministic_fails_gate(monkeypatch):
    broken_rows = [r for r in SECTIONED_ROWS if "HRA" not in r.text()]
    monkeypatch.setattr(
        payslip_reader,
        "read_pdf",
        lambda data: payslip_reader.PdfText(broken_rows, 1, "pdf_text", []),
    )

    called = {"count": 0}

    async def fake_ask(prompt, doc_id, repair, timeout_s):
        called["count"] += 1
        return {
            "month": "April", "year": 2026,
            "employee_name": "Ravi Kumar", "employer_name": "ACME TECHNOLOGIES PVT LTD",
            "pan": "ABCDE1234F", "uan": "100200300400", "bank_account": "123456789012",
            "earnings": [{"label": "Basic Salary", "value": 40000}],
            "deductions": [{"label": "Provident Fund", "value": 1800}, {"label": "Professional Tax", "value": 200}],
            "gross_salary": 60000, "total_deductions": 2000, "net_pay": 58000,
        }

    monkeypatch.setattr(payslip_llm, "_ask", fake_ask)

    fields, status, _ = await payslip_service.extract_payslip_report(MINIMAL_PDF, "application/pdf", "april.pdf")
    assert called["count"] >= 1
    assert status == "SUCCESS"
    assert fields["extractionSource"] == "local_model"
    assert fields["reviewRequired"] is True


@pytest.mark.skipif(not (SAMPLES / "Pay Slip_Z33287_May-26.pdf").exists(), reason="sample corpus not present")
@pytest.mark.asyncio
async def test_real_digital_corpus_slips_resolve_deterministically_without_llm(monkeypatch):
    async def fail_if_called(*args, **kwargs):
        raise AssertionError("LLM should not be called for clean digital Zomato payslips")

    monkeypatch.setattr(payslip_llm, "_ask", fail_if_called)

    for fname, expected_gross, expected_net in [
        ("Pay Slip_Z33287_Feb-26.pdf", 131476.0, 120541.0),
        ("Pay Slip_Z33287_Mar-26.pdf", 127367.0, 117074.0),
        ("Pay Slip_Z33287_May-26.pdf", 127367.0, 117072.0),
    ]:
        pdf_bytes = (SAMPLES / fname).read_bytes()
        fields, status, _ = await payslip_service.extract_payslip_report(pdf_bytes, "application/pdf", fname)
        assert status == "SUCCESS"
        assert fields["extractionSource"] in ("rust_engine", "deterministic")
        assert fields["reviewRequired"] is False
        assert fields["grossSalary"] == expected_gross
        assert fields["netSalary"] == expected_net


SAMPLES_001 = Path(__file__).resolve().parents[2] / "cibil-pdf-scrapper" / "payslip-001"


@pytest.mark.skipif(not (SAMPLES_001 / "2.pdf").exists(), reason="payslip-001 corpus not present")
@pytest.mark.asyncio
async def test_rust_engine_solves_complex_tables_without_llm(monkeypatch):
    async def fail_if_called(*args, **kwargs):
        raise AssertionError("LLM should not be called when Rust engine auto-accepts")

    monkeypatch.setattr(payslip_llm, "_ask", fail_if_called)

    for fname, expected_gross, expected_net in [
        ("2.pdf", 67207.0, 65207.0),
        ("EmployeeSalarySlip JAN. 2026 (3).pdf", 30768.0, 30768.0),
        ("Payslip April 2026(2) (1).pdf", 187767.0, 184913.0),
        ("Aanchal Jaggi-Payslip - Jun-2026.pdf", 51800.0, 50000.0),
    ]:
        fields, status, _ = await payslip_service.extract_payslip_report(
            (SAMPLES_001 / fname).read_bytes(), "application/pdf", fname
        )
        assert status == "SUCCESS"
        assert fields["extractionSource"] == "rust_engine"
        assert fields["reviewRequired"] is False
        assert (fields["grossSalary"], fields["netSalary"]) == (expected_gross, expected_net)


@pytest.mark.asyncio
async def test_four_column_rate_monthly_arrear_total_and_tax_worksheet_cutoff():
    from app.services import payslip_rust

    rows = [
        Row(1, ("Aditya Birla Sun Life Insurance Company Limited",), (40.0,)),
        Row(1, ("Pay Slip for the month of January 2026",), (40.0,)),
        Row(1, ("Emp Name", "Abhishek Rai", "PAN", "FPKPR0469Q"), (40.0, 120.0, 300.0, 380.0)),
        Row(1, ("Earnings",), (40.0,)),
        Row(1, ("Description", "Rate", "Monthly", "Arrear", "Total"), (40.0, 200.0, 270.0, 340.0, 410.0)),
        Row(1, ("BASIC SALARY", "8750.00", "8750.00", "1129.00", "9879.00"), (40.0, 200.0, 270.0, 340.0, 410.0)),
        Row(1, ("HOUSE RENT ALLOW", "4375.00", "4375.00", "565.00", "4940.00"), (40.0, 200.0, 270.0, 340.0, 410.0)),
        Row(1, ("SPECIAL ALLOWANCE", "9962.00", "9962.00", "1285.00", "11247.00"), (40.0, 200.0, 270.0, 340.0, 410.0)),
        Row(1, ("EDUCATION ALLOWANCE", "200.00", "200.00", "26.00", "226.00"), (40.0, 200.0, 270.0, 340.0, 410.0)),
        Row(1, ("STATUTORY ADVANCE BONUS", "1400.00", "1400.00", "181.00", "1581.00"), (40.0, 200.0, 270.0, 340.0, 410.0)),
        Row(1, ("REFERRAL ALLOWANCE", "4000.00", "0.00", "4000.00"), (40.0, 270.0, 340.0, 410.0)),
        Row(1, ("OTHER ALLOWANCE", "25000.00", "0.00", "25000.00"), (40.0, 270.0, 340.0, 410.0)),
        Row(1, ("INCENTIVE USM", "17418.00", "0.00", "17418.00"), (40.0, 270.0, 340.0, 410.0)),
        Row(1, ("GROSS EARNINGS", "24687.00", "71105.00", "3186.00", "74291.00"), (40.0, 200.0, 270.0, 340.0, 410.0)),
        Row(1, ("Deductions",), (40.0,)),
        Row(1, ("Description", "Amount"), (40.0, 410.0)),
        Row(1, ("PF", "2032.00"), (40.0, 410.0)),
        Row(1, ("PROF. TAX", "200.00"), (40.0, 410.0)),
        Row(1, ("GMC PREMIUM", "744.00"), (40.0, 410.0)),
        Row(1, ("GROSS DEDUCTIONS", "2976.00"), (40.0, 410.0)),
        Row(1, ("Net Pay", "71315.00"), (40.0, 200.0)),
        Row(1, ("Income Tax Worksheet for the Period April 2025 - March 2026",), (40.0,)),
        Row(1, ("BASIC SALARY", "105000.00", "0.00", "105000.00"), (40.0, 200.0, 270.0, 340.0)),
        Row(1, ("Gross", "377688.00", "0.00", "377688.00"), (40.0, 200.0, 270.0, 340.0)),
        Row(1, ("80CCD2", "2100.00"), (40.0, 410.0)),
    ]

    det = payslip_deterministic.extract(rows)
    assert det.status == "auto_accept"
    assert det.statement["summary"]["gross_salary"]["value"] == 74291.0
    assert det.statement["summary"]["total_deductions"]["value"] == 2976.0
    assert det.statement["summary"]["net_pay"]["value"] == 71315.0

    from app.services import payslip_rust
    rust_out = await payslip_rust.run_rows(rows)
    assert rust_out is not None
    assert rust_out["status"] == "SUCCESS"
    assert rust_out["metadata"]["extraction_status"] == "auto_accept"
    stmt = rust_out["statements"][0]
    assert stmt["summary"]["gross_salary"]["value"] == 74291.0
    assert stmt["summary"]["total_deductions"]["value"] == 2976.0
    assert stmt["summary"]["net_pay"]["value"] == 71315.0


def test_salary_period_ignores_doj_dob_and_increment_dates():
    rows_feb = [
        Row(1, ("INDIAN RAILWAYS",), (40.0,)),
        Row(1, ("DOB", "15-03-1990", "DOJ", "12-03-2015"), (40.0, 120.0, 260.0, 340.0)),
        Row(1, ("Next Inc Date", "01-07-2026", "W.E.F.", "01-03-2024"), (40.0, 120.0, 260.0, 340.0)),
        Row(1, ("Pay Slip for the month of February 2026",), (40.0,)),
    ]
    assert payslip_deterministic.extract_salary_period(rows_feb) == ("February", 2026)

    rows_apr = [
        Row(1, ("INDIAN RAILWAYS",), (40.0,)),
        Row(1, ("Appointment Date: 10-03-2018", "Increment: 01-03-2024"), (40.0, 250.0)),
        Row(1, ("Pay Month", "04/2026"), (40.0, 200.0)),
    ]
    assert payslip_deterministic.extract_salary_period(rows_apr) == ("April", 2026)

    rows_only_doj = [
        Row(1, ("Date of Joining", "12-03-2015"), (40.0, 200.0)),
        Row(1, ("Basic Pay", "50000.00"), (40.0, 200.0)),
    ]
    assert payslip_deterministic.extract_salary_period(rows_only_doj) == (None, None)


@pytest.mark.asyncio
async def test_reference_amount_split_net_pay_and_pipe_month_year():
    rows = [
        Row(1, ("Singhal Associates",), (71.0,)),
        Row(1, ("Payslip for the month of Jul", "2024"), (81.0, 210.0)),
        Row(1, ("Employee Name", "HRITIK CHUGH"), (74.0, 346.0)),
        Row(1, ("Earnings", "Reference Amount", "Amount", "Arrear Amount"), (74.0, 206.0, 318.0, 431.0)),
        Row(1, ("Basic", "35,000.00", "35,000.00", "0"), (74.0, 206.0, 318.0, 431.0)),
        Row(1, ("H.R.A", "15,000.00", "15,000.00", "0"), (74.0, 206.0, 318.0, 431.0)),
        Row(1, ("Gross Earnings", "50,000.00"), (74.0, 318.0)),
        Row(1, ("Deductions", "Amount"), (74.0, 206.0)),
        Row(1, ("LOP", "0"), (74.0, 206.0)),
        Row(2, ("Net", "Pay", "50,000.00"), (74.0, 98.0, 206.0)),
    ]

    det = payslip_deterministic.extract(rows)
    assert det.statement["period"] == {"period_type": "monthly", "month": "July", "year": 2024}
    assert det.statement["summary"]["gross_salary"]["value"] == 50000.0
    assert det.statement["summary"]["net_pay"]["value"] == 50000.0
    assert det.reasons == ["total_deductions_missing"]

    from app.services import payslip_rust
    rust_rows = [*rows[:-1], Row(2, ("Net Pay", "50,000.00"), (74.0, 206.0))]
    rust_out = await payslip_rust.run_rows(rust_rows)
    assert rust_out is not None
    stmt = rust_out["statements"][0]
    assert stmt["period"] == {"period_type": "monthly", "month": "July", "year": 2024}
    assert stmt["summary"]["gross_salary"]["value"] == 50000.0
    assert stmt["summary"]["net_pay"]["value"] == 50000.0
