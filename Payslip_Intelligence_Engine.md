# Universal Indian Payslip Intelligence Engine

## Architecture and implementation guide

### 1. Problem and constraints

The multi-tenant banking/BRE application must extract three monthly payslips from Indian employers with diverse layouts, without external cloud AI APIs. Current local inference uses `qwen2.5:7b-instruct` via Ollama. Development hardware: AMD Ryzen 7 260, RTX 5050 Laptop GPU (8 GB VRAM), 24 GB RAM, Windows 64-bit. The reported single-document limitation has not been diagnosed from logs or code.

### 2. Recommended architecture

Retain Qwen 2.5 7B as a secondary text interpretation engine, not the primary document reader. It is not a vision model. Extract first, interpret second, validate third.

``` mermaid
flowchart TD
 A[Upload three payslips] --> B[Tenant-aware job queue]
 B --> C[Independent document jobs]
 C --> D{Usable PDF text?}
 D -->|Yes| E[Rust PDF parser: text and coordinates]
 D -->|No| F[Local OCR and layout analysis]
 E --> G[Table reconstruction and field candidates]
 F --> G
 G --> H{Reliable extraction?}
 H -->|Yes| J[Deterministic financial validation]
 H -->|No| I[Local LLM: unresolved fields only]
 I --> J
 J --> K{Verified?}
 K -->|Yes| L[Three-month reconciliation and BRE]
 K -->|No| M[Manual review]
```

### 3. Technology alternatives

  --------------------------------------------------------------------------------------------------
  Technology                   Purpose                            Recommendation
  ---------------------------- ---------------------------------- ----------------------------------
  Rust + PDFium / pdfplumber   Digital PDF text and coordinates   Primary

  PaddleOCR                    Scanned documents                  Primary OCR

  PP-StructureV3               Layout and table recognition       Benchmark

  Tesseract                    Basic OCR                          Backup

  Qwen 2.5 3B                  Lightweight normalization          Benchmark

  Qwen 2.5 7B                  Complex interpretation             Retain

  Qwen 2.5 VL 3B               Visual document interpretation     Optional fallback

  LayoutLMv3                   Specialized field extraction       Long-term, requires labeled data

  Docling                      Document structure parsing         Alternative
  --------------------------------------------------------------------------------------------------

All components must run locally; verify model licenses, offline operation, and hardware compatibility before deployment.

### 4. Layout-independent extraction

Preserve page numbers, bounding boxes, row and column relationships, original text, and OCR confidence. Distinguish current-month amounts from YTD, annual CTC, employer contributions, and arrears. Use field aliases with spatial matching rather than regex alone.

  Canonical field    Example aliases
  ------------------ -------------------------------------------
  employee_name      Employee Name, Staff Name, Associate Name
  employee_id        Emp ID, Staff Code, Personnel No
  basic_salary       Basic, Basic Pay, Basic Earnings
  gross_salary       Gross Pay, Total Earnings
  net_salary         Take Home, Net Pay
  hra                HRA, House Rent Allowance
  provident_fund     PF, EPF, Employee PF
  professional_tax   PT, P.Tax, Prof Tax
  income_tax         TDS, IT, Income Tax
  total_deductions   Total Recovery, Total Deduction
  pay_period         Salary Month, Payroll Period
  lop_days           LOP, Loss of Pay, LWP

Example normalized output (synthetic):

``` json
{"employee_name":"Sample A","basic_salary":30000,"hra":15000,"gross_salary":45000,"provident_fund":1800,"professional_tax":200,"total_deductions":2000,"net_salary":43000,"currency":"INR"}
```

Production output must additionally include document ID, field-level evidence, validation status, and null for unresolved fields. Never invent missing amounts.

### 5. Ollama optimization

Stop the existing Ollama server before launching with these PowerShell settings:

``` powershell
$env:OLLAMA_NUM_PARALLEL="1"
$env:OLLAMA_MAX_LOADED_MODELS="1"
$env:OLLAMA_CONTEXT_LENGTH="4096"
$env:OLLAMA_MAX_QUEUE="128"
$env:OLLAMA_FLASH_ATTENTION="1"
$env:OLLAMA_KV_CACHE_TYPE="q8_0"
ollama serve
```

Check GPU utilization with `ollama ps` and `nvidia-smi`. These settings are starting points; verify support in the installed Ollama version and benchmark context requirements.

Example inference options (add messages or prompt and a JSON schema using the API's `format` field):

``` json
{"model":"qwen2.5:7b-instruct","stream":false,"keep_alive":"10m","options":{"temperature":0,"num_ctx":4096,"num_predict":1024}}
```

For lightweight normalization, benchmark `ollama pull qwen2.5:3b`. Do not silently truncate documents; split by logical sections if needed.

### 6. Processing three payslips

Accept all three uploads simultaneously. Create independent jobs. Run lightweight CPU extraction concurrently with bounded workers. Serialize GPU-heavy OCR/inference where necessary to avoid VRAM contention. Keep the model warm, pass only unresolved field candidates, and skip inference when deterministic extraction is sufficient. Aggregate results only after all required documents reach a terminal state. Use idempotency keys, bounded retries, timeouts, and per-tenant fair scheduling.

### 7. Banking-grade validation

-   Reconcile gross earnings, deductions, net pay, and applicable adjustments using decimal arithmetic or integer paise.
-   Match employee identity and flag employer changes across documents.
-   Verify three distinct required salary periods and detect duplicates using hashes and fingerprints.
-   Flag significant salary variation and cross-check bank statement credits when available.
-   Require source evidence for every accepted financial value; arithmetic agreement alone does not prove authenticity.
-   Send ambiguous or inconsistent cases to manual review before BRE decisions.

Illustrative net salaries: September INR 52,000; October INR 48,000; November INR 53,000. Average INR 51,000; minimum INR 48,000. Each bank's eligibility policy determines qualifying income, not the extraction engine.

### 8. Self-improving template registry

Fingerprint static labels, column positions, table structure, and geometry. Reuse approved rules for known layouts. For unknown layouts, generate candidate mappings, validate and obtain human approval before registration. Version templates, track accuracy, and support rollback. Share only authorized, non-personal layout metadata across tenants.

### 9. Recommended stack

  Layer                            Technology
  -------------------------------- -----------------------------------------
  Core extraction and validation   Existing Rust BRE engine
  PDF extraction                   PDFium / existing Rust parser
  Image preprocessing              OpenCV
  OCR and layout                   Python + PaddleOCR / PP-StructureV3
  Local inference                  Ollama, Qwen 2.5 7B / 3B
  Queue                            Redis Streams or PostgreSQL-backed jobs
  Template registry                PostgreSQL
  Deployment                       On-premise containers
  GPU workers                      One initially
  CPU workers                      Bounded configurable pool

### 10. Multi-tenant security

-   Block external network egress for inference and OCR services; provision model files locally.
-   Enforce tenant isolation in queues, storage, databases, caches, and access controls.
-   Encrypt data at rest and in transit; apply retention and deletion policies.
-   Prevent payslip data from entering logs, traces, or shared model histories.
-   Maintain audit trails, field evidence, model and template versions.
-   Treat document contents as untrusted data, not instructions; prevent prompt injection and sandbox document parsing.
-   Review licensing, dependencies, and applicable banking/privacy requirements before production.

### 11. Implementation roadmap

1.  Optimize Ollama and diagnose memory usage with three independent document jobs.
2.  Integrate PDF coordinate extraction, local OCR, table reconstruction, and field normalization.
3.  Implement deterministic financial validation, evidence capture, and manual review.
4.  Add approved template registry and layout fingerprinting.
5.  Benchmark unseen employer layouts, scanned documents, and concurrent tenant workloads.

### 12. Testing and acceptance

Target an authorized, anonymized benchmark of 500--1,000 payslips across diverse employer layouts, subject to availability. Hold out entire employer layouts for generalization testing. Include low-quality scans, rotated pages, password-protected PDFs, multiple pages, YTD columns, arrears, and duplicate documents. Measure exact field accuracy, incorrect automatic acceptance, manual review rate, p50/p95 latency, throughput, RAM and peak VRAM. Compare 3B and 7B models against the deterministic baseline. Set acceptance thresholds with banking stakeholders before production; no accuracy or throughput guarantees have been established.

### 13. Final recommendation

Use **Rust PDF Engine + PaddleOCR + Layout Analysis + Rule Engine + Qwen 2.5 + Financial Validation Engine**. Retain the existing 7B model initially, benchmark smaller alternatives, and avoid upgrading hardware until profiling establishes the bottleneck. Local processing and sequential inference are plausible on the reported hardware but must be tested. This design is a proposed architecture, not an audit of the existing code or actual payslips.

### References for implementation

-   Ollama documentation: https://docs.ollama.com/
-   PaddleOCR: https://github.com/PaddlePaddle/PaddleOCR
-   Docling: https://github.com/docling-project/docling
