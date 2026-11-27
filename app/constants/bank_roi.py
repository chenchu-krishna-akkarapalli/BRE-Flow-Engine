"""Bank car-loan interest rates (ROI) by CIBIL score band.

Each bank lists its effective rate per CIBIL band, split into Salaried and
Non-Salaried applicants. A score that matches no band (for example a band the
bank does not lend to) has no rate, and the bank shows no eligible amount.

Only Bank of Maharashtra is configured so far; the other partner banks are
added here as data, with no change to the calculation.
"""

from dataclasses import dataclass
from typing import Dict, Optional, Tuple


@dataclass(frozen=True)
class RoiSlab:
    """One CIBIL band: inclusive score range and the rate for each work type (% p.a.)."""

    label: str
    min_score: Optional[int]  # None: no lower bound
    max_score: Optional[int]  # None: no upper bound
    salaried: float
    non_salaried: float


@dataclass(frozen=True)
class BankRoiScheme:
    scheme_name: str
    effective_from: Optional[str]
    slabs: Tuple[RoiSlab, ...]
    # Rate for a score of -1 or 0 (new to credit), when the bank lends to them.
    ntc: Optional[RoiSlab] = None


BANK_ROI_SCHEMES: Dict[str, BankRoiScheme] = {
    # Bank of Maharashtra: Maha Super Car Loan (benchmark RLLR + spread).
    "BOM": BankRoiScheme(
        scheme_name="Maha Super Car Loan",
        effective_from=None,
        slabs=(
            RoiSlab("800 & above", 800, None, 7.70, 7.80),
            RoiSlab("776 to 799", 776, 799, 7.90, 8.00),
            RoiSlab("750 to 775", 750, 775, 8.00, 8.10),
            RoiSlab("700 to 749", 700, 749, 8.30, 8.50),
            RoiSlab("650 to 699", 650, 699, 9.85, 10.05),
            RoiSlab("600 to 649", 600, 649, 10.15, 10.50),
            RoiSlab("Below 600", None, 599, 10.90, 12.00),
        ),
        ntc=RoiSlab("-1 or 0 and NTC", None, None, 9.00, 10.50),
    ),
}
