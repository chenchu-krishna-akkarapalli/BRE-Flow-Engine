"""Bank car-loan interest rates (ROI) loaded from the Zen-rules Excel matrix.

`app/zen_rules/Bank_ROI_Matrix.xlsx` (sheet `ROI_Matrix`) is the single source
of truth for all partner banks' floating interest rates by CIBIL score band and
work type (Salaried vs. Self-Employed / Non-Salaried / Business).

The workbook is parsed once and cached in memory. A bank or score band absent
from the sheet has no rate, and that bank leaves its loan-eligibility fields
empty.
"""

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import xml.etree.ElementTree as ET
import zipfile

ROI_MATRIX_PATH = Path(__file__).resolve().parent.parent / "zen_rules" / "Bank_ROI_Matrix.xlsx"
ROI_SHEET_NAME = "ROI_Matrix"


@dataclass(frozen=True)
class RoiSlab:
    """One CIBIL or NTC band: inclusive score range and rate per work type (% p.a.)."""

    label: str
    min_score: Optional[int]  # None: no lower bound
    max_score: Optional[int]  # None: no upper bound
    salaried: float
    non_salaried: float
    ntc_condition: str = ""


@dataclass(frozen=True)
class BankRoiScheme:
    scheme_name: str
    effective_from: Optional[str]
    slabs: Tuple[RoiSlab, ...]
    # Default/fallback slab for -1 or 0 (new to credit), when the bank lends to them.
    ntc: Optional[RoiSlab] = None
    # Ordered NTC slabs when a bank splits NTC rates by income or employer profile.
    ntc_slabs: Tuple[RoiSlab, ...] = ()


def _parse_optional_int(value: Any) -> Optional[int]:
    if value is None or str(value).strip() == "":
        return None
    return int(float(str(value).strip()))


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().upper() in {"TRUE", "YES", "1"}


def _col_index_from_ref(ref: str) -> int:
    letters = "".join(ch for ch in ref if ch.isalpha())
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch.upper()) - ord("A") + 1)
    return idx - 1


def _read_xlsx_rows_stdlib(path: Path, sheet_name: str) -> List[List[Any]]:
    """Minimal pure-stdlib reader for .xlsx sheets when openpyxl is unavailable."""
    ns_main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    ns_rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

    with zipfile.ZipFile(path, "r") as zf:
        shared_strings: List[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.findall(f"{{{ns_main}}}si"):
                texts = [t.text or "" for t in si.iter(f"{{{ns_main}}}t")]
                shared_strings.append("".join(texts))

        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        rel_targets = {r.attrib["Id"]: r.attrib["Target"] for r in rels_root}

        target_xml = None
        for sheet_el in wb_root.findall(f".//{{{ns_main}}}sheet"):
            if sheet_el.attrib.get("name") == sheet_name:
                rid = sheet_el.attrib.get(f"{{{ns_rel}}}id")
                target = rel_targets[rid].lstrip("/")
                target_xml = target if target.startswith("xl/") else f"xl/{target}"
                break

        if not target_xml:
            raise ValueError(f"Worksheet '{sheet_name}' not found in {path}")

        ws_root = ET.fromstring(zf.read(target_xml))
        rows: List[List[Any]] = []
        for row_el in ws_root.findall(f".//{{{ns_main}}}row"):
            cells: Dict[int, Any] = {}
            max_col = -1
            for c_el in row_el.findall(f"{{{ns_main}}}c"):
                col_idx = _col_index_from_ref(c_el.attrib.get("r", "A1"))
                max_col = max(max_col, col_idx)
                ctype = c_el.attrib.get("t", "")
                if ctype == "inlineStr":
                    is_el = c_el.find(f"{{{ns_main}}}is")
                    val = "".join(t.text or "" for t in is_el.iter(f"{{{ns_main}}}t")) if is_el is not None else ""
                else:
                    v_el = c_el.find(f"{{{ns_main}}}v")
                    raw = v_el.text if v_el is not None else None
                    if raw is None:
                        val = None
                    elif ctype == "s":
                        val = shared_strings[int(raw)]
                    else:
                        val = raw
                cells[col_idx] = val
            if max_col >= 0:
                rows.append([cells.get(i) for i in range(max_col + 1)])
        return rows


def _read_sheet_dicts(path: Path, sheet_name: str = ROI_SHEET_NAME) -> List[Dict[str, Any]]:
    """Read worksheet rows as header-keyed dictionaries."""
    try:
        import openpyxl  # type: ignore

        wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
        try:
            ws = wb[sheet_name]
            raw_rows = [list(r) for r in ws.iter_rows(values_only=True)]
        finally:
            wb.close()
    except ImportError:
        raw_rows = _read_xlsx_rows_stdlib(path, sheet_name)

    if not raw_rows:
        return []
    headers = [str(h).strip() if h is not None else "" for h in raw_rows[0]]
    records: List[Dict[str, Any]] = []
    for row in raw_rows[1:]:
        if not any(cell is not None and str(cell).strip() != "" for cell in row):
            continue
        padded = list(row) + [None] * max(0, len(headers) - len(row))
        records.append(dict(zip(headers, padded)))
    return records


@lru_cache(maxsize=1)
def load_bank_roi_schemes(path: Path = ROI_MATRIX_PATH) -> Dict[str, BankRoiScheme]:
    """Parse and cache all banks' CIBIL ROI schemes from the Excel matrix."""
    grouped: Dict[str, Dict[str, Any]] = {}

    for rec in _read_sheet_dicts(path, ROI_SHEET_NAME):
        bank_code = str(rec.get("Bank Code") or "").strip().upper()
        if not bank_code:
            continue

        entry = grouped.setdefault(
            bank_code,
            {
                "scheme_name": str(rec.get("Scheme Name") or "").strip(),
                "slabs": [],
                "ntc_slabs": [],
            },
        )
        slab = RoiSlab(
            label=str(rec.get("CIBIL Band") or "").strip(),
            min_score=_parse_optional_int(rec.get("CIBIL Min")),
            max_score=_parse_optional_int(rec.get("CIBIL Max")),
            salaried=float(rec["Salaried ROI (%)"]),
            non_salaried=float(rec["Self-Employed / Non-Salaried / Business ROI (%)"]),
            ntc_condition=str(rec.get("NTC Condition") or "").strip(),
        )
        if _parse_bool(rec.get("Is NTC")):
            entry["ntc_slabs"].append(slab)
        else:
            entry["slabs"].append(slab)

    schemes: Dict[str, BankRoiScheme] = {}
    for code, entry in grouped.items():
        ntc_list: Tuple[RoiSlab, ...] = tuple(entry["ntc_slabs"])
        default_ntc = ntc_list[-1] if ntc_list else None
        schemes[code] = BankRoiScheme(
            scheme_name=entry["scheme_name"],
            effective_from=None,
            slabs=tuple(entry["slabs"]),
            ntc=default_ntc,
            ntc_slabs=ntc_list,
        )
    return schemes


BANK_ROI_SCHEMES: Dict[str, BankRoiScheme] = load_bank_roi_schemes()
