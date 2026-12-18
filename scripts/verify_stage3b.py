"""Szybka weryfikacja na żywo: JJI filtry/paginacja, NFJ body pagination, Bulldogjob schemat."""

import json
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from job_searcher.exceptions import JobRadarError
from job_searcher.scrapers.base import (
    HttpFetcher,
    extract_json_ld_job_postings,
    extract_next_data,
)
from job_searcher.scrapers.bulldogjob import BDJ_ALLOWED_HOSTS, BDJ_BASE_URL, BDJ_JUNIOR_LIST_URL

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def _read_ua() -> str:
    env_path = Path(".env")
    if env_path.is_file():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s.startswith("HTTP_USER_AGENT="):
                val = s.split("=", 1)[1].strip().strip("\"'")
                if len(val) >= 10:
                    return val
    return DEFAULT_UA


def _trunc(val: Any, depth: int = 0) -> Any:
    if depth >= 3:
        return f"<{type(val).__name__}>"
    if isinstance(val, str):
        return val if len(val) <= 120 else val[:120] + "...<cut>"
    if isinstance(val, (int, float, bool)) or val is None:
        return val
    if isinstance(val, list):
        return [_trunc(x, depth + 1) for x in val[:2]] + ([f"...(+{len(val)-2})"] if len(val) > 2 else [])
    if isinstance(val, dict):
        items = list(val.items())
        out = {str(k): _trunc(v, depth + 1) for k, v in items[:25]}
        if len(items) > 25:
            out["__more__"] = len(items) - 25
        return out
    return str(val)[:80]


def _check_jji(fetcher: HttpFetcher) -> None:
    print("=== JJI FILTERS & PAGE SIZE ===")
    tests = [
        ("junior_items50", "https://justjoin.it/api/candidate-api/offers?from=0&itemsCount=50&experienceLevels=junior&sortBy=Newest&orderBy=Descending"),
        ("trainee", "https://justjoin.it/api/candidate-api/offers?from=0&itemsCount=5&experienceLevels=trainee&sortBy=Newest&orderBy=Descending"),
        ("intern", "https://justjoin.it/api/candidate-api/offers?from=0&itemsCount=5&experienceLevels=intern&sortBy=Newest&orderBy=Descending"),
    ]
    headers = {"Referer": "https://justjoin.it/job-offers/all-locations", "Sec-Fetch-Site": "same-origin"}
    for label, url in tests:
        try:
            resp = fetcher.fetch(
                source="justjoinit",
                url=url,
                allowed_hosts=("justjoin.it",),
                extra_headers=headers,
                allow_error_status=True,
            )
            if resp.status_code == 200:
                data = resp.json()
                items = data.get("data") or []
                lvl = items[0].get("experienceLevel") if items else None
                pub = items[0].get("publishedAt") if items else None
                print(f"[{label}] STATUS=200 count={len(items)} first_lvl={lvl} first_pub={pub}")
            else:
                print(f"[{label}] STATUS={resp.status_code} body={resp.text[:220]}")
        except JobRadarError as exc:
            print(f"[{label}] ERROR={exc}")


def _check_nfj_pagination(fetcher: HttpFetcher) -> None:
    print("\n=== NFJ PAGINATION IN BODY ===")
    base_url = "https://nofluffjobs.com/api/search/posting?salaryCurrency=PLN&salaryPeriod=month&region=pl&language=pl"
    headers = {"Origin": "https://nofluffjobs.com", "Referer": "https://nofluffjobs.com/pl/junior"}
    base_body = {
        "criteriaSearch": {"seniority": ["trainee", "junior"]},
        "pageSize": 20,
        "rawSearch": "seniority=trainee,junior",
    }
    p1_head: str | None = None
    for label, extra_body, query_suffix in [
        ("page_1", {}, ""),
        ("body_page_2", {"page": 2}, ""),
        ("body_pageToSearch_2", {"pageToSearch": 2}, ""),
        ("body_offset_67", {"offset": 67}, ""),
        ("query_page_2", {}, "&page=2"),
    ]:
        body = {**base_body, **extra_body}
        try:
            data = fetcher.fetch_json(
                source="nofluffjobs",
                url=base_url + query_suffix,
                method="POST",
                allowed_hosts=("nofluffjobs.com",),
                extra_headers=headers,
                json_body=body,
            )
            postings = data.get("postings") or []
            head = postings[0].get("id") if postings else None
            if label == "page_1":
                p1_head = head
            changed = "DIFFERENT" if (p1_head and head != p1_head) else "SAME"
            print(f"[{label}] count={len(postings)} head={head} ({changed})")
        except JobRadarError as exc:
            print(f"[{label}] ERROR={exc}")


def _check_bulldogjob_schema(fetcher: HttpFetcher) -> None:
    print("\n=== BULLDOGJOB RAW SCHEMA ===")
    resp = fetcher.fetch(
        source="bulldogjob",
        url=BDJ_JUNIOR_LIST_URL,
        allowed_hosts=BDJ_ALLOWED_HOSTS,
    )
    nd = extract_next_data(resp.text)
    if not nd:
        print("BRAK __NEXT_DATA__")
        return
    pp = (nd.get("props") or {}).get("pageProps") or {}
    jobs = pp.get("jobs")
    print(f"totalCount={pp.get('totalCount')} jobs_type={type(jobs).__name__} len={len(jobs) if hasattr(jobs, '__len__') else 'N/A'}")
    sample_item = None
    if isinstance(jobs, list) and jobs:
        sample_item = jobs[0]
    elif isinstance(jobs, dict):
        print(f"jobs_dict_keys={list(jobs.keys())[:20]}")
        for k in ("jobs", "items", "edges", "nodes", "data", "results"):
            if isinstance(jobs.get(k), list) and jobs[k]:
                sample_item = jobs[k][0]
                break

    if sample_item is not None:
        print("JOB_0=" + json.dumps(_trunc(sample_item), ensure_ascii=False, indent=2))
        if isinstance(sample_item, dict) and "__ref" in sample_item:
            apollo = pp.get("__APOLLO_STATE__") or {}
            resolved = apollo.get(sample_item["__ref"])
            print("RESOLVED_JOB_0=" + json.dumps(_trunc(resolved), ensure_ascii=False, indent=2))
            sample_item = resolved or sample_item

    apollo = pp.get("__APOLLO_STATE__") or {}
    if isinstance(apollo, dict):
        print(f"APOLLO_KEYS_HEAD={list(apollo.keys())[:10]}")

    # Podgląd strony szczegółów jeśli wykryjemy link /companies/jobs/...
    import re
    matches = re.findall(r'"(/companies/jobs/[a-zA-Z0-9\-_]+)"', resp.text)
    detail_links = [m for m in dict.fromkeys(matches) if "/s/" not in m]
    print(f"DETAIL_LINKS_HEAD={detail_links[:3]}")
    if detail_links:
        d_url = urljoin(BDJ_BASE_URL, detail_links[0])
        d_resp = fetcher.fetch(source="bulldogjob", url=d_url, allowed_hosts=BDJ_ALLOWED_HOSTS, allow_error_status=True)
        ld = extract_json_ld_job_postings(d_resp.text)
        d_nd = extract_next_data(d_resp.text)
        d_pp_keys = list(((d_nd or {}).get("props") or {}).get("pageProps", {}).keys())[:20] if isinstance(d_nd, dict) else []
        print(f"DETAIL STATUS={d_resp.status_code} URL={d_url} JSON_LD={len(ld)} NEXT_PP_KEYS={d_pp_keys}")


def main() -> int:
    with HttpFetcher(
        user_agent=_read_ua(),
        timeout_seconds=15.0,
        delay_min_seconds=1.0,
        delay_max_seconds=2.0,
        max_retries=1,
    ) as fetcher:
        _check_jji(fetcher)
        _check_nfj_pagination(fetcher)
        _check_bulldogjob_schema(fetcher)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())