# Hybrid 3-Payslip Intelligence Pipeline

## 1. End-to-End Pipeline Flow

```mermaid
flowchart TD
    U["Frontend Step 3: PayslipUpload.tsx (1-3 PDFs)"] --> API["POST /api/v1/onboarding/documents/payslip/extract-batch"]
    API --> FW["1. PDF Firewall & SHA-256 (pdf_firewall.py + payslip_service.py)"]

    FW -->|"Invalid / Encrypted / 0-page / >5 MB"| ERR["422 or 413 Error"]
    FW -->|"Valid PDF bytes + fileHash"| BATCH["Concurrent Per-Slip Tasks (asyncio.gather)"]

    BATCH --> RUST1["2. Rust Native PDF Engine: payslip-cli - (payslip_rust.py)"]
    RUST1 -->|"auto_accept"| DONE_SLIP["Verified Slip (extractionSource: rust_engine)"]

    RUST1 -->|"SCAN_REQUIRED or needs_review"| READ{"3. payslip_reader.py (_PDFIUM_LOCK)"}
    READ -->|"Text layer >= 20 chars/page"| PDFIUM["pypdfium2 char boxes -> Rows"]
    READ -->|"Scanned page (< 20 chars)"| OCR["OpenCV Deskew + CLAHE + Column-Crop Tesseract"]

    PDFIUM --> RUST2["Rust Table/Gate: payslip-cli --rows-json - + payslip_deterministic.py"]
    OCR --> RUST2

    RUST2 -->|"auto_accept"| DONE_SLIP2["Verified Slip (0 LLM calls)"]
    RUST2 -->|"needs_review"| LLM["4. Ollama qwen2.5:7b-instruct (payslip_llm.py, Semaphore=1)"]

    LLM -->|"Ground values + 1 retry -> payslip_gate.py"| BEST["Pick Candidate with Fewest Gate Failures"]

    DONE_SLIP --> AGG
    DONE_SLIP2 --> AGG
    BEST --> AGG

    AGG["5. 3-Payslip Aggregator (payslip_aggregator.py)"]
    AGG -->|"Cross-checks: Dup Hash, Period, PAN/Employer, >25% Variance"| AVG["Compute Paise-Exact Avg Gross & Avg Net"]

    AVG -->|"reviewRequired == false"| STORE["useOnboardingStore.ts -> draft.grossSalary & draft.netSalary"]
    AVG -->|"reviewRequired == true"| REVIEW["Review UI -> User Confirms -> draft"]

    STORE --> BRE["BRE (bre_engine.py EMP-SAL-202) & Phase 2 FOIR (foir_service.py)"]
    REVIEW --> BRE
```

---

## 2. Layer & File Map

| Stage                                   | Responsibility                                                                                                       | Key Files & Symbols                                                                                          |
| :-------------------------------------- | :------------------------------------------------------------------------------------------------------------------- | :----------------------------------------------------------------------------------------------------------- |
| **UI Upload & Review**            | Multi-PDF picker (1–3 files), per-month breakdown, average display, applicant confirmation                          | `frontend/components/PayslipUpload.tsx`, `frontend/lib/api.ts`, `frontend/store/useOnboardingStore.ts` |
| **API & Schemas**                 | Single & batch HTTP endpoints, 5 MB/file validation, response models                                                 | `app/api/v1/endpoints/onboarding.py`, `app/api/schemas/onboarding.py`                                    |
| **Firewall & Orchestrator**       | PDF sanitization/inspection, SHA-256 hash, Rust → OCR → Deterministic → LLM routing                               | `app/services/pdf_firewall.py`, `app/services/payslip_service.py`                                        |
| **Rust Engine (`payslip-cli`)** | Fast PDF decoding (`coi-pdf`), multi-zone table splitting, accounting aliases, paise gate                          | `cibil-pdf-scrapper/crates/payslip-cli/src/{main,table,parser,gate}.rs`, `app/services/payslip_rust.py`  |
| **PDF Reader & Scan OCR**         | Thread-safe `pypdfium2` extraction, OpenCV deskew/CLAHE, vertical-divider column-crop Tesseract                    | `app/services/payslip_reader.py`, `app/services/payslip_deterministic.py`                                |
| **Local LLM & Arithmetic Gate**   | Bounded Ollama `qwen2.5:7b-instruct` (`Semaphore(1)`, `trust_env=False`), text grounding, `±₹1` paise gate | `app/services/payslip_llm.py`, `app/services/payslip_gate.py`                                            |
| **3-Slip Aggregator & BRE**       | Cross-slip dedup/period/identity/variance checks, Avg Gross & Avg Net → FOIR & BRE                                  | `app/services/payslip_aggregator.py`, `app/services/bre_engine.py`, `app/services/foir_service.py`     |
| **Runtime & Container Config**    | Binary path, timeouts, variance threshold, Ollama GPU settings                                                       | `app/core/config.py`, `Dockerfile`, `docker-compose.yml`, `docker-compose.gpu.yml`                   |

---

## 3. Running with Docker + GPU

1. Ensure `COMPOSE_FILE=docker-compose.yml;docker-compose.gpu.yml` is enabled in `.env` on NVIDIA hosts so `flowbre_ollama` uses the GPU instead of CPU.
2. Build and start the stack:
   ```powershell
   docker compose up -d --build
   ```
3. Verify `flowbre_ollama` is using GPU (`100% GPU`):
   ```powershell
   docker exec flowbre_ollama ollama ps
   ```
