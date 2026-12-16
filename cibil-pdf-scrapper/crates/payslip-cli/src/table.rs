use crate::model::InputRow;
use coi_core::TextRun;
use regex::Regex;
use std::sync::OnceLock;

#[derive(Debug, Clone)]
pub struct CellRow {
    pub page: u32,
    pub cells: Vec<String>,
    pub xs: Vec<f32>,
    pub y0: f32,
    pub y1: f32,
}

impl CellRow {
    pub fn joined(&self) -> String {
        self.cells.join(" | ")
    }
}

fn amount_then_label_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"^\s*((?:rs\.?|inr|₹)?\s*\(?-?\d[\d,]*(?:\.\d{1,2})?-?\)?)\s+([A-Za-z][A-Za-z0-9\s./&():,'-]{1,})$")
            .unwrap()
    })
}

fn zone_working_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)^\s*(?:working\s+details?|attendance|leave\s+details?)\b").unwrap()
    })
}

fn zone_earnings_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)^\s*(?:earnings?(?:\s+details?)?|emoluments?)\s*:?\s*$").unwrap()
    })
}

fn zone_deductions_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)^\s*(?:deductions?(?:\s+details?)?|contributions?|recover(?:y|ies))\s*:?\s*$").unwrap()
    })
}

fn zone_perks_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)^\s*(?:perks|other\s+income|employer\s+contribution|exemptions?)\b").unwrap()
    })
}

fn is_zone_header_cell(cell: &str) -> bool {
    zone_working_re().is_match(cell)
        || zone_earnings_re().is_match(cell)
        || zone_deductions_re().is_match(cell)
        || zone_perks_re().is_match(cell)
}

fn is_table_end_row(row: &CellRow) -> bool {
    row.cells.iter().any(|c| {
        let up = c.trim().to_ascii_uppercase();
        up.starts_with("NET PAY")
            || up.starts_with("NET SALARY")
            || up.starts_with("NET AMOUNT")
            || up.starts_with("TAKE HOME")
            || up.starts_with("IN WORDS")
            || up.starts_with("RUPEES ")
            || up.starts_with("NOTE:")
            || up.starts_with("NOTE :")
            || up.starts_with("THIS IS COMPUTER GENERATED")
    })
}

fn is_total_row(row: &CellRow) -> bool {
    // A "Total" column heading is not a summary. A populated total also
    // ends the search for staggered headings in already separated tables.
    if !row.cells.iter().any(|c| c.chars().any(|ch| ch.is_ascii_digit())) {
        return false;
    }
    row.cells.iter().any(|c| {
        let up = c.trim().to_ascii_uppercase();
        up == "TOTAL"
            || up.starts_with("TOTAL ")
            || up.starts_with("GROSS EARNING")
            || up.starts_with("GROSS INCOME")
            || up.starts_with("GROSS SALARY")
            || up.starts_with("GROSS DED")
    })
}

fn split_fused_cell(cell: &str, x: f32, width: f32) -> Vec<(String, f32)> {
    // Do not split "300.00 AIP" style labels unless left is clearly a standalone amount
    // followed by a multi-char alphabetic header/label and width/text looks fused.
    if let Some(cap) = amount_then_label_re().captures(cell) {
        let amt = cap.get(1).unwrap().as_str().trim();
        let lbl = cap.get(2).unwrap().as_str().trim();
        // Keep genuine units/ordinals like "7th Pay" or "2026" safe: amt must have decimal or >= 3 digits
        // and lbl must not look like a date/currency suffix like "Only" or "INR".
        let upper_lbl = lbl.to_ascii_uppercase();
        if (amt.contains('.') || amt.len() >= 3)
            && !matches!(upper_lbl.as_str(), "ONLY" | "INR" | "RS" | "DAYS" | "HRS")
        {
            let frac = (amt.len() as f32) / (cell.len().max(1) as f32);
            let split_x = x + (width.max(40.0) * frac);
            return vec![(amt.to_string(), x), (lbl.to_string(), split_x)];
        }
    }
    vec![(cell.to_string(), x)]
}

fn multi_space_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\s{3,}").unwrap())
}

fn header_gap_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(\s{2,})(?:DEDUCTIONS?|CONTRIBUTIONS?|EARNINGS?|This\s+month|Arrears?)\b").unwrap()
    })
}

fn is_rule_or_border(s: &str) -> bool {
    let t = s.trim();
    t.is_empty()
        || t.chars()
            .all(|c| matches!(c, '|' | '¦' | '│' | '┃' | '║' | '-' | '=' | '_' | '+' | '*'))
}

fn clean_border_chars(s: &str) -> Vec<&str> {
    s.split(|c| matches!(c, '|' | '¦' | '│' | '┃' | '║'))
        .map(|part| part.trim())
        .filter(|part| !is_rule_or_border(part))
        .collect()
}

/// Split a single PDF text run on 3+ consecutive spaces (or 2+ spaces before a table header)
/// and on fused `amount + label` boundaries, assigning proportional X coordinates.
fn expand_segment(seg: &str, x: f32, width: f32) -> Vec<(String, f32)> {
    let total_chars = seg.len().max(1) as f32;
    let w = width.max(20.0);
    let mut out = Vec::new();
    for piece in clean_border_chars(seg) {
        let piece_offset = seg.find(piece).unwrap_or(0) as f32;
        let px_base = x + w * (piece_offset / total_chars);
        let pw = w * ((piece.len() as f32) / total_chars);
        let piece_chars = piece.len().max(1) as f32;

        let mut gaps: Vec<(usize, usize)> = multi_space_re()
            .find_iter(piece)
            .map(|m| (m.start(), m.end()))
            .collect();
        for cap in header_gap_re().captures_iter(piece) {
            if let Some(m) = cap.get(1) {
                gaps.push((m.start(), m.end()));
            }
        }
        gaps.sort_unstable();

        let mut last_end = 0usize;
        for (g_start, g_end) in gaps {
            if g_start < last_end {
                continue;
            }
            let slice = piece[last_end..g_start].trim();
            if !slice.is_empty() {
                let sx = px_base + pw * (last_end as f32 / piece_chars);
                let sw = pw * ((g_start - last_end) as f32 / piece_chars);
                out.extend(split_fused_cell(slice, sx, sw));
            }
            last_end = g_end;
        }
        let tail = piece[last_end..].trim();
        if !tail.is_empty() {
            let sx = px_base + pw * (last_end as f32 / piece_chars);
            let sw = pw * ((piece.len() - last_end) as f32 / piece_chars);
            out.extend(split_fused_cell(tail, sx, sw));
        }
    }
    out
}

/// Group raw PDF `TextRun`s by visual Y-baseline without chopping multi-amount rows.
pub fn from_text_runs(runs: &[TextRun<'_>]) -> Vec<CellRow> {
    let mut ordered: Vec<&TextRun<'_>> = runs.iter().filter(|r| !r.is_blank()).collect();
    ordered.sort_by(|a, b| {
        a.page
            .cmp(&b.page)
            .then(
                a.bbox
                    .center_y()
                    .partial_cmp(&b.bbox.center_y())
                    .unwrap_or(std::cmp::Ordering::Equal),
            )
            .then(a.bbox.x.partial_cmp(&b.bbox.x).unwrap_or(std::cmp::Ordering::Equal))
    });

    let mut groups: Vec<Vec<&TextRun<'_>>> = Vec::new();
    for run in ordered {
        let same_row = groups.last().is_some_and(|cur| {
            let first = cur[0];
            let tol = first.bbox.height.min(run.bbox.height).max(8.0) * 0.65;
            first.page == run.page && (first.bbox.center_y() - run.bbox.center_y()).abs() <= tol
        });
        if same_row {
            groups.last_mut().unwrap().push(run);
        } else {
            groups.push(vec![run]);
        }
    }

    let mut out = Vec::new();
    for mut grp in groups {
        grp.sort_by(|a, b| a.bbox.x.partial_cmp(&b.bbox.x).unwrap_or(std::cmp::Ordering::Equal));
        // Merge runs that sit within normal word/label spacing, split at cell gaps.
        let mut merged: Vec<(String, f32, f32)> = Vec::new();
        for r in &grp {
            let txt = r.as_str().trim();
            if is_rule_or_border(txt) {
                continue;
            }
            let h = r.bbox.height.max(6.0);
            if let Some(last) = merged.last_mut() {
                let gap = r.bbox.x - last.2;
                if gap <= h * 0.70 {
                    if gap > h * 0.12 {
                        last.0.push(' ');
                    }
                    last.0.push_str(txt);
                    last.2 = last.2.max(r.bbox.right());
                    continue;
                }
            }
            merged.push((txt.to_string(), r.bbox.x, r.bbox.right()));
        }

        let mut cells = Vec::new();
        let mut xs = Vec::new();
        for (seg, sx, right) in merged {
            for (part, px) in expand_segment(&seg, sx, (right - sx).max(20.0)) {
                if !part.is_empty() {
                    cells.push(part);
                    xs.push(px);
                }
            }
        }
        if !cells.is_empty() {
            let y0 = grp.iter().map(|r| r.bbox.y).fold(f32::INFINITY, f32::min);
            let y1 = grp.iter().map(|r| r.bbox.y + r.bbox.height).fold(f32::NEG_INFINITY, f32::max);
            out.push(CellRow {
                page: grp[0].page,
                cells,
                xs,
                y0,
                y1,
            });
        }
    }
    out
}

pub fn from_input_rows(rows: &[InputRow]) -> Vec<CellRow> {
    rows.iter()
        .filter(|r| !r.cells.is_empty())
        .map(|r| {
            let mut cells = Vec::new();
            let mut xs = Vec::new();
            for (idx, cell) in r.cells.iter().enumerate() {
                let cx = r.xs.get(idx).copied().unwrap_or(idx as f32 * 100.0);
                let next_x = r.xs.get(idx + 1).copied().unwrap_or(cx + 120.0);
                let est_w = (next_x - cx).max(40.0);
                for (part, px) in expand_segment(cell.trim(), cx, est_w) {
                    if !part.is_empty() {
                        cells.push(part);
                        xs.push(px);
                    }
                }
            }
            CellRow {
                page: r.page,
                cells,
                xs,
                y0: r.y0,
                y1: r.y1,
            }
        })
        .filter(|r| !r.cells.is_empty())
        .collect()
}

/// Split multi-zone side-by-side tables (2 or 3 vertical columns such as
/// `WORKING DETAILS | EARNING DETAILS | DEDUCTION DETAILS` or `Earnings | Deductions`)
/// into sequential vertical blocks so each block's rows stay isolated.
pub fn split_multi_zone_tables(rows: Vec<CellRow>) -> Vec<CellRow> {
    let mut out: Vec<CellRow> = Vec::new();
    let mut i = 0usize;

    while i < rows.len() {
        let row = &rows[i];

        // Collect all zone header positions on this row.
        let mut anchors: Vec<(f32, &str)> = row
            .cells
            .iter()
            .zip(row.xs.iter())
            .filter(|(c, _)| is_zone_header_cell(c))
            .map(|(c, x)| (*x, c.as_str()))
            .collect();

        // Also handle staggered headers where Earnings or Deductions starts on row i
        // and another zone header appears within a few rows to the right.
        if anchors.len() == 1 && (zone_earnings_re().is_match(anchors[0].1) || zone_deductions_re().is_match(anchors[0].1)) {
            for look in (i + 1)..rows.len().min(i + 12) {
                if rows[look].page != row.page || is_table_end_row(&rows[look]) || is_total_row(&rows[look]) {
                    break;
                }
                if let Some((c, x)) = rows[look]
                    .cells
                    .iter()
                    .zip(rows[look].xs.iter())
                    .find(|(c, x)| {
                        **x > anchors[0].0 + 40.0
                            && (zone_deductions_re().is_match(c)
                                || zone_perks_re().is_match(c)
                                || zone_earnings_re().is_match(c))
                    })
                {
                    anchors.push((*x, c.as_str()));
                    break;
                }
            }
        }

        if anchors.len() < 2 {
            out.push(row.clone());
            i += 1;
            continue;
        }

        anchors.sort_by(|a, b| a.0.partial_cmp(&b.0).unwrap_or(std::cmp::Ordering::Equal));
        // Deduplicate closely overlapping anchors.
        let mut zones: Vec<f32> = Vec::new();
        for (ax, _) in anchors {
            if zones.last().is_none_or(|prev| ax - *prev > 30.0) {
                zones.push(ax);
            }
        }
        if zones.len() < 2 {
            out.push(row.clone());
            i += 1;
            continue;
        }

        // Find end of table: stop right before Net Pay / Note / end-of-page,
        // or after the final Total row (when one column's Total sits slightly higher
        // than the other column's Total, keep going until no more rows precede Net Pay).
        let mut end_idx = rows.len() - 1;
        let mut last_total_idx: Option<usize> = None;
        for j in (i + 1)..rows.len() {
            if rows[j].page != row.page || is_table_end_row(&rows[j]) {
                end_idx = last_total_idx.unwrap_or(j - 1);
                break;
            }
            if is_total_row(&rows[j]) {
                last_total_idx = Some(j);
            }
        }
        if end_idx == rows.len() - 1 {
            if let Some(lt) = last_total_idx {
                end_idx = lt;
            }
        }

        // Compute zone cut boundaries using actual body-row `label after amount` positions
        // (immune to proportional-space estimation drift in padded header runs).
        let mut cuts: Vec<f32> = Vec::with_capacity(zones.len() - 1);
        for w in zones.windows(2) {
            let (left_x, right_x) = (w[0], w[1]);
            let mut label_xs: Vec<f32> = Vec::new();
            for body in &rows[(i + 1)..=end_idx] {
                let mut seen_num = false;
                for (cell, &cx) in body.cells.iter().zip(body.xs.iter()) {
                    if cx <= left_x + 5.0 || cx > right_x + 150.0 {
                        continue;
                    }
                    let has_alpha = cell.chars().any(|ch| ch.is_ascii_alphabetic());
                    let has_digit = cell.chars().any(|ch| ch.is_ascii_digit());
                    if has_alpha && seen_num && cx > left_x + 20.0 && !cell.eq_ignore_ascii_case("Rs.") {
                        label_xs.push(cx);
                        break;
                    }
                    if has_digit && !has_alpha {
                        seen_num = true;
                    }
                }
            }
            let cut = if !label_xs.is_empty() {
                // Earliest real label column after a left-zone amount, or right_x if tightly aligned.
                label_xs.into_iter().fold(right_x, f32::min) - 2.0
            } else {
                right_x - (right_x - left_x) * 0.05
            };
            cuts.push(cut);
        }

        let mut zone_blocks: Vec<Vec<CellRow>> = vec![Vec::new(); zones.len()];
        for body in &rows[i..=end_idx] {
            let mut parts: Vec<Vec<(String, f32)>> = vec![Vec::new(); zones.len()];
            for (cell, &cx) in body.cells.iter().zip(body.xs.iter()) {
                let z_idx = cuts.iter().position(|&c| cx < c).unwrap_or(zones.len() - 1);
                parts[z_idx].push((cell.clone(), cx));
            }
            // Carry shared "Total" label into subsequent zones if they hold bare numbers on the Total row.
            if is_total_row(body) && !parts[0].is_empty() {
                let first_lbl = parts[0][0].0.clone();
                if first_lbl.chars().any(|c| c.is_ascii_alphabetic()) {
                    for (z_idx, part) in parts.iter_mut().enumerate().skip(1) {
                        if !part.is_empty()
                            && !part.iter().any(|(c, _)| c.chars().any(|ch| ch.is_ascii_alphabetic()))
                        {
                            let bx = cuts[z_idx - 1];
                            part.insert(0, (first_lbl.clone(), bx));
                        }
                    }
                }
            }
            for (z_idx, part) in parts.into_iter().enumerate() {
                if !part.is_empty() {
                    zone_blocks[z_idx].push(CellRow {
                        page: body.page,
                        cells: part.iter().map(|(c, _)| c.clone()).collect(),
                        xs: part.iter().map(|(_, x)| *x).collect(),
                        y0: body.y0,
                        y1: body.y1,
                    });
                }
            }
        }

        for blk in zone_blocks {
            out.extend(blk);
        }
        i = end_idx + 1;
    }

    out
}
