"""Phase 3: eligible loan amount per bank.

Each bank's rate comes from its CIBIL-band table in
`app/zen_rules/Bank_ROI_Matrix.xlsx` (loaded via `app/constants/bank_roi.py`).
The eligible loan is the largest principal whose EMI, at that rate over the
requested tenure, equals the bank's final processed income:

    EMI(P)   = P * r * (1+r)^n / ((1+r)^n - 1)          r = annual rate / 12
    Eligible = processed_income * ((1+r)^n - 1) / (r * (1+r)^n)

which is the same as the client's worked form,
    Eligible = 1,00,000 * processed_income / EMI(1,00,000).
"""

from typing import Dict, Optional, Tuple

from app.api.schemas.income import BankFoirDetail
from app.constants.bank_roi import BANK_ROI_SCHEMES, BankRoiScheme, RoiSlab

PER_LAKH = 100_000.0
INDIAN_BANK_PREFERRED_NTC_ANNUAL_FLOOR = 1_800_000.0
BOB_NTC_GMI_THRESHOLD = 40_000.0


def monthly_emi(principal: float, annual_rate_pct: float, months: int) -> float:
    """Standard reducing-balance EMI."""
    if principal <= 0 or months <= 0:
        return 0.0
    r = annual_rate_pct / 1200.0
    if r == 0:
        return principal / months
    growth = (1.0 + r) ** months
    return principal * r * growth / (growth - 1.0)


def eligible_principal(processed_income: float, annual_rate_pct: float, months: int) -> float:
    """Largest principal whose EMI equals the processed income."""
    if processed_income <= 0 or months <= 0:
        return 0.0
    r = annual_rate_pct / 1200.0
    if r == 0:
        return processed_income * months
    growth = (1.0 + r) ** months
    return processed_income * (growth - 1.0) / (r * growth)


def _match_ntc_slab(
    scheme: BankRoiScheme,
    gross_monthly_income: Optional[float],
    annual_income: Optional[float],
    is_govt_or_psu: bool,
    is_salaried: bool,
) -> Optional[RoiSlab]:
    """Select the matching NTC (-1 / 0) slab using income and sector context."""
    slabs = scheme.ntc_slabs or ((scheme.ntc,) if scheme.ntc else ())
    fallback: Optional[RoiSlab] = None

    for slab in slabs:
        cond = slab.ntc_condition.strip().lower()
        if cond in ("", "any", "others"):
            fallback = slab
            continue
        if cond == "gmi > 40000" and gross_monthly_income is not None and gross_monthly_income > BOB_NTC_GMI_THRESHOLD:
            return slab
        if cond == "gmi <= 40000" and gross_monthly_income is not None and gross_monthly_income <= BOB_NTC_GMI_THRESHOLD:
            return slab
        if cond == "govt/psu/pensioner or salaried >= 18l" and (
            is_govt_or_psu
            or (is_salaried and annual_income is not None and annual_income >= INDIAN_BANK_PREFERRED_NTC_ANNUAL_FLOOR)
        ):
            return slab

    return fallback or scheme.ntc


def find_roi_slab(
    bank_code: str,
    cibil_score: Optional[int],
    *,
    gross_monthly_income: Optional[float] = None,
    annual_income: Optional[float] = None,
    is_govt_or_psu: bool = False,
    is_salaried: bool = False,
) -> Optional[Tuple[str, RoiSlab]]:
    """Return (scheme name, matching slab) for the score, or None if not configured."""
    scheme = BANK_ROI_SCHEMES.get(bank_code.upper())
    if scheme is None or cibil_score is None:
        return None
    if cibil_score in (-1, 0):
        ntc_slab = _match_ntc_slab(
            scheme,
            gross_monthly_income=gross_monthly_income,
            annual_income=annual_income,
            is_govt_or_psu=is_govt_or_psu,
            is_salaried=is_salaried,
        )
        return (scheme.scheme_name, ntc_slab) if ntc_slab else None
    for slab in scheme.slabs:
        if (slab.min_score is None or cibil_score >= slab.min_score) and (
            slab.max_score is None or cibil_score <= slab.max_score
        ):
            return scheme.scheme_name, slab
    return None


class LoanEligibilityService:
    def apply(
        self,
        detail: BankFoirDetail,
        cibil_score: Optional[int],
        loan_amount_required: Optional[float],
        tenure_months: Optional[int],
        *,
        gross_monthly_income: Optional[float] = None,
        annual_income: Optional[float] = None,
        is_govt_or_psu: bool = False,
    ) -> BankFoirDetail:
        """Return the bank's FOIR detail with its loan-eligibility fields filled in."""
        is_salaried = detail.work_type.lower() == "salaried"
        match = find_roi_slab(
            detail.bank_code,
            cibil_score,
            gross_monthly_income=gross_monthly_income,
            annual_income=annual_income,
            is_govt_or_psu=is_govt_or_psu,
            is_salaried=is_salaried,
        )
        if match is None:
            return detail
        if not tenure_months or tenure_months <= 0:
            return detail

        scheme_name, slab = match
        roi = slab.salaried if is_salaried else slab.non_salaried

        emi_per_lakh = monthly_emi(PER_LAKH, roi, tenure_months)
        eligible = eligible_principal(detail.final_processed_income, roi, tenure_months)

        update: Dict[str, object] = {
            "roi_scheme": scheme_name,
            "roi_cibil_band": slab.label,
            "roi_percentage": roi,
            "tenure_months": tenure_months,
            "emi_per_lakh": round(emi_per_lakh, 2),
            "eligible_loan_amount": round(eligible, 0),
        }
        if loan_amount_required and loan_amount_required > 0:
            update["loan_amount_required"] = loan_amount_required
            update["required_emi"] = round(monthly_emi(loan_amount_required, roi, tenure_months), 2)
            update["covers_required"] = eligible >= loan_amount_required
        return detail.model_copy(update=update)

    def apply_all(
        self,
        results: Dict[str, BankFoirDetail],
        cibil_score: Optional[int],
        loan_amount_required: Optional[float],
        tenure_months: Optional[int],
        *,
        gross_monthly_income: Optional[float] = None,
        annual_income: Optional[float] = None,
        is_govt_or_psu: bool = False,
    ) -> Dict[str, BankFoirDetail]:
        return {
            code: self.apply(
                detail,
                cibil_score,
                loan_amount_required,
                tenure_months,
                gross_monthly_income=gross_monthly_income,
                annual_income=annual_income,
                is_govt_or_psu=is_govt_or_psu,
            )
            for code, detail in results.items()
        }


loan_eligibility_service = LoanEligibilityService()
