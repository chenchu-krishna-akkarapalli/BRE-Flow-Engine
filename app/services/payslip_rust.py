"""Subprocess bridge to the Rust `payslip-cli` binary.

Mirrors `coi_service.py` and `itr_service.py`: passes PDF bytes (or OCR rows JSON)
over stdin without persisting uploads to disk, under a strict wall-clock timeout.
Returns None gracefully when the binary has not been built or is unavailable so
Python deterministic/LLM fallbacks continue working seamlessly.
"""

import asyncio
import json
import os
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.core.config import settings
from app.core.logging import logger
from app.services.payslip_reader import Row

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
_ENGINE_DEFAULT_RELATIVE = Path("cibil-pdf-scrapper/target/release/payslip-cli.exe")
_ENGINE_DEFAULT_ABSOLUTE = _PROJECT_ROOT / "cibil-pdf-scrapper" / "target" / "release" / "payslip-cli.exe"


def binary_path() -> Optional[str]:
    """Configured binary, else workspace release build, else PATH."""
    configured = getattr(settings, "PAYSLIP_ENGINE_BINARY", "") or os.getenv("PAYSLIP_ENGINE_BINARY", "")
    if configured:
        return configured if Path(configured).exists() else None

    for candidate in (
        _ENGINE_DEFAULT_ABSOLUTE,
        _ENGINE_DEFAULT_ABSOLUTE.with_suffix(""),
        _ENGINE_DEFAULT_RELATIVE,
        _ENGINE_DEFAULT_RELATIVE.with_suffix(""),
    ):
        if candidate.exists():
            return str(candidate)
    return shutil.which("payslip-cli")


async def _exec(argv: List[str], stdin_bytes: bytes) -> Optional[Dict[str, Any]]:
    timeout_s = float(getattr(settings, "PAYSLIP_ENGINE_TIMEOUT_S", 25.0) or 25.0)
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(stdin_bytes), timeout=timeout_s)
    except asyncio.TimeoutError:
        logger.warning(f"payslip-cli timed out after {timeout_s:.0f}s")
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        return None
    except OSError as exc:
        logger.warning(f"payslip-cli invocation failed: {exc}")
        return None

    if proc.returncode != 0 or not stdout:
        err_msg = stderr.decode("utf-8", errors="replace").strip() if stderr else ""
        if err_msg:
            logger.debug(f"payslip-cli exited {proc.returncode}: {err_msg[:200]}")
        return None

    try:
        parsed = json.loads(stdout.decode("utf-8", errors="replace"))
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


async def run_pdf(pdf_bytes: bytes) -> Optional[Dict[str, Any]]:
    """Run Rust `payslip-cli -` directly on PDF bytes."""
    exe = binary_path()
    if exe is None:
        return None
    return await _exec([exe, "-"], pdf_bytes)


async def run_rows(rows: List[Row]) -> Optional[Dict[str, Any]]:
    """Run Rust `payslip-cli --rows-json -` on OCR/pdfium positioned rows."""
    exe = binary_path()
    if exe is None or not rows:
        return None
    payload = json.dumps(
        [
            {"page": r.page, "cells": r.cells, "xs": r.xs, "y0": r.y0, "y1": r.y1}
            for r in rows
        ]
    ).encode("utf-8")
    return await _exec([exe, "--rows-json", "-"], payload)
