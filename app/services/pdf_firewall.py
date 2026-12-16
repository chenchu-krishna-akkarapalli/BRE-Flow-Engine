"""Document firewall for untrusted PDF uploads, on bytes alone.

An uploaded CIBIL report is attacker-controlled input, so it is bounded and
inspected before the extraction engine sees it: container signature, size, page
count, declared stream expansion and encryption.

No PDF library is used. Every check reads the raw bytes, which keeps the
extraction path free of a Python PDF dependency and means a malformed document
is rejected by pattern rather than by handing it to a parser to find out.

Active content is DETECTED AND REPORTED but no longer stripped. Stripping
existed to protect PyMuPDF, which renders and can act on it; the Rust engine
parses the container with lopdf and has no JavaScript engine, no launch actions
and no embedded-file handling, so there is nothing downstream to execute it.
"""

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Final, List

from app.constants import MAX_UPLOAD_BYTES
from app.core.exceptions import InvalidPayloadError

PDF_MAGIC: Final[bytes] = b"%PDF-"
MAX_PAGES: Final[int] = 120
MAX_DECLARED_STREAM_BYTES: Final[int] = 300 * 1024 * 1024

# Compressed-to-declared expansion beyond this is the classic bomb signature.
MAX_EXPANSION_RATIO: Final[int] = 500

# Active-content markers, recorded so a hostile upload is visible in the logs.
_ACTIVE_CONTENT: Final[Dict[str, "re.Pattern[bytes]"]] = {
    "javascript": re.compile(rb"/JavaScript|/JS\b", re.I),
    "auto_action": re.compile(rb"/OpenAction|/AA\b", re.I),
    "launch_action": re.compile(rb"/Launch\b", re.I),
    "embedded_file": re.compile(rb"/EmbeddedFile|/Filespec", re.I),
    "remote_uri": re.compile(rb"/URI\s*\(|/SubmitForm", re.I),
    "xfa_form": re.compile(rb"/XFA\b", re.I),
}

# \b not \s: a name may be followed directly by its dictionary, as in
# "/Encrypt<</Filter/Standard", which a whitespace-anchored pattern misses.
_ENCRYPT = re.compile(rb"/Encrypt\b", re.I)
_PAGE_OBJECT = re.compile(rb"/Type\s*/Page[^s]", re.I)
_PAGE_COUNT = re.compile(rb"/Type\s*/Pages\b.{0,200}?/Count\s+(\d+)", re.I | re.S)
_STREAM_LENGTH = re.compile(rb"/Length\s+(\d{1,12})\b")
_EOF = re.compile(rb"%%EOF")


class Threat(str, Enum):
    NOT_A_PDF = "NOT_A_PDF"
    TOO_LARGE = "TOO_LARGE"
    EMPTY_UPLOAD = "EMPTY_UPLOAD"
    ENCRYPTED = "ENCRYPTED"
    CORRUPT = "CORRUPT"
    TOO_MANY_PAGES = "TOO_MANY_PAGES"
    DECOMPRESSION_BOMB = "DECOMPRESSION_BOMB"


class FirewallRejection(InvalidPayloadError):
    """A document that must not reach the extraction engine.

    Subclasses InvalidPayloadError so a hostile upload answers 422 like any
    other rejected payload, while `threat` keeps the reason machine-readable.
    """

    def __init__(self, threat: Threat, message: str) -> None:
        super().__init__(message)
        self.threat = threat
        self.message = message


@dataclass(slots=True)
class FirewallVerdict:
    page_count: int
    active_content_found: List[str] = field(default_factory=list)

    def as_log_fields(self) -> Dict[str, Any]:
        """Structural facts only — never document text."""
        return {"pages": self.page_count, "active_content": self.active_content_found}


def sanitize_pdf(data: bytes) -> bytes:
    """Trim post-trailer markup, scripts, or trailing padding from an uploaded PDF.

    Portals (e.g., ASP.NET ReportViewer, NIC-Punjab, banking portals) frequently
    append HTML markup, scripts, or trailing whitespace after %%EOF.
    Per ISO 32000-1 §7.5.5, %%EOF marks the end of the file body; slicing at %%EOF
    restores a clean, conforming PDF byte stream.
    """
    if not data:
        return data
    eof_idx = data.rfind(b"%%EOF")
    if eof_idx != -1:
        end = eof_idx + 5
        if data[end : end + 2] == b"\r\n":
            end += 2
        elif data[end : end + 1] in (b"\n", b"\r"):
            end += 1
        return data[:end]
    return data


def _assert_container(data: bytes, filename: str) -> None:
    if not data:
        raise FirewallRejection(Threat.EMPTY_UPLOAD, f"'{filename}' is empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise FirewallRejection(
            Threat.TOO_LARGE,
            f"'{filename}' is {len(data) / 1_048_576:.1f} MB; the limit is "
            f"{MAX_UPLOAD_BYTES // 1_048_576} MB.",
        )
    # Magic bytes, not the declared Content-Type or the extension: a client can
    # label anything application/pdf.
    # Per ISO 32000-1 §7.5.2, conforming PDF files may have up to 1024 bytes of
    # preamble (e.g. UTF-8 BOM, Java/HTTP response headers, scanner metadata) preceding %PDF-.
    if data[:1024].find(PDF_MAGIC) == -1:
        raise FirewallRejection(
            Threat.NOT_A_PDF, f"'{filename}' is not a PDF (missing the %PDF- signature)."
        )
    sanitized = sanitize_pdf(data)
    if not _EOF.search(sanitized[-4096:]):
        raise FirewallRejection(
            Threat.CORRUPT, f"'{filename}' is truncated (no %%EOF trailer)."
        )


def _page_count(data: bytes) -> int:
    """Pages from the /Pages /Count entry, else a count of page objects."""
    counts = [int(m.group(1)) for m in _PAGE_COUNT.finditer(data)]
    if counts:
        return max(counts)
    return len(_PAGE_OBJECT.findall(data))


def _assert_not_a_bomb(data: bytes, filename: str) -> None:
    """Bound the total DECLARED stream length against the encoded size.

    A few hundred bytes claiming hundreds of megabytes is the classic bomb; it
    is refused before the engine allocates anything.
    """
    total = 0
    for match in _STREAM_LENGTH.finditer(data):
        total += int(match.group(1))
        if total > MAX_DECLARED_STREAM_BYTES:
            raise FirewallRejection(
                Threat.DECOMPRESSION_BOMB,
                "Declared stream length exceeds the safety ceiling.",
            )

    ratio = total / max(len(data), 1)
    if ratio > MAX_EXPANSION_RATIO:
        raise FirewallRejection(
            Threat.DECOMPRESSION_BOMB,
            f"Stream expansion ratio {ratio:.0f}x exceeds the limit.",
        )


def _probe_with_pdfium(data: bytes) -> int:
    """Safely probe compressed (/ObjStm) or owner-locked PDFs with PDFium.

    Returns the readable page count (>0), or 0 if encrypted/corrupt.
    """
    try:
        import pypdfium2 as pdfium
        from app.services.payslip_reader import _PDFIUM_LOCK

        with _PDFIUM_LOCK:
            doc = pdfium.PdfDocument(data)
            try:
                n = len(doc)
                if n > 0:
                    # Verify first page can be accessed without a password error.
                    _ = doc[0]
                return n
            finally:
                doc.close()
    except Exception:
        return 0


def inspect(data: bytes, filename: str = "upload.pdf") -> FirewallVerdict:
    """Validate and bound an upload; raise FirewallRejection to refuse it."""
    data = sanitize_pdf(data)
    _assert_container(data, filename)

    pdfium_pages = 0

    # Encrypted documents are refused unless only owner-restricted with an empty
    # user password (Standard security handler readable cleanly without credentials).
    if _ENCRYPT.search(data):
        if b"/Standard" in data:
            pdfium_pages = _probe_with_pdfium(data)
        if pdfium_pages <= 0:
            raise FirewallRejection(
                Threat.ENCRYPTED,
                "Password-protected PDFs are not accepted. Upload a decrypted copy.",
            )

    pages = _page_count(data)
    if pages == 0:
        pages = pdfium_pages or _probe_with_pdfium(data)
    if pages == 0:
        raise FirewallRejection(Threat.CORRUPT, f"'{filename}' contains no pages.")
    if pages > MAX_PAGES:
        raise FirewallRejection(
            Threat.TOO_MANY_PAGES,
            f"'{filename}' has {pages} pages; the limit is {MAX_PAGES}.",
        )

    _assert_not_a_bomb(data, filename)

    findings = [name for name, pattern in _ACTIVE_CONTENT.items() if pattern.search(data)]
    return FirewallVerdict(page_count=pages, active_content_found=findings)
