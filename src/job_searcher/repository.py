"""Warstwa persystencji i deduplikacji oparta o SQLite (tryb WAL)."""

import json
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from job_searcher.exceptions import RepositoryError
from job_searcher.models import (
    EvaluatedOffer,
    JobSource,
    OfferEvaluation,
    OfferSection,
    RawOffer,
    WorkMode,
    utc_now,
)
from job_searcher.text_utils import (
    build_offer_fingerprint,
    canonicalize_url,
    fold_polish_lower,
    normalize_company,
    normalize_title,
)

CURRENT_DETAIL_VERSION = 2
_HYBRID_ONLY_PREFIXES = ("Model hybrydowy:", "Harmonogram hybrydowy:")
_ENTRY_TITLE_RE = re.compile(
    r"\b(?:junior|jr\.?|trainee|intern|internship|staz\w*|praktyk\w*|"
    r"graduate|associate|mlodsz(?:y|a)|asystent\w*|entry[\s-]+level)\b"
)
_ENTRY_LEVEL_KEYWORDS = (
    "junior",
    "jr",
    "trainee",
    "intern",
    "internship",
    "staz",
    "stazysta",
    "praktykant",
    "praktyki",
    "entry",
    "entry-level",
    "graduate",
    "associate",
    "mlodszy",
    "mlodsza",
    "asystent",
    "apprentice",
    "bootcamp",
)
_SENIOR_LEVEL_KEYWORDS = (
    "senior",
    "sr",
    "lead",
    "tech lead",
    "team lead",
    "principal",
    "staff",
    "architect",
    "architekt",
    "expert",
    "ekspert",
    "head",
    "director",
    "dyrektor",
    "vp",
    "chief",
    "starszy",
    "starsza",
    "kierownik",
)
_MID_LEVEL_KEYWORDS = ("mid", "regular", "middle", "specialist", "specjalista")


def has_substantial_description(offer: RawOffer) -> bool:
    """Sprawdza, czy oferta zawiera pelniejszy opis niz sama etykieta trybu hybrydowego."""
    text = offer.description.strip()
    if not text:
        return False
    if text.startswith(_HYBRID_ONLY_PREFIXES) and "\n\n" not in text and len(text) < 250:
        return False
    return True


def is_mid_only_without_description(offer: RawOffer) -> bool:
    """Zwraca True dla oferty z samym tagiem mid (bez tytulu junior) i bez pelnego opisu."""
    if has_substantial_description(offer):
        return False
    if _ENTRY_TITLE_RE.search(fold_polish_lower(offer.title)):
        return False
    levels = {fold_polish_lower(s).strip() for s in offer.seniority if s.strip()}
    if not levels:
        return False
    has_entry = any(any(kw in lvl for kw in _ENTRY_LEVEL_KEYWORDS) for lvl in levels)
    has_senior = any(
        any(re.search(rf"\b{re.escape(kw)}\b", lvl) for kw in _SENIOR_LEVEL_KEYWORDS)
        for lvl in levels
    )
    if has_entry or has_senior:
        return False
    return all(any(kw in lvl for kw in _MID_LEVEL_KEYWORDS) for lvl in levels)


class OfferStatus(StrEnum):
    """Status oferty w pipeline ETL."""

    PENDING_EVALUATION = "PENDING_EVALUATION"
    PREFILTERED_OUT = "PREFILTERED_OUT"
    EXCLUDED = "EXCLUDED"
    DUPLICATE_CROSS_SOURCE = "DUPLICATE_CROSS_SOURCE"
    EVALUATED = "EVALUATED"


class ExclusionEntryType(StrEnum):
    """Typ wpisu na liscie recznych wykluczen."""

    URL = "url"
    COMPANY_TITLE = "company_title"
    COMPANY_TITLE_LOCATION = "company_title_location"


class ManualExclusionRecord(BaseModel):
    """Znormalizowany wpis wykluczenia gotowy do zapisu w SQLite."""

    model_config = ConfigDict(frozen=True)

    fingerprint: str = Field(min_length=1)
    entry_type: ExclusionEntryType
    raw_entry: str = Field(min_length=1)
    company_norm: str | None = None
    title_norm: str | None = None
    location_tokens: tuple[str, ...] = ()
    url_canonical: str | None = None


@dataclass(frozen=True)
class RepositoryStats:
    """Podsumowanie stanu bazy danych."""

    total_offers: int
    by_status: dict[str, int]
    by_section: dict[str, int]
    unreported_ab_offers: int
    manual_exclusions: int


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS offers (
    dedup_key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    title TEXT NOT NULL,
    company TEXT NOT NULL,
    url TEXT NOT NULL,
    locations_json TEXT NOT NULL,
    work_mode TEXT NOT NULL,
    seniority_json TEXT NOT NULL,
    skills_json TEXT NOT NULL,
    salary_text TEXT,
    description TEXT NOT NULL DEFAULT '',
    published_at TEXT,
    fetched_at TEXT NOT NULL,
    status TEXT NOT NULL,
    prefilter_reason TEXT,
    detail_version INTEGER NOT NULL DEFAULT 0,
    detail_attempts INTEGER NOT NULL DEFAULT 0,
    section TEXT,
    score INTEGER,
    justification TEXT,
    missing_skills_json TEXT,
    detected_experience_years REAL,
    rejection_reason TEXT,
    model_used TEXT,
    evaluated_at TEXT,
    reported_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_offers_status ON offers(status);
CREATE INDEX IF NOT EXISTS idx_offers_fingerprint ON offers(fingerprint, fetched_at);
CREATE INDEX IF NOT EXISTS idx_offers_reported ON offers(status, section, reported_at);

CREATE TABLE IF NOT EXISTS manual_exclusions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint TEXT NOT NULL UNIQUE,
    entry_type TEXT NOT NULL,
    raw_entry TEXT NOT NULL,
    company_norm TEXT,
    title_norm TEXT,
    location_tokens_json TEXT NOT NULL DEFAULT '[]',
    url_canonical TEXT,
    imported_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_manual_excl_ct ON manual_exclusions(company_norm, title_norm);
CREATE INDEX IF NOT EXISTS idx_manual_excl_url ON manual_exclusions(url_canonical);
"""


def _format_dt(value: datetime | None) -> str | None:
    if value is None:
        return None
    normalized = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
    return normalized.astimezone(timezone.utc).isoformat()


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _row_to_raw_offer(row: sqlite3.Row) -> RawOffer:
    return RawOffer(
        source=JobSource(row["source"]),
        external_id=row["external_id"],
        title=row["title"],
        company=row["company"],
        url=row["url"],
        locations=tuple(json.loads(row["locations_json"])),
        work_mode=WorkMode(row["work_mode"]),
        seniority=tuple(json.loads(row["seniority_json"])),
        skills=tuple(json.loads(row["skills_json"])),
        salary_text=row["salary_text"],
        description=row["description"] or "",
        published_at=_parse_dt(row["published_at"]),
        fetched_at=_parse_dt(row["fetched_at"]) or utc_now(),
    )


class OfferRepository:
    """Repozytorium ofert i recznych wykluczen w SQLite."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        try:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self._db_path), timeout=10.0)
            self._conn.row_factory = sqlite3.Row
            self._configure_pragmas()
            self._conn.executescript(_SCHEMA_SQL)
            self._migrate_schema()
        except sqlite3.Error as exc:
            raise RepositoryError(f"Nie udalo sie otworzyc bazy SQLite ({self._db_path}): {exc}") from exc

    def _configure_pragmas(self) -> None:
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        self._conn.execute("PRAGMA foreign_keys=ON;")

    def _migrate_schema(self) -> None:
        cols = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(offers)").fetchall()
        }
        migrations: list[str] = []
        if "detail_version" not in cols:
            migrations.append(
                "ALTER TABLE offers ADD COLUMN detail_version INTEGER NOT NULL DEFAULT 0;"
            )
        if "detail_attempts" not in cols:
            migrations.append(
                "ALTER TABLE offers ADD COLUMN detail_attempts INTEGER NOT NULL DEFAULT 0;"
            )
        if migrations:
            with self._conn:
                for sql in migrations:
                    self._conn.execute(sql)

    def __enter__(self) -> "OfferRepository":
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> Literal[False]:
        self.close()
        return False

    def close(self) -> None:
        """Zamyka polaczenie z baza SQLite (zwalnia blokady plikow na Windows)."""
        self._conn.close()

    def exists_dedup_key(self, dedup_key: str) -> bool:
        """Sprawdza, czy oferta o danym source:external_id juz istnieje."""
        try:
            row = self._conn.execute(
                "SELECT 1 FROM offers WHERE dedup_key = ? LIMIT 1",
                (dedup_key,),
            ).fetchone()
            return row is not None
        except sqlite3.Error as exc:
            raise RepositoryError(f"Blad sprawdzania dedup_key ({dedup_key}): {exc}") from exc

    def is_manually_excluded(self, offer: RawOffer) -> str | None:
        """Dopasowuje oferte po URL lub parze Pracodawca + Stanowisko (bez lokalizacji)."""
        try:
            canon_url = canonicalize_url(str(offer.url))
            if canon_url:
                url_row = self._conn.execute(
                    "SELECT raw_entry FROM manual_exclusions WHERE url_canonical = ? LIMIT 1",
                    (canon_url,),
                ).fetchone()
                if url_row is not None:
                    return str(url_row["raw_entry"])

            company_norm = normalize_company(offer.company)
            title_norm = normalize_title(offer.title)
            if not company_norm or not title_norm:
                return None

            row = self._conn.execute(
                """
                SELECT raw_entry
                FROM manual_exclusions
                WHERE company_norm = ? AND title_norm = ?
                LIMIT 1
                """,
                (company_norm, title_norm),
            ).fetchone()
            return str(row["raw_entry"]) if row is not None else None
        except sqlite3.Error as exc:
            raise RepositoryError(f"Blad sprawdzania recznych wykluczen: {exc}") from exc

    def find_cross_source_duplicate(self, offer: RawOffer, lookback_days: int) -> str | None:
        """Szuka duplikatu po parze Pracodawca + Stanowisko wsrod aktywnych/wykluczonych ofert."""
        fingerprint = build_offer_fingerprint(offer.company, offer.title)
        if fingerprint == "|":
            return None
        cutoff = (utc_now() - timedelta(days=lookback_days)).isoformat()
        try:
            row = self._conn.execute(
                """
                SELECT dedup_key
                FROM offers
                WHERE fingerprint = ?
                  AND fetched_at >= ?
                  AND dedup_key != ?
                  AND status IN (?, ?, ?)
                LIMIT 1
                """,
                (
                    fingerprint,
                    cutoff,
                    offer.dedup_key,
                    OfferStatus.PENDING_EVALUATION.value,
                    OfferStatus.EVALUATED.value,
                    OfferStatus.EXCLUDED.value,
                ),
            ).fetchone()
            return str(row["dedup_key"]) if row is not None else None
        except sqlite3.Error as exc:
            raise RepositoryError(f"Blad deduplikacji miedzy zrodlami: {exc}") from exc

    def save_offer(
        self,
        offer: RawOffer,
        status: OfferStatus,
        prefilter_reason: str | None = None,
        *,
        detail_version: int = 0,
        detail_attempts: int = 0,
    ) -> bool:
        """Zapisuje nowa oferte idempotentnie (INSERT OR IGNORE). Zwraca True, jesli dodano."""
        fingerprint = build_offer_fingerprint(offer.company, offer.title)
        try:
            with self._conn:
                cursor = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO offers (
                        dedup_key, source, external_id, fingerprint, title, company, url,
                        locations_json, work_mode, seniority_json, skills_json, salary_text,
                        description, published_at, fetched_at, status, prefilter_reason,
                        detail_version, detail_attempts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        offer.dedup_key,
                        offer.source.value,
                        offer.external_id,
                        fingerprint,
                        offer.title,
                        offer.company,
                        str(offer.url),
                        json.dumps(list(offer.locations), ensure_ascii=False),
                        offer.work_mode.value,
                        json.dumps(list(offer.seniority), ensure_ascii=False),
                        json.dumps(list(offer.skills), ensure_ascii=False),
                        offer.salary_text,
                        offer.description,
                        _format_dt(offer.published_at),
                        _format_dt(offer.fetched_at),
                        status.value,
                        prefilter_reason,
                        detail_version,
                        detail_attempts,
                    ),
                )
            return cursor.rowcount > 0
        except sqlite3.Error as exc:
            raise RepositoryError(f"Blad zapisu oferty ({offer.dedup_key}): {exc}") from exc

    def list_pending_for_backfill(
        self,
        *,
        target_version: int = CURRENT_DETAIL_VERSION,
        max_attempts: int = 2,
        limit: int = 100,
    ) -> list[RawOffer]:
        """Zwraca oferty PENDING_EVALUATION wymagajace uzupelnienia szczegolow z portalu."""
        try:
            rows = self._conn.execute(
                """
                SELECT *
                FROM offers
                WHERE status = ?
                  AND source IN (?, ?)
                  AND detail_attempts < ?
                  AND (
                      trim(coalesce(description, '')) = ''
                      OR (
                          length(trim(coalesce(description, ''))) < 250
                          AND instr(description, char(10) || char(10)) = 0
                          AND (
                              description LIKE 'Model hybrydowy:%'
                              OR description LIKE 'Harmonogram hybrydowy:%'
                          )
                      )
                      OR (source = ? AND detail_version < ?)
                  )
                ORDER BY COALESCE(published_at, fetched_at) DESC
                LIMIT ?
                """,
                (
                    OfferStatus.PENDING_EVALUATION.value,
                    JobSource.JUSTJOINIT.value,
                    JobSource.NOFLUFFJOBS.value,
                    max_attempts,
                    JobSource.NOFLUFFJOBS.value,
                    target_version,
                    limit,
                ),
            ).fetchall()
            return [_row_to_raw_offer(row) for row in rows]
        except sqlite3.Error as exc:
            raise RepositoryError(f"Blad odczytu kolejki backfill: {exc}") from exc

    def update_offer_after_backfill(
        self,
        offer: RawOffer,
        *,
        status: OfferStatus,
        prefilter_reason: str | None,
        detail_version: int = CURRENT_DETAIL_VERSION,
        increment_attempts: bool = True,
    ) -> None:
        """Aktualizuje tresc i status oferty PENDING_EVALUATION po pobraniu szczegolow."""
        attempts_expr = "detail_attempts + 1" if increment_attempts else "detail_attempts"
        try:
            with self._conn:
                cursor = self._conn.execute(
                    f"""
                    UPDATE offers
                    SET locations_json = ?,
                        work_mode = ?,
                        seniority_json = ?,
                        skills_json = ?,
                        salary_text = ?,
                        description = ?,
                        status = ?,
                        prefilter_reason = ?,
                        detail_version = ?,
                        detail_attempts = {attempts_expr}
                    WHERE dedup_key = ?
                      AND status = ?
                    """,
                    (
                        json.dumps(list(offer.locations), ensure_ascii=False),
                        offer.work_mode.value,
                        json.dumps(list(offer.seniority), ensure_ascii=False),
                        json.dumps(list(offer.skills), ensure_ascii=False),
                        offer.salary_text,
                        offer.description,
                        status.value,
                        prefilter_reason,
                        detail_version,
                        offer.dedup_key,
                        OfferStatus.PENDING_EVALUATION.value,
                    ),
                )
            if cursor.rowcount == 0:
                raise RepositoryError(
                    f"Nie zaktualizowano oferty podczas backfill (status != PENDING): {offer.dedup_key}"
                )
        except sqlite3.Error as exc:
            raise RepositoryError(f"Blad aktualizacji oferty po backfill ({offer.dedup_key}): {exc}") from exc

    def mark_backfill_attempt_failed(
        self,
        dedup_key: str,
        *,
        mark_expired: bool = False,
        reason: str | None = None,
        target_version: int = CURRENT_DETAIL_VERSION,
    ) -> None:
        """Zapisuje nieudana probe pobrania szczegolow lub oznacza wygasla oferte 404/410."""
        try:
            with self._conn:
                if mark_expired:
                    self._conn.execute(
                        """
                        UPDATE offers
                        SET status = ?,
                            prefilter_reason = ?,
                            detail_version = ?,
                            detail_attempts = detail_attempts + 1
                        WHERE dedup_key = ?
                          AND status = ?
                        """,
                        (
                            OfferStatus.PREFILTERED_OUT.value,
                            reason or "expired_or_404_on_backfill",
                            target_version,
                            dedup_key,
                            OfferStatus.PENDING_EVALUATION.value,
                        ),
                    )
                else:
                    self._conn.execute(
                        """
                        UPDATE offers
                        SET detail_attempts = detail_attempts + 1
                        WHERE dedup_key = ?
                          AND status = ?
                        """,
                        (dedup_key, OfferStatus.PENDING_EVALUATION.value),
                    )
        except sqlite3.Error as exc:
            raise RepositoryError(f"Blad zapisu proby backfill ({dedup_key}): {exc}") from exc

    def list_pending_evaluation(
        self,
        limit: int,
        *,
        skip_empty_mid: bool = False,
    ) -> list[RawOffer]:
        """Zwraca najswiezsze oferty oczekujace na ocene LLM."""
        try:
            if not skip_empty_mid:
                rows = self._conn.execute(
                    """
                    SELECT *
                    FROM offers
                    WHERE status = ?
                    ORDER BY COALESCE(published_at, fetched_at) DESC
                    LIMIT ?
                    """,
                    (OfferStatus.PENDING_EVALUATION.value, limit),
                ).fetchall()
                return [_row_to_raw_offer(row) for row in rows]

            rows = self._conn.execute(
                """
                SELECT *
                FROM offers
                WHERE status = ?
                ORDER BY COALESCE(published_at, fetched_at) DESC
                """,
                (OfferStatus.PENDING_EVALUATION.value,),
            ).fetchall()
            eligible: list[RawOffer] = []
            for row in rows:
                offer = _row_to_raw_offer(row)
                if is_mid_only_without_description(offer):
                    continue
                eligible.append(offer)
                if len(eligible) >= limit:
                    break
            return eligible
        except sqlite3.Error as exc:
            raise RepositoryError(f"Blad odczytu ofert do oceny: {exc}") from exc

    def save_evaluation(self, dedup_key: str, evaluation: OfferEvaluation) -> None:
        """Zapisuje wynik oceny AI dla istniejacej oferty."""
        try:
            with self._conn:
                cursor = self._conn.execute(
                    """
                    UPDATE offers
                    SET status = ?,
                        section = ?,
                        score = ?,
                        justification = ?,
                        missing_skills_json = ?,
                        detected_experience_years = ?,
                        rejection_reason = ?,
                        model_used = ?,
                        evaluated_at = ?
                    WHERE dedup_key = ?
                    """,
                    (
                        OfferStatus.EVALUATED.value,
                        evaluation.section.value,
                        evaluation.score,
                        evaluation.justification,
                        json.dumps(evaluation.missing_skills, ensure_ascii=False),
                        evaluation.detected_experience_years,
                        evaluation.rejection_reason,
                        evaluation.model_used,
                        _format_dt(evaluation.evaluated_at),
                        dedup_key,
                    ),
                )
            if cursor.rowcount == 0:
                raise RepositoryError(
                    f"Proba zapisu oceny dla nieistniejacej oferty: {dedup_key}"
                )
        except sqlite3.Error as exc:
            raise RepositoryError(f"Blad zapisu oceny AI ({dedup_key}): {exc}") from exc

    def list_unreported_evaluated(self) -> list[EvaluatedOffer]:
        """Zwraca zakwalifikowane oferty (Sekcja A/B), ktore nie trafily jeszcze do raportu."""
        try:
            rows = self._conn.execute(
                """
                SELECT *
                FROM offers
                WHERE status = ?
                  AND section IN (?, ?)
                  AND reported_at IS NULL
                ORDER BY section ASC, score DESC, COALESCE(published_at, fetched_at) DESC
                """,
                (
                    OfferStatus.EVALUATED.value,
                    OfferSection.SECTION_A.value,
                    OfferSection.SECTION_B.value,
                ),
            ).fetchall()
            results: list[EvaluatedOffer] = []
            for row in rows:
                offer = _row_to_raw_offer(row)
                evaluation = OfferEvaluation(
                    section=OfferSection(row["section"]),
                    score=int(row["score"]),
                    justification=row["justification"] or "",
                    missing_skills=json.loads(row["missing_skills_json"] or "[]"),
                    detected_experience_years=row["detected_experience_years"],
                    rejection_reason=row["rejection_reason"],
                    model_used=row["model_used"] or "unknown",
                    evaluated_at=_parse_dt(row["evaluated_at"]) or utc_now(),
                )
                results.append(EvaluatedOffer(offer=offer, evaluation=evaluation))
            return results
        except sqlite3.Error as exc:
            raise RepositoryError(f"Blad odczytu nieraportowanych ofert: {exc}") from exc

    def mark_reported(
        self,
        dedup_keys: Sequence[str],
        reported_at: datetime | None = None,
    ) -> int:
        """Oznacza podane oferty jako wyslane w raporcie."""
        if not dedup_keys:
            return 0
        timestamp = _format_dt(reported_at or utc_now())
        placeholders = ",".join("?" for _ in dedup_keys)
        try:
            with self._conn:
                cursor = self._conn.execute(
                    f"""
                    UPDATE offers
                    SET reported_at = ?
                    WHERE dedup_key IN ({placeholders})
                    """,
                    (timestamp, *dedup_keys),
                )
            return cursor.rowcount
        except sqlite3.Error as exc:
            raise RepositoryError(f"Blad oznaczania wyslanych ofert: {exc}") from exc

    def upsert_manual_exclusions(self, records: Sequence[ManualExclusionRecord]) -> tuple[int, int]:
        """Wstawia nowe reczne wykluczenia. Zwraca krotke (dodane, pominiete_duplikaty)."""
        if not records:
            return (0, 0)
        now_iso = _format_dt(utc_now())
        inserted = 0
        skipped = 0
        try:
            with self._conn:
                for rec in records:
                    cursor = self._conn.execute(
                        """
                        INSERT OR IGNORE INTO manual_exclusions (
                            fingerprint, entry_type, raw_entry, company_norm,
                            title_norm, location_tokens_json, url_canonical, imported_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            rec.fingerprint,
                            rec.entry_type.value,
                            rec.raw_entry,
                            rec.company_norm,
                            rec.title_norm,
                            json.dumps(list(rec.location_tokens), ensure_ascii=False),
                            rec.url_canonical,
                            now_iso,
                        ),
                    )
                    if cursor.rowcount > 0:
                        inserted += 1
                    else:
                        skipped += 1
            return (inserted, skipped)
        except sqlite3.Error as exc:
            raise RepositoryError(f"Blad importu wykluczen do SQLite: {exc}") from exc

    def get_stats(self) -> RepositoryStats:
        """Zwraca podstawowe statystyki z bazy danych."""
        try:
            total = int(self._conn.execute("SELECT COUNT(*) FROM offers").fetchone()[0])
            status_rows = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM offers GROUP BY status"
            ).fetchall()
            section_rows = self._conn.execute(
                "SELECT section, COUNT(*) AS cnt FROM offers WHERE section IS NOT NULL GROUP BY section"
            ).fetchall()
            unreported = int(
                self._conn.execute(
                    """
                    SELECT COUNT(*) FROM offers
                    WHERE status = ? AND section IN (?, ?) AND reported_at IS NULL
                    """,
                    (
                        OfferStatus.EVALUATED.value,
                        OfferSection.SECTION_A.value,
                        OfferSection.SECTION_B.value,
                    ),
                ).fetchone()[0]
            )
            exclusions = int(
                self._conn.execute("SELECT COUNT(*) FROM manual_exclusions").fetchone()[0]
            )
            return RepositoryStats(
                total_offers=total,
                by_status={str(r["status"]): int(r["cnt"]) for r in status_rows},
                by_section={str(r["section"]): int(r["cnt"]) for r in section_rows},
                unreported_ab_offers=unreported,
                manual_exclusions=exclusions,
            )
        except sqlite3.Error as exc:
            raise RepositoryError(f"Blad pobierania statystyk bazy: {exc}") from exc