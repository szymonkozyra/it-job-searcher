"""Ładowanie i ścisła walidacja konfiguracji z pliku .env / zmiennych środowiskowych."""

from pathlib import Path
from typing import Annotated, Literal

from pydantic import EmailStr, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from job_searcher.models import JobSource


def _split_csv(value: object) -> list[str]:
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",") if part.strip()]
        return list(dict.fromkeys(items))
    if isinstance(value, (list, tuple)):
        items = [str(part).strip() for part in value if str(part).strip()]
        return list(dict.fromkeys(items))
    raise ValueError("Oczekiwano listy rozdzielonej przecinkami.")


class Settings(BaseSettings):
    """Centralna konfiguracja aplikacji (niemutowalna)."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        frozen=True,
    )

    # Google Gemini API
    gemini_api_key: SecretStr
    gemini_model: str = Field(default="gemini-3.7-flash", min_length=1)
    gemini_fallback_models: Annotated[tuple[str, ...], NoDecode] = (
        "gemini-3.5-flash",
        "gemini-3.8-flash",
    )
    gemini_timeout_seconds: float = Field(default=120.0, gt=0.0, le=180.0)
    gemini_max_retries: int = Field(default=3, ge=0, le=10)
    gemini_rate_limit_delay_seconds: float = Field(default=4.5, ge=0.0, le=60.0)
    gemini_batch_size: int = Field(default=3, ge=1, le=15)
    gemini_max_description_chars: int = Field(default=6000, ge=500, le=30000)

    # SMTP
    smtp_host: str = Field(default="smtp.gmail.com", min_length=1)
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_security: Literal["starttls", "ssl"] = "starttls"
    smtp_username: EmailStr
    smtp_password: SecretStr
    email_from: EmailStr | None = None
    email_to: Annotated[tuple[EmailStr, ...], NoDecode]
    smtp_timeout_seconds: float = Field(default=20.0, gt=0.0, le=120.0)
    smtp_max_retries: int = Field(default=2, ge=0, le=5)
    send_empty_report: bool = False
    max_offers_per_report: int = Field(default=50, ge=1, le=100)
    report_subject_prefix: str = Field(default="[IT Job Searcher]", min_length=1, max_length=60)

    enabled_sources: Annotated[tuple[JobSource, ...], NoDecode] = (
        JobSource.JUSTJOINIT,
        JobSource.NOFLUFFJOBS,
        JobSource.BULLDOGJOB,
    )
    target_cities: Annotated[tuple[str, ...], NoDecode] = ("lublin", "radom")
    include_remote: bool = True
    allow_warsaw_hybrid: bool = True
    max_offer_age_hours: int = Field(default=72, ge=1, le=720)
    max_llm_evaluations_per_run: int = Field(default=60, ge=1, le=500)
    cross_source_dedup_days: int = Field(default=30, ge=1, le=365)
    jji_max_pages_per_query: int = Field(default=5, ge=1, le=30)
    nfj_max_pages: int = Field(default=6, ge=1, le=20)
    max_detail_fetches_per_source: int = Field(default=120, ge=1, le=300)

    # HTTP / Scraping
    http_timeout_seconds: float = Field(default=20.0, gt=0.0, le=120.0)
    http_user_agent: str = Field(
        default=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        min_length=10,
    )
    request_delay_min_seconds: float = Field(default=1.5, ge=0.0, le=30.0)
    request_delay_max_seconds: float = Field(default=3.5, ge=0.0, le=60.0)

    # Sciezki i logi
    database_path: Path = Path("data/offers.db")
    exclusions_file: Path = Path("data/excluded_offers.txt")
    candidate_profile_path: Path = Path("data/candidate_profile.md")
    log_dir: Path = Path("logs")
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    @field_validator("gemini_api_key", "smtp_password")
    @classmethod
    def _validate_non_empty_secret(cls, value: SecretStr) -> SecretStr:
        cleaned = value.get_secret_value().strip()
        if not cleaned or cleaned.startswith("your_"):
            raise ValueError(
                "Sekret jest pusty lub nadal zawiera wartość przykładową z .env.example."
            )
        return SecretStr(cleaned)

    @field_validator("gemini_fallback_models", mode="before")
    @classmethod
    def _parse_fallback_models(cls, value: object) -> list[str]:
        return _split_csv(value)

    @field_validator("email_from", mode="before")
    @classmethod
    def _empty_string_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("email_to", mode="before")
    @classmethod
    def _parse_email_to(cls, value: object) -> list[str]:
        items = _split_csv(value)
        if not items:
            raise ValueError("EMAIL_TO musi zawierać co najmniej jeden poprawny adres e-mail.")
        return items

    @field_validator("enabled_sources", mode="before")
    @classmethod
    def _parse_sources(cls, value: object) -> list[str]:
        items = [item.lower() for item in _split_csv(value)]
        if not items:
            raise ValueError("ENABLED_SOURCES musi zawierać co najmniej jedno źródło.")
        return items

    @field_validator("target_cities", mode="before")
    @classmethod
    def _parse_cities(cls, value: object) -> list[str]:
        return [item.lower() for item in _split_csv(value)]

    @model_validator(mode="after")
    def _validate_cross_field_rules(self) -> "Settings":
        if self.request_delay_max_seconds < self.request_delay_min_seconds:
            raise ValueError(
                "REQUEST_DELAY_MAX_SECONDS nie może być mniejsze niż REQUEST_DELAY_MIN_SECONDS."
            )
        if self.smtp_security == "ssl" and self.smtp_port == 587:
            raise ValueError("Port 587 wymaga SMTP_SECURITY=starttls (lub użyj portu 465 dla ssl).")
        if self.smtp_security == "starttls" and self.smtp_port == 465:
            raise ValueError("Port 465 wymaga SMTP_SECURITY=ssl (lub użyj portu 587 dla starttls).")
        if not self.include_remote and not self.target_cities and not self.allow_warsaw_hybrid:
            raise ValueError(
                "Włącz INCLUDE_REMOTE, ALLOW_WARSAW_HYBRID albo podaj miasta w TARGET_CITIES."
            )
        return self

    @property
    def resolved_email_from(self) -> str:
        """Adres nadawcy z fallbackiem na SMTP_USERNAME."""
        return str(self.email_from or self.smtp_username)

    def get_secrets_for_redaction(self) -> tuple[str, ...]:
        """Zwraca jawne sekrety wyłącznie do filtra maskowania logów."""
        return (
            self.gemini_api_key.get_secret_value(),
            self.smtp_password.get_secret_value(),
        )

    def ensure_directories(self) -> None:
        """Tworzy wymagane katalogi na bazę i logi."""
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self.exclusions_file.parent.mkdir(parents=True, exist_ok=True)
        self.candidate_profile_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)