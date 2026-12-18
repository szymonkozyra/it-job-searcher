"""Scraper dla portalu No Fluff Jobs (POST JSON search z paginacja &page=N + HTML/serverApp-state)."""

import logging
import re
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urljoin, urlsplit

from job_searcher.exceptions import RateLimitError, ScraperError
from job_searcher.models import JobSource, RawOffer, WorkMode, utc_now
from job_searcher.scrapers.base import (
    BaseScraper,
    HttpFetcher,
    extract_json_ld_job_postings,
    extract_script_json_by_id,
    strip_html_to_text,
)

NFJ_BASE_URL = "https://nofluffjobs.com"
NFJ_SEARCH_URL = (
    "https://nofluffjobs.com/api/search/posting"
    "?salaryCurrency=PLN&salaryPeriod=month&region=pl&language=pl"
)
NFJ_ALLOWED_HOSTS: tuple[str, ...] = ("nofluffjobs.com", "www.nofluffjobs.com")
NFJ_DETAIL_HEADERS: dict[str, str] = {
    "Referer": "https://nofluffjobs.com/pl/junior",
}
_DEFAULT_SEARCH_BODY: dict[str, Any] = {
    "criteriaSearch": {"seniority": ["trainee", "junior"]},
    "pageSize": 20,
    "rawSearch": "seniority=trainee,junior",
}
_SEARCH_HEADERS: dict[str, str] = {
    "Origin": "https://nofluffjobs.com",
    "Referer": "https://nofluffjobs.com/pl/junior",
}
_SAFE_SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9\-_]{0,240}$")
_NFJ_SIMILAR_SPLIT_RE = re.compile(
    r"\b(?:podobne\s+oferty|similar\s+(?:offers|jobs))\b",
    re.IGNORECASE,
)
_NFJ_HYBRID_RATIO_RE = re.compile(
    r"\b(?:\d{1,3}\s*%\s*(?:stacjonarn\w*|w\s+biurze|on[\s-]?site|in\s+(?:the\s+)?office)"
    r"(?:\s*[,;/]\s*\d{1,3}\s*%\s*(?:zdaln\w*|remote))?"
    r"|\d{1,3}\s*%\s*(?:zdaln\w*|remote)\s*[,;/]\s*\d{1,3}\s*%\s*"
    r"(?:stacjonarn\w*|w\s+biurze|on[\s-]?site|in\s+(?:the\s+)?office))\b",
    re.IGNORECASE,
)
_NFJ_HYBRID_DAYS_RE = re.compile(
    r"\b\d\s*(?:dni|dnia|days?)\s*(?:w\s+biurze|stacjonarn\w*|in\s+(?:the\s+)?office|on[\s-]?site)"
    r"(?:\s*(?:w\s+tygodniu|w\s+miesi[aą]cu|per\s+week|per\s+month))?"
    r"(?:\s*[,;/]\s*\d\s*(?:dni|dnia|days?)\s*(?:zdaln\w*|remote))?\b",
    re.IGNORECASE,
)
_MULTI_SPACE_RE = re.compile(r"\s+")

logger = logging.getLogger("job_searcher.scrapers.nofluffjobs")


def _truncate(value: str, max_len: int) -> str:
    cleaned = value.strip()
    return cleaned if len(cleaned) <= max_len else cleaned[:max_len].rstrip()


def _parse_epoch_or_iso(raw: Any) -> datetime | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        ts = float(raw)
        if ts <= 0:
            return None
        if ts > 100_000_000_000:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(raw, str) and raw.strip():
        candidate = raw.strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


def _pick_latest_timestamp(item: Mapping[str, Any]) -> datetime | None:
    posted = _parse_epoch_or_iso(item.get("posted"))
    renewed = _parse_epoch_or_iso(item.get("renewed"))
    if posted and renewed:
        return max(posted, renewed)
    return renewed or posted


def _extract_location_info(item: Mapping[str, Any]) -> tuple[tuple[str, ...], WorkMode, str]:
    location_obj = item.get("location")
    loc_dict = location_obj if isinstance(location_obj, dict) else {}

    cities: list[str] = []
    places = loc_dict.get("places")
    if isinstance(places, list):
        for place in places:
            if not isinstance(place, dict):
                continue
            city = place.get("city")
            if isinstance(city, str) and city.strip():
                cities.append(city.strip())

    hybrid_desc_raw = loc_dict.get("hybridDesc")
    hybrid_desc = hybrid_desc_raw.strip() if isinstance(hybrid_desc_raw, str) else ""

    raw_type = loc_dict.get("type")
    loc_type = raw_type.strip().lower() if isinstance(raw_type, str) else ""

    is_remote = bool(item.get("fullyRemote")) or bool(loc_dict.get("fullyRemote")) or (
        loc_type == "remote"
    )
    if is_remote:
        work_mode = WorkMode.REMOTE
    elif loc_type == "hybrid" or hybrid_desc:
        work_mode = WorkMode.HYBRID
    elif loc_type == "onsite":
        work_mode = WorkMode.ONSITE
    else:
        work_mode = WorkMode.UNKNOWN

    dedup_cities = list(dict.fromkeys(cities))
    if not dedup_cities and is_remote:
        dedup_cities.append("Remote")
    return (tuple(dedup_cities), work_mode, hybrid_desc)


def _extract_seniority(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, str) and raw.strip():
        return (raw.strip(),)
    if isinstance(raw, list):
        items = [str(x).strip() for x in raw if isinstance(x, str) and x.strip()]
        return tuple(dict.fromkeys(items))
    return ()


def _extract_skills_from_tiles(tiles: Any) -> tuple[str, ...]:
    if not isinstance(tiles, dict):
        return ()
    values = tiles.get("values")
    if not isinstance(values, list):
        return ()
    skills: list[str] = []
    for entry in values:
        if isinstance(entry, str) and entry.strip():
            skills.append(entry.strip())
        elif isinstance(entry, dict):
            val = entry.get("value")
            if isinstance(val, str) and val.strip():
                skills.append(val.strip())
    return tuple(dict.fromkeys(skills))


def _format_num(val: Any) -> str | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    if float(val).is_integer():
        return str(int(val))
    return f"{val:g}"


def _format_salary_from_listing(raw: Any) -> str | None:
    if not isinstance(raw, dict):
        return None
    low = _format_num(raw.get("from"))
    high = _format_num(raw.get("to"))
    currency = raw.get("currency") if isinstance(raw.get("currency"), str) else ""
    sal_type = raw.get("type") if isinstance(raw.get("type"), str) else ""
    period = raw.get("period") if isinstance(raw.get("period"), str) else ""

    if low and high:
        amount = f"{low}-{high}" if low != high else low
    elif low or high:
        amount = low or high or ""
    else:
        return None

    parts = [amount]
    if currency:
        parts.append(currency.upper())
    suffix_parts = [p for p in (period.lower(), sal_type.lower()) if p]
    text = " ".join(parts)
    if suffix_parts:
        text = f"{text} ({', '.join(suffix_parts)})"
    return _truncate(text, 200)


def _format_salary_from_jsonld(raw: Any) -> str | None:
    if not isinstance(raw, dict):
        return None
    currency = raw.get("currency") if isinstance(raw.get("currency"), str) else ""
    value_obj = raw.get("value")
    if not isinstance(value_obj, dict):
        return None

    unit = value_obj.get("unitText") if isinstance(value_obj.get("unitText"), str) else ""
    single = _format_num(value_obj.get("value"))
    low = _format_num(value_obj.get("minValue"))
    high = _format_num(value_obj.get("maxValue"))

    if low and high:
        amount = f"{low}-{high}" if low != high else low
    else:
        amount = single or low or high or ""
    if not amount:
        return None

    text = f"{amount} {currency.upper()}".strip()
    if unit:
        text = f"{text}/{unit.upper()}"
    return _truncate(text, 200)


def _build_detail_url(item: Mapping[str, Any]) -> str | None:
    raw_url = item.get("url")
    candidate: str | None = None

    if isinstance(raw_url, str) and raw_url.strip():
        stripped = raw_url.strip()
        if stripped.startswith(("http://", "https://")):
            candidate = stripped
        elif stripped.startswith("/"):
            candidate = urljoin(NFJ_BASE_URL, stripped)
        elif _SAFE_SLUG_RE.fullmatch(stripped):
            candidate = f"{NFJ_BASE_URL}/pl/job/{stripped}"

    if candidate is None:
        raw_id = item.get("id")
        if isinstance(raw_id, str) and _SAFE_SLUG_RE.fullmatch(raw_id.strip()):
            candidate = f"{NFJ_BASE_URL}/pl/job/{raw_id.strip().lower()}"

    if candidate is None:
        return None

    parts = urlsplit(candidate)
    if parts.scheme.lower() not in ("http", "https"):
        return None
    if not parts.hostname or parts.hostname.lower() not in NFJ_ALLOWED_HOSTS:
        return None
    return candidate


def _extract_skills_from_jsonld(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, str) and raw.strip():
        return tuple(s.strip() for s in raw.split(",") if s.strip())
    if isinstance(raw, list):
        return tuple(str(x).strip() for x in raw if isinstance(x, str) and x.strip())
    return ()


def _find_detail_state_posting(html: str) -> dict[str, Any] | None:
    state = extract_script_json_by_id(html, "serverApp-state")
    if not isinstance(state, dict):
        return None
    for key, value in state.items():
        if isinstance(key, str) and key.startswith("/posting/") and isinstance(value, dict):
            return value
    return None


def _extract_skills_from_requirements(state_posting: Mapping[str, Any]) -> tuple[str, ...]:
    reqs = state_posting.get("requirements")
    if not isinstance(reqs, dict):
        return ()
    found: list[str] = []
    for bucket in ("musts", "nices"):
        entries = reqs.get(bucket)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get("value"), str):
                val = entry["value"].strip()
                if val:
                    found.append(val)
    return tuple(dict.fromkeys(found))


def _extract_requirements_description(state_posting: Mapping[str, Any]) -> str:
    reqs = state_posting.get("requirements")
    if not isinstance(reqs, dict):
        return ""
    raw_desc = reqs.get("description")
    if not isinstance(raw_desc, str) or not raw_desc.strip():
        return ""
    return strip_html_to_text(raw_desc).strip()


def _extract_required_languages(state_posting: Mapping[str, Any]) -> list[str]:
    reqs = state_posting.get("requirements")
    if not isinstance(reqs, dict):
        return []
    raw_langs = reqs.get("languages")
    if not isinstance(raw_langs, list):
        return []
    formatted: list[str] = []
    for entry in raw_langs:
        if not isinstance(entry, dict):
            continue
        code = str(entry.get("code") or "").strip().upper()
        level = str(entry.get("level") or "").strip().upper()
        req_type = str(entry.get("type") or "").strip().upper()
        if not code:
            continue
        meta = ", ".join(part for part in (level, req_type) if part)
        formatted.append(f"{code} ({meta})" if meta else code)
    return list(dict.fromkeys(formatted))


def _extract_daily_tasks(
    state_posting: Mapping[str, Any],
    max_items: int = 12,
    max_chars: int = 2000,
) -> list[str]:
    specs = state_posting.get("specs")
    if not isinstance(specs, dict):
        return []
    raw_tasks = specs.get("dailyTasks")
    if not isinstance(raw_tasks, list):
        return []
    tasks: list[str] = []
    total_len = 0
    for entry in raw_tasks[:max_items]:
        if not isinstance(entry, str):
            continue
        cleaned = strip_html_to_text(entry).strip()
        if not cleaned:
            continue
        if total_len + len(cleaned) > max_chars and tasks:
            break
        tasks.append(cleaned)
        total_len += len(cleaned)
    return tasks


def _extract_hybrid_badge_from_html(html: str) -> str:
    plain = strip_html_to_text(html)
    if not plain:
        return ""
    split_match = _NFJ_SIMILAR_SPLIT_RE.search(plain)
    main_section = plain[: split_match.start()] if split_match else plain[:8000]
    match = _NFJ_HYBRID_RATIO_RE.search(main_section) or _NFJ_HYBRID_DAYS_RE.search(main_section)
    if match is None:
        return ""
    return _MULTI_SPACE_RE.sub(" ", match.group(0)).strip()


def enrich_nfj_offer_from_detail(
    offer: RawOffer,
    html: str,
    list_hybrid_desc: str = "",
) -> RawOffer:
    """Wzbogaca oferte NFJ o wymagania, jezyki, zadania i tryb hybrydowy z HTML/serverApp-state."""
    postings = extract_json_ld_job_postings(html)
    job_ld = postings[0] if postings else {}
    state_posting = _find_detail_state_posting(html) or {}

    hybrid_desc = list_hybrid_desc.strip()
    if not hybrid_desc:
        loc_obj = state_posting.get("location")
        if isinstance(loc_obj, dict) and isinstance(loc_obj.get("hybridDesc"), str):
            hybrid_desc = loc_obj["hybridDesc"].strip()
    if not hybrid_desc:
        hybrid_desc = _extract_hybrid_badge_from_html(html)

    ld_desc_raw = job_ld.get("description")
    ld_desc_text = (
        strip_html_to_text(ld_desc_raw).strip()
        if isinstance(ld_desc_raw, str) and ld_desc_raw.strip()
        else ""
    )
    req_desc_text = _extract_requirements_description(state_posting)
    languages = _extract_required_languages(state_posting)
    daily_tasks = _extract_daily_tasks(state_posting)

    # Najpierw umieszczamy tryb hybrydowy, wymagania i jezyki, aby nie ucinal ich limit znakow LLM.
    description_parts: list[str] = []
    if hybrid_desc:
        description_parts.append(f"Model hybrydowy: {hybrid_desc}")
    if req_desc_text:
        description_parts.append(f"Wymagania:\n{req_desc_text}")
    if languages:
        description_parts.append(f"Wymagane jezyki: {', '.join(languages)}")
    if ld_desc_text:
        req_prefix = _MULTI_SPACE_RE.sub(" ", req_desc_text[:80]).lower() if req_desc_text else ""
        ld_norm = _MULTI_SPACE_RE.sub(" ", ld_desc_text).lower()
        if not req_prefix or req_prefix not in ld_norm or len(ld_desc_text) > len(req_desc_text) + 120:
            description_parts.append(ld_desc_text)
    if daily_tasks:
        tasks_block = "\n".join(f"- {task}" for task in daily_tasks)
        description_parts.append(f"Zakres obowiazkow:\n{tasks_block}")

    merged_description = "\n\n".join(p for p in description_parts if p)
    if not merged_description and offer.description.strip():
        merged_description = offer.description.strip()

    skills = list(offer.skills)
    skills.extend(_extract_skills_from_requirements(state_posting))
    skills.extend(_extract_skills_from_jsonld(job_ld.get("skills")))
    merged_skills = tuple(dict.fromkeys(skills))

    seniority = offer.seniority
    if not seniority:
        basics = state_posting.get("basics")
        if isinstance(basics, dict):
            seniority = _extract_seniority(basics.get("seniority"))

    salary_text = offer.salary_text or _format_salary_from_jsonld(job_ld.get("baseSalary"))
    work_mode = offer.work_mode
    if work_mode == WorkMode.UNKNOWN and hybrid_desc:
        lowered = hybrid_desc.lower()
        if "zdaln" in lowered or "remote" in lowered or "hybryd" in lowered:
            work_mode = WorkMode.HYBRID
        elif (
            "stacjonarn" in lowered
            or "biur" in lowered
            or "on-site" in lowered
            or "onsite" in lowered
        ):
            work_mode = WorkMode.ONSITE
        else:
            work_mode = WorkMode.HYBRID

    return offer.model_copy(
        update={
            "description": merged_description,
            "skills": merged_skills,
            "seniority": seniority,
            "salary_text": salary_text,
            "work_mode": work_mode,
        }
    )


def _extract_total_pages(payload: Mapping[str, Any], max_pages: int) -> int:
    exact = payload.get("exactMatchesPages")
    total = payload.get("totalPages")
    if isinstance(exact, int) and not isinstance(exact, bool) and exact >= 1:
        reported = exact
    elif isinstance(total, int) and not isinstance(total, bool) and total >= 1:
        reported = total
    else:
        reported = 1
    return min(reported, max_pages)


class NoFluffJobsScraper(BaseScraper):
    """Pobiera oferty trainee/junior z API JSON No Fluff Jobs (&page=N) i dociaga szczegoly HTML."""

    def __init__(
        self,
        fetcher: HttpFetcher,
        *,
        max_pages: int = 6,
        should_fetch_details: Callable[[RawOffer], bool] | None = None,
        max_detail_fetches: int = 80,
    ) -> None:
        self._fetcher = fetcher
        self._max_pages = max(1, max_pages)
        self._should_fetch_details = should_fetch_details
        self._max_detail_fetches = max_detail_fetches

    @property
    def source(self) -> JobSource:
        return JobSource.NOFLUFFJOBS

    def _parse_listing_item(self, item: Mapping[str, Any]) -> tuple[RawOffer, str] | None:
        raw_id = item.get("id") or item.get("url")
        raw_title = item.get("title")
        raw_company = item.get("name")
        detail_url = _build_detail_url(item)

        if (
            not isinstance(raw_id, str)
            or not raw_id.strip()
            or not isinstance(raw_title, str)
            or not raw_title.strip()
            or not isinstance(raw_company, str)
            or not raw_company.strip()
            or detail_url is None
        ):
            return None

        locations, work_mode, hybrid_desc = _extract_location_info(item)
        offer = RawOffer(
            source=self.source,
            external_id=_truncate(raw_id, 256),
            title=_truncate(raw_title, 300),
            company=_truncate(raw_company, 200),
            url=detail_url,  # type: ignore[arg-type]
            locations=locations,
            work_mode=work_mode,
            seniority=_extract_seniority(item.get("seniority")),
            skills=_extract_skills_from_tiles(item.get("tiles")),
            salary_text=_format_salary_from_listing(item.get("salary")),
            description=f"Model hybrydowy: {hybrid_desc}" if hybrid_desc else "",
            published_at=_pick_latest_timestamp(item),
            fetched_at=utc_now(),
        )
        return (offer, hybrid_desc)

    def _collect_listings(self) -> tuple[list[tuple[RawOffer, str]], int, int]:
        candidates: list[tuple[RawOffer, str]] = []
        seen_keys: set[str] = set()
        raw_entries_total = 0
        pages_fetched = 0
        target_pages = 1
        page = 1

        while page <= target_pages:
            page_url = f"{NFJ_SEARCH_URL}&page={page}"
            payload = self._fetcher.fetch_json(
                source=self.source.value,
                url=page_url,
                method="POST",
                allowed_hosts=NFJ_ALLOWED_HOSTS,
                extra_headers=_SEARCH_HEADERS,
                json_body=_DEFAULT_SEARCH_BODY,
            )
            pages_fetched += 1
            if not isinstance(payload, dict):
                raise ScraperError(
                    self.source.value,
                    f"Nieoczekiwany format odpowiedzi JSON na stronie {page} (brak obiektu).",
                )

            postings = payload.get("postings")
            if not isinstance(postings, list):
                raise ScraperError(
                    self.source.value,
                    f"Brak tablicy 'postings' w odpowiedzi API (strona {page}).",
                )
            if page == 1:
                target_pages = _extract_total_pages(payload, self._max_pages)

            if not postings:
                break

            raw_entries_total += len(postings)
            new_on_page = 0
            for raw_item in postings:
                if not isinstance(raw_item, dict):
                    continue
                parsed = self._parse_listing_item(raw_item)
                if parsed is None:
                    logger.debug(
                        "Pominieto niepelny wpis NFJ: keys=%s",
                        list(raw_item.keys())[:10],
                    )
                    continue
                offer, hybrid_desc = parsed
                if offer.dedup_key in seen_keys:
                    continue
                seen_keys.add(offer.dedup_key)
                candidates.append((offer, hybrid_desc))
                new_on_page += 1

            if page > 1 and new_on_page == 0:
                logger.debug(
                    "NFJ: zatrzymano paginacje na stronie %d (0 nowych unikalnych ofert).",
                    page,
                )
                break
            page += 1

        return (candidates, raw_entries_total, pages_fetched)

    def scrape(self) -> list[RawOffer]:
        candidates, raw_entries_total, pages_fetched = self._collect_listings()
        results: list[RawOffer] = []
        detail_fetches = 0
        skipped_errors = 0
        waf_aborted = False

        for offer, hybrid_desc in candidates:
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
                    allowed_hosts=NFJ_ALLOWED_HOSTS,
                    extra_headers=NFJ_DETAIL_HEADERS,
                )
                detail_fetches += 1
                results.append(enrich_nfj_offer_from_detail(offer, resp.text, hybrid_desc))
            except RateLimitError as exc:
                logger.warning("Zatrzymano pobieranie szczegolow NFJ (limit/WAF): %s", exc)
                waf_aborted = True
                results.append(offer)
            except ScraperError as exc:
                skipped_errors += 1
                logger.warning("Nie udalo sie pobrac szczegolow NFJ (%s): %s", offer.url, exc)

        logger.info(
            "NFJ: strony=%d | wpisy=%d | unikalne=%d | pobrane_szczegoly=%d | bledy_szczegolow=%d | waf_przerwanie=%s",
            pages_fetched,
            raw_entries_total,
            len(results),
            detail_fetches,
            skipped_errors,
            waf_aborted,
        )
        return results