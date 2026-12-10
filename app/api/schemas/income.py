"""Schemas for Phase 1 Document-Based Income Assessment (ITR + COI)."""

from typing import Any, Dict, Optional
from pydantic import BaseModel, ConfigDict, Field


class YearlyIncomeInput(BaseModel):
    """Input fields extracted from a single year's ITR and COI documents."""

    # From ITR
    total_income: float = Field(
        default=0.0,
        description="Total annual income reported in ITR (taxable_income_and_tax_details.total_income)",
    )
    total_tax_interest_and_fee_payable: float = Field(
        default=0.0,
        description="Total tax, interest and fee payable from ITR",
    )

    # From COI
    total_other_interest_income: float = Field(
        default=0.0,
        description="Total income from other sources before operational exclusions",
    )
    interest_on_partners_capital: float = Field(
        default=0.0,
        description="Interest on partner's capital (exempt from other sources deduction)",
    )
    partner_remuneration: float = Field(
        default=0.0,
        description="Partner remuneration (exempt from other sources deduction)",
    )
    income_from_capital_gain: float = Field(
        default=0.0,
        description="Total capital gains income from COI to be deducted",
    )
    income_from_speculation: float = Field(
        default=0.0,
        description="Speculation (intraday) business result from COI; a loss is not deducted",
    )

    model_config = ConfigDict(extra="ignore")


class YearlyIncomeBreakdown(BaseModel):
    """Audit breakdown for a single tax year's income computation."""

    total_income: float
    total_tax_interest_and_fee_payable: float
    # income_from_calc = total_income - total_tax_interest_and_fee_payable
    income_from_calc: float

    total_other_interest_income: float
    interest_on_partners_capital: float
    partner_remuneration: float
    # income_from_other_sources = total_other_interest_income - (interest_on_partners_capital + partner_remuneration)
    income_from_other_sources: float

    income_from_capital_gain: float
    # income_from_speculation = max(0, speculation result): only a profit is deducted
    income_from_speculation: float = 0.0
    # total_deductions = income_from_other_sources + income_from_capital_gain + income_from_speculation
    total_passive_deductions: float

    # final_yearly_income = income_from_calc - total_passive_deductions
    final_yearly_income: float

    model_config = ConfigDict(extra="ignore")


class Phase1IncomeCalculationRequest(BaseModel):
    """Request envelope carrying current and previous year document values."""

    current_year: YearlyIncomeInput
    previous_year: YearlyIncomeInput

    model_config = ConfigDict(extra="ignore")


class Phase1IncomeCalculationResponse(BaseModel):
    """Audited result of Phase 1 2-year income calculation."""

    current_year_breakdown: YearlyIncomeBreakdown
    previous_year_breakdown: YearlyIncomeBreakdown
    income_current_year: float
    income_previous_year: float
    # average_income = (income_current_year + income_previous_year) / 2
    average_income: float

    model_config = ConfigDict(extra="ignore")


# --------------------------------------------------------------------------- #
# Phase 2: FOIR & Final Processed Income Schemas
# --------------------------------------------------------------------------- #


class BankFoirDetail(BaseModel):
    """Detailed FOIR assessment for a specific bank."""

    bank_code: str
    bank_name: str
    work_type: str = Field(description="Salaried or Self-Employed")
    base_income: float = Field(
        description="Monthly base income used (average_income / 12)"
    )
    foir_percentage: float = Field(description="FOIR ratio applied (e.g. 0.60 for 60%)")
    foir_based_income: float = Field(
        description="Income capacity under FOIR: base_income * foir_percentage"
    )
    existing_emi: float = Field(default=0.0, description="Existing EMI amount deducted")
    final_processed_income: float = Field(
        description="Final processed income: foir_based_income - existing_emi"
    )
    bracket_description: str = Field(
        description="Policy tier matched from FOIR Calculation sheet"
    )
    notes: Optional[str] = None

    # Phase 3: loan eligibility. Filled only for banks whose CIBIL rate table is
    # configured (app/constants/bank_roi.py) and when a tenure was given.
    roi_scheme: Optional[str] = None
    roi_cibil_band: Optional[str] = None
    roi_percentage: Optional[float] = Field(default=None, description="Annual rate, e.g. 7.70")
    tenure_months: Optional[int] = None
    emi_per_lakh: Optional[float] = Field(default=None, description="EMI on Rs 1,00,000")
    eligible_loan_amount: Optional[float] = Field(
        default=None,
        description="Largest loan whose EMI equals final_processed_income",
    )
    loan_amount_required: Optional[float] = None
    required_emi: Optional[float] = Field(default=None, description="EMI on the loan requested")
    covers_required: Optional[bool] = None

    model_config = ConfigDict(extra="ignore")


class Phase2FoirCalculationRequest(BaseModel):
    """Request for Phase 2 Bank-specific FOIR calculation."""

    average_income: float = Field(
        ge=0.0, description="Net 2-Year Average Income derived from Phase 1"
    )
    categorization_income: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Optional Gross Annual Income used to categorize bank FOIR tiers",
    )
    occupation: str = Field(
        default="Self-Employed",
        description="Applicant profile: 'Salaried' or 'Self-Employed'",
    )
    existing_emi: float = Field(
        default=0.0, ge=0.0, description="Existing monthly/annual EMI obligations"
    )

    model_config = ConfigDict(extra="ignore")


class Phase2FoirCalculationResponse(BaseModel):
    """Response containing Phase 2 FOIR calculations for all partner banks."""

    average_income: float
    average_monthly_income: float
    occupation: str
    existing_emi: float
    bank_foir_results: Dict[str, BankFoirDetail]

    model_config = ConfigDict(extra="ignore")

