from typing import Any, List, Optional
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    PROJECT_NAME: str = "FlowBRE Onboarding BRE Engine"
    API_V1_STR: str = "/api/v1"
    ENVIRONMENT: str = "development"
    LOG_LEVEL: str = "INFO"

    # PostgreSQL Database Settings
    POSTGRES_SERVER: str = "localhost"
    POSTGRES_USER: str = "bre_user"
    POSTGRES_PASSWORD: str = "bre_password_secure"
    POSTGRES_DB: str = "bre_db"
    POSTGRES_PORT: int = 5432
    DB_POOL_SIZE: int = 20
    DB_MAX_OVERFLOW: int = 10
    DB_POOL_RECYCLE: int = 3600

    @property
    def ASYNC_DATABASE_URI(self) -> str:
        return (
            f"postgresql+asyncpg://{self.POSTGRES_USER}:{self.POSTGRES_PASSWORD}"
            f"@{self.POSTGRES_SERVER}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
        )

    # Redis Settings
    REDIS_HOST: str = "localhost"
    REDIS_PORT: int = 6379
    REDIS_DB: int = 0

    @property
    def REDIS_URL(self) -> str:
        return f"redis://{self.REDIS_HOST}:{self.REDIS_PORT}/{self.REDIS_DB}"

    # Security Settings
    SECRET_KEY: str = "super-secret-jwt-key-flowbre-enterprise-2026"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440

    # Document OCR. Off by default so a host without the stack still serves
    # uploads; set OCR_REQUIRE_REAL=true where a simulated extraction must
    # never be mistaken for a reading of the applicant's card.
    OCR_REQUIRE_REAL: bool = False

    # CIBIL report parsing. Empty resolves to the workspace release build, then
    # PATH; the endpoint 503s naming the missing half when neither is present.
    CIBIL_ENGINE_BINARY: str = ""
    CIBIL_ENGINE_TIMEOUT_S: float = 25.0

    # Payslip reading: Rust payslip-cli engine + pdfium/OCR (PaddleOCR-VL-1.6 or Tesseract) + local Ollama fallback.
    PAYSLIP_ENGINE_BINARY: str = ""
    PAYSLIP_ENGINE_TIMEOUT_S: float = 25.0
    PAYSLIP_OCR_TIMEOUT_S: float = 180.0
    PAYSLIP_OCR_BACKEND: str = "tesseract"  # "paddle_vl" | "tesseract" | "paddle"
    PAYSLIP_PADDLE_VL_URL: str = "http://127.0.0.1:8080/v1"
    PAYSLIP_PADDLE_VL_MODEL: str = "PaddleOCR-VL-1.6"
    PAYSLIP_PADDLE_VL_TIMEOUT_S: float = 45.0
    # Phase 1–4 hierarchical table parser, OpenCV/PP-DocLayoutV3 layout segmentation & budget controls.
    PAYSLIP_HIERARCHICAL_TABLES_ENABLED: bool = True
    PAYSLIP_LAYOUT_BACKEND: str = "opencv"  # "opencv" | "pp_doclayout_v3"
    PAYSLIP_LAYOUT_REGION_OCR_ENABLED: bool = False
    PAYSLIP_LAYOUT_MAX_REGIONS_PER_PAGE: int = 4
    PAYSLIP_LAYOUT_MAX_DEPTH: int = 3
    PAYSLIP_LAYOUT_SHADOW_MODE: bool = False
    PAYSLIP_LAYOUT_DEBUG_JSON: bool = False
    PAYSLIP_LAYOUT_DETECTOR_URL: str = "http://payslip-layout:8081"
    PAYSLIP_LAYOUT_DETECTOR_TIMEOUT_S: float = 15.0
    # Hybrid pipeline: deterministic spatial/alias extraction runs before Ollama.
    PAYSLIP_DETERMINISTIC_FIRST: bool = True
    # Bound concurrent Ollama requests so 8 GB VRAM does not spill to CPU.
    PAYSLIP_LLM_MAX_CONCURRENCY: int = 1
    # Flag 3-payslip batches when (max - min) / avg exceeds this percentage.
    PAYSLIP_VARIANCE_THRESHOLD_PCT: float = 25.0
    # The local model that reads every payslip. Runs in Ollama on this host or
    # private network; no external API is used.
    PAYSLIP_LLM_URL: str = "http://127.0.0.1:11434"
    PAYSLIP_LLM_MODEL: str = "qwen2.5:7b-instruct"
    # Budget for the whole read (first answer plus any retry), including a cold
    # start that loads the model onto the GPU.
    PAYSLIP_LLM_TIMEOUT_S: float = 300.0

    # COI report parsing. Empty resolves to the workspace release build, then PATH.
    COI_ENGINE_BINARY: str = ""
    COI_ENGINE_TIMEOUT_S: float = 25.0

    # Latency SLA Targets (ms)
    SLA_GET_LOOKUP_MS: float = 30.0
    SLA_CRUD_EVAL_MS: float = 80.0
    SLA_ZEN_RAM_EVAL_MS: float = 10.0

    # Resend & Email Notification Settings
    RESEND_API_KEY: str = ""
    EMAIL_FROM: str = "FlowBRE Onboarding <onboarding@resend.dev>"
    FRONTEND_LOGIN_URL: str = "http://localhost:3000/auth/login"

    # SMTP Settings (e.g. Gmail SMTP)
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_USE_TLS: bool = True

    # CORS Allowed Origins
    CORS_ORIGINS: List[str] = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://localhost:9000",
        "http://127.0.0.1:9000",
    ]
    CORS_ORIGIN_REGEX: Optional[str] = r"^https?://(localhost|127\.0\.0\.1)(:[0-9]+)?$"

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v: Any) -> list[str]:
        if isinstance(v, str) and not v.startswith("["):
            return [i.strip() for i in v.split(",") if i.strip()]
        elif isinstance(v, (list, str)):
            return v
        return v

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", case_sensitive=True, extra="ignore"
    )


settings = Settings()
