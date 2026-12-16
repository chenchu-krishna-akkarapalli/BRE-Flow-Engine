mod gate;
mod model;
mod parser;
mod table;

use std::fs;
use std::io::Read;
use std::path::Path;
use std::process::ExitCode;

use coi_core::CoiError;
use model::InputRow;

fn read_input(path: &Path) -> Result<Vec<u8>, std::io::Error> {
    if path == Path::new("-") {
        let mut buf = Vec::new();
        std::io::stdin().read_to_end(&mut buf)?;
        Ok(buf)
    } else {
        fs::read(path)
    }
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().collect();
    let flag = |name: &str| args.iter().any(|a| a == name);
    let positional: Vec<&String> = args[1..].iter().filter(|a| !a.starts_with("--")).collect();

    if positional.is_empty() {
        eprintln!("Usage: payslip-cli <file|-> [--rows-json] [--pretty]");
        return ExitCode::from(2);
    }

    let bytes = match read_input(Path::new(positional[0])) {
        Ok(b) => b,
        Err(e) => {
            eprintln!("{}: {e}", positional[0]);
            return ExitCode::FAILURE;
        }
    };

    let pretty = flag("--pretty");

    let output = if flag("--rows-json") {
        let input_rows: Vec<InputRow> = match serde_json::from_slice(&bytes) {
            Ok(r) => r,
            Err(e) => {
                eprintln!("Invalid rows JSON: {e}");
                return ExitCode::FAILURE;
            }
        };
        let page_count = input_rows.iter().map(|r| r.page).max().unwrap_or(1);
        let normalized = table::split_multi_zone_tables(table::from_input_rows(&input_rows));
        serde_json::to_value(parser::parse_payslip(&normalized, page_count, "ocr")).unwrap_or_default()
    } else {
        let page_count = match coi_pdf::pdf::page_count(&bytes) {
            Ok(p) => p,
            Err(e) => {
                eprintln!("{e}");
                return ExitCode::FAILURE;
            }
        };
        match coi_pdf::pdf::extract_runs(&bytes) {
            Ok(runs) => {
                let normalized = table::split_multi_zone_tables(table::from_text_runs(&runs));
                serde_json::to_value(parser::parse_payslip(&normalized, page_count, "pdf_text"))
                    .unwrap_or_default()
            }
            Err(CoiError::NoTextContent) => serde_json::json!({
                "status": "SCAN_REQUIRED",
                "page_count": page_count,
                "text_source": "scan_required"
            }),
            Err(e) => {
                eprintln!("{e}");
                return ExitCode::FAILURE;
            }
        }
    };

    let rendered = if pretty {
        serde_json::to_string_pretty(&output)
    } else {
        serde_json::to_string(&output)
    };
    match rendered {
        Ok(s) => {
            println!("{s}");
            ExitCode::SUCCESS
        }
        Err(e) => {
            eprintln!("Serialization failed: {e}");
            ExitCode::FAILURE
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn separated_sections_keep_their_own_headers_and_totals() {
        let row = |cells: &[&str], xs: &[f32]| InputRow {
            page: 1, cells: cells.iter().map(|c| c.to_string()).collect(),
            xs: xs.to_vec(), y0: 0.0, y1: 0.0,
        };
        let rows = vec![
            row(&["Salary Slip March 2025"], &[10.]),
            row(&["Earnings"], &[90.]),
            row(&["Description", "Total", "Rate"], &[10., 100., 200.]),
            row(&["Basic", "1100", "1000"], &[10., 100., 200.]),
            row(&["Gross Earnings", "1100", "1000"], &[10., 100., 200.]),
            row(&["Deductions"], &[300.]),
            row(&["Tax", "100"], &[270., 400.]),
            row(&["Gross Deductions", "100"], &[270., 400.]),
            row(&["Net Pay", "1000"], &[10., 100.]),
        ];
        let normalized = table::split_multi_zone_tables(table::from_input_rows(&rows));
        let parsed = parser::parse_payslip(&normalized, 1, "ocr");
        assert_eq!(parsed.metadata.extraction_status, "auto_accept", "{:?}", parsed.metadata.review_reasons);
        assert_eq!(parsed.statements[0].deductions.items.len(), 1);
    }

    #[test]
    fn splits_fused_amount_and_staggered_headers() {
        let rows = vec![
            InputRow { page: 1, cells: vec!["UP-NHM".into()], xs: vec![310.0], y0: 54.0, y1: 64.0 },
            InputRow { page: 1, cells: vec!["Salary Slip For January, 2026".into()], xs: vec![267.0], y0: 66.0, y1: 75.0 },
            InputRow { page: 1, cells: vec!["Employee Name : BRIJESH PAL".into()], xs: vec![52.0], y0: 102.0, y1: 110.0 },
            InputRow { page: 1, cells: vec!["Earnings :".into(), "Deductions :".into()], xs: vec![52.0, 281.3], y0: 172.0, y1: 180.0 },
            InputRow { page: 1, cells: vec!["Basic Pay".into(), "30768.00 Income Tax".into(), "0.00".into()], xs: vec![52.0, 240.0, 591.0], y0: 187.0, y1: 195.0 },
            InputRow { page: 1, cells: vec!["Total".into(), "30768.00 Total".into(), "0.00".into()], xs: vec![52.0, 240.0, 591.0], y0: 231.0, y1: 239.0 },
            InputRow { page: 1, cells: vec!["Net Payable Amount".into(), "30768.00".into()], xs: vec![52.0, 576.0], y0: 246.0, y1: 254.0 },
        ];
        let normalized = table::split_multi_zone_tables(table::from_input_rows(&rows));
        let parsed = parser::parse_payslip(&normalized, 1, "pdf_text");
        assert_eq!(parsed.metadata.extraction_status, "auto_accept", "{:?}", parsed.metadata.review_reasons);
        assert_eq!(parsed.statements[0].summary.gross_salary.as_ref().unwrap().value, 30768.0);
        assert_eq!(parsed.statements[0].summary.net_pay.as_ref().unwrap().value, 30768.0);
    }

    #[test]
    fn handles_contributions_and_trailing_minus() {
        let rows = vec![
            InputRow { page: 1, cells: vec!["IMARC SERVICES PRIVATE LIMITED".into()], xs: vec![48.0], y0: 20.0, y1: 30.0 },
            InputRow { page: 1, cells: vec!["PAYSLIP JUN 2026".into()], xs: vec![48.0], y0: 35.0, y1: 45.0 },
            InputRow { page: 1, cells: vec!["EARNINGS".into(), "CONTRIBUTIONS".into()], xs: vec![48.8, 312.2], y0: 100.0, y1: 110.0 },
            InputRow { page: 1, cells: vec!["Basic".into(), "17,094.00".into(), "PF Employee".into(), "1,800.00".into()], xs: vec![48.8, 244.5, 312.2, 505.3], y0: 120.0, y1: 130.0 },
            InputRow { page: 1, cells: vec!["Special Allowance".into(), "34,706.00".into(), "Round Off".into(), "0.00".into()], xs: vec![48.8, 244.5, 312.2, 505.3], y0: 135.0, y1: 145.0 },
            InputRow { page: 1, cells: vec!["Total Earnings (A)".into(), "51,800.00".into(), "Total Contributions (B)".into(), "1,800.00".into()], xs: vec![48.8, 244.5, 312.2, 505.3], y0: 150.0, y1: 160.0 },
            InputRow { page: 1, cells: vec!["Net Salary Payable ( A - B )".into(), "50,000.00".into()], xs: vec![57.8, 501.3], y0: 170.0, y1: 180.0 },
        ];
        let normalized = table::split_multi_zone_tables(table::from_input_rows(&rows));
        let parsed = parser::parse_payslip(&normalized, 1, "pdf_text");
        assert_eq!(parsed.metadata.extraction_status, "auto_accept", "{:?}", parsed.metadata.review_reasons);
        assert_eq!(parsed.statements[0].summary.gross_salary.as_ref().unwrap().value, 51800.0);
        assert_eq!(parsed.statements[0].summary.total_deductions.as_ref().unwrap().value, 1800.0);
        assert_eq!(parsed.statements[0].summary.net_pay.as_ref().unwrap().value, 50000.0);
    }
}
