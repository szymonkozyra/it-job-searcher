"""Scraper dla portalu Just Join IT (candidate-api JSON + HTML JSON-LD detail)."""

import json
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from job_searcher.exceptions import RateLimitError, ScraperError
from job_searcher.models import JobSource, RawOffer, WorkMode, utc_now
from job_searcher.scrapers.base import (
    BaseScraper,
    HttpFetcher,
    extract_json_ld_job_postings,
    strip_html_to_text,
)

JJI_BASE_URL = "https://justjoin.it"
JJI_OFFERS_API_URL = "https://justjoin.it/api/candidate-api/offers"
JJI_ALLOWED_HOSTS: tuple[str, ...] = ("justjoin.it", "www.justjoin.it")
JJI_DETAIL_HEADERS: dict[str, str] = {
    "Referer": "https://justjoin.it/job-offers/all-locations",
}

_API_HEADERS: dict[str, str] = {
    "Referer": "https://justjoin.it/job-offers/all-locations?experience-levels=junior",
    "Sec-Fetch-Site": "same-origin",
}

_SAFE_SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9\-_]{0,240}$")
_FRAC_SECONDS_RE = re.compile(r"(\.\d{6})\d+")

logger = logging.getLogger("job_searcher.scrapers.justjoinit")


def _truncate(value: str, max_len: int) -> str:
    cleaned = value.strip()
    return cleaned if len(cleaned) <= max_len else cleaned[:max_len].rstrip()


def _parse_iso_dt(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    normalized = raw.strip()
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"
    # JJI zwraca 7 cyfr ulamkowych po przecinku; przycinamy do mikrosekund (6 cyfr).
    normalized = _FRAC_SECONDS_RE.sub(r"\1", normalized)
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _pick_published_at(item: Mapping[str, Any]) -> datetime | None:
    pub = _parse_iso_dt(item.get("publishedAt"))
    last_pub = _parse_iso_dt(item.get("lastPublishedAt"))
    if pub and last_pub:
        return max(pub, last_pub)
    return last_pub or pub


def _is_expired(item: Mapping[str, Any], now: datetime) -> bool:
    exp = _parse_iso_dt(item.get("expiredAt"))
    return exp is not None and exp < now


def _map_workplace_type(raw: Any) -> WorkMode:
    if not isinstance(raw, str):
        return WorkMode.UNKNOWN
    value = raw.strip().lower()
    if value in ("remote", "fully_remote", "full_remote"):
        return WorkMode.REMOTE
    if value in ("hybrid", "partly_remote"):
        return WorkMode.HYBRID
    if value in ("office", "onsite", "on_site", "stationary"):
        return WorkMode.ONSITE
    return WorkMode.UNKNOWN


def _extract_locations(item: Mapping[str, Any], work_mode: WorkMode) -> tuple[str, ...]:
    cities: list[str] = []
    primary = item.get("city")
    if isinstance(primary, str) and primary.strip():
        cities.append(primary.strip())

    raw_locations = item.get("locations")
    if isinstance(raw_locations, list):
        for loc in raw_locations:
            if isinstance(loc, dict):
                city = loc.get("city")
                if isinstance(city, str) and city.strip():
                    cities.append(city.strip())

    deduped = list(dict.fromkeys(cities))
    if not deduped and work_mode == WorkMode.REMOTE:
        deduped.append("Remote")
    return tuple(deduped)


def _extract_skills(item: Mapping[str, Any]) -> tuple[str, ...]:
    skills: list[str] = []
    for key in ("requiredSkills", "niceToHaveSkills"):
        raw = item.get(key)
        if not isinstance(raw, list):
            continue
        for entry in raw:
            if isinstance(entry, str) and entry.strip():
                skills.append(entry.strip())
            elif isinstance(entry, dict) and isinstance(entry.get("name"), str):
                name = entry["name"].strip()
                if name:
                    skills.append(name)
    return tuple(dict.fromkeys(skills))


def _format_num(val: Any) -> str | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    if float(val).is_integer():
        return str(int(val))
    return f"{val:g}"


def _format_range(low_raw: Any, high_raw: Any) -> str | None:
    low = _format_num(low_raw)
    high = _format_num(high_raw)
    if low and high:
        return f"{low}-{high}" if low != high else low
    return low or high


def _format_salary_from_employment_types(raw: Any) -> str | None:
    if not isinstance(raw, list) or not raw:
        return None

    dict_entries = [e for e in raw if isinstance(e, dict)]
    if not dict_entries:
        return None

    original = [
        e for e in dict_entries if str(e.get("currencySource", "")).lower() == "original"
    ]
    candidates = original or dict_entries

    parts: list[str] = []
    for entry in candidates[:2]:
        amount = _format_range(entry.get("from"), entry.get("to"))
        if not amount:
            continue
        currency = str(entry.get("currency") or "").upper()
        unit = str(entry.get("unit") or "").lower()
        emp_type = str(entry.get("type") or "").lower()
        gross = entry.get("gross")

        segment = f"{amount} {currency}".strip()
        if unit == "hour":
            unit_range = _format_range(entry.get("fromPerUnit"), entry.get("toPerUnit"))
            if unit_range:
                segment = f"{segment} ({unit_range}/h)"

        meta: list[str] = []
        if emp_type:
            meta.append(emp_type)
        if isinstance(gross, bool):
            meta.append("brutto" if gross else "netto")
        if meta:
            segment = f"{segment} [{', '.join(meta)}]"
        parts.append(segment)

    if not parts:
        return None
    return _truncate(" | ".join(parts), 200)


def _format_salary_from_jsonld(raw: Any) -> str | None:
    if not isinstance(raw, dict):
        return None
    currency = str(raw.get("currency") or "").upper()
    value_obj = raw.get("value")
    if not isinstance(value_obj, dict):
        return None
    amount = _format_range(value_obj.get("minValue"), value_obj.get("maxValue")) or _format_num(
        value_obj.get("value")
    )
    if not amount:
        return None
    unit = str(value_obj.get("unitText") or "").upper()
    text = f"{amount} {currency}".strip()
    return _truncate(f"{text}/{unit}" if unit else text, 200)


def _format_hybrid_schedule(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, (dict, list)) and raw:
        return json.dumps(raw, ensure_ascii=False)
    return ""


def _build_detail_url(slug: Any) -> str | None:
    if not isinstance(slug, str):
        return None
    cleaned = slug.strip()
    if not _SAFE_SLUG_RE.fullmatch(cleaned):
        return None
    url = f"{JJI_BASE_URL}/job-offer/{cleaned}"
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in JJI_ALLOWED_HOSTS:
        return None
    return url


def enrich_jji_offer_from_detail(
    offer: RawOffer,
    html: str,
    hybrid_text: str = "",
) -> RawOffer | None:
    """Wzbogaca oferte JJI na podstawie JSON-LD strony szczegolow. Zwraca None dla wygaslej."""
    postings = extract_json_ld_job_postings(html)
    job_ld = postings[0] if postings else {}

    valid_through = _parse_iso_dt(job_ld.get("validThrough"))
    if valid_through is not None and valid_through < utc_now():
        return None

    desc_parts: list[str] = []
    cleaned_hybrid = hybrid_text.strip()
    if cleaned_hybrid:
        desc_parts.append(f"Harmonogram hybrydowy: {cleaned_hybrid}")
    elif offer.description.strip().startswith("Harmonogram hybrydowy:"):
        desc_parts.append(offer.description.strip())

    ld_desc = job_ld.get("description")
    if isinstance(ld_desc, str) and ld_desc.strip():
        desc_parts.append(strip_html_to_text(ld_desc))

    salary_text = offer.salary_text or _format_salary_from_jsonld(job_ld.get("baseSalary"))
    return offer.model_copy(
        update={
            "description": "\n\n".join(p for p in desc_parts if p),
            "salary_text": salary_text,
        }
    )


def _extract_next_cursor(payload: Mapping[str, Any]) -> str | None:
    meta = payload.get("meta")
    if not isinstance(meta, dict):
        return None
    nxt = meta.get("next")
    if not isinstance(nxt, dict):
        return None
    cursor = nxt.get("cursor")
    if cursor is None:
        return None
    cursor_str = str(cursor).strip()
    return cursor_str if cursor_str else None


class JustJoinItScraper(BaseScraper):
    """Pobiera oferty Junior, Intern oraz lokalne (Lublin/Radom) z API Just Join IT."""

    def __init__(
        self,
        fetcher: HttpFetcher,
        *,
        target_cities: Sequence[str] = ("lublin", "radom"),
        max_offer_age_hours: int = 48,
        page_size: int = 50,
        max_pages_per_query: int = 5,
        should_fetch_details: Callable[[RawOffer], bool] | None = None,
        max_detail_fetches: int = 60,
    ) -> None:
        self._fetcher = fetcher
        self._target_cities = tuple(dict.fromkeys(c.strip() for c in target_cities if c.strip()))
        self._max_offer_age_hours = max_offer_age_hours
        self._page_size = max(1, min(page_size, 100))
        self._max_pages_per_query = max(1, max_pages_per_query)
        self._should_fetch_details = should_fetch_details
        self._max_detail_fetches = max_detail_fetches

    @property
    def source(self) -> JobSource:
        return JobSource.JUSTJOINIT

    def _build_queries(self) -> list[tuple[str, dict[str, str]]]:
        queries: list[tuple[str, dict[str, str]]] = [
            (
                "junior_all",
                {
                    "experienceLevels": "junior",
                    "sortBy": "Newest",
                    "orderBy": "Descending",
                },
            ),
            (
                "intern_all",
                {
                    "experienceLevels": "intern",
                    "sortBy": "Newest",
                    "orderBy": "Descending",
                },
            ),
        ]
        # Zapytania lokalne wylapuja role bez poziomu lub mid z malym wymaganiem doswiadczenia.
        for city in self._target_cities:
            queries.append(
                (
                    f"city_{city.lower()}",
                    {
                        "city": city.title(),
                        "sortBy": "Newest",
                        "orderBy": "Descending",
                    },
                )
            )
        return queries

    def _parse_listing_item(
        self,
        item: Mapping[str, Any],
        now: datetime,
    ) -> tuple[RawOffer, str, bool] | None:
        if _is_expired(item, now):
            return None

        ext_id = item.get("guid") or item.get("slug")
        title = item.get("title")
        company = item.get("companyName")
        detail_url = _build_detail_url(item.get("slug"))

        if (
            not isinstance(ext_id, str)
            or not ext_id.strip()
            or not isinstance(title, str)
            or not title.strip()
            or not isinstance(company, str)
            or not company.strip()
            or detail_url is None
        ):
            return None

        work_mode = _map_workplace_type(item.get("workplaceType"))
        hybrid_text = _format_hybrid_schedule(item.get("hybridWorkSchedule"))
        exp_raw = item.get("experienceLevel")
        seniority = (exp_raw.strip(),) if isinstance(exp_raw, str) and exp_raw.strip() else ()
        is_promoted = bool(item.get("isPromoted"))

        offer = RawOffer(
            source=self.source,
            external_id=_truncate(ext_id, 256),
            title=_truncate(title, 300),
            company=_truncate(company, 200),
            url=detail_url,  # type: ignore[arg-type]
            locations=_extract_locations(item, work_mode),
            work_mode=work_mode,
            seniority=seniority,
            skills=_extract_skills(item),
            salary_text=_format_salary_from_employment_types(item.get("employmentTypes")),
            description=f"Harmonogram hybrydowy: {hybrid_text}" if hybrid_text else "",
            published_at=_pick_published_at(item),
            fetched_at=now,
        )
        return (offer, hybrid_text, is_promoted)

    def _collect_query(
        self,
        label: str,
        base_params: Mapping[str, str],
        now: datetime,
        cutoff: datetime,
        seen_keys: set[str],
    ) -> list[tuple[RawOffer, str]]:
        collected: list[tuple[RawOffer, str]] = []
        cursor = "0"
        seen_cursors: set[str] = set()

        for page_idx in range(1, self._max_pages_per_query + 1):
            if cursor in seen_cursors:
                break
            seen_cursors.add(cursor)

            params = dict(base_params)
            params["from"] = cursor
            params["itemsCount"] = str(self._page_size)
            url = f"{JJI_OFFERS_API_URL}?{urlencode(params, quote_via=quote)}"

            payload = self._fetcher.fetch_json(
                source=self.source.value,
                url=url,
                allowed_hosts=JJI_ALLOWED_HOSTS,
                extra_headers=_API_HEADERS,
            )
            if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
                raise ScraperError(
                    self.source.value,
                    f"Nieoczekiwany schemat JSON dla zapytania '{label}' (strona {page_idx}).",
                )

            items = payload["data"]
            if not items:
                break

            non_promoted_total = 0
            non_promoted_old = 0

            for raw_item in items:
                if not isinstance(raw_item, dict):
                    continue
                parsed = self._parse_listing_item(raw_item, now)
                if parsed is None:
                    continue
                offer, hybrid_text, is_promoted = parsed
                if not is_promoted and offer.published_at is not None:
                    non_promoted_total += 1
                    if offer.published_at < cutoff:
                        non_promoted_old += 1

                if offer.dedup_key in seen_keys:
                    continue
                seen_keys.add(offer.dedup_key)
                collected.append((offer, hybrid_text))

            if len(items) < self._page_size:
                break

            next_cursor = _extract_next_cursor(payload)
            if not next_cursor or next_cursor == cursor:
                break
            if non_promoted_total > 0 and non_promoted_old == non_promoted_total:
                logger.debug(
                    "JJI [%s]: zatrzymano na stronie %d (wszystkie niepromowane stare).",
                    label,
                    page_idx,
                )
                break
            cursor = next_cursor

        return collected

    def scrape(self) -> list[RawOffer]:
        now = utc_now()
        cutoff = now - timedelta(hours=self._max_offer_age_hours)
        seen_keys: set[str] = set()
        candidates: list[tuple[RawOffer, str]] = []

        for label, base_params in self._build_queries():
            candidates.extend(self._collect_query(label, base_params, now, cutoff, seen_keys))

        results: list[RawOffer] = []
        detail_fetches = 0
        empty_after_fetch = 0
        skipped_errors = 0
        waf_aborted = False

        for offer, hybrid_text in candidates:
            want_detail = (
                self._should_fetch_details(offer) if self._should_fetch_details is not None else True
            )
            if not want_detail or waf_aborted or detail_fetches >= self._max_detail_fetches:
                results.append(offer)
                continue

            try:
                resp = self._fetcher.fetch(
                    source=self.source.value,
                    url=str(offer.url),
                    allowed_hosts=JJI_ALLOWED_HOSTS,
                    extra_headers=JJI_DETAIL_HEADERS,
                )
                detail_fetches += 1
                enriched = enrich_jji_offer_from_detail(offer, resp.text, hybrid_text)
                if enriched is not None:
                    if not enriched.description.strip():
                        empty_after_fetch += 1
                        logger.warning(
                            "JJI zwrocil pusty JSON-LD description po pobraniu szczegolow: %s",
                            offer.url,
                        )
                    results.append(enriched)
            except RateLimitError as exc:
                logger.warning("Zatrzymano pobieranie szczegolow JJI (limit/WAF): %s", exc)
                waf_aborted = True
                results.append(offer)
            except ScraperError as exc:
                skipped_errors += 1
                logger.warning("Nie udalo sie pobrac szczegolow JJI (%s): %s", offer.url, exc)

        logger.info(
            "JJI: unikalne=%d | pobrane_szczegoly=%d | puste_po_fetch=%d | bledy_szczegolow=%d | waf_przerwanie=%s",
            len(results),
            detail_fetches,
            empty_after_fetch,
            skipped_errors,
            waf_aborted,
        )
        return results