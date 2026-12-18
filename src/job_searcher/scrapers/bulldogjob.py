"""Scraper dla portalu Bulldogjob (__NEXT_DATA__ + szczegóły JSON-LD / Next.js)."""

import logging
import re
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from job_searcher.exceptions import RateLimitError, ScraperError
from job_searcher.models import JobSource, RawOffer, WorkMode, utc_now
from job_searcher.scrapers.base import (
    BaseScraper,
    HttpFetcher,
    extract_json_ld_job_postings,
    extract_next_data,
    strip_html_to_text,
)

BDJ_BASE_URL = "https://bulldogjob.pl"
BDJ_JUNIOR_LIST_URL = "https://bulldogjob.pl/companies/jobs/s/experienceLevel,junior"
BDJ_ALLOWED_HOSTS: tuple[str, ...] = ("bulldogjob.pl", "www.bulldogjob.pl")

_DETAIL_HEADERS: dict[str, str] = {
    "Referer": BDJ_JUNIOR_LIST_URL,
}
_SAFE_SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9\-_]{0,240}$")
_FRAC_SECONDS_RE = re.compile(r"(\.\d{6})\d+")
_WHITESPACE_RE = re.compile(r"\s+")

logger = logging.getLogger("job_searcher.scrapers.bulldogjob")


def _truncate(value: str, max_len: int) -> str:
    cleaned = value.strip()
    return cleaned if len(cleaned) <= max_len else cleaned[:max_len].rstrip()


def _parse_dt(raw: Any) -> datetime | None:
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
        candidate = raw.strip()
        if candidate.endswith(("Z", "z")):
            candidate = candidate[:-1] + "+00:00"
        candidate = _FRAC_SECONDS_RE.sub(r"\1", candidate)
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


def _resolve_apollo_node(node: Any, apollo_state: Mapping[str, Any], depth: int = 0) -> Any:
    if depth > 4:
        return node
    if isinstance(node, dict) and "__ref" in node and isinstance(node["__ref"], str):
        resolved = apollo_state.get(node["__ref"])
        if isinstance(resolved, dict):
            return _resolve_apollo_node(resolved, apollo_state, depth + 1)
    return node


def _extract_raw_job_items(
    next_data: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], Mapping[str, Any], int | None]:
    props = next_data.get("props")
    page_props = props.get("pageProps") if isinstance(props, dict) else None
    if not isinstance(page_props, dict):
        raise ScraperError("bulldogjob", "Brak obiektu props.pageProps w __NEXT_DATA__.")

    apollo_raw = page_props.get("__APOLLO_STATE__")
    apollo_state: Mapping[str, Any] = apollo_raw if isinstance(apollo_raw, dict) else {}

    total_raw = page_props.get("totalCount")
    total_count = total_raw if isinstance(total_raw, int) and not isinstance(total_raw, bool) else None

    jobs_node = page_props.get("jobs")
    if not isinstance(jobs_node, list):
        raise ScraperError(
            "bulldogjob",
            f"Nieoczekiwany typ pageProps.jobs: {type(jobs_node).__name__}.",
        )

    items: list[dict[str, Any]] = []
    for entry in jobs_node:
        resolved = _resolve_apollo_node(entry, apollo_state)
        if isinstance(resolved, dict):
            items.append(resolved)
    return (items, apollo_state, total_count)


def _extract_company(item: Mapping[str, Any], apollo_state: Mapping[str, Any]) -> str | None:
    company_raw = _resolve_apollo_node(item.get("company"), apollo_state)
    if isinstance(company_raw, dict):
        name = company_raw.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    elif isinstance(company_raw, str) and company_raw.strip():
        return company_raw.strip()
    return None


def _build_detail_url(job_id: str) -> str | None:
    if not _SAFE_SLUG_RE.fullmatch(job_id):
        return None
    candidate = f"{BDJ_BASE_URL}/companies/jobs/{job_id}"
    parts = urlsplit(candidate)
    if parts.scheme != "https" or parts.hostname not in BDJ_ALLOWED_HOSTS:
        return None
    return candidate


def _extract_locations_and_mode(
    item: Mapping[str, Any],
    apollo_state: Mapping[str, Any],
) -> tuple[tuple[str, ...], WorkMode]:
    is_remote = item.get("remote") is True
    env = _resolve_apollo_node(item.get("environment"), apollo_state)
    remote_possible = env.get("remotePossible") if isinstance(env, dict) else None

    if is_remote:
        work_mode = WorkMode.REMOTE
    elif remote_possible is True:
        work_mode = WorkMode.HYBRID
    elif remote_possible is False:
        work_mode = WorkMode.ONSITE
    else:
        work_mode = WorkMode.UNKNOWN

    cities: list[str] = []
    raw_city = item.get("city")
    if isinstance(raw_city, str) and raw_city.strip():
        for part in raw_city.split(","):
            cleaned = part.strip()
            if cleaned:
                cities.append(cleaned)

    dedup_cities = list(dict.fromkeys(cities))
    if not dedup_cities and work_mode == WorkMode.REMOTE:
        dedup_cities.append("Remote")
    return (tuple(dedup_cities), work_mode)


def _extract_skills(item: Mapping[str, Any], apollo_state: Mapping[str, Any]) -> tuple[str, ...]:
    raw_tags = item.get("technologyTags")
    if not isinstance(raw_tags, list):
        return ()
    skills: list[str] = []
    for entry in raw_tags:
        resolved = _resolve_apollo_node(entry, apollo_state)
        if isinstance(resolved, str) and resolved.strip():
            skills.append(resolved.strip())
        elif isinstance(resolved, dict) and isinstance(resolved.get("name"), str):
            val = resolved["name"].strip()
            if val:
                skills.append(val)
    return tuple(dict.fromkeys(skills))


def _format_contracts(item: Mapping[str, Any]) -> str:
    contracts: list[str] = []
    if item.get("contractEmployment") is True:
        contracts.append("UoP")
    if item.get("contractB2b") is True:
        contracts.append("B2B")
    if item.get("contractOther") is True:
        contracts.append("inne")
    return ", ".join(contracts)


def _format_salary(item: Mapping[str, Any]) -> str | None:
    if item.get("showSalary") is False or item.get("hiddenBrackets") is True:
        return None
    sal = item.get("denominatedSalaryLong")
    if not isinstance(sal, dict) or sal.get("hidden") is True:
        return None

    money_raw = sal.get("money")
    if not isinstance(money_raw, str) or not money_raw.strip():
        return None
    money = _WHITESPACE_RE.sub(" ", money_raw.strip())
    currency = str(sal.get("currency") or "PLN").strip().upper()
    text = f"{money} {currency}".strip()

    contracts = _format_contracts(item)
    if contracts:
        text = f"{text} [{contracts}]"
    return _truncate(text, 200)


def _extract_seniority(item: Mapping[str, Any]) -> tuple[str, ...]:
    raw = item.get("experienceLevel")
    if isinstance(raw, str) and raw.strip():
        return (raw.strip(),)
    if isinstance(raw, list):
        vals = [str(x).strip() for x in raw if isinstance(x, str) and x.strip()]
        return tuple(dict.fromkeys(vals))
    return ("junior",)


def _extract_detail_fields(html: str) -> tuple[str, str | None, datetime | None]:
    postings = extract_json_ld_job_postings(html)
    if postings:
        ld = postings[0]
        raw_desc = ld.get("description")
        desc = strip_html_to_text(raw_desc) if isinstance(raw_desc, str) else ""
        published_at = _parse_dt(ld.get("datePosted"))
        salary: str | None = None
        base_salary = ld.get("baseSalary")
        if isinstance(base_salary, dict) and isinstance(base_salary.get("value"), dict):
            val = base_salary["value"]
            low = val.get("minValue")
            high = val.get("maxValue")
            cur = str(base_salary.get("currency") or "").upper()
            if low is not None and high is not None:
                salary = _truncate(f"{low}-{high} {cur}".strip(), 200)
        if desc or published_at is not None:
            return (desc, salary, published_at)

    next_data = extract_next_data(html)
    if isinstance(next_data, dict):
        pp = (next_data.get("props") or {}).get("pageProps")
        if isinstance(pp, dict):
            for key in ("job", "offer", "jobOffer", "initialJob"):
                obj = pp.get(key)
                if not isinstance(obj, dict):
                    continue
                parts: list[str] = []
                for field in ("description", "duties", "requirements", "offer"):
                    val = obj.get(field)
                    if isinstance(val, str) and val.strip():
                        parts.append(strip_html_to_text(val))
                    elif isinstance(val, list):
                        joined = "\n".join(
                            strip_html_to_text(x) for x in val if isinstance(x, str)
                        )
                        if joined.strip():
                            parts.append(joined)
                published_at = _parse_dt(
                    obj.get("publishedAt") or obj.get("createdAt") or obj.get("datePosted")
                )
                if parts or published_at is not None:
                    return ("\n\n".join(parts), None, published_at)

    return ("", None, None)


class BulldogjobScraper(BaseScraper):
    """Pobiera oferty Junior z portalu Bulldogjob na podstawie __NEXT_DATA__."""

    def __init__(
        self,
        fetcher: HttpFetcher,
        *,
        should_fetch_details: Callable[[RawOffer], bool] | None = None,
        max_detail_fetches: int = 60,
    ) -> None:
        self._fetcher = fetcher
        self._should_fetch_details = should_fetch_details
        self._max_detail_fetches = max_detail_fetches

    @property
    def source(self) -> JobSource:
        return JobSource.BULLDOGJOB

    def _parse_listing_item(
        self,
        item: Mapping[str, Any],
        apollo_state: Mapping[str, Any],
        now: datetime,
    ) -> RawOffer | None:
        raw_id = item.get("id")
        raw_title = item.get("position")
        company = _extract_company(item, apollo_state)

        if (
            not isinstance(raw_id, str)
            or not raw_id.strip()
            or not isinstance(raw_title, str)
            or not raw_title.strip()
            or not company
        ):
            return None

        job_id = raw_id.strip()
        detail_url = _build_detail_url(job_id)
        if detail_url is None:
            return None

        locations, work_mode = _extract_locations_and_mode(item, apollo_state)
        return RawOffer(
            source=self.source,
            external_id=_truncate(job_id, 256),
            title=_truncate(raw_title, 300),
            company=_truncate(company, 200),
            url=detail_url,  # type: ignore[arg-type]
            locations=locations,
            work_mode=work_mode,
            seniority=_extract_seniority(item),
            skills=_extract_skills(item, apollo_state),
            salary_text=_format_salary(item),
            description="",
            published_at=None,
            fetched_at=now,
        )

    def scrape(self) -> list[RawOffer]:
        resp = self._fetcher.fetch(
            source=self.source.value,
            url=BDJ_JUNIOR_LIST_URL,
            allowed_hosts=BDJ_ALLOWED_HOSTS,
        )
        next_data = extract_next_data(resp.text)
        if next_data is None:
            raise ScraperError(self.source.value, "Brak tagu __NEXT_DATA__ na liście ofert.")

        raw_items, apollo_state, total_count = _extract_raw_job_items(next_data)
        if not raw_items:
            raise ScraperError(self.source.value, "Lista pageProps.jobs jest pusta.")
        if total_count is not None and total_count > len(raw_items):
            logger.warning(
                "BDJ: totalCount=%d > pobrane=%d (listing wymaga paginacji).",
                total_count,
                len(raw_items),
            )

        now = utc_now()
        parsed_offers: list[RawOffer] = []
        seen_keys: set[str] = set()

        for raw_item in raw_items:
            offer = self._parse_listing_item(raw_item, apollo_state, now)
            if offer is None:
                continue
            if offer.dedup_key in seen_keys:
                continue
            seen_keys.add(offer.dedup_key)
            parsed_offers.append(offer)

        if not parsed_offers:
            sample_keys = list(raw_items[0].keys())[:30]
            raise ScraperError(
                self.source.value,
                f"Nie udało się sparsować żadnej oferty z {len(raw_items)} wpisów. "
                f"Klucze jobs[0]: {sample_keys}",
            )

        results: list[RawOffer] = []
        detail_attempted = 0
        detail_succeeded = 0
        waf_aborted = False

        for offer in parsed_offers:
            want_detail = (
                self._should_fetch_details(offer) if self._should_fetch_details is not None else True
            )
            if not want_detail or waf_aborted or detail_attempted >= self._max_detail_fetches:
                results.append(offer)
                continue

            detail_attempted += 1
            try:
                detail_resp = self._fetcher.fetch(
                    source=self.source.value,
                    url=str(offer.url),
                    allowed_hosts=BDJ_ALLOWED_HOSTS,
                    extra_headers=_DETAIL_HEADERS,
                )
                detail_succeeded += 1
                desc, salary, published_at = _extract_detail_fields(detail_resp.text)
                updates: dict[str, Any] = {}
                if desc:
                    updates["description"] = desc
                if not offer.salary_text and salary:
                    updates["salary_text"] = salary
                if published_at is not None:
                    updates["published_at"] = published_at
                results.append(offer.model_copy(update=updates) if updates else offer)
            except RateLimitError as exc:
                logger.warning("Zatrzymano pobieranie szczegolow Bulldogjob (limit/WAF): %s", exc)
                waf_aborted = True
                results.append(offer)
            except ScraperError as exc:
                logger.warning("Nie udalo sie pobrac szczegolow Bulldogjob (%s): %s", offer.url, exc)

        if detail_attempted >= 3 and detail_succeeded == 0 and not waf_aborted:
            logger.error(
                "BDJ: wszystkie %d proba pobrania szczegolow nie powiodly sie. "
                "Zweryfikuj wzorzec URL /companies/jobs/{id}.",
                detail_attempted,
            )

        logger.info(
            "BDJ: wpisy=%d | unikalne=%d | szczegoly=%d/%d | waf_przerwanie=%s",
            len(raw_items),
            len(results),
            detail_succeeded,
            detail_attempted,
            waf_aborted,
        )
        return results