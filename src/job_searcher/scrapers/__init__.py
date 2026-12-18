"""Warstwa pobierania i parsowania ofert z portali IT."""

from job_searcher.scrapers.base import (
    BaseScraper,
    HttpFetcher,
    HttpResponse,
    detect_waf_challenge,
    extract_json_ld_job_postings,
    extract_next_data,
    extract_script_json_by_id,
    run_scrapers,
    strip_html_to_text,
)
from job_searcher.scrapers.bulldogjob import BulldogjobScraper
from job_searcher.scrapers.justjoinit import JustJoinItScraper
from job_searcher.scrapers.nofluffjobs import NoFluffJobsScraper

__all__ = [
    "BaseScraper",
    "BulldogjobScraper",
    "HttpFetcher",
    "HttpResponse",
    "JustJoinItScraper",
    "NoFluffJobsScraper",
    "detect_waf_challenge",
    "extract_json_ld_job_postings",
    "extract_next_data",
    "extract_script_json_by_id",
    "run_scrapers",
    "strip_html_to_text",
]