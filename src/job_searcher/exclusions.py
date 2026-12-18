"""Parser i importer listy już zgłoszonych ofert (TXT / CSV) do SQLite."""

import csv
import re
from dataclasses import dataclass, field
from pathlib import Path

from job_searcher.exceptions import JobRadarError
from job_searcher.repository import ExclusionEntryType, ManualExclusionRecord, OfferRepository
from job_searcher.text_utils import (
    canonicalize_url,
    fold_polish_lower,
    normalize_company,
    normalize_title,
)

_LIST_PREFIX_RE = re.compile(r"^(?:[-*•]\s+|\d+[.)]\s+)")
_PLUS_SEPARATOR_RE = re.compile(r"\s+\+\s+")

_COMPANY_HEADERS = frozenset({"company", "pracodawca", "firma", "employer"})
_TITLE_HEADERS = frozenset({"title", "stanowisko", "position", "role", "nazwa stanowiska"})
_LOCATION_HEADERS = frozenset({"location", "lokalizacja", "city", "miasto", "tryb"})
_URL_HEADERS = frozenset({"url", "link", "href"})

MAX_COLLECTED_ERRORS = 20


@dataclass
class ExclusionImportSummary:
    """Raport z importu pliku wykluczeń."""

    total_entries: int = 0
    inserted: int = 0
    skipped_duplicates: int = 0
    invalid_entries: int = 0
    errors: list[str] = field(default_factory=list)

    def add_error(self, message: str) -> None:
        self.invalid_entries += 1
        if len(self.errors) < MAX_COLLECTED_ERRORS:
            self.errors.append(message)


def _build_record_from_url(raw_entry: str, url: str) -> ManualExclusionRecord | None:
    canon = canonicalize_url(url)
    if not canon:
        return None
    return ManualExclusionRecord(
        fingerprint=f"url:{canon}",
        entry_type=ExclusionEntryType.URL,
        raw_entry=raw_entry,
        url_canonical=canon,
    )


def _build_record_from_fields(
    raw_entry: str,
    company: str,
    title: str,
) -> ManualExclusionRecord | None:
    company_norm = normalize_company(company)
    title_norm = normalize_title(title)
    if not company_norm or not title_norm:
        return None

    # Deduplikacja oparta wyłącznie o parę Pracodawca + Stanowisko (niezależnie od lokalizacji).
    return ManualExclusionRecord(
        fingerprint=f"ct:{company_norm}|{title_norm}",
        entry_type=ExclusionEntryType.COMPANY_TITLE,
        raw_entry=raw_entry,
        company_norm=company_norm,
        title_norm=title_norm,
        location_tokens=(),
    )


def _parse_txt_line(line: str) -> ManualExclusionRecord | None:
    cleaned = _LIST_PREFIX_RE.sub("", line.strip()).strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1].strip()
    if not cleaned:
        return None

    if cleaned.lower().startswith(("http://", "https://")):
        return _build_record_from_url(cleaned, cleaned)

    if "|" in cleaned:
        parts = [p.strip() for p in cleaned.split("|")]
    elif ";" in cleaned:
        parts = [p.strip() for p in cleaned.split(";")]
    elif _PLUS_SEPARATOR_RE.search(cleaned):
        # Dzielimy wyłącznie po " + " ze spacjami, żeby nie uszkodzić nazw typu "C++".
        parts = [p.strip() for p in _PLUS_SEPARATOR_RE.split(cleaned)]
    else:
        return None

    parts = [p for p in parts if p]
    if len(parts) < 2:
        return None
    return _build_record_from_fields(cleaned, company=parts[0], title=parts[1])


def _detect_csv_delimiter(sample: str) -> str:
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=";,\t")
        return dialect.delimiter
    except csv.Error:
        return ";" if sample.count(";") >= sample.count(",") else ","


def _is_header_row(row: list[str]) -> bool:
    normalized = {fold_polish_lower(cell.strip()) for cell in row if cell.strip()}
    known = _COMPANY_HEADERS | _TITLE_HEADERS | _LOCATION_HEADERS | _URL_HEADERS
    return len(normalized & known) >= 1


def _parse_csv_content(text: str, summary: ExclusionImportSummary) -> list[ManualExclusionRecord]:
    non_comment_lines = [
        line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")
    ]
    if not non_comment_lines:
        return []

    delimiter = _detect_csv_delimiter("\n".join(non_comment_lines[:10]))
    reader = csv.reader(non_comment_lines, delimiter=delimiter)
    rows = list(reader)
    if not rows:
        return []

    records: list[ManualExclusionRecord] = []
    start_idx = 0
    col_map: dict[str, int] | None = None

    if _is_header_row(rows[0]):
        start_idx = 1
        col_map = {}
        for idx, raw_header in enumerate(rows[0]):
            h = fold_polish_lower(raw_header.strip())
            if h in _COMPANY_HEADERS:
                col_map["company"] = idx
            elif h in _TITLE_HEADERS:
                col_map["title"] = idx
            elif h in _LOCATION_HEADERS:
                col_map["location"] = idx
            elif h in _URL_HEADERS:
                col_map["url"] = idx

    for offset, row in enumerate(rows[start_idx:], start=start_idx + 1):
        cells = [cell.strip() for cell in row]
        if not any(cells):
            continue
        summary.total_entries += 1
        raw_entry = f" {delimiter} ".join(c for c in cells if c)

        record: ManualExclusionRecord | None = None
        if col_map is not None:
            url_val = cells[col_map["url"]] if "url" in col_map and col_map["url"] < len(cells) else ""
            comp_val = (
                cells[col_map["company"]] if "company" in col_map and col_map["company"] < len(cells) else ""
            )
            title_val = (
                cells[col_map["title"]] if "title" in col_map and col_map["title"] < len(cells) else ""
            )
            if url_val:
                record = _build_record_from_url(raw_entry, url_val)
            elif comp_val and title_val:
                record = _build_record_from_fields(raw_entry, comp_val, title_val)
        else:
            if len(cells) == 1 and cells[0].lower().startswith(("http://", "https://")):
                record = _build_record_from_url(raw_entry, cells[0])
            elif len(cells) >= 2:
                record = _build_record_from_fields(raw_entry, cells[0], cells[1])

        if record is None:
            summary.add_error(f"Wiersz CSV {offset}: niepoprawny format '{raw_entry[:80]}'")
            continue
        records.append(record)

    return records


def parse_exclusions_file(file_path: Path) -> tuple[list[ManualExclusionRecord], ExclusionImportSummary]:
    """Parsuje plik wykluczeń TXT lub CSV (z obsługą UTF-8 BOM z Excela/Notatnika)."""
    if not file_path.exists():
        raise JobRadarError(f"Plik wykluczeń nie istnieje: {file_path}")
    if not file_path.is_file():
        raise JobRadarError(f"Ścieżka wykluczeń nie jest plikiem: {file_path}")

    try:
        content = file_path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise JobRadarError(f"Nie udało się odczytać pliku {file_path}: {exc}") from exc

    summary = ExclusionImportSummary()
    if file_path.suffix.lower() == ".csv":
        records = _parse_csv_content(content, summary)
        return (records, summary)

    records = []
    for line_no, raw_line in enumerate(content.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        summary.total_entries += 1
        record = _parse_txt_line(stripped)
        if record is None:
            summary.add_error(f"Linia {line_no}: niepoprawny format '{stripped[:80]}'")
            continue
        records.append(record)

    return (records, summary)


def import_exclusions_file(repository: OfferRepository, file_path: Path) -> ExclusionImportSummary:
    """Ładuje listę wykluczeń z pliku TXT/CSV do bazy SQLite (idempotentnie)."""
    records, summary = parse_exclusions_file(file_path)
    inserted, skipped = repository.upsert_manual_exclusions(records)
    summary.inserted = inserted
    summary.skipped_duplicates = skipped
    return summary