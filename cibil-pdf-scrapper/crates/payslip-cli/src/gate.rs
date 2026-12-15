use crate::model::{AmountValue, GateResult, LineItem, Statement};

pub const AUTO_ACCEPT: &str = "auto_accept";
pub const NEEDS_REVIEW: &str = "needs_review";
pub const TOLERANCE_PAISE: i64 = 100;

fn paise(amt: Option<&AmountValue>) -> Option<i64> {
    amt.map(|a| (a.value * 100.0).round() as i64)
}

fn is_computed(amt: Option<&AmountValue>) -> bool {
    amt.is_some_and(|a| a.match_method.starts_with("computed"))
}

fn sum_items(items: &[LineItem]) -> i64 {
    items.iter().map(|i| (i.amount.value * 100.0).round() as i64).sum()
}

fn is_unpaid_grade_pay(label: &str) -> bool {
    label.to_ascii_uppercase().contains("GRADE PAY")
}

/// Label-free integer-paise arithmetic gate matching `app/services/payslip_gate.py`.
pub fn evaluate(stmt: &Statement) -> GateResult {
    let gross = paise(stmt.summary.gross_salary.as_ref());
    let ded = paise(stmt.summary.total_deductions.as_ref());
    let net = paise(stmt.summary.net_pay.as_ref());

    let mut checks_run = 0usize;
    let mut failures: Vec<String> = Vec::new();
    let mut check = |ok: bool, reason: &str| {
        checks_run += 1;
        if !ok {
            failures.push(reason.to_string());
        }
    };

    check(gross.is_some(), "gross_salary_missing");
    check(net.is_some(), "net_pay_missing");
    check(ded.is_some(), "total_deductions_missing");
    check(
        stmt.period.month.is_some() && stmt.period.year.is_some(),
        "period_missing",
    );
    check(!stmt.earnings.items.is_empty(), "no_earning_items");

    if let Some(n) = net {
        check(n > 0, "net_pay_not_positive");
    }
    if let (Some(g), Some(n)) = (gross, net) {
        check(n <= g, "net_exceeds_gross");
    }

    if let Some(g) = gross {
        if !is_computed(stmt.summary.gross_salary.as_ref()) {
            let items = sum_items(&stmt.earnings.items);
            let grade: i64 = stmt
                .earnings
                .items
                .iter()
                .filter(|i| is_unpaid_grade_pay(&i.raw_label))
                .map(|i| (i.amount.value * 100.0).round() as i64)
                .sum();
            let ok = (g - items).abs() <= TOLERANCE_PAISE
                || (grade != 0 && (g - (items - grade)).abs() <= TOLERANCE_PAISE);
            check(ok, "earning_items_do_not_sum_to_gross");
        }
    }

    if let (Some(g), Some(d), Some(n)) = (gross, ded, net) {
        if !is_computed(stmt.summary.total_deductions.as_ref()) {
            check(
                (g - d - n).abs() <= TOLERANCE_PAISE,
                "gross_minus_deductions_does_not_equal_net",
            );
        }
    }

    if let Some(d) = ded {
        if d != 0 {
            let sum_d = sum_items(&stmt.deductions.items);
            check(
                (d - sum_d).abs() <= TOLERANCE_PAISE,
                "deduction_items_do_not_sum_to_total",
            );
        }
    }

    let status = if failures.is_empty() {
        AUTO_ACCEPT
    } else {
        NEEDS_REVIEW
    };
    let confidence = if checks_run == 0 {
        0.0
    } else {
        let ok_count = checks_run.saturating_sub(failures.len()) as f64;
        ((ok_count / checks_run as f64) * 100.0).round() / 100.0
    };

    GateResult {
        status,
        confidence,
        checks_run,
        failures,
    }
}
