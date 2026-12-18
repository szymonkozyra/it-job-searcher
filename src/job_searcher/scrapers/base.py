"""Wspólny interfejs scraperów, odporny klient HTTP oraz helpery parsowania HTML/JSON."""

import json
import logging
import random
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup
from tenacity import RetryCallState, Retrying, retry_if_exception_type, stop_after_attempt, wait_exponential_jitter

from job_searcher.exceptions import RateLimitError, ScraperError
from job_searcher.models import JobSource, RawOffer, ScrapeResult

DEFAULT_MAX_RESPONSE_BYTES = 10 * 1024 * 1024  # 10 MiB
DEFAULT_MAX_REDIRECTS = 5
_RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})
_BLOCK_TAGS = (
    "p",
    "div",
    "li",
    "tr",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "section",
    "article",
    "header",
    "footer",
    "ul",
    "ol",
    "blockquote",
)
_REMOVE_TAGS = ("script", "style", "noscript", "svg", "template")
_HORIZONTAL_SPACE_RE = re.compile(r"[ \t\r\f\v]+")
_MULTI_BLANK_RE = re.compile(r"\n{3,}")

_WAF_BODY_MARKERS: tuple[tuple[str, str], ...] = (
    ("attention required! | cloudflare", "cloudflare_block"),
    ("just a moment...", "cloudflare_js_challenge"),
    ("cf-browser-verification", "cloudflare_browser_verification"),
    ("checking your browser before accessing", "browser_challenge"),
    ("verify you are human", "human_verification"),
    ("captcha-delivery.com", "datadome_captcha"),
    ("access denied", "waf_access_denied"),
)


class _TransientHttpError(Exception):
    """Wewnętrzny wyjątek oznaczający błąd tymczasowy kwalifikujący się do retry."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


@dataclass(frozen=True)
class HttpResponse:
    """Niemutowalna reprezentacja odpowiedzi HTTP po walidacji rozmiaru."""

    url: str
    status_code: int
    headers: Mapping[str, str]
    text: str
    content_bytes: int
    elapsed_seconds: float

    def json(self) -> Any:
        """Parsuje ciało odpowiedzi jako JSON."""
        return json.loads(self.text)


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    stripped = header_value.strip()
    if not stripped:
        return None
    try:
        seconds = float(stripped)
    except ValueError:
        return None
    if seconds < 0:
        return None
    return min(seconds, 60.0)


def detect_waf_challenge(
    status_code: int,
    headers: Mapping[str, str],
    body_sample: str,
) -> str | None:
    """Wykrywa typowe blokady Cloudflare/DataDome/WAF bez fałszywych alarmów w treści ofert."""
    lower_headers = {k.lower(): v.lower() for k, v in headers.items()}
    if "cf-mitigated" in lower_headers:
        return "cloudflare_mitigated"
    if "x-datadome" in lower_headers and status_code in (401, 403, 429):
        return "datadome_challenge"

    sample_lower = body_sample[:16384].lower()
    if status_code in (403, 503):
        for marker, label in _WAF_BODY_MARKERS:
            if marker in sample_lower:
                return label
        if "challenge-platform" in sample_lower or "__cf_chl_" in sample_lower:
            return "cloudflare_challenge"
        return "http_forbidden_or_unavailable" if status_code == 403 else None

    if status_code == 200 and len(body_sample) < 20000:
        if "challenge-platform" in sample_lower and "__cf_chl_" in sample_lower:
            return "cloudflare_js_challenge"

    return None


def _retry_wait_strategy(retry_state: RetryCallState) -> float:
    exc = retry_state.outcome.exception() if retry_state.outcome else None
    if isinstance(exc, _TransientHttpError) and exc.retry_after is not None:
        return max(exc.retry_after, 0.5)
    return float(wait_exponential_jitter(initial=1.5, max=20.0, jitter=1.0)(retry_state))


def _validate_target_url(url: str, allowed_hosts: frozenset[str] | None) -> str:
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        raise ScraperError("http", f"Niedozwolony schemat lub host URL: {url}")
    if allowed_hosts is not None and parts.hostname.lower() not in allowed_hosts:
        raise ScraperError(
            "http",
            f"Host '{parts.hostname}' spoza listy dozwolonych domen.",
        )
    return url


class HttpFetcher:
    """Synchroniczny klient HTTP z rate-limitingiem, retry, limitem rozmiaru i walidacją hosta."""

    def __init__(
        self,
        *,
        user_agent: str,
        timeout_seconds: float = 20.0,
        delay_min_seconds: float = 1.5,
        delay_max_seconds: float = 3.5,
        max_retries: int = 3,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if delay_max_seconds < delay_min_seconds:
            raise ValueError("delay_max_seconds nie może być mniejsze niż delay_min_seconds.")
        self._delay_min = delay_min_seconds
        self._delay_max = delay_max_seconds
        self._max_retries = max_retries
        self._max_response_bytes = max_response_bytes
        self._max_redirects = max_redirects
        self._last_request_monotonic: float | None = None

        default_headers = {
            "User-Agent": user_agent,
            "Accept-Language": "pl-PL,pl;q=0.9,en-US;q=0.8,en;q=0.7",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
            "Upgrade-Insecure-Requests": "1",
        }
        self._client = httpx.Client(
            headers=default_headers,
            timeout=httpx.Timeout(timeout_seconds),
            follow_redirects=False,
            transport=transport,
        )

    def __enter__(self) -> "HttpFetcher":
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> Literal[False]:
        self.close()
        return False

    def close(self) -> None:
        """Zamyka pulę połączeń HTTP."""
        self._client.close()

    def _apply_rate_limit(self) -> None:
        if self._delay_max <= 0:
            return
        now = time.monotonic()
        if self._last_request_monotonic is not None:
            target_delay = random.uniform(self._delay_min, self._delay_max)  # noqa: S311
            elapsed = now - self._last_request_monotonic
            remaining = target_delay - elapsed
            if remaining > 0:
                time.sleep(remaining)
        self._last_request_monotonic = time.monotonic()

    def _read_bounded(
        self,
        response: httpx.Response,
        source: str,
    ) -> tuple[str, int]:
        raw_cl = response.headers.get("content-length")
        if raw_cl:
            try:
                if int(raw_cl) > self._max_response_bytes * 2:
                    raise ScraperError(
                        source,
                        f"Nagłówek Content-Length ({raw_cl}) przekracza bezpieczny limit.",
                    )
            except ValueError:
                pass

        buf = bytearray()
        for chunk in response.iter_bytes():
            buf.extend(chunk)
            if len(buf) > self._max_response_bytes:
                raise ScraperError(
                    source,
                    f"Odpowiedź przekroczyła limit {self._max_response_bytes} B.",
                )

        content_type = response.headers.get("content-type", "").lower()
        encoding = response.encoding or ("utf-8" if "json" in content_type else "utf-8")
        try:
            text = bytes(buf).decode(encoding, errors="replace")
        except LookupError:
            text = bytes(buf).decode("utf-8", errors="replace")
        return (text, len(buf))

    def _perform_single_attempt(
        self,
        *,
        source: str,
        method: Literal["GET", "POST"],
        url: str,
        allowed_hosts: frozenset[str] | None,
        extra_headers: Mapping[str, str] | None,
        json_body: Mapping[str, Any] | None,
        allow_error_status: bool,
    ) -> HttpResponse:
        current_url = _validate_target_url(url, allowed_hosts)
        headers = dict(extra_headers) if extra_headers else None
        started = time.monotonic()

        for hop in range(self._max_redirects + 1):
            self._apply_rate_limit()
            try:
                with self._client.stream(
                    method,
                    current_url,
                    headers=headers,
                    json=json_body if method == "POST" else None,
                ) as response:
                    if response.status_code in (301, 302, 303, 307, 308):
                        if method != "GET":
                            raise ScraperError(
                                source,
                                f"Nieoczekiwane przekierowanie HTTP {response.status_code} dla metody {method}.",
                            )
                        location = response.headers.get("location")
                        if not location:
                            raise ScraperError(
                                source,
                                f"Brak nagłówka Location w przekierowaniu HTTP {response.status_code}.",
                            )
                        if hop == self._max_redirects:
                            raise ScraperError(source, "Przekroczono limit przekierowań HTTP.")
                        current_url = _validate_target_url(
                            urljoin(current_url, location),
                            allowed_hosts,
                        )
                        continue

                    text, size = self._read_bounded(response, source)
                    elapsed = time.monotonic() - started
                    resp_headers = dict(response.headers.items())
                    status = response.status_code

                    if allow_error_status:
                        return HttpResponse(
                            url=str(response.url),
                            status_code=status,
                            headers=resp_headers,
                            text=text,
                            content_bytes=size,
                            elapsed_seconds=elapsed,
                        )

                    waf_reason = detect_waf_challenge(status, resp_headers, text)
                    if waf_reason is not None:
                        raise RateLimitError(
                            source,
                            f"Wykryto blokadę/WAF ({waf_reason}, HTTP {status}) dla {current_url}.",
                        )

                    if status in _RETRYABLE_STATUS_CODES:
                        retry_after = _parse_retry_after(response.headers.get("retry-after"))
                        raise _TransientHttpError(
                            f"HTTP {status} dla {current_url}",
                            retry_after=retry_after,
                        )

                    if status >= 400:
                        raise ScraperError(
                            source,
                            f"Błąd HTTP {status} dla {current_url}.",
                        )

                    return HttpResponse(
                        url=str(response.url),
                        status_code=status,
                        headers=resp_headers,
                        text=text,
                        content_bytes=size,
                        elapsed_seconds=elapsed,
                    )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                raise _TransientHttpError(f"Błąd transportu HTTP dla {current_url}: {exc}") from exc

        raise ScraperError(source, "Nieoczekiwane wyjście z pętli przekierowań HTTP.")

    def fetch(
        self,
        *,
        source: str,
        url: str,
        method: Literal["GET", "POST"] = "GET",
        allowed_hosts: Sequence[str] | None = None,
        extra_headers: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
        allow_error_status: bool = False,
    ) -> HttpResponse:
        """Wykonuje zapytanie HTTP z ograniczonym retry dla błędów przejściowych."""
        hosts = frozenset(h.lower() for h in allowed_hosts) if allowed_hosts is not None else None
        retrying = Retrying(
            retry=retry_if_exception_type(_TransientHttpError),
            stop=stop_after_attempt(self._max_retries + 1),
            wait=_retry_wait_strategy,
            reraise=True,
        )
        try:
            return retrying(
                self._perform_single_attempt,
                source=source,
                method=method,
                url=url,
                allowed_hosts=hosts,
                extra_headers=extra_headers,
                json_body=json_body,
                allow_error_status=allow_error_status,
            )
        except _TransientHttpError as exc:
            raise RateLimitError(
                source,
                f"Wyczerpano próby ponowienia zapytania: {exc}",
            ) from exc

    def fetch_json(
        self,
        *,
        source: str,
        url: str,
        method: Literal["GET", "POST"] = "GET",
        allowed_hosts: Sequence[str] | None = None,
        extra_headers: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> Any:
        """Pobiera i parsuje odpowiedź JSON."""
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-site",
        }
        if extra_headers:
            headers.update(extra_headers)
        response = self.fetch(
            source=source,
            url=url,
            method=method,
            allowed_hosts=allowed_hosts,
            extra_headers=headers,
            json_body=json_body,
        )
        try:
            return response.json()
        except json.JSONDecodeError as exc:
            snippet = response.text[:160].replace("\n", " ")
            raise ScraperError(
                source,
                f"Oczekiwano JSON z {url}, ale otrzymano niepoprawną treść: {snippet!r}",
            ) from exc


def strip_html_to_text(raw_html: str) -> str:
    """Konwertuje HTML opisu oferty na czytelny tekst, zachowując podział na akapity/linie."""
    if not raw_html or not raw_html.strip():
        return ""
    soup = BeautifulSoup(raw_html, "html.parser")
    for tag in soup.find_all(_REMOVE_TAGS):
        tag.decompose()
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for block in soup.find_all(_BLOCK_TAGS):
        block.insert_before("\n")
        block.insert_after("\n")

    raw_text = soup.get_text(" ")
    cleaned_lines = [
        _HORIZONTAL_SPACE_RE.sub(" ", line).strip() for line in raw_text.splitlines()
    ]
    joined = "\n".join(cleaned_lines)
    joined = _MULTI_BLANK_RE.sub("\n\n", joined)
    return joined.strip()


def extract_script_json_by_id(html: str, script_id: str) -> Any | None:
    """Wyciąga i parsuje JSON z tagu <script id='...'> (np. __NEXT_DATA__, serverApp-state)."""
    soup = BeautifulSoup(html, "html.parser")
    tag = soup.find("script", attrs={"id": script_id})
    if tag is None:
        return None
    raw = tag.get_text()
    if not raw or not raw.strip():
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def extract_next_data(html: str) -> dict[str, Any] | None:
    """Wyciąga obiekt __NEXT_DATA__ ze strony Next.js Pages Router."""
    data = extract_script_json_by_id(html, "__NEXT_DATA__")
    return data if isinstance(data, dict) else None


def _collect_job_postings(node: Any, output: list[dict[str, Any]], depth: int = 0) -> None:
    if depth > 8:
        return
    if isinstance(node, list):
        for item in node:
            _collect_job_postings(item, output, depth + 1)
        return
    if not isinstance(node, dict):
        return

    node_type = node.get("@type")
    is_job = (isinstance(node_type, str) and node_type.lower() == "jobposting") or (
        isinstance(node_type, list)
        and any(isinstance(t, str) and t.lower() == "jobposting" for t in node_type)
    )
    if is_job:
        output.append(node)

    graph = node.get("@graph")
    if graph is not None:
        _collect_job_postings(graph, output, depth + 1)


def extract_json_ld_job_postings(html: str) -> list[dict[str, Any]]:
    """Wyciąga wszystkie bloki schema.org JobPosting z tagów JSON-LD."""
    soup = BeautifulSoup(html, "html.parser")
    postings: list[dict[str, Any]] = []
    for tag in soup.find_all("script", attrs={"type": re.compile(r"application/ld\+json", re.I)}):
        raw = tag.get_text()
        if not raw or not raw.strip():
            continue
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            continue
        _collect_job_postings(parsed, postings)
    return postings


class BaseScraper(ABC):
    """Wspólny kontrakt dla wszystkich scraperów portali."""

    @property
    @abstractmethod
    def source(self) -> JobSource:
        """Identyfikator portalu."""

    @abstractmethod
    def scrape(self) -> list[RawOffer]:
        """Pobiera i normalizuje aktualną listę ofert z portalu."""


def run_scrapers(
    scrapers: Sequence[BaseScraper],
    logger: logging.Logger,
) -> list[ScrapeResult]:
    """Uruchamia scrapery sekwencyjnie z pełną izolacją błędów poszczególnych źródeł."""
    results: list[ScrapeResult] = []
    for scraper in scrapers:
        started = time.monotonic()
        src = scraper.source
        logger.info("Start pobierania: %s", src.value)
        try:
            offers = scraper.scrape()
            elapsed = time.monotonic() - started
            logger.info(
                "Zakończono %s: pobrano=%d ofert w %.2fs",
                src.value,
                len(offers),
                elapsed,
            )
            results.append(
                ScrapeResult(source=src, offers=offers, error=None, duration_seconds=elapsed)
            )
        except ScraperError as exc:
            elapsed = time.monotonic() - started
            logger.error("Awaria źródła %s (%.2fs): %s", src.value, elapsed, exc)
            results.append(
                ScrapeResult(source=src, offers=[], error=str(exc), duration_seconds=elapsed)
            )
        except Exception as exc:
            elapsed = time.monotonic() - started
            logger.exception("Nieoczekiwany błąd źródła %s (%.2fs): %s", src.value, elapsed, exc)
            results.append(
                ScrapeResult(
                    source=src,
                    offers=[],
                    error=f"Nieoczekiwany błąd: {exc}",
                    duration_seconds=elapsed,
                )
            )
    return results