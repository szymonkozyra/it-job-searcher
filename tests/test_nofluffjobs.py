"""Testy jednostkowe scrapera No Fluff Jobs."""

import json
import unittest
from datetime import datetime, timezone

import httpx

from job_searcher.models import WorkMode
from job_searcher.scrapers import HttpFetcher, NoFluffJobsScraper


class NoFluffJobsScraperTest(unittest.TestCase):
    def test_parses_listing_and_fetches_details_only_when_selected(self) -> None:
        requested_urls: list[str] = []

        detail_html = """
        <html>
          <head>
            <script type="application/ld+json">
            {
              "@type": "JobPosting",
              "title": "Junior Python Developer",
              "description": "<p>Praca z <b>Python</b> i PostgreSQL.</p><p>2 dni w miesiacu w biurze.</p>",
              "skills": ["Python", "SQL"],
              "baseSalary": {
                "@type": "MonetaryAmount",
                "currency": "PLN",
                "value": {"@type": "QuantitativeValue", "minValue": 6000, "maxValue": 9000, "unitText": "MONTH"}
              }
            }
            </script>
            <script id="serverApp-state" type="application/json">
            {
              "/posting/junior-python-dev-acme-warsaw?region=pl": {
                "location": {"hybridDesc": "2 dni w miesiacu"},
                "requirements": {"musts": [{"value": "Git"}], "nices": [{"value": "Docker"}]}
              }
            }
            </script>
          </head>
        </html>
        """

        listing_payload = {
            "totalCount": 2,
            "totalPages": 1,
            "postings": [
                {
                    "id": "junior-python-dev-acme-Warsaw",
                    "name": "Acme Sp. z o.o.",
                    "title": "Junior Python Developer",
                    "url": "junior-python-dev-acme-warsaw",
                    "posted": 1795607615741,
                    "renewed": 1797427815676,
                    "seniority": ["Junior"],
                    "fullyRemote": False,
                    "location": {
                        "places": [{"city": "Warsaw", "country": {"code": "pl"}}],
                        "fullyRemote": False,
                        "hybridDesc": "2 dni w miesiacu",
                        "type": "hybrid",
                    },
                    "tiles": {"values": [{"value": "Python"}, {"value": "PostgreSQL"}]},
                    "salary": None,
                },
                {
                    "id": "skipped-offer-xyz",
                    "name": "Other Corp",
                    "title": "Junior PHP Developer",
                    "url": "skipped-offer-xyz",
                    "posted": 1795607615741,
                    "seniority": ["Junior"],
                    "fullyRemote": True,
                    "location": {"places": [], "fullyRemote": True, "type": "remote"},
                },
            ],
        }

        def handler(request: httpx.Request) -> httpx.Response:
            requested_urls.append(str(request.url))
            if request.method == "POST" and "/api/search/posting" in str(request.url):
                return httpx.Response(200, json=listing_payload)
            if request.url.path == "/pl/job/junior-python-dev-acme-warsaw":
                return httpx.Response(200, text=detail_html)
            return httpx.Response(404, text="not found")

        with HttpFetcher(
            user_agent="TestAgent/1.0",
            delay_min_seconds=0.0,
            delay_max_seconds=0.0,
            transport=httpx.MockTransport(handler),
        ) as fetcher:
            scraper = NoFluffJobsScraper(
                fetcher,
                should_fetch_details=lambda offer: "python" in offer.title.lower(),
            )
            offers = scraper.scrape()

        self.assertEqual(len(offers), 2)
        self.assertEqual(len(requested_urls), 2)

        py_offer = offers[0]
        self.assertEqual(py_offer.work_mode, WorkMode.HYBRID)
        self.assertEqual(py_offer.locations, ("Warsaw",))
        self.assertEqual(py_offer.salary_text, "6000-9000 PLN/MONTH")
        self.assertIn("Praca z Python i PostgreSQL.", py_offer.description)
        self.assertIn("Model hybrydowy: 2 dni w miesiacu", py_offer.description)
        self.assertEqual(py_offer.skills, ("Python", "PostgreSQL", "Git", "Docker", "SQL"))
        self.assertEqual(
            py_offer.published_at,
            datetime.fromtimestamp(1797427815.676, tz=timezone.utc),
        )

        php_offer = offers[1]
        self.assertEqual(php_offer.work_mode, WorkMode.REMOTE)
        self.assertEqual(php_offer.locations, ("Remote",))

    def test_stops_detail_fetches_on_waf_and_skips_404(self) -> None:
        detail_calls = 0
        postings = [
            {
                "id": f"offer-{i}",
                "name": "Acme",
                "title": f"Junior Dev {i}",
                "url": f"offer-{i}",
                "location": {"places": [{"city": "Lublin"}], "type": "onsite"},
            }
            for i in range(3)
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal detail_calls
            if request.method == "POST":
                return httpx.Response(200, content=json.dumps({"postings": postings}))
            detail_calls += 1
            if detail_calls == 1:
                return httpx.Response(404, text="gone")
            return httpx.Response(
                403,
                headers={"cf-mitigated": "challenge"},
                text="Just a moment...",
            )

        with HttpFetcher(
            user_agent="TestAgent/1.0",
            delay_min_seconds=0.0,
            delay_max_seconds=0.0,
            transport=httpx.MockTransport(handler),
        ) as fetcher:
            offers = NoFluffJobsScraper(fetcher).scrape()

        # offer-0 (404) zostaje pominiete; offer-1 wyzwala WAF -> brak pobierania offer-2.
        self.assertEqual(detail_calls, 2)
        self.assertEqual([o.external_id for o in offers], ["offer-1", "offer-2"])


if __name__ == "__main__":
    unittest.main()