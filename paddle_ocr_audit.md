# PaddleOCR-VL-1.6 — Hierarchical Table Architecture Audit

## 1. Executive conclusion

**Yes, we can upgrade the existing production PaddleOCR-VL-1.6 implementation to support hierarchical payslip tables without replacing the model or breaking the downstream extraction contracts.**

My recommendation is a hybrid of **Option A + Option C**:

- **OpenCV** for physical grid detection and internal segmentation.
- **PaddleOCR-VL-1.6** for region-specific recognition.
- **Hierarchical structural reconstruction** for understanding relationships between tables, headers, rows and footers.
- **PP-DocLayoutV3** as an optional layout detector for complex documents.
- **Existing Rust, deterministic extraction and arithmetic gates** for financial verification.

We can retain the existing GGUF weights, llama.cpp server, GPU configuration and Qwen fallback.

I inspected the current repository, verified the running Docker configuration, checked the official PaddleOCR documentation and executed read-only parser experiments.

**No code, configuration or container settings were modified during this audit.**

---

# 2. Current architecture — verified

Your implementation has already evolved beyond the earlier single-page OCR architecture. It now includes dual-band recognition, OpenCV column detection, Redis inference locking, quality-triggered Tesseract recovery, document segmentation and a final arithmetic audit.

The remaining major limitation is **the absence of a hierarchical document representation between OCR recognition and financial extraction**.

## 2.1 Current production flow

```text
                    Uploaded Payslip
                           │
                    PDF Firewall
                           │
                  Payslip Segmenter
                           │
                  Rust Native Engine
                           │
                  PDFium Text Reader
                           │
                    Scanned Page
                           │
                  Render at 300 DPI
                           │
              OpenCV detect_page_columns()
                           │
              ┌────────────┴────────────┐
              │                         │
         Header Crop                Body Crop
          0% – 44%                  20% – 100%
              │                         │
           "OCR:"              "Table Recognition:"
              │                         │
              └────────────┬────────────┘
                           │
                parse_vl_output_to_rows()
                           │
                    Flat List[Row]
                           │
                  split_side_by_side()
                           │
                     payable_rows()
                           │
                Rust / Deterministic
                           │
               Arithmetic Validation
                           │
             Tesseract / Qwen Recovery
                           │
                Final Financial Audit
```

**The structural information is lost at the conversion to `List[Row]`.**

## 2.2 Current deployed environment

I verified these values against the running containers.

| Component | Current configuration |
|---|---|
| Recognition model | PaddleOCR-VL-1.6 |
| Model size | 0.9B |
| Model format | GGUF + MMProj |
| Inference runtime | llama.cpp CUDA |
| GPU | RTX 5050 Laptop, 8 GB |
| Context window | 6,144 tokens |
| Maximum generated tokens | 4,096 |
| Parallel inference slots | 1 |
| Temperature | 0 |
| Individual VLM timeout | 60 seconds |
| Document OCR timeout | 180 seconds |
| Standard image pixel ceiling | 1,450,000 |
| High-resolution pixel ceiling | 1,900,000 |
| OpenCV in production container | Installed |
| NumPy in production container | Installed |
| PaddleOCR Python SDK in production | Not installed |
| PaddlePaddle in production | Not installed |
| Cross-process inference lock | Redis |
| Local LLM fallback | Qwen 2.5 7B |

Relevant files:

- [payslip_paddle_vl.py](C:/Projects/onboarding-bre-engine/app/services/payslip_paddle_vl.py)
- [config.py](C:/Projects/onboarding-bre-engine/app/core/config.py#L56)
- [docker-compose.yml](C:/Projects/onboarding-bre-engine/docker-compose.yml#L273)
- [docker-compose.gpu.yml](C:/Projects/onboarding-bre-engine/docker-compose.gpu.yml)

The Python configuration defaults to Tesseract and a 45-second VLM timeout. Docker overrides these to PaddleOCR-VL and 60 seconds.

---

# 3. Root-cause diagnosis

## 3.1 Problem A — The body crop assumes one logical table

**Severity: Critical**

Inside [parse_page_image_sync()](C:/Projects/onboarding-bre-engine/app/services/payslip_paddle_vl.py#L364), sufficiently large images follow this approach:

```python
header_crop = pil_image.crop(
    (0, 0, w, int(h * 0.44))
)

body_crop = pil_image.crop(
    (0, int(h * 0.20), w, h)
)
```

The header receives:

```python
_HEADER_PROMPT = "OCR:"
```

The entire remaining body receives:

```python
_OCR_PROMPT = "Table Recognition:"
```

Smaller images receive a single full-page table recognition request.

### Why this fails on Indian payslips

Consider a typical Indian payslip layout.

```text
┌─────────────────────────────────────────────────────┐
│                  COMPANY NAME                       │
│             PAYSLIP FOR APRIL 2026                  │
├─────────────────────────┬───────────────────────────┤
│ Employee Information    │ Employment Information    │
│ Name, PAN, UAN          │ Grade, Department, DOJ    │
├─────────────────────────┴───────────────────────────┤
│                 Attendance Details                  │
│ Paid Days | LOP | Leave | Working Days               │
├─────────────────────────┬───────────────────────────┤
│ EARNINGS                │ DEDUCTIONS                │
├──────────┬──────┬───────┼────────────┬──────┬───────┤
│ Component│Month │ YTD   │ Component  │Month │ YTD   │
├──────────┼──────┼───────┼────────────┼──────┼───────┤
│ Basic    │30000 │360000 │ PF         │1800  │21600  │
│ HRA      │12000 │144000 │ Income Tax │2200  │26400  │
├──────────┴──────┴───────┼────────────┴──────┴───────┤
│ Total Earnings  42000   │ Total Deductions   4000   │
├─────────────────────────┴───────────────────────────┤
│                  NET PAY 38000                      │
├─────────────────────────────────────────────────────┤
│               Employer Contributions                │
├─────────────────────────────────────────────────────┤
│                  Income Tax / YTD                   │
└─────────────────────────────────────────────────────┘
```

Visually, this is one outer rectangle containing multiple logical tables with different column schemas.

The current engine submits most of this structure as one recognition task.

Consequently, the model must simultaneously infer:

- Multiple independent column systems.
- Nested section boundaries.
- Full-width headings.
- Side-by-side financial tables.
- Merged cells.
- Employee and employer contributions.
- Monthly and annual amounts.
- Attendance numbers.
- Salary summaries.

The recognition model can successfully read the numbers while assigning them to an incorrect grid structure.

### Additional problem — overlapping recognition

The header and body crops overlap between 20% and 44% of the page.

That is a **24% vertical overlap**.

Currently, the resulting rows are appended together without spatial deduplication at this stage.

This creates opportunities for:

- Duplicate salary components.
- Duplicate headings.
- Repeated employee information.
- Conflicting totals.
- Incorrect component summation.

---

## 3.2 Problem B — The deployed GGUF model is an element recognizer

**Severity: Critical**

There is an important distinction between the standalone PaddleOCR-VL recognition model and the complete PaddleOCR-VL document parsing pipeline.

| Capability | Current GGUF endpoint | Full PaddleOCR-VL pipeline |
|---|---|---|
| Text recognition | Yes | Yes |
| Table recognition | Yes | Yes |
| Formula recognition | Yes | Yes |
| Chart recognition | Yes | Yes |
| Text spotting | Supported by model | Supported |
| Page-level layout detection | No separate detector | Yes |
| Layout categories | Requires additional processing | Yes |
| Region bounding boxes | Limited to supported recognition modes | Yes |
| Layout reading order | No dedicated layout stage | Yes |
| Per-region recognition | Requires orchestration | Yes |
| Semantic payslip child tables | Requires custom logic | Requires custom logic |
| Financial validation | No | No |

The official GGUF documentation describes six element-level recognition modes:

```text
OCR:
Table Recognition:
Formula Recognition:
Chart Recognition:
Seal Recognition:
Spotting:
```

It also documents connecting the complete `PaddleOCRVL` pipeline to an existing llama.cpp recognition server.

Sources: [Official PaddleOCR-VL-1.6 GGUF](https://huggingface.co/PaddlePaddle/PaddleOCR-VL-1.6-GGUF) and [PaddleOCR-VL pipeline documentation](https://www.paddleocr.ai/latest/en/version3.x/pipeline_usage/PaddleOCR-VL.html).

### Can we simply change the prompt?

We could experiment with a prompt such as:

```text
Identify all nested tables, section headers,
child tables and footers. Return hierarchical JSON.
```

However, I would not introduce this approach into production as the primary extraction mechanism.

There is no documented, reliable hierarchical payslip JSON prompt for the deployed model.

Similarly, `Spotting:` can provide useful text localization evidence, subject to runtime configuration, but it does not establish semantic relationships between salary tables.

### Would switching to vLLM solve this?

**No.**

Switching inference servers alone would not introduce a layout detector or payslip-specific hierarchy.

The current llama.cpp deployment can already serve the recognition portion of the full official pipeline.

---

## 3.3 Problem C — Even PP-DocLayoutV3 can detect a single outer table

This is particularly important given the diagnostic inspector we previously implemented.

Our live test on `3.pdf` returned eight layout regions:

| Detected category | Count |
|---|---:|
| Header image | 1 |
| Header | 5 |
| Table | 1 |
| Number | 1 |

The full layout-first pipeline still identified **one main table**.

The diagnostic deterministic mapping subsequently returned an incorrect gross salary and triggered arithmetic review.

PP-DocLayoutV3 supports layout regions, polygon detection and logical reading order. Its generic region categories do not inherently encode Indian payroll concepts such as Earnings, Deductions, Employer PF or YTD. [Official PP-DocLayoutV3 documentation](https://huggingface.co/PaddlePaddle/PP-DocLayoutV3).

Therefore, adding PP-DocLayoutV3 alone will not completely solve your problem.

We need a second level of segmentation inside detected table regions.

---

## 3.4 Problem D — `_TableExtractor` cannot maintain nested table state

**Severity: Critical**

Current implementation:

[_TableExtractor](C:/Projects/onboarding-bre-engine/app/services/payslip_paddle_vl.py#L54)

It maintains a single parsing context:

```python
self._in_table = False
self._in_row = False
self._in_cell = False

self._col_idx = 0
self._cell_colspan = 1
self._cell_buf = []
self._row_cells = []
```

This is sufficient for simple HTML tables.

Nested HTML tables require a stack containing the active parent table, row, cell and child table contexts.

### Current HTML support

| HTML element | Current support | Required upgrade |
|---|---|---|
| `<table>` | Basic | Recursive table stack |
| Nested `<table>` | Broken | Parent-child preservation |
| `<tr>` | Yes | Preserve row role and table identity |
| `<td>` | Yes | Preserve cell geometry and spans |
| `<th>` | Treated like `<td>` | Preserve header semantics |
| `<thead>` | Ignored structurally | Header group |
| `<tbody>` | Ignored structurally | Body group |
| `<tfoot>` | Ignored structurally | Footer group |
| `<caption>` | Lost inside table | Table title |
| `colspan` | Partial positional support | Preserve explicit span |
| `rowspan` | Unsupported | Occupied-cell tracking |
| `<br>` | Converted to spaces | Preserve meaningful line boundaries |
| Empty cells | Removed from row content | Preserve logical positions |

### Confirmed parser experiment

I passed a synthetic nested HTML table through the existing production parser.

The input contained:

```text
Employee Info
    └── Earnings
          └── Basic | 1000
Outer amount
Net Pay | 950
```

Actual parser output:

```python
[
    ["Earnings", "Amount"],
    ["Basic", "1000"],
    ["Outer amountNet Pay950"]
]
```

The parent employee information was lost, and the outer amount was concatenated with the net-pay footer.

**This is a confirmed parser defect independent of OCR accuracy.**

---

## 3.5 Problem E — OTSL structure is flattened prematurely

Current implementation:

[_parse_otsl_rows()](C:/Projects/onboarding-bre-engine/app/services/payslip_paddle_vl.py#L167)

The parser recognizes these tokens:

| Token | Structural meaning |
|---|---|
| `<fcel>` | Filled cell |
| `<ecel>` | Empty cell |
| `<lcel>` | Horizontal continuation |
| `<ucel>` | Vertical continuation |
| `<xcel>` | Combined span continuation |
| `<nl>` | New row |

The current parser advances column indices for continuation tokens but does not retain complete merged-cell relationships.

Consider this structure:

```text
┌───────────────────┬───────────────────┐
│     EARNINGS      │    DEDUCTIONS     │
├──────────┬────────┼──────────┬────────┤
│ Component│ Amount │ Component│ Amount │
└──────────┴────────┴──────────┴────────┘
```

The first row contains two logical cells spanning four physical columns.

The existing parser retains approximate x positions but loses the information that:

- Earnings owns columns 0–1.
- Deductions owns columns 2–3.
- The first row is a grouped section header.
- The following row is a child column header.
- The subsequent rows should inherit those relationships.

We should reconstruct an occupancy grid before converting anything to `Row`.

OTSL reconstruction can recover explicit span relationships. Additional semantic logic is required to infer independent child tables.

---

## 3.6 Problem F — Page-level coordinates are unsuitable for child tables

Current implementation:

- [detect_page_columns()](C:/Projects/onboarding-bre-engine/app/services/payslip_reader.py#L515)
- [_col_to_physical_x()](C:/Projects/onboarding-bre-engine/app/services/payslip_paddle_vl.py#L140)

`detect_page_columns()` finds major vertical lines across the entire document image.

That already provides a useful starting point. However, nested tables frequently have different internal column boundaries.

```text
Employee Info       │ 2 columns
Attendance          │ 5 columns
Earnings            │ 4 columns
Deductions          │ 3 columns
Net Salary          │ 1 merged cell
Tax Worksheet       │ 6 columns
```

A single global column map cannot accurately represent every section.

### Confirmed coordinate defect

The existing fallback calculation contains:

```python
usable = max(
    page_width_pt - 2 * _SYNTH_X0,
    420.0
)
```

I tested a child region measuring 200 PDF points in width.

The parser returned:

```python
xs = [36.0, 246.0]
```

The second coordinate lies outside the region.

This must be addressed before introducing child-region cropping.

### Additional geometry limitations

Current Paddle-generated rows generally contain:

```python
y0 = 0.0
y1 = 0.0
confs = [98.0, ...]
```

The `98.0` value is assigned by the adapter. It is not measured per-cell OCR confidence.

The upgraded architecture should distinguish actual detector confidence, estimated coordinates and unknown recognition confidence.

---

# 4. Upgrade options — ranked

The following ratings are engineering estimates based on the implementation and observed results. They are not measured accuracy benchmarks.

| Option | Expected hierarchy accuracy | Additional latency | Additional VRAM | Implementation effort | Rank |
|---|---|---|---|---|---:|
| **A + C — OpenCV segmentation + reconstruction** | Very high on ruled grids | Moderate | Minimal | Medium–High | **1** |
| **A + C — PP-DocLayoutV3 CPU + OpenCV + reconstruction** | High across diverse layouts | Moderate–High | Minimal | High | **2** |
| **C — Structural reconstruction alone** | High when recognition preserves cells | Very low | None | Medium | **3** |
| A — OpenCV region cropping alone | High on clearly separated grids | Moderate | Minimal | Medium | 4 |
| A — PP-DocLayoutV3 alone | Good page-level layout | Moderate–High | Minimal on CPU | Medium | 5 |
| B — Custom VLM prompting alone | Uncertain | Variable | Minimal | Low | 6 |

## Option A — Two-stage layout detection and child-region recognition

### A1. OpenCV hierarchical grid segmentation

**Recommended primary approach for your current production environment.**

OpenCV and NumPy are already available inside the running application container.

We can implement the following sequence:

```text
Rendered Payslip
       │
       ▼
Grayscale and adaptive threshold
       │
       ▼
Horizontal and vertical line extraction
       │
       ▼
Grid intersections and whitespace analysis
       │
       ▼
Outer table detection
       │
       ▼
Internal row and column boundary detection
       │
       ▼
Merged-cell and separator analysis
       │
       ▼
Child region proposals
       │
       ▼
Semantic classification using recognized labels
       │
       ▼
Selective child-region OCR
```

### Physical segmentation techniques

| Technique | Purpose |
|---|---|
| Adaptive thresholding | Handle low-contrast scans |
| Horizontal morphology | Detect row boundaries and section separators |
| Vertical morphology | Detect internal column systems |
| Grid intersections | Identify cell boundaries |
| Contour hierarchy | Identify enclosed structures |
| Horizontal whitespace projection | Detect independent vertical sections |
| Vertical whitespace projection | Detect side-by-side child tables |
| Line continuity analysis | Identify merged heading and footer cells |
| Column-pattern changes | Locate transitions between different tables |
| OCR heading anchors | Assign financial meaning |

A crucial design decision is to avoid treating every enclosed rectangle as a child table.

A payslip may contain 150 individual cells but only six logical sections.

The algorithm must group connected cells using shared boundaries, recurring column patterns and recognized headings.

### Expected output

```text
Main Payslip Table
│
├── Employee Information
├── Employment Information
├── Attendance
├── Salary Components
│   ├── Earnings
│   │   ├── Section heading
│   │   ├── Column headers
│   │   ├── Component rows
│   │   └── Total earnings
│   │
│   └── Deductions
│       ├── Section heading
│       ├── Column headers
│       ├── Component rows
│       └── Total deductions
│
├── Net Pay Summary
├── Employer Contributions
└── Tax / YTD Information
```

### Advantages

- Uses existing CPU dependencies.
- Requires no additional GPU model.
- Provides physical cell coordinates.
- Works well for bordered government and corporate payslips.
- Reduces the recognition burden on individual VLM requests.
- Makes targeted recovery possible.

### Limitations

- Borderless tables.
- Broken or faded lines.
- Photographs with perspective distortion.
- Watermarks intersecting grids.
- Dense overlapping text.
- Visually similar sections without headings.

These cases justify an optional layout detector and structural reconstruction.

---

## Option A2 — PP-DocLayoutV3 followed by internal segmentation

We have already demonstrated that this architecture works locally through the isolated diagnostic inspector.

The production integration could use:

```text
PP-DocLayoutV3 — CPU
         │
         ├── Document title
         ├── Header
         ├── Text
         ├── Main Table
         │       │
         │       └── OpenCV internal segmentation
         │               ├── Employee Information
         │               ├── Earnings
         │               ├── Deductions
         │               └── Net Pay
         └── Footer
```

The layout detector should identify coarse regions. OpenCV and semantic analysis should further subdivide large table regions.

### Recommended deployment

```text
FastAPI / Celery
       │
       ├── OpenCV — CPU
       │
       ├── PP-DocLayoutV3 — optional CPU service
       │
       ├── PaddleOCR-VL-1.6 — existing GPU service
       │
       └── Qwen 2.5 7B — existing GPU service
```

For your 8 GB GPU, I would keep PP-DocLayoutV3 on CPU initially.

The isolated diagnostic application already contains a useful reference implementation:

[diagnostics/paddle/pipeline.py](C:/Projects/onboarding-bre-engine/diagnostics/paddle/pipeline.py)

Production should not depend directly on the diagnostic application.

---

## Option B — Native VLM prompting and layout modes

### What is possible with the existing GGUF server?

| Feature | Feasible now? |
|---|---|
| Recognize a cropped earnings table | Yes |
| Recognize a cropped deductions table | Yes |
| Recognize a separate header | Yes |
| Recognize a net-pay footer | Yes |
| Recognize multiple sequential regions | Yes |
| Experiment with text spotting | Yes, verify runtime pixel settings |
| Reliably detect semantic child tables using one custom prompt | Unverified |
| Produce guaranteed recursive HTML | Unverified |
| Produce guaranteed hierarchical salary JSON | Unverified |
| Run the full official pipeline against the existing server | Yes, with additional client dependencies |

### Recommended recognition routing

| Region | Recognition prompt |
|---|---|
| Company name | `OCR:` |
| Payslip period | `OCR:` |
| Employee information | `OCR:` or `Table Recognition:` |
| Attendance | `Table Recognition:` |
| Earnings | `Table Recognition:` |
| Deductions | `Table Recognition:` |
| Gross and deduction totals | `OCR:` or `Table Recognition:` |
| Net-pay summary | `OCR:` |
| Amount in words | `OCR:` |
| Employer contributions | `Table Recognition:` |
| Tax worksheet | `Table Recognition:` when required |

I would avoid running every one of these requests on every payslip.

The goal should be to recognize the smallest number of regions necessary to produce verified financial evidence.

---

## Option C — Post-OCR structural reconstruction

**This should be implemented first.**

It addresses confirmed defects without adding inference calls or GPU requirements.

### C1. Recursive HTML parser

Replace the current single-context `_TableExtractor` implementation with a stack-based parser.

Conceptually:

```text
TableContext
├── table_id
├── parent_table_id
├── caption
├── current_section
├── current_row
├── current_cell
├── occupied_columns
├── pending_rowspans
└── child_tables[]
```

When a nested `<table>` starts, the parser pushes a new context.

When it ends, the parser restores the parent context and attaches the child table to its parent cell.

### C2. OTSL occupancy grid

Reconstruct each OTSL table into a logical grid.

```text
Physical grid

┌────────────┬──────────┬────────────┬──────────┐
│ EARNINGS              │ DEDUCTIONS            │
├────────────┼──────────┼────────────┼──────────┤
│ Component  │ Amount   │ Component  │ Amount   │
├────────────┼──────────┼────────────┼──────────┤
│ Basic      │ 30000    │ PF         │ 1800     │
└────────────┴──────────┴────────────┴──────────┘
```

Internally:

```text
Row 0
    Cell 0 → Earnings, colspan=2
    Cell 2 → Deductions, colspan=2

Row 1
    Cell 0 → Component
    Cell 1 → Amount
    Cell 2 → Component
    Cell 3 → Amount

Row 2
    Cell 0 → Basic
    Cell 1 → 30000
    Cell 2 → PF
    Cell 3 → 1800
```

The structural representation should retain empty slots and span ownership while ensuring merged amounts are never counted multiple times.

### C3. Semantic section reconstruction

Once the logical grid exists, classify regions using evidence such as:

| Recognized evidence | Proposed semantic classification |
|---|---|
| Employee Code, PAN, UAN, Department | `employee_info` |
| Paid Days, LOP, Attendance | `attendance` |
| Earnings, Income, Emoluments | `earnings` |
| Deductions, Recoveries | `deductions` |
| Employer PF, Employer NPS | `employer_contributions` |
| Gross Pay, Total Earnings | `earnings_footer` |
| Total Deductions, Total Recovery | `deductions_footer` |
| Net Pay, Take Home | `net_pay_summary` |
| Income Tax Worksheet | `tax_worksheet` |
| YTD, Annual Income | `annual_or_ytd` |

The classifier must consider the table context, bounding box, neighboring headers and amount relationships.

For example, `Contributions` can refer to employee deductions on some payslips. An unconditional exclusion would introduce regressions.

---

# 5. Recommended hierarchical data model

I recommend introducing an intermediate document structure that remains internal to the extraction service.

## 5.1 Proposed object hierarchy

```text
PayslipDocument
└── Page[]
    └── LayoutBlock[]
        └── Table
            ├── SectionHeading[]
            ├── ColumnHeader[]
            ├── TableRow[]
            │   └── TableCell[]
            ├── TableFooter[]
            └── ChildTable[]
                ├── SectionHeading[]
                ├── ColumnHeader[]
                ├── TableRow[]
                └── TableFooter[]
```

Each node should preserve:

- Unique identifier.
- Parent identifier.
- Page number.
- Physical bounding box.
- Logical reading order.
- Semantic role.
- Raw OCR content.
- Recognition source.
- Detection confidence, when supplied.
- Structural confidence or classification evidence.
- Original cell references.
- Coordinate provenance.

## 5.2 Example structured JSON

The following is a proposed internal representation using illustrative salary figures.

```json
{
  "page": 1,
  "width": 2480,
  "height": 3508,
  "coordinate_space": "page_pixels",
  "tables": [
    {
      "id": "p1-t1",
      "parent_id": null,
      "type": "main_payslip",
      "bbox": [100, 300, 2380, 3000],
      "children": [
        {
          "id": "p1-t1-earnings",
          "parent_id": "p1-t1",
          "type": "earnings",
          "bbox": [100, 900, 1240, 2000],
          "heading": {
            "text": "EARNINGS",
            "colspan": 3
          },
          "headers": [
            {
              "text": "Component",
              "column": 0,
              "role": "label"
            },
            {
              "text": "Monthly",
              "column": 1,
              "role": "payable"
            },
            {
              "text": "YTD",
              "column": 2,
              "role": "ytd"
            }
          ],
          "rows": [
            {
              "id": "earn-r1",
              "cells": [
                {
                  "text": "Basic",
                  "column": 0
                },
                {
                  "text": "30,000.00",
                  "column": 1
                },
                {
                  "text": "3,60,000.00",
                  "column": 2
                }
              ]
            },
            {
              "id": "earn-r2",
              "cells": [
                {
                  "text": "HRA",
                  "column": 0
                },
                {
                  "text": "12,000.00",
                  "column": 1
                }
              ]
            }
          ],
          "footer": {
            "label": "Total Earnings",
            "raw_amount": "42,000.00",
            "amount_paise": 4200000
          }
        },
        {
          "id": "p1-t1-deductions",
          "parent_id": "p1-t1",
          "type": "deductions",
          "bbox": [1240, 900, 2380, 2000],
          "rows": [
            {
              "label": "PF",
              "raw_amount": "1,800.00"
            },
            {
              "label": "Income Tax",
              "raw_amount": "2,200.00"
            }
          ],
          "footer": {
            "label": "Total Deductions",
            "raw_amount": "4,000.00",
            "amount_paise": 400000
          }
        },
        {
          "id": "p1-t1-net",
          "parent_id": "p1-t1",
          "type": "net_pay_summary",
          "bbox": [100, 2000, 2380, 2150],
          "label": "Net Pay",
          "raw_amount": "38,000.00",
          "amount_paise": 3800000
        }
      ]
    }
  ]
}
```

This structure would also allow the diagnostic inspector to display:

- Main table boundaries.
- Child table boundaries.
- Section headings.
- Column headers.
- Individual component rows.
- Financial footers.
- Excluded financial regions.
- Reading order.

The original PaddleOCR response should remain separately available for debugging. Inferred hierarchy must be distinguishable from model-produced output.

---

# 6. Backward compatibility with the existing architecture

## 6.1 Preserve the public `Row` interface

The existing reader uses:

```python
@dataclass
class Row:
    page: int
    cells: List[str]
    xs: List[float]
    y0: float
    y1: float
    confs: List[float]
    columns: dict[str, str]
```

We should retain this interface.

The hierarchical output should pass through a compatibility adapter.

```text
             Hierarchical Payslip Document
                          │
             ┌────────────┴────────────┐
             │                         │
       Structured JSON           Row Projection
             │                         │
       Diagnostic UI             Existing List[Row]
                                       │
                              Existing Consumers
```

## 6.2 Example projected rows

The earlier hierarchical JSON should produce rows equivalent to:

```python
Row(1, ["Earnings", "Monthly", "YTD"], ...)
Row(1, ["Basic", "30,000.00", "3,60,000.00"], ...)
Row(1, ["HRA", "12,000.00"], ...)
Row(1, ["Total Earnings", "42,000.00"], ...)

Row(1, ["Deductions", "Amount"], ...)
Row(1, ["PF", "1,800.00"], ...)
Row(1, ["Income Tax", "2,200.00"], ...)
Row(1, ["Total Deductions", "4,000.00"], ...)

Row(1, ["Net Pay", "38,000.00"], ...)
```

The production projection must use recognized labels and values. It should not manufacture salary evidence to complete an incomplete table.

The adapter must also preserve blank payable positions, physical column alignment and original page numbers.

## 6.3 Compatibility with `payslip_reader.py`

The existing [split_side_by_side()](C:/Projects/onboarding-bre-engine/app/services/payslip_reader.py#L430) already attempts to transform combined Earnings/Deductions tables into independent blocks.

However, it relies on heading patterns, column positions and finding a subsequent total row.

The upgraded adapter should ensure that:

- Already-separated child tables are processed once.
- Unresolved combined tables can continue using the existing splitter.
- Employer contributions remain isolated.
- Repeated header and body evidence is deduplicated spatially.
- A child table cannot unintentionally consume the following child table.

## 6.4 Compatibility with `payslip_deterministic.py`

The most important consumers are:

- [payable_rows()](C:/Projects/onboarding-bre-engine/app/services/payslip_deterministic.py#L316)
- [column_conflicts()](C:/Projects/onboarding-bre-engine/app/services/payslip_deterministic.py#L369)
- [extract()](C:/Projects/onboarding-bre-engine/app/services/payslip_deterministic.py#L444)

The existing deterministic layer already understands:

- Monthly versus YTD.
- Rate versus payable amounts.
- Arrears.
- Earnings and deductions sections.
- Employer contribution exclusions.
- Horizontal salary summaries.
- Column conflicts.

The hierarchical layer should improve the evidence supplied to these functions.

One specific risk is that `payable_rows()` currently stops when it encounters certain tax worksheet headings. Incorrectly ordering a tax child table before a valid net-pay summary could suppress legitimate financial evidence.

The adapter should maintain separate payroll and supplementary sections, with explicit boundaries.

## 6.5 Compatibility with Rust

Current [payslip_rust.run_rows()](C:/Projects/onboarding-bre-engine/app/services/payslip_rust.py) serializes only:

```json
{
  "page": 1,
  "cells": ["Basic", "30,000.00"],
  "xs": [52.0, 240.0],
  "y0": 195.0,
  "y1": 210.0
}
```

That contract can remain unchanged.

The hierarchy should be projected into the existing Rust input representation before calling:

```text
payslip-cli --rows-json -
```

I also checked Rust's `from_input_rows()` implementation. It consumes the supplied row sequence and expands individual cells.

**No Rust schema or binary changes are required for the initial implementation.**

---

# 7. Protecting the ±₹1 arithmetic gate

Your current arithmetic architecture should remain authoritative.

[payslip_gate.py](C:/Projects/onboarding-bre-engine/app/services/payslip_gate.py)

```python
TOLERANCE_PAISE = 100
```

The upgraded extraction must continue passing through:

```python
payslip_gate.evaluate()
payslip_gate.rank()
payslip_gate.audit_final_fields()
```

### Mandatory financial invariants

| Validation | Rule |
|---|---|
| Gross salary | Must be present |
| Net salary | Must be present and positive |
| Total deductions | Must be present |
| Pay period | Valid month and year |
| Earnings components | Must be present |
| Gross reconciliation | Existing component reconciliation within ₹1 |
| Deductions reconciliation | Existing deduction reconciliation within ₹1 |
| Net reconciliation | Gross − deductions = net within ₹1 |
| Monthly/YTD selection | Preserve existing payable-column rules |
| Net exceeds gross | Requires review |

### Additional structural review conditions

I recommend adding these supplementary review reasons after hierarchy reconstruction:

```text
ambiguous_child_table_boundary
unresolved_merged_cell
conflicting_region_totals
overlapping_salary_components
multiple_net_pay_candidates
unresolved_payable_column
truncated_table_recognition
incomplete_child_table
```

These should flow through the existing review mechanism.

They must remain attached to the relevant extraction candidate during Rust selection, deterministic evaluation and LLM fallback.

### Important financial limitation

Arithmetic reconciliation alone cannot guarantee correct field selection.

For example:

```text
Monthly Gross:      ₹50,000
Monthly Deductions:  ₹5,000
Monthly Net:        ₹45,000
```

And:

```text
YTD Gross:         ₹600,000
YTD Deductions:     ₹60,000
YTD Net:           ₹540,000
```

Both sets reconcile perfectly.

Only correct structural and semantic identification establishes which set represents monthly income.

This is one of the strongest reasons to introduce hierarchical extraction.

---

# 8. Recommended production architecture

```text
                      PDF Firewall
                            │
                  Multi-slip Segmentation
                            │
                   Rust Native PDF Engine
                            │
                    PDFium Text Reader
                            │
                     Scanned Document
                            │
                    OpenCV Preprocessing
                            │
             ┌──────────────┴──────────────┐
             │                             │
       Ruled Grid Detection        Optional PP-DocLayoutV3
             │                             │
             └──────────────┬──────────────┘
                            │
                 Main Layout Regions
                            │
              Internal Grid Segmentation
                            │
          ┌─────────┬───────┴───────┬──────────┐
          │         │               │          │
       Metadata  Earnings      Deductions    Summary
          │         │               │          │
          └─────────┴───────┬───────┴──────────┘
                            │
                Selective PaddleOCR-VL
                            │
                  HTML / OTSL Parser
                            │
               Hierarchical Reconstruction
                            │
                  Spatial Deduplication
                            │
                Semantic Classification
                            │
                 Compatibility Adapter
                            │
                      List[Row]
                            │
              ┌─────────────┴─────────────┐
              │                           │
         Rust Engine              Python Deterministic
              │                           │
              └─────────────┬─────────────┘
                            │
                  Financial Validation
                            │
                   Targeted Recovery
                            │
                  Existing Qwen Fallback
                            │
                   Final Paise Audit
                            │
                  Three-slip Aggregator
                            │
                       BRE / FOIR
```

The digital PDF fast path remains unchanged.

---

# 9. Latency and 8 GB VRAM feasibility

Your current hardware can support the recommended approach without introducing another GPU-resident recognition model.

## 9.1 Previously measured local performance

From our earlier full-pipeline diagnostic test:

| Operation | Observed time |
|---|---:|
| First PDF, including initialization | 65.9 s |
| Repeat PDF | 28.7 s |
| JPEG | 27.2 s |
| PNG | 23.6 s |
| Two-page PDF | 56.0 s |

These measurements include the diagnostic pipeline's CPU layout detection and region recognition.

They are reference observations, not production latency guarantees.

## 9.2 Recommended resource allocation

| Component | Device | Additional GPU requirement |
|---|---|---|
| PDFium | CPU | None |
| OpenCV morphology | CPU | None |
| HTML/OTSL reconstruction | CPU | None |
| Semantic classification | CPU | None |
| PP-DocLayoutV3 | CPU | None |
| PaddleOCR-VL-1.6 | Existing GPU service | Reuse existing allocation |
| Qwen 2.5 7B | Existing GPU service | Reuse existing allocation |

### Latency risk

The current production OCR timeout is 180 seconds per document read.

Individual region requests can each consume up to 60 seconds, with additional inference-lock waiting time.

Unrestricted region recognition could therefore exceed the document budget, especially for three concurrent uploads.

### Recommended adaptive inference strategy

| Situation | Proposed action |
|---|---|
| Simple digital PDF | Existing Rust fast path |
| Simple scanned table | Existing banded OCR with improved reconstruction |
| Clearly separated ruled tables | Region-specific recognition |
| One large nested grid | Internal segmentation and selective crops |
| Uncertain net salary | Retry only the summary region |
| Uncertain payable amount | Retry the affected financial table |
| Unresolved complex layout | Optional PP-DocLayoutV3 |
| Remaining financial inconsistencies | Existing Tesseract and Qwen recovery |

I would initially benchmark a maximum of four recognition requests per page, including retries, under a shared document deadline.

This is a proposed starting budget that needs measurement against your payslip corpus.

---

# 10. Exact files and functions to modify

## Phase 1 — Structural parser reconstruction

| File | Function or component | Proposed change |
|---|---|---|
| [payslip_paddle_vl.py](C:/Projects/onboarding-bre-engine/app/services/payslip_paddle_vl.py) | `_TableExtractor` | Recursive HTML table contexts |
| Same | `_parse_otsl_rows()` | Reconstruct span-aware occupancy grid |
| Same | `_col_to_physical_x()` | Region-relative coordinate calculation |
| Same | `_expand_net_pay_row()` | Preserve source references and coordinate bounds |
| Same | `parse_vl_output_to_rows()` | Preserve existing signature through compatibility projection |
| **New** `app/services/payslip_table_structure.py` | `TableNode`, `TableCell`, `TableRow`, `TableSection` | Hierarchical data model |
| **New** `app/services/payslip_table_structure.py` | `reconstruct_otsl_grid()` | Span reconstruction |
| **New** `app/services/payslip_table_structure.py` | `classify_table_sections()` | Headings, body, subtotal and footer identification |
| **New** `app/services/payslip_table_structure.py` | `project_to_rows()` | Backward-compatible conversion |

**No model or Docker upgrade required.**

## Phase 2 — Physical child table detection

| File | Function | Proposed change |
|---|---|---|
| **New** `app/services/payslip_layout.py` | `detect_layout_regions()` | Page-level region detection |
| Same | `extract_grid_lines()` | Horizontal and vertical morphology |
| Same | `detect_table_cells()` | Grid intersection analysis |
| Same | `split_nested_tables()` | Hierarchical child segmentation |
| Same | `detect_section_boundaries()` | Column transitions and separators |
| Same | `map_region_coordinates()` | Crop-to-page coordinate transformation |
| [payslip_reader.py](C:/Projects/onboarding-bre-engine/app/services/payslip_reader.py#L515) | `detect_page_columns()` | Reuse or extend with region-specific geometry |
| Same | `read_pdf()` | Collect hierarchical extraction results |
| Same | `split_side_by_side()` | Prevent double splitting |
| [payslip_paddle_vl.py](C:/Projects/onboarding-bre-engine/app/services/payslip_paddle_vl.py#L364) | `parse_page_image_sync()` | Adaptive region orchestration |
| Same | `_query_vl_sync()` | Response metadata and truncation detection |

**No additional model weights required for the OpenCV path.**

## Phase 3 — Contract and validation integration

| File | Proposed changes |
|---|---|
| [payslip_deterministic.py](C:/Projects/onboarding-bre-engine/app/services/payslip_deterministic.py) | Verify section boundaries and payable-column handling. Modify only where regression tests demonstrate a need |
| [payslip_service.py](C:/Projects/onboarding-bre-engine/app/services/payslip_service.py) | Propagate structural warnings, manage OCR budgets and targeted recovery |
| [payslip_gate.py](C:/Projects/onboarding-bre-engine/app/services/payslip_gate.py) | Preserve existing arithmetic rules. Additional structural review checks only if required |
| [config.py](C:/Projects/onboarding-bre-engine/app/core/config.py) | Feature flags and inference budgets |
| [docker-compose.yml](C:/Projects/onboarding-bre-engine/docker-compose.yml) | Expose feature settings consistently to FastAPI and Celery |

## Phase 4 — Optional layout detector

| File | Proposed change |
|---|---|
| **New** `app/services/payslip_layout_client.py` | Local PP-DocLayoutV3 client |
| **New** `docker-compose.layout.yml` | Optional CPU-only layout service |
| **New** dedicated layout Dockerfile | Isolated PaddlePaddle dependencies |
| [Diagnostic pipeline](C:/Projects/onboarding-bre-engine/diagnostics/paddle/pipeline.py) | Expose reconstructed hierarchy for inspection |
| [Diagnostic UI](C:/Projects/onboarding-bre-engine/diagnostics/paddle/ui/inspector.js) | Parent/child overlays and expandable table hierarchy |

## Files that should remain unchanged initially

- `app/services/payslip_rust.py`
- `app/services/payslip_llm.py`
- `app/services/payslip_aggregator.py`
- `app/services/payslip_segmenter.py`
- `app/api/schemas/onboarding.py`
- `app/api/v1/endpoints/onboarding.py`
- `frontend/components/PayslipUpload.tsx`
- `app/services/bre_engine.py`
- FOIR service
- Rust CLI input schemas
- `docker-compose.gpu.yml`

---

# 11. Proposed feature flags

I recommend introducing the following configuration parameters with the new execution paths disabled by default.

```env
PAYSLIP_HIERARCHICAL_TABLES_ENABLED=false

PAYSLIP_LAYOUT_BACKEND=opencv

PAYSLIP_LAYOUT_REGION_OCR_ENABLED=false

PAYSLIP_LAYOUT_MAX_REGIONS_PER_PAGE=4

PAYSLIP_LAYOUT_MAX_DEPTH=3

PAYSLIP_LAYOUT_SHADOW_MODE=true

PAYSLIP_LAYOUT_DEBUG_JSON=false

PAYSLIP_LAYOUT_DETECTOR_URL=http://payslip-layout:8081
```

### Shadow mode

```text
Existing OCR response
        │
        ├── Existing parser
        │       └── Production extraction
        │
        └── Hierarchical parser
                └── Comparison metrics only
```

This allows us to evaluate Phase 1 without changing production decisions or doubling recognition calls.

Region-specific OCR experiments should run separately with explicit resource limits.

---

# 12. Regression testing strategy

We already have an excellent starting corpus in `payslip-001`.

The earlier benchmark contained:

- 83 PDFs.
- 80 unique documents.
- 29 scanned documents that returned extraction results.
- Multiple employer formats.
- Multi-month documents.
- Government payslips.
- Complex financial tables.

Since the production pipeline has changed since that benchmark, we should establish a fresh baseline before implementing the upgrade.

## Required test cases

| Test case | Expected behavior |
|---|---|
| Nested HTML table | Parent and child tables preserved |
| Multiple sibling tables | Independent column definitions |
| HTML `rowspan` | Correct occupied-column handling |
| HTML `colspan` | Correct group-header ownership |
| OTSL horizontal spans | Correct child-column grouping |
| OTSL vertical spans | Correct cell inheritance |
| Blank monthly amount | No substitution from YTD |
| Earnings and deductions side by side | Separate financial sections |
| Attendance values | Excluded from salary components |
| Employer PF | Excluded from employee deductions where applicable |
| Net-pay footer | Preserved independently |
| Header/body overlap | No duplicated amounts |
| Repeated page headers | No repeated components |
| Truncated OCR output | Recovery or manual review |
| Rupee arithmetic difference of ₹1 | Existing tolerance preserved |
| Rupee arithmetic difference of ₹1.01 | Arithmetic failure |
| Multiple salary periods | Existing segmentation preserved |

### Metrics to measure

- Gross salary exact-match accuracy.
- Net salary exact-match accuracy.
- Total deductions exact-match accuracy.
- Pay-period accuracy.
- Component classification accuracy.
- Child-table detection precision and recall.
- Incorrect automatic acceptance.
- Manual-review rate.
- Qwen fallback frequency.
- P50 and P95 latency.
- Peak RAM and VRAM consumption.

The most important release criterion should be **zero newly introduced incorrect automatic acceptances on the verified regression corpus**.

---

# 13. Final recommendation

| Decision | Recommendation |
|---|---|
| Replace PaddleOCR-VL-1.6 | No |
| Replace GGUF model weights | No |
| Replace llama.cpp with vLLM | No |
| Upgrade GPU | No immediate requirement |
| Add recursive HTML parsing | **Yes** |
| Add span-aware OTSL reconstruction | **Yes** |
| Add OpenCV child-table segmentation | **Yes** |
| Add region-specific OCR | **Yes, selectively** |
| Add PP-DocLayoutV3 | Optional CPU enhancement |
| Preserve existing `Row` contract | **Mandatory** |
| Preserve Rust engine | **Mandatory** |
| Preserve ±₹1 arithmetic gate | **Mandatory** |
| Introduce hierarchical debug JSON | **Yes** |
| Extend existing diagnostic inspector | **Yes** |

**Recommended implementation sequence:**

1. **Phase 1 — Structural reconstruction.** Fix confirmed nested HTML, OTSL span and coordinate defects.
2. **Phase 2 — OpenCV segmentation.** Identify independent child tables inside large outer grids.
3. **Phase 3 — Selective region recognition.** Recognize ambiguous financial sections independently.
4. **Phase 4 — Hierarchical diagnostic visualization.** Inspect parent-child relationships and financial evidence.
5. **Phase 5 — Optional PP-DocLayoutV3 integration.** Address borderless and visually complex documents.
6. **Phase 6 — Full corpus regression and controlled production rollout.**

The underlying principle is straightforward. **PaddleOCR should recognize the document, the hierarchical layer should understand its structure, and the existing financial engine should decide whether the extracted salary is trustworthy.**

---

# 14. Integrated Authoritative Execution Specifications (Browser-Verified)

This section integrates verified specifications from the official upstream repositories and runtime artifacts so an implementing agent can execute Phases 1–6 strictly without guesswork or trial-and-error.

Verified primary sources:
- `HuggingFace`: [PaddlePaddle/PaddleOCR-VL-1.6-GGUF](https://huggingface.co/PaddlePaddle/PaddleOCR-VL-1.6-GGUF) (`README.md`, `chat_template.jinja`, `/tree/main`)
- `PaddleOCR Docs`: [PaddleOCR-VL Pipeline Usage](https://www.paddleocr.ai/latest/en/version3.x/pipeline_usage/PaddleOCR-VL.html) (`PaddleOCR-VL.en.md` parameter tables)
- `HuggingFace`: [PaddlePaddle/PP-DocLayoutV3](https://huggingface.co/PaddlePaddle/PP-DocLayoutV3) (`README.md`, `inference.yml`)
- `Local Inspector`: [diagnostics/paddle/pipeline.py](C:/Projects/onboarding-bre-engine/diagnostics/paddle/pipeline.py)

---

## 14.1 Official `PaddleOCR-VL-1.6-GGUF` & `llama-server` Runtime Contract

Agents **MUST** enforce these exact GGUF filenames, vision pixel caps, chat template flags, and prompt strings:

| Parameter / Artifact | Verified Exact Specification | Production Impact / Action Required |
|---|---|---|
| Weight filename | `PaddleOCR-VL-1.6-GGUF.gguf` (936 MB) | Keep exact name in `paddleocr-vl-pull` (note upstream *Usage Tips* omit `-GGUF`, while `Basic Usage` & `/tree/main` use `-GGUF`). |
| Projector filename | `PaddleOCR-VL-1.6-GGUF-mmproj.gguf` (882 MB) | Must be mounted read-only into `llama-server` via `--mmproj`. |
| `clip.vision.image_max_pixels` (Default) | **`1,003,520` pixels** | **CRITICAL:** Currently [payslip_paddle_vl.py](C:/Projects/onboarding-bre-engine/app/services/payslip_paddle_vl.py#L29) sets `_MAX_IMAGE_PIXELS = 1_450_000` and `_HIGH_RES_BAND_PIXELS = 1_900_000`. Unless `gguf_set_metadata.py` bumps `clip.vision.image_max_pixels` in `mmproj.gguf` (up to `1,605,632`), `llama.cpp` downscales images > `1,003,520` px internally. Match client band caps (`<= 1,003,520` default or patch GGUF metadata explicitly to `1,605,632`). |
| `clip.vision.image_max_pixels` (`Spotting:`) | **`1,605,632` pixels** | Mandatory metadata update via `gguf_set_metadata.py ... clip.vision.image_max_pixels 1605632 --force` before using the `Spotting:` prompt. |
| Official `chat_template.jinja` | `cls_token="<|begin_of_sentence|>"`, user turn: `User: <|IMAGE_START|><|IMAGE_PLACEHOLDER|><|IMAGE_END|>{text}\n`, `eos_token="</s>"` | Always pass `--jinja` on `llama-server` (`docker-compose.yml`) so multimodal tokens serialize per `chat_template.jinja`. |
| Exact 6 Element Prompts | `OCR:`, `Formula Recognition:`, `Table Recognition:`, `Chart Recognition:`, `Seal Recognition:`, `Spotting:` | **Never** send unverified multi-task JSON instructions as the primary extraction path. |
| Truncation Guardrail | Check OpenAI response `choices[0].get("finish_reason")` | Currently `_query_vl_sync()` ignores `finish_reason`. Agent **MUST** inspect `finish_reason == "length"`: mark table `truncated = True`, attach `truncated_table_recognition`, and trigger child-crop recovery or manual review. |
| Official `vl_rec_backend` (SDK mode) | `vl_rec_backend="llama-cpp-server"`, `vl_rec_server_url`, `vl_rec_api_model_name="PaddleOCR-VL-1.6"`, `vl_rec_max_concurrency=1` | Already verified working against `http://paddleocr-vl:8080/v1` in [diagnostics/paddle/pipeline.py](C:/Projects/onboarding-bre-engine/diagnostics/paddle/pipeline.py#L22). |
| Official `vlm_extra_args` (SDK mode) | `table_min_pixels`, `table_max_pixels`, `ocr_min_pixels`, `ocr_max_pixels` + `format_block_content=True\|False`, `repetition_penalty`, `max_new_tokens` | Use `table_max_pixels` in SDK mode to prevent excessive token counts on nested grids. |

---

## 14.2 Complete `PP-DocLayoutV3` Schema, Preprocessing & Payslip Filter Rules

When Phase 4 (`PAYSLIP_LAYOUT_BACKEND=pp_doclayout_v3` or diagnostic pipeline) runs, agents **MUST** implement against these exact verified contracts from `PaddlePaddle/PP-DocLayoutV3` (`inference.yml`):

1. **Architecture & Preprocessing Config:**
   - Architecture: `DETR` (`mode: paddle`, `metric: COCO`, `draw_threshold: 0.5`).
   - Resize transform: `target_size: [800, 800]`, `interp: 2`, `keep_ratio: false`; `NormalizeImage` (`mean: [0,0,0]`, `std: [1,1,1]`, `norm_type: none`).
   - Shape modes (`layout_shape_mode`): `"rect"`, `"quad"`, `"poly"`, `"auto"` (default `"auto"`).
2. **Exact 25-Class `label_list` Taxonomy (`index 0..24`):**
   ```python
   PP_DOCLAYOUT_V3_LABELS = (
       "abstract", "algorithm", "aside_text", "chart", "content",
       "display_formula", "doc_title", "figure_title", "footer", "footer_image",
       "footnote", "formula_number", "header", "header_image", "image",
       "inline_formula", "number", "paragraph_title", "reference", "reference_content",
       "seal", "table", "text", "vertical_text", "vision_footnote",
   )
   ```
3. **Mandatory Polygon-to-AABB Reduction (`bounds()` Contract):**
   Verified in [diagnostics/paddle/pipeline.py](C:/Projects/onboarding-bre-engine/diagnostics/paddle/pipeline.py#L27): multi-point polygons `[[x1, y1], ...]` **MUST** be normalized via `[min(xs), min(ys), max(xs), max(ys)]`, verified finite (`math.isfinite`), clamped to `[0, 0, page_w, page_h]`, and discarded if `x0 >= x1 or y0 >= y1`.
4. **CRITICAL Payslip Override on `markdown_ignore_labels`:**
   - Official `PaddleOCR-VL.html` defaults `markdown_ignore_labels` to `['number', 'footnote', 'header', 'header_image', 'footer', 'footer_image', 'aside_text']`.
   - **Agent MUST NOT apply that default ignore list on payslips.** On Indian payslips, `header`, `doc_title`, `paragraph_title`, `footer`, `number`, and `text` routinely contain the **Employer Name, Salary Month/Year, Employee PAN/UAN, and Net Pay**.
   - **Allowed Ignore Set:** Discard ONLY pure non-text visual noise (`{"image", "header_image", "footer_image"}`), route `{"seal"}` to logging only, route `{"table"}` to OpenCV internal child segmentation + `"Table Recognition:"`, and route `{"header", "doc_title", "paragraph_title", "text", "footer", "number", "aside_text"}` to `"OCR:"`.
5. **CPU Container Flags (`x64 CPU`):**
   - Official defaults: `device="cpu"`, `enable_mkldnn=True`, `cpu_threads=10`.
   - Slim Docker container safety contract (verified in `diagnostics/paddle/pipeline.py`): pass `enable_mkldnn=False`, `cpu_threads=2`, `use_queues=False`, `use_doc_orientation_classify=False`, `use_doc_unwarping=False` unless benchmarked safe with oneDNN in the target image.

---

## 14.3 Recursive HTML Parser State Machine (`_TableExtractor`)

Replace single-state flags in `_TableExtractor` with an explicit stack so nested `<table>`, `<thead>`/`<tbody>`/`<tfoot>`, `<caption>`, `colspan`, `rowspan`, and `<br>` behave deterministically:

1. **Context Stack:**
   ```python
   @dataclass
   class HtmlTableFrame:
       table_id: str
       parent_table_id: Optional[str]
       section_group: str  # "thead" | "tbody" | "tfoot"
       caption: Optional[str] = None
       row_idx: int = -1
       col_idx: int = 0
       occupied: Dict[Tuple[int, int], bool] = field(default_factory=dict)
       rows: List[ParsedCellRow] = field(default_factory=list)
       child_tables: List["HtmlTableFrame"] = field(default_factory=list)
       in_row: bool = False
       in_cell: bool = False
       is_header_cell: bool = False
       colspan: int = 1
       rowspan: int = 1
       cell_buf: List[str] = field(default_factory=list)
       row_cells: List[ParsedCell] = field(default_factory=list)
   ```
2. **Mandatory Stack Rules:**
   - **Nested `<table>`:** If `self._stack` is non-empty when a child `<table>` opens while `in_cell` is `True`, push a new `HtmlTableFrame(parent_table_id=top.table_id)` onto `self._stack`. Do **not** clear `top.cell_buf` until the child closes; attach finished child table to `top.child_tables` AND record a structural marker on that cell.
   - **Occupied-Grid Cursor (`rowspan` + `colspan`):** On `<tr>` start, increment `frame.row_idx += 1` and set `frame.col_idx = 0`. Before placing each `<td>`/`<th>`, advance `while frame.occupied.get((frame.row_idx, frame.col_idx)): frame.col_idx += 1`. On `</td>`/`</th>`, mark `(frame.row_idx + dr, frame.col_idx + dc)` in `frame.occupied` for `dr in range(rowspan)`, `dc in range(colspan)`.
   - **`<br>` Boundary Rule:** Do **not** collapse `<br>` blindly to `" "` when a stacked cell holds multiple distinct lines (`"BASIC SALARY<br>HRA"` matched with `"30,000.00<br>12,000.00"`). Preserve `"\n"` inside `cell_buf` cleanly; if all cells in a `<tr>` contain the same line count `L > 1` on `\n`, expand them into `L` aligned sub-rows (`row_idx.0 .. row_idx.(L-1)`) before downstream emission!
   - **Empty Cells:** Retain empty `<td></td>` placeholders in the logical occupancy grid (`text=""`, `col=c, colspan=cs`) so column indices downstream never shift.

---

## 14.4 OTSL Span-Aware Occupancy Grid Reconstruction

`_parse_otsl_rows()` **MUST** build a full 2D grid matrix first before creating any `TableNode` or `Row`:

1. Split stream cleanly by `<nl>` (trimmed; ignore empty trailing rows).
2. For each row `r`:
   - `<fcel>`: starts a filled cell anchored at `(r, c)`. Read text up to next tag.
   - `<ecel>`: starts an explicitly empty cell anchored at `(r, c)`. Must consume column `c` so later columns keep their true index.
   - `<lcel>`: merges horizontally **leftward** — increment `colspan += 1` of the nearest anchor cell in row `r` to the left. Never duplicate the text into column `c`.
   - `<ucel>`: merges vertically **upward** — increment `rowspan += 1` of the nearest anchor cell in column `c` above. Never count merged numeric values twice.
   - `<xcel>`: extends **both** horizontally and vertically (`colspan`/`rowspan` continuation along the spanned rectangle).
3. Track active anchor lookup `(r, c) -> root_cell_id` across the matrix so grouped column headers (`Row 0: Earnings (colspan=3) | Deductions (colspan=2)`) explicitly bind child headers (`Row 1: Rate | Monthly | Arrear | Component | Amount`) by column-interval overlap (`child_col in [parent.col, parent.col + parent.colspan - 1]`).

---

## 14.5 Hierarchical Data Model Specification (`app/services/payslip_table_structure.py`)

Implement these exact internal typed dataclasses (projected cleanly to `List[Row]` for Rust/deterministic compatibility):

```python
@dataclass(slots=True)
class TableCell:
    row: int
    col: int
    colspan: int
    rowspan: int
    text: str
    is_header: bool = False
    is_empty: bool = False
    bbox_pt: Optional[Tuple[float, float, float, float]] = None
    ocr_conf: float = -1.0  # -1.0 = unmeasured (NEVER fake 98.0)

@dataclass(slots=True)
class TableRowNode:
    row_id: str
    row_index: int
    role: str  # "section_heading" | "column_header" | "item" | "subtotal" | "footer"
    cells: List[TableCell]
    bbox_pt: Optional[Tuple[float, float, float, float]] = None

@dataclass(slots=True)
class TableNode:
    table_id: str
    parent_id: Optional[str]
    semantic_type: str  # "main_payslip" | "employee_info" | "attendance" | "earnings" | "deductions" | "employer_contributions" | "net_pay_summary" | "tax_worksheet" | "annual_or_ytd" | "unknown"
    bbox_pt: Tuple[float, float, float, float]
    page: int
    source: str  # "paddle_vl" | "opencv_grid" | "pp_doclayout_v3"
    confidence_source: str  # "vl_detector" | "estimated" | "unknown"
    headers: List[TableRowNode] = field(default_factory=list)
    rows: List[TableRowNode] = field(default_factory=list)
    footers: List[TableRowNode] = field(default_factory=list)
    children: List["TableNode"] = field(default_factory=list)
    truncated: bool = False
    warnings: List[str] = field(default_factory=list)
```

### Deterministic Semantic Classification (`classify_table_sections()`)
- **Rule 1 (`employer_contributions`):** Heading contains `\bemployer\b|\ber\.?\s*(pf|epf|nps|esi|contrib)|\bcompany\s+contrib`. **Never** merge with `deductions`. (Bare `"Contributions"` without `"Employer"` stays inspectable by column/net math rather than blindly dropped.)
- **Rule 2 (`tax_worksheet` / `annual_or_ytd`):** Heading contains `income tax worksheet|tax working|chapter vi-?a|taxable hra|tds deducted monthly|projection`. Isolate at end; **never** place before `net_pay_summary`.
- **Rule 3 (`attendance`):** Headers/labels dominated (`>= 50%` of cells) by `days|lop|lwp|arrear days|leave|payable days|working days` with no salary totals. Exclude from `earnings`/`deductions`.
- **Rule 4 (`project_to_rows()` Contract):**
  - Emit blocks in strict deterministic payroll order:
    `employee_info` → `earnings` (with explicit header + column names + component rows + `Total/Gross Earnings` footer) → `deductions` (with explicit header + component rows + `Total Deductions` footer) → `net_pay_summary` → *(stopped cleanly before `employer_contributions` / `tax_worksheet`)*.
  - Retain empty `"Monthly"`/`"Rate"` columns as physical gaps in `Row.xs` so `payslip_deterministic.payable_rows()` never shifts columns!

---

## 14.6 Region-Relative Coordinate Restoration & Confidence Provenance

Fixes Section 3.6's 200-pt crop overflow defect (`max(..., 420.0)`):

1. **Exact Linear Transform (`map_region_coordinates()`):**
   Given a crop spanning PDF points `(region_x0, region_y0, region_x1, region_y1)` (`region_w = region_x1 - region_x0 > 0`):
   ```python
   def map_col_x_to_page_pt(
       col_idx: int,
       total_cols: int,
       region_x0: float,
       region_x1: float,
       local_col_edges_pt: Optional[Sequence[float]] = None,
   ) -> float:
       region_w = max(region_x1 - region_x0, 1.0)
       if local_col_edges_pt and len(local_col_edges_pt) >= total_cols + 1 and 0 <= col_idx < len(local_col_edges_pt) - 1:
           # local_col_edges_pt MUST already be relative to region_x0 (or full-page clamped within [region_x0, region_x1])
           x = min(max(float(local_col_edges_pt[col_idx]) + 2.0, region_x0), region_x1 - 1.0)
           return round(x, 2)
       pad = min(4.0, region_w * 0.03)
       usable = max(region_w - 2.0 * pad, 1.0)
       step = usable / max(total_cols, 1)
       return round(region_x0 + pad + col_idx * step, 2)
   ```
   - On a 200-pt child crop `[40.0, 240.0]` with 2 columns, this emits `[44.0, 140.0]` — **strictly inside `[40.0, 240.0]`** (never `246.0`!).
2. **`y0`, `y1`, and `confs` Contract:**
   - Populate `Row.y0` and `Row.y1` from evenly interpolated row vertical bands inside the crop `[region_y0, region_y1]` (or OpenCV horizontal grid row lines when detected), ordered strictly top-to-bottom.
   - Populate `Row.confs` with `[-1.0] * len(cells)` (unknown VLM token confidence) alongside metadata `confidence_source = "unknown"` — **never** emit synthetic `98.0` claiming measured OCR confidence.

---

## 14.7 Spatial Deduplication Spec (Resolving the 20%–44% Overlap)

When overlapping crops (`header_crop` `0%–44%` and `body_crop` `20%–100%`) both capture lines inside the overlap band:
- Normalize each row signature as `(page, norm_text, round(y0_pt / 18.0))` where `norm_text = re.sub(r"[^a-z0-9.]+", "", row.text().lower())`.
- Precedence rule: **Structured table rows (`Table Recognition:` / `OTSL` / `HTML`) strictly win over ungridded `"OCR:"` text lines** when two rows sit within `abs(y0_a - y0_b) <= 24.0 pt` AND share either identical `norm_text` OR >= 85% overlapping numeric tokens + matching label prefix.
- Keep one canonical occurrence only; if a conflicting numeric amount exists at the same `y_pt` overlap, emit `overlapping_salary_components` rather than silently keeping both!

---

## 14.8 OpenCV Internal Grid Segmentation Specification (`app/services/payslip_layout.py`)

Operating at **300 DPI** (`~2480 × 3508` A4):
1. **Binary Ink Mask:** `cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 31, 12)` (resilient to uneven camera lighting / stamps).
2. **Morphological Line Extraction (width `W`, height `H`):**
   - Horizontal lines: kernel `(max(W // 22, 40), 1)`, followed by `min_run >= W * 0.25`.
   - Vertical lines: kernel `(1, max(H // 45, 30))`, followed by `min_run >= H * 0.08`.
3. **Child Region Proposal Rules:**
   - Detect outer bordered tables via external/tree contour hierarchy (`cv2.RETR_TREE`).
   - Inside any outer table > 25% of page height:
     - Locate full-width horizontal separator lines (lines spanning `>= 85%` of outer box width) to split stacked bands cleanly (`Header`, `Attendance`, `Salary Table`, `Net Summary`, `Tax Worksheet`).
     - Inside a `Salary Table` band, detect a full-height vertical splitter (`>= 70%` of band height, sitting between `35%` and `65%` of band width) OR vertical whitespace valley (`>= 2.5%` width gap with distinct left/right amount columns) to propose independent **`left_child` (Earnings)** and **`right_child` (Deductions)** crops!
     - Bound proposals strictly: merge adjacent non-financial rows so total VLM calls stay **≤ 4 requests per page** (`Header OCR`, `Main/Left Table`, `Right Table`, `Summary/Retry` — stopping before `Tax Worksheet`).

---

## 14.9 Structural Review Triggers, Budget Guardrails & Final Gate

Attach explicit structural `reviewReasons` on the candidate's metadata and pass them through `payslip_gate.audit_final_fields()`:

| Review Reason | Exact Deterministic Trigger | Blocks Auto-Accept? |
|---|---|---|
| `truncated_table_recognition` | `llama-server` returns `finish_reason == "length"` on any table region | **Yes** |
| `unresolved_merged_cell` | `<lcel>`/`<ucel>`/`<xcel>` or HTML `colspan`/`rowspan` wraps conflicting numeric amounts within the same logical cell | **Yes** |
| `conflicting_region_totals` | Child table footer total differs from another printed total on the same page by `> ₹1` (`100` paise) | **Yes** |
| `overlapping_salary_components` | Spatial deduplication detects same component label with differing amounts across overlapping bands | **Yes** |
| `ambiguous_child_table_boundary` | Side-by-side table split finds `>= 2` valid split points OR OpenCV vertical divider cuts through digits | **Yes** |
| `multiple_net_pay_candidates` | Two distinct `Net Pay` summary blocks found with `abs(a - b) > 100` paise | **Yes** |
| `unresolved_payable_column` | Multi-column table lacks distinct `Payable`/`Total`/`Monthly`/`Current` vs `YTD`/`Rate` header differentiation | **Yes** |
| `incomplete_child_table` | Earnings section detected with header only (`0` item rows) OR deductions footer missing alongside missing item rows | **Yes** |

**Shared VLM Page Budget:**
- Enforce `MAX_VLM_CALLS_PER_PAGE = 4` (including selective targeted retries).
- Respect shared `PAYSLIP_OCR_TIMEOUT_S = 180.0`: compute remaining deadline before each region call; if `remaining < 12.0s`, abort additional VLM calls cleanly and fall back to Tesseract / partial evidence rather than hanging until timeout.

---

## 14.10 Feature Flags, Docker Compose Parity & Shadow Mode Protocol

Add all flags in both [config.py](C:/Projects/onboarding-bre-engine/app/core/config.py) and `web` / `celery_worker` in [docker-compose.yml](C:/Projects/onboarding-bre-engine/docker-compose.yml):

| Env Flag | Default | Allowed Values / Contract |
|---|---|---|
| `PAYSLIP_HIERARCHICAL_TABLES_ENABLED` | `false` (Phase 1 rollout) -> `true` after gate | `bool`: enables Phase 1–2 hierarchical reconstruction + `project_to_rows()`. |
| `PAYSLIP_LAYOUT_BACKEND` | `"opencv"` | `"opencv"` \| `"pp_doclayout_v3"`. |
| `PAYSLIP_LAYOUT_REGION_OCR_ENABLED` | `false` | `bool`: enables Phase 2–3 child-region cropping (kept `<= PAYSLIP_LAYOUT_MAX_REGIONS_PER_PAGE`). |
| `PAYSLIP_LAYOUT_MAX_REGIONS_PER_PAGE` | `4` | `int`: hard cap on VLM `/chat/completions` calls per page (retries included). |
| `PAYSLIP_LAYOUT_MAX_DEPTH` | `3` | `int`: max recursion depth for nested HTML tables / child grids. |
| `PAYSLIP_LAYOUT_SHADOW_MODE` | `true` | `bool`: runs Phase 1 `payslip_table_structure` on the exact same VLM response, logs `gross`/`net`/`reasons` diffs + hierarchy JSON when `PAYSLIP_LAYOUT_DEBUG_JSON=true`, **without altering production decisions** until `0` regressions are verified across the 83-PDF corpus. |
| `PAYSLIP_LAYOUT_DEBUG_JSON` | `false` | `bool`: attaches hierarchical tree snapshot in diagnostic / debug metadata only. |
| `PAYSLIP_LAYOUT_DETECTOR_URL` | `"http://payslip-layout:8081"` | HTTP endpoint for optional CPU `PP-DocLayoutV3` service (`docker-compose.layout.yml`). |

**Mandatory Shadow Promotion Criteria:**
Switch `PAYSLIP_HIERARCHICAL_TABLES_ENABLED=true` and `PAYSLIP_LAYOUT_SHADOW_MODE=false` **only** when shadow evaluation on `cibil-pdf-scrapper/payslip-001` proves:
1. **Zero** newly introduced false `auto_accept` decisions (`±₹1` / `100` paise invariant held on 100% of files).
2. **Equal or higher** scanned auto-accept rate (`>= 65.4%` baseline) and lower/equal Qwen escalation (`<= 34.6%`).
3. Nested HTML & OTSL synthetic test matrix (Section 12) **100% green**.