"""Non-destructive benchmark of the hybrid deterministic-first payslip pipeline."""

import asyncio
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import payslip_deterministic, payslip_reader, payslip_service

CORPUS_DIR = Path(__file__).resolve().parents[1] / "cibil-pdf-scrapper" / "payslip-test"


async def main() -> None:
    pdfs = sorted(CORPUS_DIR.glob("*.pdf"))
    print(f"Found {len(pdfs)} PDFs in {CORPUS_DIR}")
    det_ok = 0
    for pdf in pdfs:
        t0 = time.perf_counter()
        try:
            text = payslip_reader.read_pdf(pdf.read_bytes())
            det = payslip_deterministic.extract(text.rows)
            elapsed_ms = (time.perf_counter() - t0) * 1000
            summary = det.statement.get("summary") or {}
            gross = (summary.get("gross_salary") or {}).get("value")
            net = (summary.get("net_pay") or {}).get("value")
            period = det.statement.get("period") or {}
            if det.status == "auto_accept":
                det_ok += 1
            print(
                f"{pdf.name:<45} | {text.source:<8} | {det.status:<12} | "
                f"gross={str(gross):<10} net={str(net):<10} | "
                f"period={period.get('month')} {period.get('year')} | "
                f"{elapsed_ms:6.1f} ms | reasons={det.reasons}"
            )
        except Exception as exc:
            print(f"{pdf.name:<45} | ERROR: {exc}")

    print(f"\nDeterministic auto-accept rate: {det_ok}/{len(pdfs)}")

    zomato = [
        CORPUS_DIR / "Pay Slip_Z33287_Feb-26.pdf",
        CORPUS_DIR / "Pay Slip_Z33287_Mar-26.pdf",
        CORPUS_DIR / "Pay Slip_Z33287_May-26.pdf",
    ]
    if all(p.exists() for p in zomato):
        t0 = time.perf_counter()
        batch = await payslip_service.extract_payslip_batch(
            [(p.read_bytes(), "application/pdf", p.name) for p in zomato]
        )
        print(
            f"\n3-Payslip Batch Benchmark ({(time.perf_counter() - t0) * 1000:.1f} ms): "
            f"avgGross={batch['averageGrossSalary']}, avgNet={batch['averageNetSalary']}, "
            f"reviewRequired={batch['reviewRequired']}, reasons={batch['reviewReasons']}"
        )


if __name__ == "__main__":
    asyncio.run(main())
