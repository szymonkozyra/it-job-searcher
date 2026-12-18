"""Sonda diagnostyczna realnych odpowiedzi HTTP/JSON/HTML portali przed napisaniem parserów."""

import json
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from job_searcher.exceptions import JobRadarError
from job_searcher.scrapers.base import (
    HttpFetcher,
    detect_waf_challenge,
    extract_json_ld_job_postings,
    extract_next_data,
    extract_script_json_by_id,
    strip_html_to_text,
)

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
REPORT_PATH = Path("logs/probe_report.txt")

_OFFER_HINT_KEYS = frozenset(
    {
        "title",
        "company",
        "companyname",
        "company_name",
        "slug",
        "url",
        "offerurl",
        "city",
        "locations",
        "location",
        "postingid",
        "technology",
        "workplace",
        "workplacetype",
        "publishedat",
        "posted",
    }
)
_INTERESTING_HEADERS = ("server", "cf-ray", "cf-mitigated", "x-datadome", "x-powered-by")


@dataclass(frozen=True)
class ProbeTarget:
    """Pojedynczy kandydacki endpoint/strona do sprawdzenia."""

    source: str
    label: str
    url: str
    allowed_hosts: tuple[str, ...]
    method: Literal["GET", "POST"] = "GET"
    expect_json: bool = False
    extra_headers: Mapping[str, str] | None = None
    json_body: Mapping[str, Any] | None = None


# Historyczne/kandydackie wzorce URL (niepewne - weryfikowane na żywo przez tę sondę).
TARGETS: tuple[ProbeTarget, ...] = (
    ProbeTarget(
        source="justjoinit",
        label="SSR_junior_list",
        url="https://justjoin.it/job-offers/all-locations?experience-level=junior&orderBy=DESC&sortBy=published",
        allowed_hosts=("justjoin.it", "www.justjoin.it"),
    ),
    ProbeTarget(
        source="justjoinit",
        label="API_candidate_v1",
        url="https://justjoin.it/api/candidate-api/offers?from=0&itemsCount=5&orderBy=DESC&sortBy=published",
        allowed_hosts=("justjoin.it", "www.justjoin.it"),
        expect_json=True,
    ),
    ProbeTarget(
        source="justjoinit",
        label="API_v2_public",
        url="https://api.justjoin.it/v2/user-panel/offers/public?page=1&sortBy=published&orderBy=DESC&perPage=5&experienceLevels[]=junior",
        allowed_hosts=("api.justjoin.it", "justjoin.it"),
        expect_json=True,
    ),
    ProbeTarget(
        source="nofluffjobs",
        label="SSR_junior_list",
        url="https://nofluffjobs.com/pl/junior",
        allowed_hosts=("nofluffjobs.com", "www.nofluffjobs.com"),
    ),
    ProbeTarget(
        source="nofluffjobs",
        label="API_get_posting",
        url="https://nofluffjobs.com/api/posting?criteria=seniority%3Dtrainee%2Cjunior&limit=5",
        allowed_hosts=("nofluffjobs.com", "www.nofluffjobs.com"),
        expect_json=True,
    ),
    ProbeTarget(
        source="nofluffjobs",
        label="API_post_search",
        url="https://nofluffjobs.com/api/search/posting?salaryCurrency=PLN&salaryPeriod=month&region=pl&language=pl",
        allowed_hosts=("nofluffjobs.com", "www.nofluffjobs.com"),
        method="POST",
        expect_json=True,
        extra_headers={
            "Origin": "https://nofluffjobs.com",
            "Referer": "https://nofluffjobs.com/pl/junior",
        },
        json_body={
            "criteriaSearch": {"seniority": ["trainee", "junior"]},
            "pageSize": 5,
            "rawSearch": "seniority=trainee,junior",
        },
    ),
    ProbeTarget(
        source="theprotocol",
        label="SSR_junior_list",
        url="https://theprotocol.it/filtry/trainee,junior;p",
        allowed_hosts=("theprotocol.it", "www.theprotocol.it"),
    ),
    ProbeTarget(
        source="theprotocol",
        label="SSR_remote_junior",
        url="https://theprotocol.it/filtry/zdalna;rw/trainee,junior;p",
        allowed_hosts=("theprotocol.it", "www.theprotocol.it"),
    ),
)

_DETAIL_LINK_PATTERNS: dict[str, re.Pattern[str]] = {
    "justjoinit": re.compile(r'https?://(?:www\.)?justjoin\.it/job-offer/[a-zA-Z0-9\-_]+|/job-offer/[a-zA-Z0-9\-_]+'),
    "nofluffjobs": re.compile(r'https?://(?:www\.)?nofluffjobs\.com/pl/job/[a-zA-Z0-9\-_]+|/pl/job/[a-zA-Z0-9\-_]+'),
    "theprotocol": re.compile(
        r'https?://(?:www\.)?theprotocol\.it/(?:praca|szczegoly)/[a-zA-Z0-9\-_,;]+|/(?:praca|szczegoly)/[a-zA-Z0-9\-_,;]+'
    ),
}
_DETAIL_HOSTS: dict[str, tuple[str, ...]] = {
    "justjoinit": ("justjoin.it", "www.justjoin.it"),
    "nofluffjobs": ("nofluffjobs.com", "www.nofluffjobs.com"),
    "theprotocol": ("theprotocol.it", "www.theprotocol.it"),
}
_DETAIL_BASE_URLS: dict[str, str] = {
    "justjoinit": "https://justjoin.it",
    "nofluffjobs": "https://nofluffjobs.com",
    "theprotocol": "https://theprotocol.it",
}


def _truncate_value(value: Any, depth: int = 0) -> Any:
    if depth >= 4:
        return f"<{type(value).__name__}>"
    if isinstance(value, str):
        compact = " ".join(value.split())
        return compact if len(compact) <= 140 else compact[:140] + "...<cut>"
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, list):
        preview = [_truncate_value(item, depth + 1) for item in value[:2]]
        if len(value) > 2:
            preview.append(f"...(+{len(value) - 2} items)")
        return preview
    if isinstance(value, dict):
        items = list(value.items())
        out = {str(k): _truncate_value(v, depth + 1) for k, v in items[:30]}
        if len(items) > 30:
            out["__more_keys__"] = len(items) - 30
        return out
    return str(value)[:100]


def _find_offer_list(node: Any, path: str = "$", depth: int = 0) -> tuple[str, list[dict[str, Any]]] | None:
    if depth > 7:
        return None
    if isinstance(node, list) and node and isinstance(node[0], dict):
        lower_keys = {str(k).lower() for k in node[0].keys()}
        if len(lower_keys & _OFFER_HINT_KEYS) >= 2:
            dict_items = [item for item in node if isinstance(item, dict)]
            return (path, dict_items)
    if isinstance(node, dict):
        for k, v in node.items():
            found = _find_offer_list(v, f"{path}.{k}", depth + 1)
            if found is not None:
                return found
    elif isinstance(node, list):
        for idx, item in enumerate(node[:5]):
            found = _find_offer_list(item, f"{path}[{idx}]", depth + 1)
            if found is not None:
                return found
    return None


def _extract_detail_links(source: str, raw_text: str) -> list[str]:
    pattern = _DETAIL_LINK_PATTERNS[source]
    base_url = _DETAIL_BASE_URLS[source]
    found: list[str] = []
    seen: set[str] = set()
    for match in pattern.findall(raw_text):
        full = urljoin(base_url, match)
        if full not in seen:
            seen.add(full)
            found.append(full)
        if len(found) >= 5:
            break
    return found


def _inspect_json(data: Any, lines: list[str]) -> None:
    if isinstance(data, dict):
        lines.append(f"JSON root=dict keys={list(data.keys())[:25]}")
    elif isinstance(data, list):
        lines.append(f"JSON root=list len={len(data)}")
    else:
        lines.append(f"JSON root={type(data).__name__}")

    offer_list = _find_offer_list(data)
    if offer_list is not None:
        path, items = offer_list
        lines.append(f"DETECTED_OFFER_LIST path={path} count={len(items)}")
        lines.append(f"FIRST_ITEM_KEYS={list(items[0].keys())[:40]}")
        sample = json.dumps(_truncate_value(items[0]), ensure_ascii=False, indent=2)
        lines.append("FIRST_ITEM_SAMPLE:")
        lines.append(sample[:2200])
    else:
        sample = json.dumps(_truncate_value(data), ensure_ascii=False, indent=2)
        lines.append("JSON_PREVIEW:")
        lines.append(sample[:1200])


def _inspect_html(source: str, html: str, lines: list[str]) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else "(brak)"
    lines.append(f"HTML title={title[:120]!r}")

    next_data = extract_next_data(html)
    if next_data is not None:
        page_props = (next_data.get("props") or {}).get("pageProps")
        pp_keys = list(page_props.keys())[:25] if isinstance(page_props, dict) else []
        lines.append(f"__NEXT_DATA__: YES keys={list(next_data.keys())} pageProps_keys={pp_keys}")
        offer_list = _find_offer_list(next_data)
        if offer_list is not None:
            path, items = offer_list
            lines.append(f"NEXT_DATA_OFFERS path={path} count={len(items)}")
            lines.append(f"NEXT_DATA_ITEM_KEYS={list(items[0].keys())[:40]}")
            lines.append(json.dumps(_truncate_value(items[0]), ensure_ascii=False, indent=2)[:1800])
    else:
        lines.append("__NEXT_DATA__: NO")

    for angular_id in ("serverApp-state", "ng-state"):
        state = extract_script_json_by_id(html, angular_id)
        if state is not None:
            keys = list(state.keys())[:20] if isinstance(state, dict) else []
            lines.append(f"{angular_id}: YES keys={keys}")
            offer_list = _find_offer_list(state)
            if offer_list is not None:
                path, items = offer_list
                lines.append(f"ANGULAR_OFFERS path={path} count={len(items)}")
                lines.append(f"ANGULAR_ITEM_KEYS={list(items[0].keys())[:40]}")
                lines.append(json.dumps(_truncate_value(items[0]), ensure_ascii=False, indent=2)[:1800])

    flight_count = html.count("self.__next_f.push")
    if flight_count:
        lines.append(f"NEXT_APP_FLIGHT_CHUNKS: {flight_count}")

    postings = extract_json_ld_job_postings(html)
    lines.append(f"JSON_LD_JOBPOSTINGS: {len(postings)}")
    if postings:
        lines.append(f"JSON_LD_KEYS={list(postings[0].keys())[:30]}")
        lines.append(json.dumps(_truncate_value(postings[0]), ensure_ascii=False, indent=2)[:1400])

    links = _extract_detail_links(source, html)
    lines.append(f"SAMPLE_DETAIL_LINKS ({len(links)}): {links[:3]}")
    return links


def _format_headers(headers: Mapping[str, str]) -> str:
    found = {k.lower(): v for k, v in headers.items() if k.lower() in _INTERESTING_HEADERS}
    return str(found)


def _probe_one(
    fetcher: HttpFetcher,
    target: ProbeTarget,
    lines: list[str],
) -> list[str]:
    lines.append("")
    lines.append(f"=== [{target.source}] {target.label} ({target.method} {target.url}) ===")
    headers: dict[str, str] = {}
    if target.expect_json:
        headers.update(
            {
                "Accept": "application/json, text/plain, */*",
                "Sec-Fetch-Dest": "empty",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Site": "same-site",
            }
        )
    if target.extra_headers:
        headers.update(target.extra_headers)

    try:
        resp = fetcher.fetch(
            source=target.source,
            url=target.url,
            method=target.method,
            allowed_hosts=target.allowed_hosts,
            extra_headers=headers or None,
            json_body=target.json_body,
            allow_error_status=True,
        )
    except JobRadarError as exc:
        lines.append(f"REQUEST_ERROR: {exc}")
        return []

    ctype = resp.headers.get("content-type", resp.headers.get("Content-Type", ""))
    waf = detect_waf_challenge(resp.status_code, resp.headers, resp.text)
    lines.append(
        f"STATUS={resp.status_code} FINAL_URL={resp.url} BYTES={resp.content_bytes} "
        f"TIME={resp.elapsed_seconds:.2f}s CTYPE={ctype!r} WAF={waf}"
    )
    lines.append(f"HEADERS={_format_headers(resp.headers)}")

    if "json" in ctype.lower() or (target.expect_json and resp.text.lstrip().startswith(("{", "["))):
        try:
            data = json.loads(resp.text)
        except json.JSONDecodeError as exc:
            lines.append(f"JSON_DECODE_ERROR: {exc} | HEAD={resp.text[:200]!r}")
            return []
        _inspect_json(data, lines)
        return _extract_detail_links(target.source, resp.text)

    if "html" in ctype.lower() or "<html" in resp.text[:500].lower():
        return _inspect_html(target.source, resp.text, lines)

    lines.append(f"BODY_HEAD={resp.text[:250]!r}")
    return _extract_detail_links(target.source, resp.text)


def _read_user_agent() -> str:
    env_path = Path(".env")
    if env_path.is_file():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("HTTP_USER_AGENT="):
                val = stripped.split("=", 1)[1].strip().strip("\"'")
                if len(val) >= 10:
                    return val
    return DEFAULT_UA


def main(targets: Sequence[ProbeTarget] = TARGETS) -> int:
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = ["IT JOB SEARCHER - PROBE REPORT (Etap 3A)"]
    discovered_details: dict[str, str] = {}

    with HttpFetcher(
        user_agent=_read_user_agent(),
        timeout_seconds=15.0,
        delay_min_seconds=1.5,
        delay_max_seconds=2.5,
        max_retries=1,
    ) as fetcher:
        for target in targets:
            links = _probe_one(fetcher, target, lines)
            if links and target.source not in discovered_details:
                discovered_details[target.source] = links[0]

        for source, detail_url in discovered_details.items():
            detail_target = ProbeTarget(
                source=source,
                label="DETAIL_SAMPLE",
                url=detail_url,
                allowed_hosts=_DETAIL_HOSTS[source],
            )
            _probe_one(fetcher, detail_target, lines)
            # Krótki podgląd wyczyszczonego tekstu oferty z ostatnich 4 linii
            try:
                resp = fetcher.fetch(
                    source=source,
                    url=detail_url,
                    allowed_hosts=_DETAIL_HOSTS[source],
                    allow_error_status=True,
                )
                if resp.status_code == 200:
                    clean_preview = strip_html_to_text(resp.text)[:450]
                    lines.append(f"DETAIL_TEXT_PREVIEW:\n{clean_preview}")
            except JobRadarError as exc:
                lines.append(f"DETAIL_TEXT_PREVIEW_ERROR: {exc}")

    report = "\n".join(lines) + "\n"
    REPORT_PATH.write_text(report, encoding="utf-8")
    print(f"Zapisano raport: {REPORT_PATH} ({len(report)} znakow)")
    for line in lines:
        if line.startswith(("===", "STATUS=", "REQUEST_ERROR:", "DETECTED_OFFER_LIST", "JSON_LD_JOBPOSTINGS:", "__NEXT_DATA__:", "serverApp-state:", "ng-state:", "NEXT_APP_FLIGHT_CHUNKS:")):
            print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())