"""Tests for multi-payslip PDF page classification and splitting."""

import io

from PIL import Image, ImageDraw
import pypdfium2 as pdfium

from app.services import payslip_segmenter


def test_plan_page_groups_splits_four_separate_slips():
    # (has_banner, has_summary, is_continuation_only, period_tuple)
    signals = [
        (True, True, False, ("October", 2025)),
        (True, True, False, ("November", 2025)),
        (True, True, False, ("December", 2025)),
        (True, True, False, ("January", 2026)),
    ]
    assert payslip_segmenter.plan_page_groups(signals) == [[1], [2], [3], [4]]


def test_plan_page_groups_keeps_tax_worksheet_continuation_with_parent():
    signals = [
        (True, True, False, ("January", 2026)),
        (False, False, True, ("March", 2026)),  # Income Tax Worksheet for Period Apr 2025 - Mar 2026
    ]
    assert payslip_segmenter.plan_page_groups(signals) == [[1, 2]]


def test_split_payslips_separates_two_page_scanned_months(monkeypatch):
    # Create a 2-page PDF with image pages
    imgs = []
    for _ in range(2):
        img = Image.new("RGB", (400, 200), "white")
        ImageDraw.Draw(img).text((10, 10), "PAYSLIP", fill="black")
        imgs.append(img)
    buf = io.BytesIO()
    imgs[0].save(buf, format="PDF", save_all=True, append_images=imgs[1:])
    pdf_bytes = buf.getvalue()

    calls = iter([
        (True, True, False, ("February", 2026)),
        (True, True, False, ("March", 2026)),
    ])
    monkeypatch.setattr(payslip_segmenter, "_page_signals", lambda *a, **kw: next(calls))

    slices = payslip_segmenter.split_payslips(pdf_bytes, "combined.pdf")
    assert len(slices) == 2
    assert slices[0][2] == "combined.pdf (Pg 1)"
    assert slices[1][2] == "combined.pdf (Pg 2)"
    assert slices[0][1] != slices[1][1]
    for sbytes, _, _ in slices:
        doc = pdfium.PdfDocument(sbytes)
        assert len(doc) == 1
        doc.close()
