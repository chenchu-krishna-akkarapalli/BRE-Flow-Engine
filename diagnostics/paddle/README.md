# Local PaddleOCR-VL-1.6 payslip inspector

This is a separate FastAPI app and browser client. Its only published port is 127.0.0.1:8046. The main application, onboarding API, draft store, BRE and FOIR do not import it. Keep the port private and use trusted local files. The UI displays sensitive data and Copy JSON places the selected page's full tab on the system clipboard.

## Run on Windows with Docker Desktop

Run from the repository root in PowerShell. If the repository's Redis and PaddleOCR-VL services are already running, skip the first command. The main project uses its existing Compose configuration and GGUF model volume.

```powershell
docker compose up -d --no-recreate redis paddleocr-vl
docker compose -f diagnostics/paddle/compose.yaml -f diagnostics/paddle/gpu.yaml up -d --build
Start-Process http://127.0.0.1:8046/
```

The GPU overlay grants the inspector access to NVIDIA monitoring utilities. Omit the second `-f` and its argument without NVIDIA support. If the main project uses a different network, set `$env:BRE_NETWORK` to its Docker network name. The default is `onboarding-bre-engine_default`. Build downloads PyPI packages and the pinned [PP-DocLayoutV3 weights](https://huggingface.co/PaddlePaddle/PP-DocLayoutV3/tree/241f8bdfc77a7c7bee915a5057aaee58c235a8d3). The existing stack supplies [PaddleOCR-VL-1.6 GGUF and its visual projector](https://huggingface.co/PaddlePaddle/PaddleOCR-VL-1.6-GGUF). Inference uses the local Docker network. No cloud inference credentials are required.

```powershell
docker compose -f diagnostics/paddle/compose.yaml exec inspector python -m unittest -v test_inspector
docker compose -f diagnostics/paddle/compose.yaml logs --tail 40 inspector
docker compose -f diagnostics/paddle/compose.yaml down
```

The last command stops only this diagnostic project. The tests use fixture OCR results and run the real firewall, image decoder, PDF renderer and comparison code. To exercise live recognition, use the page or this PowerShell command. The response can contain account and salary data.

```powershell
$doc = Get-Item 'cibil-pdf-scrapper/payslip-001/3.pdf'
$output = curl.exe -sS -F "file=@$($doc.FullName)" http://127.0.0.1:8046/api/v1/dev/payslip/paddleocr-vl-inspect | ConvertFrom-Json
$output.diagnostics
```

## Reading results

- Send one multipart field named `file` up to 5 MiB. The inspector limits PDFs to 10 pages and static JPEG/PNG inputs to 24 megapixels. It renders to at most 2,000 pixels on the long edge. PDFium and the repository firewall handle PDFs. EXIF rotation is applied before inference. The page PNG and model share the same raster. The container uses a memory-backed temporary directory for multipart spooling.
- Each `raw_json[i]` is the unmodified [PaddleOCRVL result.json](https://www.paddleocr.ai/latest/en/version3.x/pipeline_usage/PaddleOCR-VL.html) for the rendered page. This is the pipeline export, distinct from the internal llama.cpp HTTP responses. Raw page indices can be null because input is an array of pixels. The corresponding `pages[i].page` is one-based. The viewer filters what is displayed and copies the whole current tab for that page.
- The overlay uses parsed block rectangles in pixels [left, top, right, bottom]. A polygon is reduced to its enclosing rectangle for display. Missing order and unmatched layout scores stay null. Detection scores measure region classification, not correctness of salary digits. Click a box to open its JSON. Click a block to locate the corresponding region. Use the percentage button to reset zoom.
- The comparison runs the existing HTML/OTSL row adapter, deterministic parser, field mapper and final ±₹1 audit separately per page. Within-table cell spacing is approximate. It reports selected fields, breakdown and review reasons. It cannot reproduce native Rust extraction, page grouping, alternative OCR, Qwen, cross-slip checks or the final application decision.
- Production can use native PDF text, Rust, PDFium and two-band PaddleOCR or OpenCV/Tesseract before Qwen and aggregation. This tool rasterizes even digital PDFs. The full layout model can distinguish header regions, side-by-side tables and salary summaries, but does not establish which rupee amount is payable, whether a date is the pay month or whether several pages belong together. Retain the deterministic checks and use layout as additional evidence for difficult scans.
- A single inspector worker serializes inference and uses the shared Paddle lock. Each recognized region may add a model request. Running the inspector can delay onboarding OCR on the same model server. Prefer idle periods. Timings include initialization and waiting. NVIDIA snapshots cover all processes and do not measure peak memory or attribute usage to this request.
