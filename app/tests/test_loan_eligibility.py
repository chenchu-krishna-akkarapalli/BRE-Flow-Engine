"""Phase 3: eligible loan amount from the bank's CIBIL rate table."""

import pytest

from app.services.foir_service import foir_service
from app.services.loan_eligibility_service import (
    eligible_principal,
    find_roi_slab,
    loan_eligibility_service,
    monthly_emi,
)


def test_emi_matches_client_example():
    # Rs 1,00,000 at 7% for 60 months -> about Rs 1,980
    assert monthly_emi(100_000, 7.0, 60) == pytest.approx(1980.12, abs=0.01)


def test_eligible_equals_client_formula():
    # 1,00,000 x 16,000 / EMI-per-lakh
    expected = 100_000 * 16_000 / monthly_emi(100_000, 7.0, 60)
    assert eligible_principal(16_000, 7.0, 60) == pytest.approx(expected, rel=1e-9)
    assert eligible_principal(16_000, 7.0, 60) == pytest.approx(808_032, abs=1)


@pytest.mark.parametrize(
    "score, band, salaried, non_salaried",
    [
        (900, "800 & above", 7.70, 7.80),
        (800, "800 & above", 7.70, 7.80),
        (799, "776 to 799", 7.90, 8.00),
        (776, "776 to 799", 7.90, 8.00),
        (775, "750 to 775", 8.00, 8.10),
        (750, "750 to 775", 8.00, 8.10),
        (749, "700 to 749", 8.30, 8.50),
        (700, "700 to 749", 8.30, 8.50),
        (699, "650 to 699", 9.85, 10.05),
        (650, "650 to 699", 9.85, 10.05),
        (649, "600 to 649", 10.15, 10.50),
        (600, "600 to 649", 10.15, 10.50),
        (599, "Below 600", 10.90, 12.00),
        (300, "Below 600", 10.90, 12.00),
        (-1, "-1 or 0 and NTC", 9.00, 10.50),
        (0, "-1 or 0 and NTC", 9.00, 10.50),
    ],
)
def test_bom_cibil_bands(score, band, salaried, non_salaried):
    scheme, slab = find_roi_slab("BOM", score)
    assert scheme == "Maha Super Car Loan"
    assert (slab.label, slab.salaried, slab.non_salaried) == (band, salaried, non_salaried)


def test_unconfigured_bank_left_untouched():
    assert find_roi_slab("UNKNOWN_BANK", 801) is None
    result = foir_service.calculate_phase2_foir(26_000 * 12, "Salaried", 0)
    unknown_detail = result.bank_foir_results["BOM"].model_copy(update={"bank_code": "UNKNOWN_BANK"})
    detail = loan_eligibility_service.apply(unknown_detail, 801, 500_000, 60)
    assert detail.eligible_loan_amount is None
    assert detail.roi_percentage is None


@pytest.mark.parametrize(
    "bank_code, score, expected_band, expected_salaried, expected_non_salaried",
    [
        ("BOB", 780, "771 & above", 7.90, 7.90),
        ("BOB", 760, "751 to 770", 7.95, 7.95),
        ("BOB", 730, "726 to 750", 8.30, 8.30),
        ("BOI", 845, "840 & above", 7.85, 7.85),
        ("BOI", 810, "800 to 824", 7.85, 7.85),
        ("BOI", 770, "760 to 799", 8.30, 8.30),
        ("BOI", 740, "725 to 759", 8.75, 8.75),
        ("BOI", 710, "700 to 724", 9.05, 9.05),
        ("BOI", 680, "Below 700 (Review)", 10.25, 10.25),
        ("INDIAN_BANK", 805, "800 & above", 7.80, 7.80),
        ("INDIAN_BANK", 780, "772 to 799", 7.80, 7.80),
        ("INDIAN_BANK", 760, "751 to 771", 7.85, 7.85),
        ("INDIAN_BANK", 740, "730 to 750", 8.30, 8.30),
        ("INDIAN_BANK", 715, "701 to 729", 8.50, 8.50),
        ("INDIAN_BANK", 690, "700 and below", 9.10, 9.10),
        ("IOB", 810, "800 & above (CIC-1)", 7.85, 7.85),
        ("IOB", 785, "775 to 799 (CIC-2)", 7.90, 7.90),
        ("IOB", 760, "750 to 774 (CIC-3)", 7.95, 7.95),
        ("IOB", 735, "725 to 749 (CIC-4)", 8.00, 8.00),
        ("IOB", 710, "700 to 724 (CIC-5)", 8.10, 8.10),
        ("IOB", 690, "680 to 699 (CIC-6)", 8.85, 8.85),
        ("HDFC", 801, "Flat 8.00% (All CIBIL)", 8.00, 8.00),
        ("HDFC", 620, "Flat 8.00% (All CIBIL)", 8.00, 8.00),
        ("AXIS", 750, "Flat 8.00% (All CIBIL)", 8.00, 8.00),
        ("KOTAK", 680, "Flat 8.00% (All CIBIL)", 8.00, 8.00),
    ],
)
def test_all_eight_banks_cibil_bands(bank_code, score, expected_band, expected_salaried, expected_non_salaried):
    match = find_roi_slab(bank_code, score)
    assert match is not None
    _, slab = match
    assert (slab.label, slab.salaried, slab.non_salaried) == (
        expected_band,
        expected_salaried,
        expected_non_salaried,
    )


def test_out_of_range_scores_return_none():
    assert find_roi_slab("BOB", 725) is None
    assert find_roi_slab("IOB", 679) is None


def test_ntc_conditions_for_bob_and_indian_bank():
    _, bob_high = find_roi_slab("BOB", -1, gross_monthly_income=50_000)
    _, bob_low = find_roi_slab("BOB", -1, gross_monthly_income=35_000)
    assert bob_high.salaried == 8.50
    assert bob_low.salaried == 9.05

    _, ib_govt = find_roi_slab("INDIAN_BANK", -1, is_govt_or_psu=True, is_salaried=True)
    _, ib_18l = find_roi_slab("INDIAN_BANK", -1, annual_income=1_800_000, is_salaried=True)
    _, ib_other = find_roi_slab("INDIAN_BANK", -1, annual_income=600_000, is_salaried=True)
    assert ib_govt.salaried == 8.00
    assert ib_18l.salaried == 8.00
    assert ib_other.salaried == 8.50


def test_apply_all_populates_all_eight_partner_banks():
    result = foir_service.calculate_phase2_foir(50_000 * 12, "Salaried", 0)
    updated = loan_eligibility_service.apply_all(result.bank_foir_results, 801, 500_000, 60)

    for bank in ("BOM", "BOB", "BOI", "INDIAN_BANK", "IOB", "HDFC", "AXIS", "KOTAK"):
        assert updated[bank].roi_percentage is not None
        assert updated[bank].eligible_loan_amount is not None
        assert updated[bank].eligible_loan_amount > 0

    for bank in ("HDFC", "AXIS", "KOTAK"):
        assert updated[bank].roi_percentage == 8.00


def test_sagar_case_at_bom():
    # Net Rs 26,000, no EMI, CIBIL 801, wants Rs 5 lakh over 60 months.
    result = foir_service.calculate_phase2_foir(26_000 * 12, "Salaried", 0)
    bom = loan_eligibility_service.apply(result.bank_foir_results["BOM"], 801, 500_000, 60)

    assert bom.final_processed_income == pytest.approx(15_600)
    assert bom.roi_percentage == 7.70
    assert bom.emi_per_lakh == pytest.approx(monthly_emi(100_000, 7.70, 60), abs=0.01)
    assert bom.eligible_loan_amount == pytest.approx(
        round(100_000 * 15_600 / monthly_emi(100_000, 7.70, 60)), abs=1
    )
    assert bom.required_emi == pytest.approx(5 * bom.emi_per_lakh, abs=0.05)
    assert bom.covers_required is True


def test_non_salaried_rate_and_shortfall():
    result = foir_service.calculate_phase2_foir(26_000 * 12, "Self-Employed", 0)
    bom = loan_eligibility_service.apply(result.bank_foir_results["BOM"], 801, 10_00_000, 60)
    assert bom.roi_percentage == 7.80
    assert bom.covers_required is False


def test_no_tenure_means_no_eligibility():
    result = foir_service.calculate_phase2_foir(26_000 * 12, "Salaried", 0)
    bom = loan_eligibility_service.apply(result.bank_foir_results["BOM"], 801, 500_000, None)
    assert bom.eligible_loan_amount is None
