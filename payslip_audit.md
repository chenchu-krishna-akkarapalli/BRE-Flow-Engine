
Tested **all 83 PDFs** in `cibil-pdf-scrapper/payslip-001` using the running local PaddleOCR-VL-1.6, Rust, Python deterministic parser and Ollama pipeline.

I also tested PaddleOCR directly on all 132 readable pages and reran 10 scans in isolation to eliminate concurrent OCR interference.

**No code, configuration or source PDFs were changed.**

## 1. Test results

| Result                        |        Files |     Percentage |
| ----------------------------- | -----------: | -------------: |
| Auto-accepted                 |           41 |          49.4% |
| Manual review required        |           33 |          39.8% |
| Extraction failed or rejected |            2 |           2.4% |
| Blocked by PDF firewall       |            7 |           8.4% |
| **Total**               | **83** | **100%** |

The folder contains 80 unique PDFs, including three duplicate pairs.

### Digital vs scanned payslips

| Metric                         | Digital PDF |     Scanned PDF |
| ------------------------------ | ----------: | --------------: |
| Successfully returned a result |          45 |              29 |
| Auto-accepted                  |          32 |               9 |
| Manual review                  |          13 |              20 |
| Auto-acceptance rate           |       71.1% | **31.0%** |

**Nearly 69% of scanned documents required manual review.** This is the biggest weakness in the current pipeline.

Auto-acceptance measures the application's decision. Actual field-level accuracy requires independently verified ground truth for every document.

## 2. Confirmed extraction problems

I visually checked the printed figures on selected problematic PDFs.

| Payslip                           | Printed value                | Pipeline result                | Problem                                                                           |
| --------------------------------- | ---------------------------- | ------------------------------ | --------------------------------------------------------------------------------- |
| April 2026 salary slip            | Net ₹94,323                 | ₹94,525                       | OCR digit recognition error                                                       |
| `Form 16(1)_2.pdf`              | Gross ₹1,10,183             | Rust ₹40,183, Python ₹46,383 | Both parsers misinterpreted correctly recognized figures. LLM recovered the gross |
| February 2026 railway payslip     | Gross ₹1,11,222             | ₹1,25,193                     | Incorrect earnings calculation                                                    |
| February 2026 railway payslip     | February 2026                | March 2015                     | Wrong date selected                                                               |
| April 2026 railway payslip        | April 2026                   | March 2024                     | Wrong date selected                                                               |
| December 2025 salary slip         | Gross ₹70,228, Net ₹63,339 | Gross ₹74,428, Net missing    | Split-page table extraction                                                       |
| November 2025 salary slip         | Gross ₹70,228, Net ₹63,339 | Gross ₹74,428, Net missing    | Split-page table extraction                                                       |
| `Salary Slip (Dec-Jan-Feb).pdf` | First-page gross ₹74,291    | Gross ₹62,355, Net ₹71,315   | Incorrect column selection and multi-month handling                               |

Several of these errors occurred even when PaddleOCR recognized the correct numbers.

## 3. Gaps in the current PaddleOCR architecture

### 🔴 P0 — Multi-payslip document handling

The architecture combines rows from multiple pages into a single extraction.

For example, `Document 3.pdf` contains four payslips.

| Page | Printed net salary |
| ---- | -----------------: |
| 1    |         ₹1,00,997 |
| 2    |         ₹1,00,997 |
| 3    |           ₹83,997 |
| 4    |           ₹73,997 |

The application returned only ₹1,00,997.

Another PDF contains six monthly payslips from October 2025 to March 2026. The application returned one monthly result and auto-accepted it.

**Impact:** Incomplete salary history and potentially incorrect income assessment.

### 🔴 P0 — Loss of table layout information

The current implementation converts PaddleOCR output into synthetic coordinates.

```python
_SYNTH_X0 = 40.0
_SYNTH_COL_STEP = 90.0
```

Actual physical positions are unavailable to downstream parsers.

This creates problems with:

- Side-by-side earnings and deductions
- Actual versus payable salary
- Arrears and regular earnings
- Monthly versus annual amounts
- Merged cells and wrapped labels
- Multiple tables on the same page

This explains several cases where correct OCR figures were subsequently misinterpreted.

[View PaddleOCR parser](/C:/Projects/onboarding-bre-engine/app/services/payslip_paddle_vl.py#L29)

### 🔴 P0 — Insufficient validation of recognized numbers

The April 2026 scan demonstrates this clearly.

| Field                |          Amount |
| -------------------- | --------------: |
| Gross                |      ₹1,12,470 |
| Deductions           |        ₹18,147 |
| Expected net         |        ₹94,323 |
| OCR net              |        ₹94,525 |
| **Difference** | **₹202** |

The Python arithmetic checker detected the mismatch. However, the final selected result retained the incorrect net amount and omitted that particular mismatch from its review reasons.

The architecture needs consistent validation across every extraction candidate, including the final selected result.

### 🔴 P0 — Incorrect salary-period extraction

Among the 29 scanned documents, **10 reported missing pay periods**.

Some documents had clearly printed salary months, while others returned unrelated historical dates.

The current architecture needs stronger differentiation between:

- Salary month
- Date of joining
- Date of birth
- Financial year
- Payment date
- Document generation date

### 🟠 P1 — Single-purpose OCR prompt

The current prompt is simply:

```python
_OCR_PROMPT = "Table Recognition:"
```

This prioritizes table extraction.

Important information outside tables can be missed, including employer name, employee identity, salary month and header information.

### 🟠 P1 — Excessive image downscaling

Although the PDF reader renders at 300 DPI, the PaddleOCR client subsequently limits the image to:

```python
_MAX_IMAGE_PIXELS = 950_000
```

A standard A4 page at 300 DPI contains approximately 8.7 million pixels. The current limit retains roughly 11% of that pixel count.

This is a likely contributor to difficulties with dense government payslips, small fonts, watermarks and faint scans. The exact contribution would require a resolution comparison benchmark.

### 🟠 P1 — Context-window and concurrency limitations

The current configuration uses:

| Parameter               | Current value |
| ----------------------- | ------------: |
| Server context size     |  4,096 tokens |
| Requested output tokens |         4,096 |
| OCR timeout             |    45 seconds |
| In-process concurrency  |             1 |

During the concurrent diagnostic test, I observed:

- 12 page-level HTTP 500 responses
- One page with no parseable rows
- Server-side context exhaustion
- KV cache allocation failures
- Truncated responses

Several failures disappeared during isolated reruns.

The semaphore operates within an individual Python process, so independent processes can still compete for the same inference server.

[View Docker configuration](/C:/Projects/onboarding-bre-engine/docker-compose.yml#L272)

### 🟠 P1 — Weak fallback decisions

Currently, Tesseract fallback is triggered primarily when PaddleOCR is unavailable or returns no parseable rows.

PaddleOCR can return technically valid rows containing incomplete or incorrect information. Those results continue downstream without a second OCR attempt.

A quality-based fallback would help when:

- Gross or net salary is missing
- Arithmetic reconciliation fails
- Only a few rows are recognized
- The salary month is missing
- The table is visibly incomplete

[View PDF reader](/C:/Projects/onboarding-bre-engine/app/services/payslip_reader.py#L549)

### 🟠 P1 — Heavy dependence on the local LLM

Of the 29 scanned documents:

- **23 invoked the local LLM fallback**
- 19 ultimately used the local model's result
- Only six completed without invoking the LLM

Some individual scanned documents took between 40 and 80 seconds.

The current architecture depends heavily on Qwen to compensate for incomplete extraction and table interpretation.

### 🟡 P2 — PDF firewall false rejections

Seven documents were blocked before extraction.

| Reason                                      | Count |
| ------------------------------------------- | ----: |
| Password protection or encryption detection |     3 |
| Reported as containing no pages             |     4 |

All four PDFs reported as containing no pages could be opened and rendered by PDFium.

One of the three encryption-related rejections was also readable without supplying a password.

This is a separate issue in the [PDF firewall](/C:/Projects/onboarding-bre-engine/app/services/pdf_firewall.py#L129).

## 4. Recommended architecture

Based on these test results, I would prioritize the following architecture.

```text
PDF Upload
    │
    ▼
PDF Validation and Document Classification
    │
    ▼
Page Classification and Payslip Grouping
    │
    ├── Digital PDF ──► Native Text Extraction
    │
    └── Scanned PDF
            │
            ▼
        Image Enhancement
            │
            ▼
        Layout Detection
            │
            ├── Header Recognition
            ├── Employee Information
            ├── Earnings Table
            ├── Deductions Table
            └── Salary Summary
                    │
                    ▼
        Coordinate-Aware Field Extraction
                    │
                    ▼
        Arithmetic and Evidence Validation
                    │
            ┌───────┴────────┐
          Passed           Failed
            │                │
            │         Targeted OCR Retry
            │                │
            │         Alternative OCR
            │                │
            │         LLM if necessary
            │                │
            └───────┬────────┘
                    ▼
        Final Independent Validation
                    │
                    ▼
        Month-wise Structured Results
```

## 5. Recommended priority

| Priority | Improvement                                  | Expected benefit                       |
| -------- | -------------------------------------------- | -------------------------------------- |
| P0       | Multi-payslip page segmentation              | Prevent missing salary months          |
| P0       | Preserve actual table coordinates            | Reduce incorrect salary calculations   |
| P0       | Independent final arithmetic validation      | Prevent inconsistent financial figures |
| P0       | Salary-period identification                 | Prevent incorrect monthly aggregation  |
| P1       | Region-based high-resolution OCR             | Improve small-text recognition         |
| P1       | Quality-triggered OCR retries                | Recover incomplete scans               |
| P1       | Context and inference queue management       | Improve reliability                    |
| P2       | PDF firewall compatibility                   | Reduce false rejections                |
| P2       | Field-level confidence and evidence tracking | Improve auditability                   |

## Final assessment

**I would retain PaddleOCR-VL-1.6 and improve the surrounding architecture first.**

The tests demonstrate that PaddleOCR can recognize correct salary figures while downstream processing still produces incorrect results.

The biggest opportunities are layout preservation, multi-month document segmentation, field selection and final arithmetic validation.

For a lending BRE application, I would prioritize preventing incorrect financial figures from being accepted before optimizing the auto-acceptance rate.
