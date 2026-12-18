"""Testy jednostkowe scraperów Just Join IT, No Fluff Jobs (paginacja) i Bulldogjob."""

import json
import unittest
from datetime import datetime, timedelta, timezone

import httpx

from job_searcher.exceptions import ScraperError
from job_searcher.models import WorkMode
from job_searcher.scrapers import (
    BulldogjobScraper,
    HttpFetcher,
    JustJoinItScraper,
    NoFluffJobsScraper,
)


class JustJoinItScraperTest(unittest.TestCase):
    def test_parses_7digit_iso_salary_intern_and_stops_on_old_page(self) -> None:
        now = datetime.now(timezone.utc)
        fresh_iso = (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S.%f") + "3Z"
        old_iso = (now - timedelta(hours=90)).strftime("%Y-%m-%dT%H:%M:%S.%f") + "1Z"
        api_calls: list[str] = []

        page1 = {
            "meta": {"from": 0, "next": {"cursor": 2, "itemsCount": 2}},
            "data": [
                {
                    "guid": "guid-1",
                    "slug": "acme-junior-java-warszawa",
                    "title": "Junior Java Developer",
                    "workplaceType": "hybrid",
                    "experienceLevel": "junior",
                    "city": "Warszawa",
                    "locations": [{"city": "Warszawa"}, {"city": "Lublin"}],
                    "companyName": "Acme Sp. z o.o.",
                    "publishedAt": fresh_iso,
                    "isPromoted": False,
                    "hybridWorkSchedule": "2 dni w miesiącu w biurze",
                    "requiredSkills": [{"name": "Java"}, {"name": "Spring"}],
                    "niceToHaveSkills": [{"name": "Docker"}],
                    "employmentTypes": [
                        {
                            "from": 8000.0,
                            "to": 10000.0,
                            "currency": "PLN",
                            "currencySource": "original",
                            "type": "permanent",
                            "unit": "Month",
                            "gross": True,
                        },
                        {
                            "from": 2000.0,
                            "to": 2500.0,
                            "currency": "EUR",
                            "currencySource": "conversion",
                            "type": "permanent",
                            "unit": "Month",
                            "gross": True,
                        },
                    ],
                },
                {
                    "guid": "guid-promo",
                    "slug": "promo-old-offer",
                    "title": "Junior Python Dev",
                    "workplaceType": "remote",
                    "experienceLevel": "junior",
                    "city": "Kraków",
                    "companyName": "Beta",
                    "publishedAt": old_iso,
                    "isPromoted": True,
                },
            ],
        }
        page2 = {
            "meta": {"from": 2, "next": {"cursor": 4, "itemsCount": 2}},
            "data": [
                {
                    "guid": "guid-old",
                    "slug": "old-offer-page2",
                    "title": "Junior QA",
                    "workplaceType": "remote",
                    "experienceLevel": "junior",
                    "city": "Gdańsk",
                    "companyName": "Gamma",
                    "publishedAt": old_iso,
                    "isPromoted": False,
                }
            ],
        }
        intern_page = {
            "meta": {"from": 0, "next": None},
            "data": [
                {
                    "guid": "guid-intern",
                    "slug": "intern-cloud-lublin",
                    "title": "Cloud Intern",
                    "workplaceType": "remote",
                    "experienceLevel": "intern",
                    "city": "Lublin",
                    "companyName": "CloudCo",
                    "publishedAt": fresh_iso,
                    "isPromoted": False,
                }
            ],
        }
        detail_html = """
        <script type="application/ld+json">
        {
          "@type": "JobPosting",
          "description": "<p>Praca z <b>Java 21</b> i Spring Boot.</p>",
          "validThrough": "2099-01-01T00:00:00Z"
        }
        </script>
        """

        def handler(request: httpx.Request) -> httpx.Response:
            url_str = str(request.url)
            if "/api/candidate-api/offers" in url_str:
                api_calls.append(url_str)
                if "experienceLevels=intern" in url_str:
                    return httpx.Response(200, json=intern_page)
                if "from=0" in url_str:
                    return httpx.Response(200, json=page1)
                if "from=2" in url_str:
                    return httpx.Response(200, json=page2)
                return httpx.Response(200, json={"meta": {"next": None}, "data": []})
            if request.url.path == "/job-offer/acme-junior-java-warszawa":
                return httpx.Response(200, text=detail_html)
            return httpx.Response(404, text="missing")

        with HttpFetcher(
            user_agent="TestAgent/1.0",
            delay_min_seconds=0.0,
            delay_max_seconds=0.0,
            transport=httpx.MockTransport(handler),
        ) as fetcher:
            scraper = JustJoinItScraper(
                fetcher,
                target_cities=(),
                max_offer_age_hours=48,
                page_size=2,
                max_pages_per_query=5,
                should_fetch_details=lambda offer: offer.external_id == "guid-1",
            )
            offers = scraper.scrape()

        # 2 strony junior + 1 strona intern (1 < page_size=2 zatrzymało od razu).
        self.assertEqual(len(api_calls), 3)
        self.assertTrue(any("experienceLevels=intern" in u for u in api_calls))
        self.assertEqual(len(offers), 4)

        first = offers[0]
        self.assertEqual(first.work_mode, WorkMode.HYBRID)
        self.assertEqual(first.locations, ("Warszawa", "Lublin"))
        self.assertEqual(first.salary_text, "8000-10000 PLN [permanent, brutto]")
        self.assertEqual(first.skills, ("Java", "Spring", "Docker"))
        self.assertIn("Praca z Java 21 i Spring Boot.", first.description)
        self.assertIn("Harmonogram hybrydowy: 2 dni w miesiącu w biurze", first.description)
        self.assertIsNotNone(first.published_at)
        assert first.published_at is not None
        self.assertEqual(first.published_at.microsecond, int(fresh_iso[-8:-2]))


class NoFluffJobsPaginationTest(unittest.TestCase):
    def test_paginates_via_page_query_and_deduplicates(self) -> None:
        pages_requested: list[str] = []

        def make_item(offer_id: str) -> dict[str, object]:
            return {
                "id": offer_id,
                "name": "Acme",
                "title": f"Junior Dev {offer_id}",
                "url": offer_id,
                "location": {"places": [{"city": "Lublin"}], "type": "onsite"},
            }

        def handler(request: httpx.Request) -> httpx.Response:
            pages_requested.append(str(request.url))
            if "page=1" in str(request.url):
                return httpx.Response(
                    200,
                    json={
                        "exactMatchesPages": 2,
                        "totalPages": 5,
                        "postings": [make_item("a-1"), make_item("a-1")],
                    },
                )
            if "page=2" in str(request.url):
                return httpx.Response(
                    200,
                    json={
                        "exactMatchesPages": 2,
                        "totalPages": 5,
                        "postings": [make_item("a-1"), make_item("b-2")],
                    },
                )
            return httpx.Response(404, text="unexpected page")

        with HttpFetcher(
            user_agent="TestAgent/1.0",
            delay_min_seconds=0.0,
            delay_max_seconds=0.0,
            transport=httpx.MockTransport(handler),
        ) as fetcher:
            offers = NoFluffJobsScraper(
                fetcher,
                max_pages=6,
                should_fetch_details=lambda _: False,
            ).scrape()

        self.assertEqual(len(pages_requested), 2)
        self.assertIn("page=1", pages_requested[0])
        self.assertIn("page=2", pages_requested[1])
        self.assertEqual([o.external_id for o in offers], ["a-1", "b-2"])


class BulldogjobScraperTest(unittest.TestCase):
    def test_parses_real_schema_salary_visibility_and_jsonld_date(self) -> None:
        list_next_data = {
            "props": {
                "pageProps": {
                    "totalCount": 2,
                    "jobs": [
                        {
                            "__typename": "Job",
                            "id": "280935-digital-transformation-engineer-krakow-teamquest",
                            "position": "Digital Transformation Engineer",
                            "company": {"__typename": "Company", "name": "TeamQuest"},
                            "denominatedSalaryLong": {
                                "__typename": "Salary",
                                "money": "10 000 - 16 000",
                                "currency": "PLN",
                                "hidden": False,
                            },
                            "environment": {"remotePossible": False},
                            "city": "Krakow, Lublin",
                            "experienceLevel": "junior",
                            "hiddenBrackets": False,
                            "remote": False,
                            "showSalary": True,
                            "technologyTags": ["SQL", "Linux"],
                            "contractB2b": True,
                            "contractEmployment": True,
                            "contractOther": None,
                        },
                        {
                            "__typename": "Job",
                            "id": "270059-mlodszy-specjalista-soc-warszawa",
                            "position": "Młodszy Specjalista SOC",
                            "company": {"__typename": "Company", "name": "Grupa Polsat Plus"},
                            "denominatedSalaryLong": {
                                "__typename": "Salary",
                                "money": "7 000 - 9 000",
                                "currency": "PLN",
                                "hidden": False,
                            },
                            "environment": {"remotePossible": True},
                            "city": "Warszawa",
                            "experienceLevel": "junior",
                            "hiddenBrackets": False,
                            "remote": False,
                            "showSalary": False,
                            "technologyTags": ["SIEM"],
                            "contractEmployment": True,
                        },
                    ],
                    "__APOLLO_STATE__": {},
                }
            }
        }
        list_html = (
            '<script id="__NEXT_DATA__" type="application/json">'
            + json.dumps(list_next_data)
            + "</script>"
        )
        detail_html = (
            '<script type="application/ld+json">'
            '{"@type":"JobPosting","datePosted":"2026-12-18","description":"<p>Python i SQL.</p>"}'
            "</script>"
        )

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/companies/jobs/s/experienceLevel,junior":
                return httpx.Response(200, text=list_html)
            if request.url.path.startswith("/companies/jobs/"):
                return httpx.Response(200, text=detail_html)
            return httpx.Response(404, text="not found")

        with HttpFetcher(
            user_agent="TestAgent/1.0",
            delay_min_seconds=0.0,
            delay_max_seconds=0.0,
            transport=httpx.MockTransport(handler),
        ) as fetcher:
            offers = BulldogjobScraper(fetcher).scrape()

        self.assertEqual(len(offers), 2)

        first = offers[0]
        self.assertEqual(first.company, "TeamQuest")
        self.assertEqual(first.locations, ("Krakow", "Lublin"))
        self.assertEqual(first.work_mode, WorkMode.ONSITE)
        self.assertEqual(first.salary_text, "10 000 - 16 000 PLN [UoP, B2B]")
        self.assertEqual(first.skills, ("SQL", "Linux"))
        self.assertIn("Python i SQL.", first.description)
        self.assertEqual(first.published_at, datetime(2026, 12, 18, tzinfo=timezone.utc))

        second = offers[1]
        self.assertEqual(second.work_mode, WorkMode.HYBRID)
        self.assertIsNone(second.salary_text)

    def test_fails_loudly_when_jobs_schema_unrecognized(self) -> None:
        list_next_data = {
            "props": {"pageProps": {"jobs": [{"weirdKeyA": 1, "weirdKeyB": 2}]}}
        }
        list_html = (
            '<script id="__NEXT_DATA__" type="application/json">'
            + json.dumps(list_next_data)
            + "</script>"
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=list_html)

        with HttpFetcher(
            user_agent="TestAgent/1.0",
            delay_min_seconds=0.0,
            delay_max_seconds=0.0,
            transport=httpx.MockTransport(handler),
        ) as fetcher:
            with self.assertRaises(ScraperError) as ctx:
                BulldogjobScraper(fetcher).scrape()
        self.assertIn("weirdKeyA", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()