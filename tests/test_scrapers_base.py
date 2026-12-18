"""Testy jednostkowe warstwy bazowej scraperów (Etap 3A)."""

import logging
import unittest

import httpx

from job_searcher.exceptions import RateLimitError, ScraperError
from job_searcher.models import JobSource, RawOffer
from job_searcher.scrapers import (
    BaseScraper,
    HttpFetcher,
    detect_waf_challenge,
    extract_json_ld_job_postings,
    extract_next_data,
    run_scrapers,
    strip_html_to_text,
)


class _FakeScraper(BaseScraper):
    def __init__(self, source: JobSource, error: Exception | None = None) -> None:
        self._source = source
        self._error = error

    @property
    def source(self) -> JobSource:
        return self._source

    def scrape(self) -> list[RawOffer]:
        if self._error is not None:
            raise self._error
        return [
            RawOffer(
                source=self._source,
                external_id="1",
                title="Junior Python Developer",
                company="Acme",
                url="https://justjoin.it/job-offer/acme-1",
            )
        ]


class HtmlAndJsonHelpersTest(unittest.TestCase):
    def test_strip_html_preserves_paragraphs_and_inline_clauses(self) -> None:
        html = (
            "<div><script>alert(1)</script>"
            "<p>Wymagane <b>2 lata</b> doświadczenia.</p>"
            "<p>Brak zmian nocnych.<br/>Praca hybrydowa.</p></div>"
        )
        text = strip_html_to_text(html)
        self.assertNotIn("alert", text)
        lines = [line for line in text.splitlines() if line.strip()]
        self.assertEqual(
            lines,
            [
                "Wymagane 2 lata doświadczenia.",
                "Brak zmian nocnych.",
                "Praca hybrydowa.",
            ],
        )

    def test_extract_next_data(self) -> None:
        html = '<html><body><script id="__NEXT_DATA__" type="application/json">{"props":{"a":1}}</script></body></html>'
        self.assertEqual(extract_next_data(html), {"props": {"a": 1}})
        self.assertIsNone(extract_next_data("<html></html>"))

    def test_extract_json_ld_job_postings_handles_graph_and_broken_json(self) -> None:
        html = """
        <script type="application/ld+json">{broken json</script>
        <script type="application/ld+json">
          {"@graph": [
            {"@type": "Organization", "name": "Acme"},
            {"@type": ["JobPosting", "Thing"], "title": "Junior Java Dev"}
          ]}
        </script>
        """
        postings = extract_json_ld_job_postings(html)
        self.assertEqual(len(postings), 1)
        self.assertEqual(postings[0]["title"], "Junior Java Dev")

    def test_detect_waf_does_not_flag_normal_content_mentioning_cloudflare(self) -> None:
        normal_body = "<p>Doświadczenie z Cloudflare i CAPTCHA będzie atutem.</p>"
        self.assertIsNone(detect_waf_challenge(200, {"content-type": "text/html"}, normal_body))
        self.assertEqual(
            detect_waf_challenge(403, {"cf-mitigated": "challenge"}, "blocked"),
            "cloudflare_mitigated",
        )
        self.assertEqual(
            detect_waf_challenge(403, {"content-type": "text/html"}, "<title>Just a moment...</title>"),
            "cloudflare_js_challenge",
        )


class HttpFetcherTest(unittest.TestCase):
    def test_retries_on_503_and_succeeds(self) -> None:
        attempts = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return httpx.Response(503, text="busy")
            return httpx.Response(200, json={"ok": True})

        with HttpFetcher(
            user_agent="TestAgent/1.0",
            delay_min_seconds=0.0,
            delay_max_seconds=0.0,
            max_retries=2,
            transport=httpx.MockTransport(handler),
        ) as fetcher:
            data = fetcher.fetch_json(
                source="justjoinit",
                url="https://justjoin.it/api/test",
                allowed_hosts=("justjoin.it",),
            )
        self.assertEqual(data, {"ok": True})
        self.assertEqual(attempts, 2)

    def test_waf_403_fails_fast_without_retry(self) -> None:
        attempts = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            return httpx.Response(
                403,
                headers={"cf-mitigated": "challenge"},
                text="Just a moment...",
            )

        with HttpFetcher(
            user_agent="TestAgent/1.0",
            delay_min_seconds=0.0,
            delay_max_seconds=0.0,
            max_retries=3,
            transport=httpx.MockTransport(handler),
        ) as fetcher:
            with self.assertRaises(RateLimitError):
                fetcher.fetch(
                    source="theprotocol",
                    url="https://theprotocol.it/test",
                    allowed_hosts=("theprotocol.it",),
                )
        self.assertEqual(attempts, 1)

    def test_rejects_disallowed_redirect_and_oversized_body(self) -> None:
        def redirect_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"Location": "https://evil.example/payload"})

        with HttpFetcher(
            user_agent="TestAgent/1.0",
            delay_min_seconds=0.0,
            delay_max_seconds=0.0,
            transport=httpx.MockTransport(redirect_handler),
        ) as fetcher:
            with self.assertRaises(ScraperError):
                fetcher.fetch(
                    source="justjoinit",
                    url="https://justjoin.it/start",
                    allowed_hosts=("justjoin.it",),
                )

        def large_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="x" * 200)

        with HttpFetcher(
            user_agent="TestAgent/1.0",
            delay_min_seconds=0.0,
            delay_max_seconds=0.0,
            max_response_bytes=100,
            transport=httpx.MockTransport(large_handler),
        ) as fetcher:
            with self.assertRaises(ScraperError):
                fetcher.fetch(
                    source="justjoinit",
                    url="https://justjoin.it/big",
                    allowed_hosts=("justjoin.it",),
                )


class RunScrapersTest(unittest.TestCase):
    def test_isolates_failing_scraper(self) -> None:
        logger = logging.getLogger("job_searcher.test")
        logger.addHandler(logging.NullHandler())
        scrapers = [
            _FakeScraper(JobSource.JUSTJOINIT, error=ScraperError("justjoinit", "boom")),
            _FakeScraper(JobSource.NOFLUFFJOBS),
            _FakeScraper(JobSource.THEPROTOCOL, error=RuntimeError("unexpected")),
        ]
        results = run_scrapers(scrapers, logger)
        self.assertEqual(len(results), 3)
        self.assertFalse(results[0].ok)
        self.assertTrue(results[1].ok)
        self.assertEqual(len(results[1].offers), 1)
        self.assertFalse(results[2].ok)


if __name__ == "__main__":
    unittest.main()