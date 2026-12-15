use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct InputRow {
    pub page: u32,
    pub cells: Vec<String>,
    #[serde(default)]
    pub xs: Vec<f32>,
    #[serde(default)]
    pub y0: f32,
    #[serde(default)]
    pub y1: f32,
}

#[derive(Debug, Clone, Serialize)]
pub struct AmountValue {
    pub value: f64,
    pub currency: &'static str,
    pub raw_label: String,
    pub raw_value_string: String,
    pub match_method: &'static str,
    pub confidence: f64,
}

impl AmountValue {
    pub fn from_paise(paise: i64, label: impl Into<String>, method: &'static str, conf: f64) -> Self {
        let value = (paise as f64) / 100.0;
        Self {
            value: (value * 100.0).round() / 100.0,
            currency: "INR",
            raw_label: label.into(),
            raw_value_string: format!("{value:.2}"),
            match_method: method,
            confidence: conf,
        }
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct LineItem {
    pub raw_label: String,
    pub canonical_category: &'static str,
    pub amount: AmountValue,
    pub frequency: &'static str,
    pub page: u32,
}

#[derive(Debug, Clone, Serialize)]
pub struct Period {
    pub period_type: &'static str,
    pub month: Option<String>,
    pub year: Option<i32>,
}

#[derive(Debug, Clone, Serialize)]
pub struct ItemsGroup {
    pub items: Vec<LineItem>,
}

#[derive(Debug, Clone, Serialize)]
pub struct Summary {
    pub gross_salary: Option<AmountValue>,
    pub total_deductions: Option<AmountValue>,
    pub net_pay: Option<AmountValue>,
}

#[derive(Debug, Clone, Serialize)]
pub struct Statement {
    pub period: Period,
    pub earnings: ItemsGroup,
    pub deductions: ItemsGroup,
    pub summary: Summary,
    pub reconciliation: Option<serde_json::Value>,
}

#[derive(Debug, Clone, Serialize)]
pub struct EmployeeInfo {
    pub name: Option<String>,
    pub pan: Option<String>,
    pub uan: Option<String>,
    pub bank_account: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct EmployerInfo {
    pub name: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct GateResult {
    pub status: &'static str,
    pub confidence: f64,
    pub checks_run: usize,
    pub failures: Vec<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct RawLineOut {
    pub page: u32,
    pub segments: Vec<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct RawBlock {
    pub lines: Vec<RawLineOut>,
}

#[derive(Debug, Clone, Serialize)]
pub struct MetadataOut {
    pub page_count: u32,
    pub extraction_status: &'static str,
    pub review_reasons: Vec<String>,
    pub extraction_confidence_overall: f64,
    pub extraction_source: &'static str,
    pub text_source: &'static str,
    pub ocr_low_confidence_tokens: Vec<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct PayslipOutput {
    pub status: &'static str,
    pub statements: Vec<Statement>,
    pub employee: EmployeeInfo,
    pub employer: EmployerInfo,
    pub metadata: MetadataOut,
    pub raw: RawBlock,
}
