"""Modele domenowe i schematy walidacji danych."""

from datetime import datetime, timezone
from enum import StrEnum

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, field_validator, model_validator


def utc_now() -> datetime:
    """Zwraca bieżący czas UTC (timezone-aware)."""
    return datetime.now(timezone.utc)


def _normalize_to_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class JobSource(StrEnum):
    """Obsługiwane portale z ogłoszeniami IT."""

    JUSTJOINIT = "justjoinit"
    NOFLUFFJOBS = "nofluffjobs"
    BULLDOGJOB = "bulldogjob"
    THEPROTOCOL = "theprotocol"


class WorkMode(StrEnum):
    """Tryb pracy."""

    REMOTE = "remote"
    HYBRID = "hybrid"
    ONSITE = "onsite"
    UNKNOWN = "unknown"


class OfferSection(StrEnum):
    """Klasyfikacja końcowa oferty przez ewaluator AI."""

    SECTION_A = "A"
    SECTION_B = "B"
    REJECTED = "REJECT"


class RawOffer(BaseModel):
    """Znormalizowana oferta pobrana z portalu źródłowego."""

    model_config = ConfigDict(frozen=True, str_strip_whitespace=True)

    source: JobSource
    external_id: str = Field(min_length=1, max_length=256)
    title: str = Field(min_length=1, max_length=300)
    company: str = Field(min_length=1, max_length=200)
    url: AnyHttpUrl
    locations: tuple[str, ...] = ()
    work_mode: WorkMode = WorkMode.UNKNOWN
    seniority: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()
    salary_text: str | None = Field(default=None, max_length=200)
    description: str = ""
    published_at: datetime | None = None
    fetched_at: datetime = Field(default_factory=utc_now)

    @field_validator("published_at", "fetched_at", mode="after")
    @classmethod
    def _ensure_utc(cls, value: datetime | None) -> datetime | None:
        return _normalize_to_utc(value)

    @property
    def dedup_key(self) -> str:
        """Deterministyczny klucz deduplikacji w bazie danych."""
        return f"{self.source.value}:{self.external_id.strip().lower()}"


class LLMEvaluationPayload(BaseModel):
    """Schemat odpowiedzi wymagany od API Gemini (Structured Outputs)."""

    model_config = ConfigDict(str_strip_whitespace=True)

    section: OfferSection
    score: int = Field(ge=0, le=10)
    justification: str = Field(min_length=1, max_length=1000)
    missing_skills: list[str] = Field(default_factory=list, max_length=20)
    detected_experience_years: float | None = Field(default=None, ge=0.0, le=20.0)
    rejection_reason: str | None = Field(default=None, max_length=300)

    @model_validator(mode="after")
    def _validate_score_against_section(self) -> "LLMEvaluationPayload":
        if self.section in (OfferSection.SECTION_A, OfferSection.SECTION_B) and self.score < 1:
            raise ValueError("Oferty zakwalifikowane do sekcji A lub B muszą mieć ocenę >= 1.")
        return self


class OfferEvaluation(LLMEvaluationPayload):
    """Rozszerzona ocena wzbogacona o metadane uruchomienia modelu."""

    model_used: str = Field(min_length=1)
    evaluated_at: datetime = Field(default_factory=utc_now)

    @field_validator("evaluated_at", mode="after")
    @classmethod
    def _ensure_utc(cls, value: datetime) -> datetime:
        normalized = _normalize_to_utc(value)
        assert normalized is not None
        return normalized


class EvaluatedOffer(BaseModel):
    """Para: oferta + jej ocena AI gotowa do raportu."""

    model_config = ConfigDict(frozen=True)

    offer: RawOffer
    evaluation: OfferEvaluation


class ScrapeResult(BaseModel):
    """Wynik pojedynczego przebiegu scrapera (izolacja awarii źródła)."""

    source: JobSource
    offers: list[RawOffer] = Field(default_factory=list)
    error: str | None = None
    duration_seconds: float = Field(default=0.0, ge=0.0)

    @property
    def ok(self) -> bool:
        """Czy pobieranie zakończyło się bez błędu."""
        return self.error is None