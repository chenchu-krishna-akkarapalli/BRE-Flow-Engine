"""Payslip PDF extraction: local text/OCR reading, then a local model, verified.

Everything runs on this host: pdfium reads the text layer (Tesseract OCRs scanned
pages), a local Ollama model returns the figures as JSON, and the payslip's own
arithmetic decides whether they are verified (payslip_llm, payslip_gate). PDF
firewall inspection runs first, and the upload is never written to disk.
"""

import asyncio
import hashlib
import json
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import pypdfium2 as pdfium
import pytesseract

from app.core.config import settings
from app.core.exceptions import InvalidPayloadError
from app.core.logging import logger, redact_pii
from app.services import payslip_aggregator, payslip_deterministic, payslip_llm, payslip_reader, payslip_rust
from app.services.pdf_firewall import inspect, sanitize_pdf

ACCEPTED_CONTENT_TYPES = frozenset({"application/pdf"})
STATUS_SUCCESS = "SUCCESS"


class PayslipEngineError(RuntimeError):
    """Payslip reading is unavailable on this server (model down, timeout)."""


class PayslipDocumentError(InvalidPayloadError):
    """The document could not be read as a payslip."""


def validate_upload(content: bytes, content_type: Optional[str], filename: str) -> None:
    """Validate content type of uploaded document."""
    if (content_type or "").lower() not in ACCEPTED_CONTENT_TYPES:
        raise InvalidPayloadError(
            f"'{filename}' is {content_type or 'of unknown type'}; upload the payslip report as a PDF."
        )


def _to_rupees(amount_obj: Any) -> Optional[float]:
    """Convert amount dict (value / paise / raw string) or number into rupee float."""
    if isinstance(amount_obj, dict):
        if "value" in amount_obj and isinstance(amount_obj["value"], (int, float)):
            return round(float(amount_obj["value"]), 2)
        if "paise" in amount_obj and isinstance(amount_obj["paise"], (int, float)):
            return round(float(amount_obj["paise"]) / 100.0, 2)
        if "payable" in amount_obj and isinstance(amount_obj["payable"], dict):
            return _to_rupees(amount_obj["payable"])
        if "actual" in amount_obj and isinstance(amount_obj["actual"], dict):
            return _to_rupees(amount_obj["actual"])
        if "raw_value_string" in amount_obj and amount_obj["raw_value_string"]:
            raw_str = str(amount_obj["raw_value_string"]).replace(",", "").strip()
            try:
                return float(raw_str)
            except ValueError:
                pass
        if "raw" in amount_obj and amount_obj["raw"]:
            raw_str = str(amount_obj["raw"]).replace(",", "").strip()
            try:
                return float(raw_str)
            except ValueError:
                pass
    elif isinstance(amount_obj, (int, float)):
        return float(amount_obj)
    elif isinstance(amount_obj, str) and amount_obj.strip():
        raw_str = amount_obj.replace(",", "").strip()
        try:
            return float(raw_str)
        except ValueError:
            pass
    return None


def _detect_salary_payment_method(data: Dict[str, Any], employee_obj: Dict[str, Any]) -> str:
    """Derive 'Bank Account' vs 'Cash' from employee bank/PF/UAN details and transfer keywords."""
    if not isinstance(employee_obj, dict):
        employee_obj = {}

    for key in ("bank_account", "pf_number", "uan", "bank_name", "esi_number"):
        val = str(employee_obj.get(key) or "").strip()
        if val and val.upper() not in ("NONE", "NIL", "N/A", "NULL", "-"):
            return "Bank Account"

    # Search raw text lines or labels for bank transfer indicators
    raw_blob = json.dumps(data).lower()
    keywords = ("bank account", "bank transfer", "neft", "rtgs", "imps", "account no", "ac no", "hdfc", "icici", "sbi", "axis", "kotak")
    if any(kw in raw_blob for kw in keywords):
        return "Bank Account"

    return "Cash"


ANNUAL_KEYWORDS = (
    "compensation",
    "annual",
    "ytd",
    "projected",
    "ctc",
    "taxable income",
    "retainer",
    "reported by the employee",
    "tax payable",
    "tax deducted so far",
    "tax payable/refundable",
    "chapter vi-a",
    "exemption under section",
    "add any other income",
    "other sections under",
    "total income",
    "sec 10 exemption",
)


def _is_annual_label(label: str) -> bool:
    lbl_lower = (label or "").lower()
    return any(kw in lbl_lower for kw in ANNUAL_KEYWORDS)


MAX_MONTHLY_LINE_ITEM = 10_000_000.0  # 1 Crore monthly item cap


def map_to_payslip_fields(data: Dict[str, Any]) -> Dict[str, Any]:
    """Translate raw payslip engine JSON payload to structured Nested Relational format."""
    statements = data.get("statements") if isinstance(data.get("statements"), list) else []
    first_stmt = statements[0] if statements and isinstance(statements[0], dict) else {}

    summary_obj = first_stmt.get("summary") if isinstance(first_stmt.get("summary"), dict) else {}
    gross_obj = summary_obj.get("gross_salary") or data.get("gross_earnings") or {}
    net_obj = summary_obj.get("net_pay") or data.get("net_pay") or {}
    employee_obj = data.get("employee") if isinstance(data.get("employee"), dict) else {}
    employer_obj = data.get("employer") if isinstance(data.get("employer"), dict) else {}

    parsed_gross = _to_rupees(gross_obj)
    parsed_net = _to_rupees(net_obj)

    # Extract total_deductions, total_allowances, and total_incentives_and_bonus from summary_obj
    summary_deductions_val = _to_rupees(summary_obj.get("total_deductions"))
    total_allowances_val = _to_rupees(summary_obj.get("total_allowances"))
    total_incentives_val = _to_rupees(summary_obj.get("total_incentives_and_bonus"))

    # Parse earnings breakdown, excluding annual compensation / YTD tax figures
    earnings_breakdown: List[Dict[str, Any]] = []
    total_earnings_sum = 0.0

    raw_earnings = (
        first_stmt.get("earnings", {}).get("items")
        if isinstance(first_stmt.get("earnings"), dict)
        else data.get("earnings")
    ) or []

    for item in raw_earnings:
        if isinstance(item, dict):
            amt = _to_rupees(item.get("amount") or item.get("amount_payable"))
            lbl = item.get("raw_label") or item.get("label")
            if lbl and not _is_annual_label(str(lbl)):
                if amt is None or (amt > 0 and amt <= MAX_MONTHLY_LINE_ITEM):
                    earnings_breakdown.append({"label": str(lbl), "amount": amt})
                    if amt and amt > 0:
                        total_earnings_sum += amt

    # Extract Monthly Gross Salary directly from document label (parsed_gross)
    if parsed_gross and parsed_gross > 0:
        monthly_gross_salary = round(parsed_gross, 2)
    else:
        monthly_gross_salary = round(total_earnings_sum, 2)

    total_earnings = monthly_gross_salary
    annual_gross_salary = round(monthly_gross_salary * 12.0, 2)

    # Parse deductions breakdown
    deductions_breakdown: List[Dict[str, Any]] = []
    total_deductions_sum = 0.0
    pf_amount: Optional[float] = None
    pt_amount: Optional[float] = None
    it_amount: Optional[float] = None

    raw_deductions = (
        first_stmt.get("deductions", {}).get("items")
        if isinstance(first_stmt.get("deductions"), dict)
        else data.get("deductions")
    ) or []

    for item in raw_deductions:
        if isinstance(item, dict):
            amt = _to_rupees(item.get("amount") or item.get("amount_payable"))
            lbl = str(item.get("raw_label") or item.get("label") or "")
            cat = str(item.get("canonical_category") or "")
            if lbl and not _is_annual_label(lbl):
                deductions_breakdown.append({"label": lbl, "amount": amt})
                if amt and amt > 0:
                    total_deductions_sum += amt

                lbl_lower = lbl.lower()
                if "provident_fund" in cat or "provident fund" in lbl_lower or "pf" == lbl_lower:
                    pf_amount = amt
                elif "professional_tax" in cat or "professional tax" in lbl_lower or "pt" == lbl_lower:
                    pt_amount = amt
                elif "income_tax_tds" in cat or "income tax" in lbl_lower or "tds" in lbl_lower or "tax" in lbl_lower:
                    if it_amount is None:
                        it_amount = amt

    if summary_deductions_val is not None and summary_deductions_val >= 0:
        total_deductions = round(summary_deductions_val, 2)
    else:
        total_deductions = round(total_deductions_sum, 2)

    if parsed_net and 0 < parsed_net <= monthly_gross_salary:
        monthly_net_salary = round(parsed_net, 2)
    else:
        monthly_net_salary = round(max(0.0, monthly_gross_salary - total_deductions), 2)

    salary_payment_method = _detect_salary_payment_method(data, employee_obj)

    # Engine's arithmetic gate; a missing status (older engine) is never trusted.
    metadata_obj = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    review_reasons = metadata_obj.get("review_reasons") or []
    review_required = metadata_obj.get("extraction_status") != "auto_accept"

    employer_name = employer_obj.get("name")
    applicant_name = employee_obj.get("name")
    pan_number = employee_obj.get("pan")
    bank_account = employee_obj.get("bank_account")
    pf_number = employee_obj.get("pf_number")
    uan = employee_obj.get("uan")
    period_obj = first_stmt.get("period") if isinstance(first_stmt.get("period"), dict) else {}

    employee_metadata = {
        "applicantName": applicant_name,
        "panNumber": pan_number,
        "employerName": employer_name,
        "bankAccount": bank_account,
        "pfNumber": pf_number,
        "uan": uan,
    }

    evaluated = {
        "monthlyGrossSalary": monthly_gross_salary,
        "annualGrossSalary": annual_gross_salary,
        "salaryPaymentMethod": salary_payment_method,
    }

    transparent_breakdown = {
        "monthlyNetSalary": monthly_net_salary,
        "totalEarnings": total_earnings,
        "totalDeductions": total_deductions,
        "totalAllowances": total_allowances_val,
        "totalIncentivesAndBonus": total_incentives_val,
        "earningsBreakdown": earnings_breakdown,
        "deductionsBreakdown": deductions_breakdown,
        "employeeMetadata": {k: v for k, v in employee_metadata.items() if v is not None},
    }

    return {
        # Flat convenience keys for backward compatibility and store draft mapping
        "grossSalary": monthly_gross_salary,
        "netSalary": monthly_net_salary,
        "totalAllowances": total_allowances_val,
        "totalIncentivesAndBonus": total_incentives_val,
        "employerName": employer_name,
        "applicantName": applicant_name,
        "panNumber": pan_number,
        "providentFund": pf_amount,
        "professionalTax": pt_amount,
        "incomeTax": it_amount,
        "salaryPaymentMethod": salary_payment_method,
        "reviewRequired": review_required,
        "reviewReasons": review_reasons,
        "extractionConfidence": metadata_obj.get("extraction_confidence_overall"),
        "extractionSource": metadata_obj.get("extraction_source", "local_model"),
        "textSource": metadata_obj.get("text_source", "pdf_text"),
        "ocrLowConfidenceTokens": metadata_obj.get("ocr_low_confidence_tokens") or [],
        "payPeriod": period_obj if period_obj else None,
        "fileHash": metadata_obj.get("file_hash"),
        # Nested Relational payload
        "evaluated": evaluated,
        "transparentBreakdown": transparent_breakdown,
    }


async def _read(content: bytes, doc_id: str) -> payslip_reader.PdfText:
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(payslip_reader.read_pdf, content), timeout=settings.PAYSLIP_OCR_TIMEOUT_S
        )
    except asyncio.TimeoutError as exc:
        raise PayslipEngineError(f"Reading the PDF exceeded its {settings.PAYSLIP_OCR_TIMEOUT_S:.0f}s budget.") from exc
    except payslip_reader.OcrUnavailable as exc:
        raise PayslipDocumentError(
            f"'{doc_id}' is a scanned payslip and OCR is not installed on this server "
            "(install Tesseract: `apt-get install tesseract-ocr` / `winget install UB-Mannheim.TesseractOCR`)."
        ) from exc
    except (pdfium.PdfiumError, pytesseract.TesseractError) as exc:
        raise PayslipDocumentError(f"'{doc_id}' could not be read; the file appears damaged or password-protected.") from exc


def _as_payslip_data(
    text: payslip_reader.PdfText,
    result: Any,
    *,
    extraction_source: str = "local_model",
    file_hash: Optional[str] = None,
) -> Dict[str, Any]:
    """Shape a verified extraction like the payload map_to_payslip_fields reads."""
    identity = result.identity
    return {
        "statements": [result.statement],
        "employee": {
            "name": identity.get("employee_name"),
            "pan": identity.get("pan"),
            "uan": identity.get("uan"),
            "bank_account": identity.get("bank_account"),
        },
        "employer": {"name": identity.get("employer_name")},
        "metadata": {
            "page_count": text.pages,
            "extraction_status": result.status,
            "review_reasons": result.reasons,
            "extraction_confidence_overall": result.confidence,
            "extraction_source": extraction_source,
            "text_source": text.source,
            "ocr_low_confidence_tokens": text.low_confidence_digits,
            "file_hash": file_hash,
        },
        # The payment-method detector scans the slip text for bank keywords.
        "raw": {"lines": [{"page": row.page, "segments": row.cells} for row in text.rows]},
    }


EventCallback = Optional[Callable[[Dict[str, Any]], Awaitable[None]]]


async def _emit(
    on_event: EventCallback,
    *,
    file_index: Optional[int],
    filename: str,
    step_key: str,
    label: str,
    status: str,
    detail: str = "",
    accuracy_pct: Optional[int] = None,
) -> None:
    if on_event is None:
        return
    await on_event({
        "type": "step",
        "fileIndex": file_index,
        "filename": filename,
        "stepKey": step_key,
        "label": label,
        "status": status,
        "detail": detail,
        "accuracyPct": accuracy_pct,
    })


def _prepare_upload(content: bytes, content_type: Optional[str], filename: str) -> Tuple[bytes, str]:
    content = sanitize_pdf(content)
    validate_upload(content, content_type, filename)
    verdict = inspect(content, filename)
    if verdict.active_content_found:
        logger.warning(
            f"Active content detected in payslip upload '{redact_pii(filename)}': "
            f"{verdict.as_log_fields()}"
        )
    return content, hashlib.sha256(content).hexdigest()


def _rust_payload_with_meta(
    rust_out: Dict[str, Any],
    file_hash: str,
    *,
    text_source: Optional[str] = None,
    low_conf: Optional[List[str]] = None,
) -> Dict[str, Any]:
    data = dict(rust_out)
    meta = dict(data.get("metadata") or {})
    meta["file_hash"] = file_hash
    if text_source is not None:
        meta["text_source"] = text_source
    if low_conf is not None:
        meta["ocr_low_confidence_tokens"] = low_conf
    data["metadata"] = meta
    return data


def _rust_has_summary(rust_out: Optional[Dict[str, Any]]) -> bool:
    if not rust_out or rust_out.get("status") != "SUCCESS":
        return False
    stmts = rust_out.get("statements") or []
    summary = (stmts[0].get("summary") or {}) if stmts and isinstance(stmts[0], dict) else {}
    return any(summary.get(k) is not None for k in ("gross_salary", "net_pay"))


async def _extract_prepared_payslip(
    content: bytes,
    file_hash: str,
    filename: str,
    *,
    on_event: EventCallback = None,
    file_index: Optional[int] = None,
) -> Tuple[Dict[str, Any], str, str]:
    det_first = getattr(settings, "PAYSLIP_DETERMINISTIC_FIRST", True)
    reader_mocked = payslip_reader.read_pdf is not payslip_reader._ORIGINAL_READ_PDF

    best_non_llm: Optional[Tuple[int, str, Dict[str, Any]]] = None  # (failure_count, source, fields_dict)

    def _consider_rust(rust_out: Optional[Dict[str, Any]], text_src: Optional[str] = None, low_conf: Optional[List[str]] = None) -> Optional[Dict[str, Any]]:
        nonlocal best_non_llm
        if not rust_out or rust_out.get("status") != "SUCCESS":
            return None
        meta = rust_out.get("metadata") or {}
        reasons = meta.get("review_reasons") or []
        enriched = _rust_payload_with_meta(rust_out, file_hash, text_source=text_src, low_conf=low_conf)
        fields = map_to_payslip_fields(enriched)
        if meta.get("extraction_status") == "auto_accept":
            return fields
        if _rust_has_summary(rust_out):
            cand = (len(reasons), "rust_engine", fields)
            if best_non_llm is None or cand[0] < best_non_llm[0]:
                best_non_llm = cand
        return None

    # 1. Try native Rust `payslip-cli -` directly on digital PDFs first (<10ms).
    if det_first and not reader_mocked:
        await _emit(
            on_event,
            file_index=file_index,
            filename=filename,
            step_key="rust_engine",
            label="Rust Engine (payslip-cli)",
            status="in_progress",
            detail="Decoding PDF & checking arithmetic gate",
        )
        rust_pdf_out = await payslip_rust.run_pdf(content)
        accepted = _consider_rust(rust_pdf_out)
        if accepted is not None:
            conf_pct = round(float(accepted.get("extractionConfidence") or 1.0) * 100)
            await _emit(
                on_event,
                file_index=file_index,
                filename=filename,
                step_key="rust_engine",
                label="Rust Engine — Auto Accept",
                status="done",
                detail=f"Gross ₹{accepted['grossSalary']:,.0f} · Net ₹{accepted['netSalary']:,.0f}",
                accuracy_pct=conf_pct,
            )
            logger.info(
                f"Payslip extracted via Rust engine from '{redact_pii(filename)}' "
                f"({len(content)} bytes, pdf_text, 0 LLM calls): {redact_pii(dict(accepted))}"
            )
            return accepted, STATUS_SUCCESS, "Payslip report parsed successfully."

        rust_status = (rust_pdf_out or {}).get("status")
        if rust_status == "SCAN_REQUIRED":
            await _emit(
                on_event,
                file_index=file_index,
                filename=filename,
                step_key="rust_engine",
                label="SCAN_REQUIRED detected",
                status="warning",
                detail="No PDF text layer — routing to OpenCV + Tesseract OCR",
            )
        else:
            await _emit(
                on_event,
                file_index=file_index,
                filename=filename,
                step_key="rust_engine",
                label="Rust Engine — Needs Review",
                status="warning",
                detail="Routing to pypdfium2 + Rust Table Gate",
            )

    # 2. Read via pdfium / OpenCV+Tesseract OCR, then normalize in Rust (--rows-json) + Python fallback.
    await _emit(
        on_event,
        file_index=file_index,
        filename=filename,
        step_key="reader",
        label="PDF Reader (pypdfium2 / OCR)",
        status="in_progress",
        detail="Extracting positioned rows",
    )
    text = await _read(content, filename)
    if not text.rows:
        await _emit(
            on_event,
            file_index=file_index,
            filename=filename,
            step_key="reader",
            label="PDF Reader Failed",
            status="failed",
            detail="No text could be read from this PDF",
        )
        return {}, "FAILED", "No text could be read from this PDF."

    reader_label = "OpenCV + Tesseract OCR" if text.source == "ocr" else "pypdfium2 Text Layer"
    await _emit(
        on_event,
        file_index=file_index,
        filename=filename,
        step_key="reader",
        label=reader_label,
        status="done",
        detail=f"{len(text.rows)} rows across {text.pages} page(s)",
    )

    if det_first:
        await _emit(
            on_event,
            file_index=file_index,
            filename=filename,
            step_key="rust_table_gate",
            label="Rust Table & Arithmetic Gate",
            status="in_progress",
            detail="Splitting table columns & reconciling totals",
        )
        if not reader_mocked:
            rust_rows_out = await payslip_rust.run_rows(text.rows)
            accepted = _consider_rust(rust_rows_out, text_src=text.source, low_conf=text.low_confidence_digits)
            if accepted is not None:
                conf_pct = round(float(accepted.get("extractionConfidence") or 1.0) * 100)
                await _emit(
                    on_event,
                    file_index=file_index,
                    filename=filename,
                    step_key="rust_table_gate",
                    label="Rust Table Gate — Auto Accept",
                    status="done",
                    detail=f"Gross ₹{accepted['grossSalary']:,.0f} · Net ₹{accepted['netSalary']:,.0f} (0 LLM calls)",
                    accuracy_pct=conf_pct,
                )
                logger.info(
                    f"Payslip extracted via Rust engine from '{redact_pii(filename)}' "
                    f"({len(content)} bytes, {text.source}, 0 LLM calls): {redact_pii(dict(accepted))}"
                )
                return accepted, STATUS_SUCCESS, "Payslip report parsed successfully."

        det_result = payslip_deterministic.extract(text.rows)
        if det_result.status == "auto_accept":
            fields = map_to_payslip_fields(
                _as_payslip_data(text, det_result, extraction_source="deterministic", file_hash=file_hash)
            )
            conf_pct = round(float(fields.get("extractionConfidence") or 1.0) * 100)
            await _emit(
                on_event,
                file_index=file_index,
                filename=filename,
                step_key="rust_table_gate",
                label="Deterministic Gate — Auto Accept",
                status="done",
                detail=f"Gross ₹{fields['grossSalary']:,.0f} · Net ₹{fields['netSalary']:,.0f} (0 LLM calls)",
                accuracy_pct=conf_pct,
            )
            logger.info(
                f"Payslip extracted deterministically from '{redact_pii(filename)}' "
                f"({len(content)} bytes, {text.source}, 0 LLM calls): {redact_pii(dict(fields))}"
            )
            return fields, STATUS_SUCCESS, "Payslip report parsed successfully."
        if any((det_result.statement.get("summary") or {}).get(k) is not None for k in ("gross_salary", "net_pay")):
            cand = (
                len(det_result.reasons),
                "deterministic",
                map_to_payslip_fields(
                    _as_payslip_data(text, det_result, extraction_source="deterministic", file_hash=file_hash)
                ),
            )
            if best_non_llm is None or cand[0] < best_non_llm[0]:
                best_non_llm = cand

        await _emit(
            on_event,
            file_index=file_index,
            filename=filename,
            step_key="rust_table_gate",
            label="Table Gate — Needs Review",
            status="warning",
            detail="Totals incomplete — escalating to Local AI",
        )

    # 3. Local Ollama LLM fallback (bounded concurrency) for layouts Rust/deterministic didn't auto-accept.
    await _emit(
        on_event,
        file_index=file_index,
        filename=filename,
        step_key="local_llm",
        label=f"Local AI ({settings.PAYSLIP_LLM_MODEL})",
        status="in_progress",
        detail="Extracting salary components & grounding",
    )
    try:
        llm_result = await payslip_llm.extract(text.rows, filename)
    except payslip_llm.ModelUnavailable as exc:
        await _emit(
            on_event,
            file_index=file_index,
            filename=filename,
            step_key="local_llm",
            label="Local AI Unavailable",
            status="failed",
            detail=str(exc),
        )
        raise PayslipEngineError(f"The payslip reader is unavailable: {exc}.") from exc

    if llm_result is None:
        if best_non_llm is not None:
            _, src, fields = best_non_llm
            await _emit(
                on_event,
                file_index=file_index,
                filename=filename,
                step_key="local_llm",
                label="Needs Review (Partial Extraction)",
                status="warning",
                detail="Verify figures manually against the payslip",
            )
            return fields, STATUS_SUCCESS, (
                "Payslip read, but its totals did not reconcile; check the figures against the payslip."
            )
        await _emit(
            on_event,
            file_index=file_index,
            filename=filename,
            step_key="local_llm",
            label="Extraction Failed",
            status="failed",
            detail="Could not read payslip figures",
        )
        return {}, "FAILED", "The payslip could not be read. Please upload a clearer copy."

    if best_non_llm is not None and best_non_llm[0] < len(llm_result.reasons):
        _, src, fields = best_non_llm
        attempts = 0
    else:
        src = "local_model"
        attempts = llm_result.attempts
        fields = map_to_payslip_fields(
            _as_payslip_data(text, llm_result, extraction_source=src, file_hash=file_hash)
        )

    logger.info(
        f"Payslip extracted from '{redact_pii(filename)}' ({len(content)} bytes, {text.source}, "
        f"source={src}, attempts={attempts}): {redact_pii(dict(fields))}"
    )
    conf_pct = round(float(fields.get("extractionConfidence") or 0.0) * 100)
    if fields["reviewRequired"]:
        await _emit(
            on_event,
            file_index=file_index,
            filename=filename,
            step_key="local_llm",
            label="Local AI — Needs Review",
            status="warning",
            detail=", ".join(fields.get("reviewReasons") or ["Check totals"]),
            accuracy_pct=conf_pct,
        )
        return fields, STATUS_SUCCESS, (
            "Payslip read, but its totals did not reconcile; check the figures against the payslip."
        )
    await _emit(
        on_event,
        file_index=file_index,
        filename=filename,
        step_key="local_llm",
        label="Local AI — Auto Accept",
        status="done",
        detail=f"Gross ₹{fields['grossSalary']:,.0f} · Net ₹{fields['netSalary']:,.0f}",
        accuracy_pct=conf_pct,
    )
    return fields, STATUS_SUCCESS, "Payslip report parsed successfully."


async def extract_payslip_report(
    content: bytes, content_type: Optional[str], filename: str
) -> Tuple[Dict[str, Any], str, str]:
    """Parse an uploaded Payslip PDF into Step-3 draft fields."""
    prepared, file_hash = _prepare_upload(content, content_type, filename)
    return await _extract_prepared_payslip(prepared, file_hash, filename)


async def extract_payslip_batch(
    uploads: List[Tuple[bytes, Optional[str], str]],
    *,
    on_event: EventCallback = None,
) -> Dict[str, Any]:
    """Process 1-3 payslips concurrently on CPU with bounded GPU/LLM concurrency, then average Gross & Net."""
    if not uploads:
        raise InvalidPayloadError("Upload at least one payslip PDF (up to 3 monthly payslips).")
    if len(uploads) > 3:
        raise InvalidPayloadError("Upload at most 3 payslip PDFs per batch.")

    prepared_items: List[Tuple[bytes, str]] = []
    for idx, (content, ctype, fname) in enumerate(uploads):
        await _emit(
            on_event,
            file_index=idx,
            filename=fname,
            step_key="validate_pdf",
            label="Validate PDF & Size",
            status="in_progress",
            detail=f"{len(content) / 1024:.0f} KB",
        )
        try:
            content = sanitize_pdf(content)
            validate_upload(content, ctype, fname)
        except Exception as exc:
            await _emit(
                on_event,
                file_index=idx,
                filename=fname,
                step_key="validate_pdf",
                label="PDF Validation Failed",
                status="failed",
                detail=str(exc),
            )
            raise
        await _emit(
            on_event,
            file_index=idx,
            filename=fname,
            step_key="validate_pdf",
            label="Validate PDF",
            status="done",
            detail=f"{len(content) / 1024:.0f} KB PDF",
        )

        await _emit(
            on_event,
            file_index=idx,
            filename=fname,
            step_key="firewall",
            label="PDF Firewall Check",
            status="in_progress",
            detail="Checking container integrity",
        )
        try:
            verdict = inspect(content, fname)
        except Exception as exc:
            await _emit(
                on_event,
                file_index=idx,
                filename=fname,
                step_key="firewall",
                label="Firewall Rejected",
                status="failed",
                detail=str(exc),
            )
            raise
        if verdict.active_content_found:
            logger.warning(
                f"Active content detected in payslip upload '{redact_pii(fname)}': "
                f"{verdict.as_log_fields()}"
            )
        await _emit(
            on_event,
            file_index=idx,
            filename=fname,
            step_key="firewall",
            label="PDF Firewall Passed",
            status="done",
            detail=f"{verdict.page_count} page(s)",
        )
        prepared_items.append((content, hashlib.sha256(content).hexdigest()))

    async def _run_one(idx: int, content: bytes, file_hash: str, filename: str) -> Dict[str, Any]:
        extracted, extraction_status, message = await _extract_prepared_payslip(
            content, file_hash, filename, on_event=on_event, file_index=idx
        )
        return {
            "filename": filename,
            "extraction_status": extraction_status,
            "message": message,
            "extracted": extracted,
        }

    slips = await asyncio.gather(
        *[_run_one(idx, p, h, uploads[idx][2]) for idx, (p, h) in enumerate(prepared_items)]
    )

    await _emit(
        on_event,
        file_index=None,
        filename="Batch Aggregator",
        step_key="aggregator",
        label="3-Payslip Aggregation & Averaging",
        status="in_progress",
        detail="Reconciling periods, identity & Gross/Net averages",
    )
    aggregated = payslip_aggregator.aggregate_payslips(list(slips))
    confs = [
        float(m["extractionConfidence"])
        for m in (aggregated.get("monthBreakdown") or [])
        if m.get("extractionConfidence") is not None
    ]
    avg_acc = round(sum(confs) / len(confs) * 100) if confs else None
    await _emit(
        on_event,
        file_index=None,
        filename="Batch Aggregator",
        step_key="aggregator",
        label="Aggregation — Needs Review" if aggregated["reviewRequired"] else "Aggregation — Auto Accept",
        status="warning" if aggregated["reviewRequired"] else "done",
        detail=f"Avg Gross ₹{aggregated['averageGrossSalary']:,.0f} · Avg Net ₹{aggregated['averageNetSalary']:,.0f}",
        accuracy_pct=avg_acc,
    )
    return aggregated
