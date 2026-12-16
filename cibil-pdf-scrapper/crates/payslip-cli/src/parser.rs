use crate::gate;
use crate::model::{
    AmountValue, EmployeeInfo, EmployerInfo, ItemsGroup, LineItem, MetadataOut, PayslipOutput,
    Period, RawBlock, RawLineOut, Statement, Summary,
};
use crate::table::CellRow;
use regex::Regex;
use std::sync::OnceLock;

const MONTHS: [&str; 12] = [
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
];

fn cap_month(idx: usize) -> String {
    let m = MONTHS[idx];
    let mut chars = m.chars();
    match chars.next() {
        Some(first) => first.to_uppercase().collect::<String>() + chars.as_str(),
        None => String::new(),
    }
}

fn month_year_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)\b(jan(?:uary)?|feb(?:ruary|uary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember|t)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)[\s,./'|-]*((?:19|20)\d{2}|'\d{2}|\d{2})\b")
            .unwrap()
    })
}

fn numeric_date_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"\b(?:0?[1-9]|[12]\d|3[01])[./-](0?[1-9]|1[0-2])[./-]((?:19|20)\d{2})\b")
            .unwrap()
    })
}

fn month_year_num_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\b(0?[1-9]|1[0-2])[./-]((?:19|20)\d{2})\b").unwrap())
}

fn amount_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)^\s*(?:rs\.?|inr|₹)?\s*(\(?-?\d[\d,]*(?:\.\d{1,2})?-?\)?)\s*$").unwrap()
    })
}

fn inline_amount_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)(?:rs\.?|inr|₹)?\s*(\(?-?\d[\d,]*(?:\.\d{1,2})?-?\)?)\s*$").unwrap()
    })
}

fn pan_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\b([A-Z]{5}[0-9]{4}[A-Z])\b").unwrap())
}

fn uan_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\b(\d{12})\b").unwrap())
}

fn acct_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)\b([X*\d]{6,20})\b").unwrap())
}

pub fn parse_amount_paise(text: &str) -> Option<i64> {
    let cap = amount_re().captures(text.trim())?;
    let mut raw = cap.get(1)?.as_str().trim().to_string();
    let mut neg = false;
    if raw.starts_with('(') && raw.ends_with(')') {
        neg = true;
        raw = raw[1..raw.len() - 1].trim().to_string();
    }
    if raw.starts_with('-') {
        neg = true;
        raw = raw[1..].trim().to_string();
    }
    if raw.ends_with('-') {
        neg = true;
        raw = raw[..raw.len() - 1].trim().to_string();
    }
    let cleaned = raw.replace(',', "");
    let val: f64 = cleaned.parse().ok()?;
    let paise = (val * 100.0).round() as i64;
    Some(if neg { -paise } else { paise })
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Section {
    Working,
    Earnings,
    Deductions,
    Perks,
}

#[derive(Debug, Clone, Default)]
struct ColumnProfile {
    skip_xs: Vec<f32>,
    payable_x: Option<f32>,
    actual_x: Option<f32>,
    this_month_x: Option<f32>,
    arrears_x: Option<f32>,
    amount_x: Option<f32>,
}

impl ColumnProfile {
    fn from_header(row: &CellRow) -> Self {
        let mut prof = Self::default();
        for (idx, (cell, &x)) in row.cells.iter().zip(row.xs.iter()).enumerate() {
            let up = cell.to_ascii_uppercase();
            if up.contains("YTD")
                || up.contains("YEAR TO DATE")
                || up.contains("ANNUAL")
                || up.contains("CTC")
                || up.contains("PROJECTED")
                || up.contains("FIXED")
                || up.contains("CUMULATIVE")
                || up.contains("REFERENCE")
                || up == "RATE"
                || up == "BASE"
                || up == "STD RATE"
            {
                prof.skip_xs.push(x);
            } else if up.contains("PAYABLE") || (idx > 0 && (up == "TOTAL" || up.contains("NET TOTAL"))) {
                prof.payable_x = Some(x);
            } else if up.contains("ACTUAL") {
                prof.actual_x = Some(x);
            } else if up.contains("THIS MONTH") || up == "MONTHLY" {
                prof.this_month_x = Some(x);
            } else if up.contains("ARREAR") {
                prof.arrears_x = Some(x);
            } else if idx > 0
                && (up.contains("AMOUNT")
                    || up.contains("EARNED")
                    || up.contains("CURRENT")
                    || up.contains("RUPEES")
                    || up == "RS"
                    || up == "RS."
                    || up == "INR")
                && prof.amount_x.is_none()
            {
                prof.amount_x = Some(x);
            }
        }
        // When both Payable and Actual columns are present (e.g. "Earnings | Actual | Payable"),
        // treat Actual as skipped so Payable is always selected.
        if prof.payable_x.is_some() {
            if let Some(ax) = prof.actual_x {
                prof.skip_xs.push(ax);
            }
        }
        prof
    }

    fn has_headers(&self) -> bool {
        !self.skip_xs.is_empty()
            || self.payable_x.is_some()
            || self.this_month_x.is_some()
            || self.arrears_x.is_some()
            || self.amount_x.is_some()
    }

    fn is_skipped_x(&self, x: f32) -> bool {
        if self.skip_xs.is_empty() {
            return false;
        }
        let min_skip = self
            .skip_xs
            .iter()
            .map(|sx| (sx - x).abs())
            .fold(f32::INFINITY, f32::min);
        let min_keep = [self.payable_x, self.this_month_x, self.arrears_x, self.amount_x]
            .into_iter()
            .flatten()
            .map(|kx| (kx - x).abs())
            .fold(f32::INFINITY, f32::min);
        min_skip < 35.0 && min_skip < min_keep
    }
}

fn is_working_header(text: &str) -> bool {
    let up = text.trim().to_ascii_uppercase();
    up.starts_with("WORKING DETAIL")
        || up.starts_with("ATTENDANCE")
        || up.starts_with("LEAVE DETAIL")
}

fn is_perks_header(text: &str) -> bool {
    let up = text.trim().to_ascii_uppercase();
    up.starts_with("PERKS")
        || up.starts_with("OTHER INCOME")
        || up.starts_with("EXEMPTION")
        || up.starts_with("EMPLOYER CONTRIBUTION")
}

fn is_earnings_header(text: &str) -> bool {
    let up = text.trim().trim_end_matches(':').trim().to_ascii_uppercase();
    (up == "EARNING" || up == "EARNINGS" || up == "EARNING DETAILS" || up == "EMOLUMENTS")
        || ((up.starts_with("EARNING") || up.starts_with("EMOLUMENT"))
            && !up.contains("TOTAL")
            && !up.contains("GROSS"))
}

fn is_deductions_header(text: &str) -> bool {
    let up = text.trim().trim_end_matches(':').trim().to_ascii_uppercase();
    up == "DEDUCTION"
        || up == "DEDUCTIONS"
        || up == "DEDUCTION DETAILS"
        || up == "CONTRIBUTIONS"
        || up == "CONTRIBUTION"
        || up == "RECOVERIES"
        || up == "RECOVERY"
}

fn is_gross_total_label(lbl: &str) -> bool {
    let up = lbl.trim().to_ascii_uppercase();
    up.starts_with("TOTAL EARNING")
        || up.starts_with("GROSS EARNING")
        || up.starts_with("GROSS INCOME")
        || up.starts_with("GROSS SALARY")
        || up.starts_with("GROSS PAY")
        || up.starts_with("TOTAL GROSS")
}

fn is_deduction_total_label(lbl: &str) -> bool {
    let up = lbl.trim().to_ascii_uppercase();
    up.starts_with("TOTAL DEDUCTION")
        || up.starts_with("GROSS DED")
        || up.starts_with("TOTAL CONTRIBUTION")
        || up.starts_with("TOTAL RECOVERY")
}

fn is_net_pay_label(lbl: &str) -> bool {
    let up = lbl.trim().to_ascii_uppercase();
    up.starts_with("NET PAY")
        || up.starts_with("NET SALARY")
        || up.starts_with("NET AMOUNT")
        || up.starts_with("TAKE HOME")
}

fn is_stop_table(lbl: &str) -> bool {
    let up = lbl.trim().to_ascii_uppercase();
    up.starts_with("IN WORDS")
        || up.starts_with("RUPEES ")
        || up.starts_with("NOTE:")
        || up.starts_with("NOTE :")
        || up.starts_with("DAYS IN MONTH")
        || up.starts_with("THIS IS COMPUTER GENERATED")
        || up.starts_with("INCOME TAX WORKSHEET")
        || up.starts_with("TAX WORKING")
        || up.starts_with("DEDUCTION UNDER CHAPTER VI-A")
        || up.starts_with("TAXABLE HRA")
        || up.starts_with("TDS DEDUCTED")
}

fn is_excluded_date_context(up: &str) -> bool {
    up.contains("DOB")
        || up.contains("DATE OF BIRTH")
        || up.contains("DOJ")
        || up.contains("DATE OF JOINING")
        || up.contains("JOINING")
        || up.contains("APPOINTMENT")
        || up.contains("RETIREMENT")
        || up.contains("INCREMENT")
        || up.contains("W.E.F")
        || up.contains("PRINT DATE")
        || up.contains("FINANCIAL YEAR")
        || up.contains("ASSESSMENT")
}

fn filtered_period_text(row: &CellRow) -> (String, bool) {
    let joined_up = row.joined().to_ascii_uppercase();
    let positive = joined_up.contains("PAYSLIP")
        || joined_up.contains("PAY SLIP")
        || joined_up.contains("SALARY SLIP")
        || joined_up.contains("PAY PERIOD")
        || joined_up.contains("PAY MONTH")
        || joined_up.contains("FOR THE MONTH");
    let mut kept: Vec<&str> = Vec::new();
    let mut idx = 0;
    while idx < row.cells.len() {
        let cell = row.cells[idx].as_str();
        let up = cell.to_ascii_uppercase();
        if is_excluded_date_context(&up) {
            if !cell.contains(':') && idx + 1 < row.cells.len() {
                idx += 2;
                continue;
            }
            idx += 1;
            continue;
        }
        kept.push(cell);
        idx += 1;
    }
    (kept.join(" | "), positive)
}

fn extract_period(rows: &[CellRow]) -> Period {
    let mut items: Vec<(u8, String, bool)> = Vec::new();
    for (pos_idx, row) in rows.iter().take(35).enumerate() {
        let (text, positive) = filtered_period_text(row);
        if text.trim().is_empty() {
            continue;
        }
        let up = text.to_ascii_uppercase();
        let prio = if positive {
            0
        } else if up.contains("MONTH") || up.contains("PERIOD") || pos_idx < 10 {
            1
        } else {
            2
        };
        items.push((prio, text, positive));
    }
    items.sort_by_key(|item| item.0);

    for (_, text, _) in &items {
        if let Some(cap) = month_year_re().captures(text) {
            let m_raw = cap.get(1).unwrap().as_str().to_ascii_lowercase();
            let prefix = &m_raw[..3];
            let yr_raw = cap.get(2).unwrap().as_str().trim_start_matches('\'');
            let yr: i32 = if yr_raw.len() == 4 {
                yr_raw.parse().unwrap_or(0)
            } else {
                2000 + yr_raw.parse::<i32>().unwrap_or(0)
            };
            if (2000..=2099).contains(&yr) {
                if let Some(m_idx) = MONTHS.iter().position(|m| m.starts_with(prefix)) {
                    return Period {
                        period_type: "monthly",
                        month: Some(cap_month(m_idx)),
                        year: Some(yr),
                    };
                }
            }
        }
    }

    for (_, text, positive) in &items {
        if let Some(cap) = numeric_date_re().captures(text).or_else(|| month_year_num_re().captures(text)) {
            let m_num: usize = cap.get(1).unwrap().as_str().parse().unwrap_or(0);
            let yr: i32 = cap.get(2).unwrap().as_str().parse().unwrap_or(0);
            if (1..=12).contains(&m_num) && (*positive || (2020..=2099).contains(&yr)) && (2000..=2099).contains(&yr) {
                return Period {
                    period_type: "monthly",
                    month: Some(cap_month(m_num - 1)),
                    year: Some(yr),
                };
            }
        }
    }

    Period {
        period_type: "monthly",
        month: None,
        year: None,
    }
}

fn cell_after_label(rows: &[CellRow], pat: &Regex) -> Option<String> {
    for row in rows {
        for (i, cell) in row.cells.iter().enumerate() {
            if pat.is_match(cell) {
                if let Some((_, after)) = cell.split_once(':') {
                    let t = after.trim();
                    if !t.is_empty() {
                        return Some(t.to_string());
                    }
                }
                if let Some(next) = row.cells.get(i + 1) {
                    let t = next.trim().trim_start_matches(':').trim();
                    if !t.is_empty() {
                        return Some(t.to_string());
                    }
                }
            }
        }
    }
    None
}

fn extract_identity(rows: &[CellRow]) -> (EmployeeInfo, EmployerInfo) {
    let emp_lbl = Regex::new(r"(?i)\b(?:employee|emp\.?|staff|associate)\s*name\b").unwrap();
    let emp_reject = Regex::new(r"(?i)\b(?:pan|uan|code|id|dob|gender|department|beneficiary)\b").unwrap();
    let mut emp_name = cell_after_label(rows, &emp_lbl);
    if let Some(ref name) = emp_name {
        if let Some(idx) = name.find("Beneficiary") {
            emp_name = Some(name[..idx].trim().to_string());
        }
    }
    if emp_name.as_ref().is_some_and(|n| emp_reject.is_match(n)) {
        emp_name = None;
    }

    let full_text: String = rows.iter().map(|r| r.joined()).collect::<Vec<_>>().join("\n");
    let pan = pan_re().captures(&full_text).map(|c| c.get(1).unwrap().as_str().to_string());

    let uan_lbl = Regex::new(r"(?i)\buan\b").unwrap();
    let uan = cell_after_label(rows, &uan_lbl)
        .and_then(|s| uan_re().captures(&s).map(|c| c.get(1).unwrap().as_str().to_string()));

    let acct_lbl = Regex::new(r"(?i)\b(?:bank\s*a/?c|account\s*(?:no|number)|a/?c\s*no)\b").unwrap();
    let bank_account = cell_after_label(rows, &acct_lbl)
        .and_then(|s| acct_re().captures(&s).map(|c| c.get(1).unwrap().as_str().to_string()));

    let employer_lbl = Regex::new(r"(?i)\b(?:name\s+of\s+establishment|employer\s*name|company\s*name)\b").unwrap();
    let company_hint = Regex::new(
        r"(?i)\b(?:pvt\.?|private|ltd\.?|limited|llp|inc\.?|corp\.?|bank|technologies|solutions|services|enterprises|nigam|industries|government|department)\b",
    )
    .unwrap();
    let mut employer_name = cell_after_label(rows, &employer_lbl);
    if employer_name.is_none() {
        for row in rows.iter().take(8) {
            if let Some(first) = row.cells.first() {
                let t = first.trim();
                let up = t.to_ascii_uppercase();
                if company_hint.is_match(t) && !up.contains("PAYSLIP") && !up.contains("SALARY SLIP") {
                    employer_name = Some(t.to_string());
                    break;
                }
            }
        }
    }

    (
        EmployeeInfo {
            name: emp_name,
            pan,
            uan,
            bank_account,
        },
        EmployerInfo {
            name: employer_name,
        },
    )
}

fn row_label_and_paise(row: &CellRow, profile: &ColumnProfile) -> Option<(String, i64)> {
    if row.cells.is_empty() {
        return None;
    }
    if row.cells.len() == 1 {
        let cap = inline_amount_re().captures(&row.cells[0])?;
        let full = cap.get(0)?;
        let paise = parse_amount_paise(cap.get(1)?.as_str())?;
        let lbl = row.cells[0][..full.start()].trim_matches(|c: char| " :-|".contains(c));
        if lbl.is_empty() {
            return None;
        }
        return Some((lbl.to_string(), paise));
    }

    let lbl = row.cells[0].trim_matches(|c: char| " :-".contains(c));
    if lbl.is_empty() || parse_amount_paise(lbl).is_some() {
        return None;
    }

    // Collect candidate numeric cells after the label, respecting skipped columns.
    let mut candidates: Vec<(usize, f32, i64)> = Vec::new();
    for idx in 1..row.cells.len() {
        let x = row.xs.get(idx).copied().unwrap_or(idx as f32 * 100.0);
        if profile.is_skipped_x(x) {
            continue;
        }
        if let Some(p) = parse_amount_paise(&row.cells[idx]) {
            candidates.push((idx, x, p));
        }
    }
    if candidates.is_empty() {
        return None;
    }

    // If a preferred column header ("Payable" or "Total") exists, pick the candidate closest to it.
    if let Some(pref_x) = profile.payable_x {
        if let Some((_, _, p)) = candidates
            .iter()
            .min_by(|a, b| (a.1 - pref_x).abs().partial_cmp(&(b.1 - pref_x).abs()).unwrap())
        {
            return Some((lbl.to_string(), *p));
        }
    }

    // When both "This month" and "Arrears" columns are present, sum their values for the row
    // so Gross Earnings (This month + Arrears) reconciles deterministically.
    if profile.this_month_x.is_some() && profile.arrears_x.is_some() {
        let sum: i64 = candidates.iter().map(|(_, _, p)| *p).sum();
        return Some((lbl.to_string(), sum));
    }

    if let Some(pref_x) = profile.amount_x {
        if let Some((_, _, p)) = candidates
            .iter()
            .min_by(|a, b| (a.1 - pref_x).abs().partial_cmp(&(b.1 - pref_x).abs()).unwrap())
        {
            return Some((lbl.to_string(), *p));
        }
    }

    Some((lbl.to_string(), candidates[0].2))
}

fn is_header_continuation(row: &CellRow) -> bool {
    row.cells.len() >= 2
        && row.cells.iter().all(|c| parse_amount_paise(c).is_none())
        && row.cells.iter().any(|c| {
            let up = c.to_ascii_uppercase();
            up.contains("AMOUNT")
                || up.contains("YTD")
                || up.contains("PAYABLE")
                || up.contains("ACTUAL")
                || up.contains("THIS MONTH")
                || up.contains("ARREAR")
                || up.contains("FIXED")
                || up == "RATE"
                || up == "MONTHLY"
                || up == "TOTAL"
        })
}

pub fn parse_payslip(rows: &[CellRow], page_count: u32, text_source: &'static str) -> PayslipOutput {
    let mut section: Option<Section> = None;
    let mut profile = ColumnProfile::default();
    let mut has_section_headers = false;

    let mut earnings_items: Vec<LineItem> = Vec::new();
    let mut deductions_items: Vec<LineItem> = Vec::new();
    let mut gross: Option<AmountValue> = None;
    let mut total_deductions: Option<AmountValue> = None;
    let mut net_pay: Option<AmountValue> = None;

    for row in rows {
        let first = row.cells.first().map(|s| s.trim()).unwrap_or("");
        let joined_up = row.joined().to_ascii_uppercase();
        if joined_up.contains("INCOME TAX WORKSHEET") || joined_up.starts_with("TAX WORKING") {
            break;
        }
        if is_stop_table(first) {
            section = None;
            profile = ColumnProfile::default();
            continue;
        }

        // Net Pay can sit anywhere outside or below tables.
        if row.cells.iter().any(|c| is_net_pay_label(c)) {
            // Find the net pay cell index and grab its trailing/adjacent amount.
            if let Some(pos) = row.cells.iter().position(|c| is_net_pay_label(c)) {
                let mut net_p = None;
                for c in &row.cells[(pos + 1)..] {
                    if let Some(p) = parse_amount_paise(c) {
                        net_p = Some(p);
                        break;
                    }
                }
                if net_p.is_none() {
                    if let Some((_, p)) = row_label_and_paise(row, &ColumnProfile::default()) {
                        net_p = Some(p);
                    }
                }
                if let Some(p) = net_p {
                    if net_pay.is_none() {
                        net_pay = Some(AmountValue::from_paise(p, row.cells[pos].clone(), "rust_rule", 0.95));
                    }
                    continue;
                }
            }
        }

        if is_working_header(first) {
            section = Some(Section::Working);
            profile = ColumnProfile::default();
            continue;
        }
        if is_perks_header(first) {
            section = Some(Section::Perks);
            profile = ColumnProfile::default();
            continue;
        }
        if is_earnings_header(first) {
            has_section_headers = true;
            section = Some(Section::Earnings);
            profile = ColumnProfile::from_header(row);
            continue;
        }
        if is_deductions_header(first) {
            has_section_headers = true;
            section = Some(Section::Deductions);
            profile = ColumnProfile::from_header(row);
            continue;
        }

        if matches!(section, Some(Section::Earnings | Section::Deductions)) && is_header_continuation(row) {
            let next_prof = ColumnProfile::from_header(row);
            if next_prof.has_headers() {
                profile = next_prof;
            }
            continue;
        }

        if !has_section_headers || matches!(section, None | Some(Section::Working) | Some(Section::Perks)) {
            continue;
        }

        // Use the same column profile for items and summaries. With no
        // named column, the last non-YTD value is the printed grand total.
        if is_gross_total_label(first) || is_deduction_total_label(first) {
            let val = if profile.payable_x.is_some() || profile.amount_x.is_some() {
                row_label_and_paise(row, &profile).map(|(_, p)| p)
            } else {
                (1..row.cells.len()).rev().find_map(|idx| {
                    let x = row.xs.get(idx).copied().unwrap_or(idx as f32 * 100.0);
                    if profile.is_skipped_x(x) {
                        None
                    } else {
                        parse_amount_paise(&row.cells[idx])
                    }
                })
            };
            let target = if is_gross_total_label(first) { &mut gross } else { &mut total_deductions };
            if let Some(p) = val {
                target.get_or_insert_with(|| AmountValue::from_paise(p, first, "rust_rule", 0.95));
            }
            section = None;
            continue;
        }

        let Some((lbl, paise)) = row_label_and_paise(row, &profile) else {
            continue;
        };

        let up_lbl = lbl.to_ascii_uppercase();
        if up_lbl == "TOTAL" {
            match section {
                Some(Section::Earnings) => {
                    if gross.is_none() {
                        gross = Some(AmountValue::from_paise(paise, lbl, "rust_rule", 0.95));
                    }
                    section = None;
                }
                Some(Section::Deductions) => {
                    if total_deductions.is_none() {
                        total_deductions = Some(AmountValue::from_paise(paise, lbl, "rust_rule", 0.95));
                    }
                    section = None;
                }
                _ => {}
            }
            continue;
        }

        if up_lbl.contains("EMPLOYER")
            || up_lbl.contains("YTD")
            || up_lbl.contains("YEAR TO DATE")
            || up_lbl.contains("ANNUAL")
            || up_lbl.contains("CTC")
        {
            continue;
        }
        if paise == 0 {
            continue;
        }

        let item = LineItem {
            raw_label: lbl.clone(),
            canonical_category: "rust_extracted",
            amount: AmountValue::from_paise(paise, lbl, "rust_rule", 0.95),
            frequency: "monthly",
            page: row.page,
        };
        match section {
            Some(Section::Earnings) => earnings_items.push(item),
            Some(Section::Deductions) => deductions_items.push(item),
            _ => {}
        }
    }

    if net_pay.is_none() {
        if let (Some(ref g), Some(ref d)) = (&gross, &total_deductions) {
            let np = ((g.value - d.value) * 100.0).round() as i64;
            net_pay = Some(AmountValue::from_paise(
                np,
                "NET PAY",
                "computed_from_gross_minus_deductions",
                0.85,
            ));
        }
    }

    let period = extract_period(rows);
    let (employee, employer) = extract_identity(rows);
    let statement = Statement {
        period,
        earnings: ItemsGroup { items: earnings_items },
        deductions: ItemsGroup { items: deductions_items },
        summary: Summary {
            gross_salary: gross,
            total_deductions,
            net_pay,
        },
        reconciliation: None,
    };

    let gate_res = gate::evaluate(&statement);
    let raw_lines = rows
        .iter()
        .map(|r| RawLineOut {
            page: r.page,
            segments: r.cells.clone(),
        })
        .collect();

    PayslipOutput {
        status: "SUCCESS",
        statements: vec![statement],
        employee,
        employer,
        metadata: MetadataOut {
            page_count,
            extraction_status: gate_res.status,
            review_reasons: gate_res.failures,
            extraction_confidence_overall: gate_res.confidence,
            extraction_source: "rust_engine",
            text_source,
            ocr_low_confidence_tokens: Vec::new(),
        },
        raw: RawBlock { lines: raw_lines },
    }
}
