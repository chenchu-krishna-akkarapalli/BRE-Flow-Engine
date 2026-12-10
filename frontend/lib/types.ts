// Wire contract for POST /api/v1/onboarding/evaluate/form, mirroring app/api/schemas/onboarding.py.
// The backend validates with `extra="forbid"`, so a field outside the submitted branch is a 422, not
// a silently ignored key — the payload builder must strip empty values rather than send them.

// HUF is not offered by this wizard. The API still models it; the frontend
// simply never constructs that branch.
export type EntityType = "Individual" | "Company";
export type ProfileType = "Salaried" | "Self-Employed" | "Rental Income" | "Company";

export const BANK_CODES = [
  "BOI", "INDIAN_BANK", "IOB", "BOB", "BOM", "HDFC", "AXIS", "KOTAK",
] as const;
export type BankCode = (typeof BANK_CODES)[number];

export interface IndividualIdentity {
  entityType: "Individual";
  applicantName: string;
  dob: string;
  gender?: "Male" | "Female" | "Other";
  pan: string;
  maritalStatus?: "Married" | "Unmarried";
  citizenshipStatus: "Resident Indian" | "NRI/PIO";
  nriStayPeriod?: number;
  phone: string;
  email: string;
}

export interface CompanyIdentity {
  entityType: "Company";
  applicantName: string;
  companyName: string;
  companyType: "partnership_firm" | "proprietorship" | "private_limited" | "public_limited";
  companyPan: string;
  companyLocation: string;
  contactPersonName: string;
  contactPersonDesignation?: string;
  companyMobile: string;
  companyEmail: string;
  companyEmployees?: number;
}

export type Identity = IndividualIdentity | CompanyIdentity;

export interface AddressStep {
  pincode: string;
  cityName?: string;
  stateName?: string;
  residentDetails: "Owned House" | "Rented House";
  aadhaarNumber?: string;
}

export interface SalariedOccupation {
  profileType: "Salaried";
  employerType?: string;
  tenureBand: "0-6m" | "6m-1y" | "1y-2y" | "2y+";
  prevCompanyName?: string;
  prevCompanyJoining?: string;
  grossSalary: number;
  netSalary?: number;
  salaryMode: "Salary payment mode- Bank Credit" | "Salary payment mode-Cash";
  form16Status: "Payslip" | "Form 16" | "ITR" | "No Income Proof";
  // Years of Form 16 on file — required only when Form 16 is claimed.
  form16Years?: number;
  // Required instead of form16Years when the proof offered is an ITR.
  currentYearItr?: number;
  previousYearItr?: number;
  averageMonthlyIncome?: number;
}

export interface SelfEmployedOccupation {
  profileType: "Self-Employed";
  officeAddressType?: "Same" | "Separate";
  officeAddress?: string;
  officePremisesStatus?: "Owned" | "Rented";
  guarantorStatus?: "Without a Gaurantor" | "With a Gaurantor";
  businessEntityType: string;
  businessProof?: string;
  isRegisteredBusiness?: boolean;
  businessEstablishmentDate?: string;
  currentITRAmount?: number;
  prevITRAmount?: number;
  businessItrAmount?: number;
  // add-on.md §3: the farming branch's own field set. Sent only when
  // businessEntityType is Agriculture; the API rejects them otherwise.
  ownsAgriculturalLand?: boolean;
  agriculturalLandLocation?: string;
  annualAgriculturalIncome?: number;
  agricultureItrFiled?: boolean;
  agriculturalIncomeProof?: string;
}

// add-on.md §7: rent as a top-level category rather than a rider question.
export interface RentalIncomeOccupation {
  profileType: "Rental Income";
  rentalPropertyAddress: string;
  rentalIncomeDocumentation: string;
  currentYearItr?: number;
  previousYearItr?: number;
  rentalBankStatementProvided?: boolean;
  rentalIncomeAmount?: number;
}

export interface CompanyBusiness {
  profileType: "Company";
  companyEstablishmentDate: string;
  companyGstin: string;
  companyCurrentITRAmount: number;
  companyPrevITRAmount: number;
  businessItrAmountCompany: number;
}

export type Occupation =
  | SalariedOccupation
  | SelfEmployedOccupation
  | RentalIncomeOccupation
  | CompanyBusiness;

export interface BankingStep {
  existingAccountBank: string;
  existingCarLoanBank: string;
  loanType: "Auto Loan" | "Personal Loan" | "Home Loan";
  loanAmountRequired?: number;
  tenureMonths?: number;
  bureauCibilScore: number;
  bureauDpd: number;
  bureauLoanEnquiry: boolean;
  bureauCurrentlyOutstanding: number;
  // Omitted by the wizard; the API derives it from the DOB (age + 7).
  bureauAgeAtLastEMI?: number;
  cibilPlScoreToggle: boolean;
  bureauCibilPlScore?: number;
  bureauFlagPL: boolean;
  bureauFlagHome: boolean;
  bureauFlagConsumer: boolean;
  bureauFlagAgri: boolean;
  bureauFlagMSME: boolean;
  bureauFlagAuto: boolean;
  bureauFlagCC: boolean;
  bureauWriteOffAmount: number;
  existingEmi?: number;
}


export interface CoApplicantStep {
  coAppAgeRelation: "None" | "Brother" | "Sister";
  coAppIncomeRelation: "None" | "Father" | "Mother" | "Brother" | "Sister";
  coApplicantName?: string;
  coApplicantDob?: string;
  coApplicantOccupation?: "Salaried" | "Self-Employed";
  coApplicantCurrentItr?: number;
  coApplicantPreviousItr?: number;
}

export interface OnboardingFormRequest {
  identity: Identity;
  address?: AddressStep;
  occupation: Occupation;
  banking: BankingStep;
  coApplicant?: CoApplicantStep;
  assessedAnnualIncome?: number;
  grossAnnualIncome?: number;
}

export interface RejectionReason {
  rule_id: string;
  category: string;
  message: string;
}

export interface RuleOutcome {
  rule_id: string;
  parameter_name: string;
  category: string;
  status: "PASS" | "FAIL";
  user_value: string;
  limit_value: string;
  description: string;
}

export interface BankEvaluationReport {
  is_eligible: boolean;
  passed_rules: RuleOutcome[];
  failed_rules: RuleOutcome[];
}

export interface EvaluationResponse {
  success: boolean;
  status: "APPROVED" | "REJECTED";
  overall_eligible: boolean;
  executed_rules_count: number;
  execution_time_ms: number;
  rejection_reasons: RejectionReason[];
  bank_eligibility: Record<BankCode, boolean>;
  evaluation_report: Record<BankCode, BankEvaluationReport>;
  foir_assessment?: Record<string, BankFoirDetail>;
  application_id: string | null;
  entity_type: EntityType;
  selected_bank: BankCode;
  persisted: boolean;
}


// FastAPI 422 body: {"detail": [{loc, msg, type}, ...]}
export interface ValidationErrorItem {
  loc: (string | number)[];
  msg: string;
  type: string;
}

export interface YearlyIncomeInput {
  total_income: number;
  total_tax_interest_and_fee_payable: number;
  total_other_interest_income: number;
  interest_on_partners_capital: number;
  partner_remuneration: number;
  income_from_capital_gain: number;
  income_from_speculation: number;
}

export interface YearlyIncomeBreakdown {
  total_income: number;
  total_tax_interest_and_fee_payable: number;
  income_from_calc: number;
  total_other_interest_income: number;
  interest_on_partners_capital: number;
  partner_remuneration: number;
  income_from_other_sources: number;
  income_from_capital_gain: number;
  income_from_speculation: number;
  total_passive_deductions: number;
  final_yearly_income: number;
}

export interface Phase1IncomeCalculationRequest {
  current_year: YearlyIncomeInput;
  previous_year: YearlyIncomeInput;
}

export interface Phase1IncomeCalculationResponse {
  current_year_breakdown: YearlyIncomeBreakdown;
  previous_year_breakdown: YearlyIncomeBreakdown;
  income_current_year: number;
  income_previous_year: number;
  average_income: number;
}

export interface BankFoirDetail {
  bank_code: string;
  bank_name: string;
  work_type: "Salaried" | "Self-Employed";
  base_income: number;
  foir_percentage: number;
  foir_based_income: number;
  existing_emi: number;
  final_processed_income: number;
  bracket_description: string;
  notes?: string | null;
  // Phase 3: loan eligibility (only for banks with a configured CIBIL rate table)
  roi_scheme?: string | null;
  roi_cibil_band?: string | null;
  roi_percentage?: number | null;
  tenure_months?: number | null;
  emi_per_lakh?: number | null;
  eligible_loan_amount?: number | null;
  loan_amount_required?: number | null;
  required_emi?: number | null;
  covers_required?: boolean | null;
}

export interface Phase2FoirCalculationResponse {
  average_income: number;
  average_monthly_income: number;
  occupation: string;
  existing_emi: number;
  bank_foir_results: Record<string, BankFoirDetail>;
}

