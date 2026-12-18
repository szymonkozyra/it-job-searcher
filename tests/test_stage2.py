"""Testy jednostkowe Etapu 2 (normalizacja, SQLite, wykluczenia, pre-filtr)."""

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from job_searcher.exclusions import import_exclusions_file
from job_searcher.models import (
    JobSource,
    OfferEvaluation,
    OfferSection,
    RawOffer,
    WorkMode,
)
from job_searcher.prefilter import OfferPrefilter
from job_searcher.repository import OfferRepository, OfferStatus
from job_searcher.text_utils import canonicalize_url, extract_location_tokens, normalize_company


def _make_offer(**overrides: object) -> RawOffer:
    base: dict[str, object] = {
        "source": JobSource.JUSTJOINIT,
        "external_id": "offer-1",
        "title": "Junior Java Developer",
        "company": "Acme Polska Sp. z o.o.",
        "url": "https://justjoin.it/job-offer/acme-junior-java?utm_source=test",
        "locations": ("Lublin",),
        "work_mode": WorkMode.HYBRID,
        "seniority": ("junior",),
        "skills": ("Java", "Spring Boot"),
        "description": "Praca z Java 21, Spring Boot i SQL.",
        "published_at": datetime.now(timezone.utc) - timedelta(hours=4),
    }
    base.update(overrides)
    return RawOffer(**base)  # type: ignore[arg-type]


class TextUtilsTest(unittest.TestCase):
    def test_normalize_company_strips_legal_and_country(self) -> None:
        self.assertEqual(normalize_company("Sii Polska Sp. z o.o."), "sii")
        self.assertEqual(normalize_company("Capgemini Polska S.A."), "capgemini")
        self.assertEqual(normalize_company("Łódzki Tech Sp. k."), "lodzki tech")
        self.assertEqual(
            normalize_company("Elektromontaż-Lublin Sp. z.o.o."),
            "elektromontaz lublin",
        )

    def test_location_tokens(self) -> None:
        self.assertEqual(
            extract_location_tokens(["Lublin (hybrydowo)", "Zdalnie (Polska)"]),
            ("lublin", "remote"),
        )
        self.assertEqual(extract_location_tokens(["Warszawa, Polska"]), ("warszawa",))
        self.assertEqual(extract_location_tokens(["Radomsko"]), ("radomsko",))
        self.assertEqual(extract_location_tokens(["Zdalnie Polska"]), ("remote",))
        self.assertEqual(extract_location_tokens(["Cała Polska"]), ("remote",))
        self.assertEqual(extract_location_tokens(["100% zdalnie (cała Polska)"]), ("remote",))
        self.assertEqual(extract_location_tokens(["Lublin (Polska)"]), ("lublin",))
        self.assertEqual(extract_location_tokens(["Warszawa (zdalnie)"]), ("warszawa", "remote"))
        self.assertEqual(extract_location_tokens(["Płock"]), ("plock",))

    def test_canonicalize_url_drops_tracking(self) -> None:
        self.assertEqual(
            canonicalize_url("https://www.justjoin.it/job-offer/abc/?utm_source=x#top"),
            "https://justjoin.it/job-offer/abc",
        )


class PrefilterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.prefilter = OfferPrefilter(
            target_cities=("lublin", "radom"),
            include_remote=True,
            allow_warsaw_hybrid=True,
            max_offer_age_hours=48,
        )

    def test_accepts_target_city_and_remote(self) -> None:
        self.assertTrue(self.prefilter.evaluate(_make_offer(locations=("Lublin",))).accepted)
        self.assertTrue(self.prefilter.evaluate(_make_offer(locations=("Radom",))).accepted)
        self.assertTrue(
            self.prefilter.evaluate(
                _make_offer(locations=("Gdańsk",), work_mode=WorkMode.REMOTE)
            ).accepted
        )

    def test_warsaw_hybrid_vs_onsite_and_weekly_days(self) -> None:
        ok = self.prefilter.evaluate(
            _make_offer(
                locations=("Warszawa",),
                work_mode=WorkMode.HYBRID,
                description="Praca hybrydowa, 2 dni w miesiącu w biurze.",
            )
        )
        self.assertTrue(ok.accepted)
        self.assertIn("warsaw_hybrid_verify_office_days", ok.notes)

        onsite = self.prefilter.evaluate(
            _make_offer(locations=("Warszawa",), work_mode=WorkMode.ONSITE)
        )
        self.assertFalse(onsite.accepted)
        self.assertEqual(onsite.reason, "warsaw_not_hybrid")

        weekly = self.prefilter.evaluate(
            _make_offer(
                locations=("Warszawa",),
                work_mode=WorkMode.HYBRID,
                description="Wymagamy 3 dni w tygodniu w biurze.",
            )
        )
        self.assertFalse(weekly.accepted)
        self.assertEqual(weekly.reason, "warsaw_hybrid_too_frequent")

    def test_rejects_radomsko_and_lubliniec(self) -> None:
        self.assertFalse(self.prefilter.evaluate(_make_offer(locations=("Radomsko",))).accepted)
        self.assertFalse(self.prefilter.evaluate(_make_offer(locations=("Lubliniec",))).accepted)

    def test_rejects_shift_work_but_allows_negation(self) -> None:
        shift = self.prefilter.evaluate(
            _make_offer(description="Praca zmianowa oraz zmiany nocne.")
        )
        self.assertFalse(shift.accepted)
        self.assertEqual(shift.reason, "shift_work_24_7_or_night")

        negated = self.prefilter.evaluate(
            _make_offer(description="Brak zmian nocnych. Platforma działa 24/7.")
        )
        self.assertTrue(negated.accepted)

    def test_experience_rules(self) -> None:
        reject_2y = self.prefilter.evaluate(
            _make_offer(description="Wymagane min. 2 lata doświadczenia komercyjnego.")
        )
        self.assertFalse(reject_2y.accepted)
        self.assertEqual(reject_2y.reason, "requires_over_1y_experience")

        allow_range = self.prefilter.evaluate(
            _make_offer(description="0-2 lata doświadczenia w Javie.")
        )
        self.assertTrue(allow_range.accepted)

        allow_flexible = self.prefilter.evaluate(
            _make_offer(description="2 lata doświadczenia w Pythonie (mile widziane).")
        )
        self.assertTrue(allow_flexible.accepted)

    def test_rejects_senior_unpaid_sales_old(self) -> None:
        # Neutralny tytul + tag senior -> odrzucenie.
        self.assertFalse(
            self.prefilter.evaluate(
                _make_offer(title="Java Developer", seniority=("senior",))
            ).accepted
        )
        # Tytul Junior ma pierwszenstwo nad pojedynczym podejrzanym tagiem senior.
        self.assertTrue(
            self.prefilter.evaluate(
                _make_offer(title="Junior Java Developer", seniority=("senior",))
            ).accepted
        )
        self.assertFalse(
            self.prefilter.evaluate(_make_offer(title="Senior Java Developer")).accepted
        )
        self.assertFalse(
            self.prefilter.evaluate(_make_offer(description="Bezpłatne praktyki 3 miesiące.")).accepted
        )
        self.assertFalse(
            self.prefilter.evaluate(_make_offer(title="Konsultant Call Center")).accepted
        )
        old = datetime.now(timezone.utc) - timedelta(hours=72)
        self.assertFalse(self.prefilter.evaluate(_make_offer(published_at=old)).accepted)


class RepositoryAndExclusionsTest(unittest.TestCase):
    def test_dedup_exclusions_and_evaluation_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "test.db"
            excl_txt = tmp_path / "excluded.txt"
            excl_csv = tmp_path / "excluded.csv"

            excl_txt.write_text(
                "\n".join(
                    [
                        "# komentarz",
                        "[Acme Polska + Junior C++ Developer + Lublin / Zdalnie]",
                        "Acme | Junior C++ Developer | Gdańsk",
                        "https://justjoin.it/job-offer/blocked-url?utm_source=abc",
                        "niepoprawna linia bez separatora",
                    ]
                ),
                encoding="utf-8",
            )
            excl_csv.write_text(
                "company;title;location;url\nSii Polska;Java Intern;Remote;\n",
                encoding="utf-8-sig",
            )

            with OfferRepository(db_path) as repo:
                s1 = import_exclusions_file(repo, excl_txt)
                self.assertEqual(s1.total_entries, 4)
                self.assertEqual(s1.inserted, 2)
                self.assertEqual(s1.skipped_duplicates, 1)
                self.assertEqual(s1.invalid_entries, 1)

                # Ponowny import musi być idempotentny.
                s1_again = import_exclusions_file(repo, excl_txt)
                self.assertEqual(s1_again.inserted, 0)
                self.assertEqual(s1_again.skipped_duplicates, 3)

                s2 = import_exclusions_file(repo, excl_csv)
                self.assertEqual(s2.inserted, 1)

                # Inne miasto (Kraków zamiast Lublin/Gdańsk) nadal ma zostać wykluczone.
                cpp_offer = _make_offer(
                    external_id="cpp-1",
                    company="Acme Sp. z o.o.",
                    title="Junior C++ Developer",
                    locations=("Kraków",),
                    work_mode=WorkMode.ONSITE,
                )
                self.assertIsNotNone(repo.is_manually_excluded(cpp_offer))

                url_offer = _make_offer(
                    external_id="url-1",
                    url="https://www.justjoin.it/job-offer/blocked-url/",
                )
                self.assertIsNotNone(repo.is_manually_excluded(url_offer))

                sii_offer = _make_offer(
                    external_id="sii-1",
                    company="Sii",
                    title="Java Intern",
                    locations=("Wrocław",),
                    work_mode=WorkMode.ONSITE,
                )
                self.assertIsNotNone(repo.is_manually_excluded(sii_offer))

                # Deduplikacja między portalami bez lokalizacji (Lublin vs Wrocław).
                jji_offer = _make_offer(
                    source=JobSource.JUSTJOINIT,
                    external_id="jji-100",
                    locations=("Lublin",),
                )
                nfj_dup = _make_offer(
                    source=JobSource.NOFLUFFJOBS,
                    external_id="nfj-200",
                    company="Acme",
                    title="Junior Java Developer",
                    locations=("Wrocław",),
                )
                self.assertTrue(repo.save_offer(jji_offer, OfferStatus.PENDING_EVALUATION))
                self.assertFalse(repo.save_offer(jji_offer, OfferStatus.PENDING_EVALUATION))
                self.assertEqual(repo.find_cross_source_duplicate(nfj_dup, 30), jji_offer.dedup_key)

                evaluation = OfferEvaluation(
                    section=OfferSection.SECTION_A,
                    score=9,
                    justification="Dobre dopasowanie do stacku Java/Spring.",
                    missing_skills=["Kubernetes"],
                    detected_experience_years=0.0,
                    model_used="gemini-3.8-flash",
                )
                repo.save_evaluation(jji_offer.dedup_key, evaluation)

                unreported = repo.list_unreported_evaluated()
                self.assertEqual(len(unreported), 1)
                self.assertEqual(repo.mark_reported([jji_offer.dedup_key]), 1)
                self.assertEqual(len(repo.list_unreported_evaluated()), 0)


if __name__ == "__main__":
    unittest.main()