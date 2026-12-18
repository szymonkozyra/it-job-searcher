"""Sonda runda 2: API Just Join IT, paginacja/schemat NFJ oraz test Bulldogjob."""

import json
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

from job_searcher.exceptions import JobRadarError
from job_searcher.scrapers.base import (
    HttpFetcher,
    detect_waf_challenge,
    extract_json_ld_job_postings,
    extract_next_data,
)

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
REPORT_PATH = Path("logs/probe_round2.txt")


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


def _truncate(val: Any, depth: int = 0) -> Any:
    if depth >= 4:
        return f"<{type(val).__name__}>"
    if isinstance(val, str):
        return val if len(val) <= 180 else val[:180] + "...<cut>"
    if isinstance(val, (int, float, bool)) or val is None:
        return val
    if isinstance(val, list):
        out = [_truncate(x, depth + 1) for x in val[:3]]
        if len(val) > 3:
            out.append(f"...(+{len(val) - 3})")
        return out
    if isinstance(val, dict):
        items = list(val.items())
        out = {str(k): _truncate(v, depth + 1) for k, v in items[:25]}
        if len(items) > 25:
            out["__more_keys__"] = len(items) - 25
        return out
    return str(val)[:100]


def _probe_jji(fetcher: HttpFetcher, lines: list[str]) -> None:
    lines.append("=== JUST JOIN IT: candidate-api/offers ===")
    # Kandydackie kombinacje parametrow (niepewne, do weryfikacji na zywo).
    candidates = [
        ("base_no_sort", "https://justjoin.it/api/candidate-api/offers?from=0&itemsCount=5"),
        (
            "sort_newest_desc",
            "https://justjoin.it/api/candidate-api/offers?from=0&itemsCount=5&sortBy=newest&orderBy=descending",
        ),
        (
            "sort_published_lowercase",
            "https://justjoin.it/api/candidate-api/offers?from=0&itemsCount=5&sortBy=publishedAt&orderBy=descending",
        ),
        (
            "filter_junior_no_sort",
            "https://justjoin.it/api/candidate-api/offers?from=0&itemsCount=5&experienceLevels[]=junior",
        ),
        (
            "filter_junior_pascal",
            "https://justjoin.it/api/candidate-api/offers?from=0&itemsCount=5&experienceLevels=junior&sortBy=Newest&orderBy=Descending",
        ),
        (
            "filter_city_lublin",
            "https://justjoin.it/api/candidate-api/offers?from=0&itemsCount=5&city=Lublin",
        ),
        (
            "bad_sort_probe",
            "https://justjoin.it/api/candidate-api/offers?from=0&itemsCount=5&sortBy=__invalid__&orderBy=__invalid__",
        ),
    ]
    json_headers = {
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://justjoin.it/job-offers/all-locations?experience-levels=junior",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
    }
    first_ok_saved = False
    for label, url in candidates:
        try:
            resp = fetcher.fetch(
                source="justjoinit",
                url=url,
                allowed_hosts=("justjoin.it", "www.justjoin.it"),
                extra_headers=json_headers,
                allow_error_status=True,
            )
            waf = detect_waf_challenge(resp.status_code, resp.headers, resp.text)
            lines.append(f"[{label}] STATUS={resp.status_code} BYTES={resp.content_bytes} WAF={waf}")
            if resp.status_code == 200 and not first_ok_saved:
                data = resp.json()
                if isinstance(data, dict):
                    lines.append(f"  ROOT_KEYS={list(data.keys())}")
                    lines.append(f"  META={json.dumps(_truncate({k: v for k, v in data.items() if k != 'data'}), ensure_ascii=False)}")
                    items = data.get("data")
                    if isinstance(items, list) and items:
                        lines.append(f"  DATA_COUNT={len(items)} FIRST_KEYS={list(items[0].keys())}")
                        lines.append(json.dumps(_truncate(items[0]), ensure_ascii=False, indent=2)[:2400])
                elif isinstance(data, list) and data:
                    lines.append(f"  LIST_COUNT={len(data)} FIRST_KEYS={list(data[0].keys())}")
                    lines.append(json.dumps(_truncate(data[0]), ensure_ascii=False, indent=2)[:2400])
                first_ok_saved = True
            elif resp.status_code == 200:
                data = resp.json()
                count = len(data.get("data", [])) if isinstance(data, dict) else len(data)
                sample_title = ""
                items = data.get("data") if isinstance(data, dict) else data
                if isinstance(items, list) and items and isinstance(items[0], dict):
                    sample_title = f"{items[0].get('title')} | city={items[0].get('city')} | lvl={items[0].get('experienceLevel')}"
                lines.append(f"  COUNT={count} SAMPLE={sample_title}")
            else:
                lines.append(f"  BODY={resp.text[:350]}")
        except (JobRadarError, json.JSONDecodeError) as exc:
            lines.append(f"[{label}] ERROR={exc}")


def _probe_nfj_schema(fetcher: HttpFetcher, lines: list[str]) -> None:
    lines.append("")
    lines.append("=== NO FLUFF JOBS: schema & pagination ===")
    body = {
        "criteriaSearch": {"seniority": ["trainee", "junior"]},
        "pageSize": 20,
        "rawSearch": "seniority=trainee,junior",
    }
    headers = {
        "Origin": "https://nofluffjobs.com",
        "Referer": "https://nofluffjobs.com/pl/junior",
        "Accept": "application/json",
    }
    for page in (1, 2):
        url = (
            "https://nofluffjobs.com/api/search/posting"
            f"?salaryCurrency=PLN&salaryPeriod=month&region=pl&language=pl&pageToSearch={page}"
        )
        try:
            resp = fetcher.fetch(
                source="nofluffjobs",
                url=url,
                method="POST",
                allowed_hosts=("nofluffjobs.com",),
                extra_headers=headers,
                json_body=body,
                allow_error_status=True,
            )
            lines.append(f"[page={page}] STATUS={resp.status_code} BYTES={resp.content_bytes}")
            if resp.status_code != 200:
                lines.append(f"  BODY={resp.text[:250]}")
                continue
            data = resp.json()
            postings = data.get("postings") or []
            ids_head = [p.get("id") for p in postings[:3] if isinstance(p, dict)]
            lines.append(
                f"  totalCount={data.get('totalCount')} totalPages={data.get('totalPages')} "
                f"exactMatchesPages={data.get('exactMatchesPages')} count={len(postings)} head={ids_head}"
            )
            if page == 1 and postings:
                first = postings[0]
                subset = {
                    k: first.get(k)
                    for k in ("seniority", "salary", "fullyRemote", "location", "tiles", "posted", "renewed", "url")
                }
                lines.append("  FIRST_SUBSET=" + json.dumps(_truncate(subset), ensure_ascii=False, indent=2)[:2000])
                # Znajdz pierwsza oferte hybrydowa lub zdalna dla podgladu.
                for p in postings:
                    loc = p.get("location") if isinstance(p, dict) else None
                    if isinstance(loc, dict) and loc.get("type") in ("hybrid", "remote"):
                        lines.append(
                            "  NON_ONSITE_SAMPLE="
                            + json.dumps(
                                _truncate(
                                    {
                                        "id": p.get("id"),
                                        "fullyRemote": p.get("fullyRemote"),
                                        "location": loc,
                                        "salary": p.get("salary"),
                                    }
                                ),
                                ensure_ascii=False,
                            )
                        )
                        break
        except (JobRadarError, json.JSONDecodeError) as exc:
            lines.append(f"[page={page}] ERROR={exc}")


def _probe_bulldogjob(fetcher: HttpFetcher, lines: list[str]) -> None:
    lines.append("")
    lines.append("=== BULLDOGJOB (kandydat na 3. zrodlo) ===")
    url = "https://bulldogjob.pl/companies/jobs/s/experienceLevel,junior"
    try:
        resp = fetcher.fetch(
            source="bulldogjob",
            url=url,
            allowed_hosts=("bulldogjob.pl", "www.bulldogjob.pl"),
            allow_error_status=True,
        )
        waf = detect_waf_challenge(resp.status_code, resp.headers, resp.text)
        soup = BeautifulSoup(resp.text, "html.parser")
        title = soup.title.get_text(" ", strip=True) if soup.title else "(brak)"
        next_data = extract_next_data(resp.text)
        postings = extract_json_ld_job_postings(resp.text)
        lines.append(
            f"STATUS={resp.status_code} BYTES={resp.content_bytes} WAF={waf} "
            f"TITLE={title[:100]!r} __NEXT_DATA__={'YES' if next_data else 'NO'} "
            f"JSON_LD={len(postings)}"
        )
        if next_data:
            pp = (next_data.get("props") or {}).get("pageProps")
            pp_keys = list(pp.keys())[:25] if isinstance(pp, dict) else []
            lines.append(f"  pageProps_keys={pp_keys}")
        if postings:
            lines.append("  JSON_LD_0=" + json.dumps(_truncate(postings[0]), ensure_ascii=False)[:1000])
    except JobRadarError as exc:
        lines.append(f"ERROR={exc}")


def main() -> int:
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    lines = ["IT JOB SEARCHER - PROBE ROUND 2"]
    with HttpFetcher(
        user_agent=_read_user_agent(),
        timeout_seconds=15.0,
        delay_min_seconds=1.0,
        delay_max_seconds=2.0,
        max_retries=1,
    ) as fetcher:
        _probe_jji(fetcher, lines)
        _probe_nfj_schema(fetcher, lines)
        _probe_bulldogjob(fetcher, lines)

    report = "\n".join(lines) + "\n"
    REPORT_PATH.write_text(report, encoding="utf-8")
    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())