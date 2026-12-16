"""Separate loopback-only ASGI process. Never register this router in app.main."""
import asyncio
import base64
import io
import logging
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import perf_counter

import numpy as np
import pypdfium2 as pdfium
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps
from starlette.datastructures import UploadFile
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.constants import MAX_UPLOAD_BYTES
from app.services import inference_lock, pdf_firewall
from app.services.payslip_reader import _PDFIUM_LOCK
from pipeline import MODEL, URL, build_hierarchy_preview, compare, engine, normalize

UI = Path(__file__).parent / "ui"
MAX_SIDE = 2000
MAX_PAGES = 10
app = FastAPI(openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
app.mount("/assets", StaticFiles(directory=UI), name="assets")
worker = ThreadPoolExecutor(max_workers=1)
busy = threading.Lock()


@app.middleware("http")
async def local_only(request: Request, call_next):
    if request.method == "POST":
        if request.headers.get("origin", str(request.base_url).rstrip("/")) != str(request.base_url).rstrip("/"):
            return JSONResponse({"detail": "Use the local inspector page."}, 403)
        length = request.headers.get("content-length", "")
        if not length.isdigit() or int(length) > MAX_UPLOAD_BYTES + 16384:
            return JSONResponse({"detail": "Upload one file up to 5 MiB."}, 413)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "frame-ancestors 'none'; base-uri 'none'; object-src 'none'"
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.get("/")
def index():
    return FileResponse(UI / "index.html")


def render(data):
    if data.startswith(b"%PDF-"):
        try:
            data = pdf_firewall.sanitize_pdf(data)
            pdf_firewall.inspect(data, "document.pdf")
            with _PDFIUM_LOCK:
                doc = pdfium.PdfDocument(data)
                try:
                    if not 1 <= len(doc) <= MAX_PAGES:
                        raise HTTPException(422, "Choose a PDF with 1–10 pages.")
                    images = []
                    for page in doc:
                        try:
                            w, h = page.get_size()
                            if not 1 <= min(w, h) or max(w, h) > 50000:
                                raise HTTPException(422, "Invalid page dimensions.")
                            bitmap = page.render(scale=min(3, MAX_SIDE / max(w, h)))
                            images.append(bitmap.to_pil().convert("RGB"))
                            bitmap.close()
                        finally:
                            page.close()
                    return images
                finally:
                    doc.close()
        except pdf_firewall.FirewallRejection as exc:
            raise HTTPException(422, exc.message) from exc
        except (pdfium.PdfiumError, ValueError, OverflowError) as exc:
            raise HTTPException(422, "Unable to render PDF.") from exc
    try:
        with Image.open(io.BytesIO(data), formats=["PNG", "JPEG"]) as source:
            if source.width * source.height > 24_000_000 or getattr(source, "n_frames", 1) != 1:
                raise HTTPException(422, "Choose a static image up to 24 megapixels.")
            source.thumbnail((MAX_SIDE, MAX_SIDE))
            rgba = ImageOps.exif_transpose(source).convert("RGBA")
            image = Image.new("RGB", rgba.size, "white")
            image.paste(rgba, mask=rgba.getchannel("A"))
            return [image]
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise HTTPException(422, "Choose a readable PDF, PNG or JPEG.") from exc


def recognize(image):
    pixels = np.asarray(image)[:, :, ::-1].copy()  # PaddleX accepts BGR
    pipeline = engine()
    with inference_lock.acquire_sync("paddle_vl", ttl_s=300, wait_s=60):
        result, = pipeline.predict(pixels)
        return result.json


def gpu_sample():
    """Device-wide reading only. The model lives in another container."""
    try:
        line = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name,memory.used,memory.total", "--format=csv,noheader,nounits"],
            timeout=3, text=True, stderr=subprocess.DEVNULL,
        ).splitlines()[0]
        name, used, total = line.split(", ")
        return {"name": name, "used_mib": int(used), "total_mib": int(total)}
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def inspect_document(data):
    start = perf_counter()
    images = render(data)
    before = gpu_sample()
    pages, raw, comparisons, warnings = [], [], [], []
    for number, image in enumerate(images, 1):
        t = perf_counter()
        try:
            output = recognize(image)
        except Exception as exc:
            logging.error("Local inference failed on page %d (%s)", number, type(exc).__name__)
            raise HTTPException(503, f"Page {number}: local inference failed ({type(exc).__name__}). "
                                "Check the layout model and local llama.cpp service.") from exc
        elapsed = round((perf_counter() - t) * 1000)
        raw.append(output)
        boxes = normalize(output, number, *image.size, warnings)
        _, child_boxes = build_hierarchy_preview(boxes, number, image.width)
        try:
            comparisons.append(compare(boxes, number, image.width))
        except Exception as exc:
            warnings.append(f"Page {number}: comparison unavailable ({type(exc).__name__}).")
            comparisons.append(None)
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        pages.append(dict(page=number, width=image.width, height=image.height,
                          image="data:image/png;base64," + base64.b64encode(buf.getvalue()).decode(),
                          boxes=boxes, child_boxes=child_boxes, inference_ms=elapsed))
    after = gpu_sample()
    return dict(pages=pages, raw_json=raw, architecture_mapping_preview=comparisons,
                diagnostics=dict(model=MODEL, layout_device="CPU", recognition_service=URL,
                                 system_gpu_before=before, system_gpu_after=after,
                                 measurement="GPU-wide snapshots, including other processes. "
                                             "llama.cpp does not expose per-request VRAM. "
                                             "Timings include queue and cold start.",
                                 total_ms=round((perf_counter() - start) * 1000),
                                 inference_ms=sum(p["inference_ms"] for p in pages),
                                 warnings=warnings))


@app.post("/detect")
async def detect_layout(request: Request):
    """Lightweight CPU PP-DocLayoutV3 detection endpoint consumed by `payslip_layout_client`."""
    try:
        body = await request.json()
        raw_b64 = str(body.get("image_base64") or "")
        if not raw_b64:
            raise HTTPException(422, "Missing image_base64.")
        img_bytes = base64.b64decode(raw_b64)
        with Image.open(io.BytesIO(img_bytes)) as src:
            img = src.convert("RGB")
        output = await asyncio.get_running_loop().run_in_executor(worker, recognize, img)
        res = output.get("res", output)
        det = (res.get("layout_det_res") or {}).get("boxes") or []
        return {"boxes": det}
    except HTTPException:
        raise
    except Exception as exc:
        logging.error("Layout detection failed (%s)", type(exc).__name__)
        raise HTTPException(503, f"Layout detection unavailable ({type(exc).__name__}).") from exc


@app.post("/api/v1/dev/payslip/paddleocr-vl-inspect")
async def inspect_upload(request: Request):
    if not busy.acquire(blocking=False):
        raise HTTPException(429, "An analysis is running. Try again when it finishes.")
    try:
        async with request.form(max_files=1, max_fields=0) as form:
            upload = form.get("file")
            if not isinstance(upload, UploadFile):
                raise HTTPException(422, "Choose one document.")
            data = await upload.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, "File exceeds 5 MiB.")
        return await asyncio.get_running_loop().run_in_executor(worker, inspect_document, data)
    finally:
        busy.release()
