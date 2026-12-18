"""Testy jednostkowe rozszerzonego prefiltra, parsera NFJ, migracji SQLite i backfillu."""

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from job_searcher.models import JobSource, RawOffer, WorkMode
from job_searcher.prefilter import OfferPrefilter
from job_searcher.repository import (
    CURRENT_DETAIL_VERSION,
    OfferRepository,
    OfferStatus,
    has_substantial_description,
    is_mid_only_without_description,
)
from job_searcher.scrapers.nofluffjobs import enrich_nfj_offer_from_detail


def _make_offer(
    ext_id: str = "o1",
    *,
    source: JobSource = JobSource.JUSTJOINIT,
    title: str = "Junior Backend Developer",
    company: str = "Acme",
    locations: tuple[str, ...] = ("Lublin",),
    work_mode: WorkMode = WorkMode.HYBRID,
    seniority: tuple[str, ...] = ("junior",),
    description: str = "",
) -> RawOffer:
    return RawOffer(
        source=source,
        external_id=ext_id,
        title=title,
        company=company,
        url=f"https://justjoin.it/job-offer/{ext_id}",  # type: ignore[arg-type]
        locations=locations,
        work_mode=work_mode,
        seniority=seniority,
        description=description,
        published_at=datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc),
    )


class Stage6PrefilterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.pf = OfferPrefilter(
            target_cities=("lublin", "radom"),
            include_remote=True,
            allow_warsaw_hybrid=True,
            max_offer_age_hours=72,
        )
        self.now = datetime(2026, 12, 18, 18, 0, tzinfo=timezone.utc)

    def test_rejects_real_3y_requirements_and_allows_entry_ranges(self) -> None:
        rejected_cases = [
            "Minimum 3 lata na stanowisku Architekta, Inżyniera lub Tech Leada.",
            "Minimum 3 years of experience with the ServiceNow platform.",
            "2-letnie doświadczenie komercyjne w Python.",
            "Min. 2-3 lata doświadczenia w Javie.",
        ]
        for desc in rejected_cases:
            decision = self.pf.evaluate(_make_offer(description=desc), now=self.now)
            self.assertFalse(decision.accepted, f"Powinno odrzucic: {desc}")
            self.assertEqual(decision.reason, "requires_over_1y_experience")

        allowed_cases = [
            "0-2 lata doświadczenia komercyjnego.",
            "1-2 years of experience in backend.",
            "Do 2 lat doświadczenia w IT.",
            "Start projektu w 2026 roku.",
            "Mile widziane 2 lata doświadczenia z Dockerem.",
        ]
        for desc in allowed_cases:
            decision = self.pf.evaluate(_make_offer(description=desc), now=self.now)
            self.assertTrue(decision.accepted, f"Powinno przepuscic: {desc}")

    def test_warsaw_hybrid_percentages_and_monthly_limits(self) -> None:
        for bad_desc in (
            "Model hybrydowy: 40% stacjonarnie, 60% zdalnie",
            "Wymagane 6 dni w biurze w miesiącu.",
            "Praca 2 dni w biurze w tygodniu.",
        ):
            offer = _make_offer(locations=("Warszawa",), work_mode=WorkMode.HYBRID, description=bad_desc)
            decision = self.pf.evaluate(offer, now=self.now)
            self.assertFalse(decision.accepted, f"Powinno odrzucic: {bad_desc}")
            self.assertEqual(decision.reason, "warsaw_hybrid_too_frequent")

        for ok_desc in (
            "Model hybrydowy: 2 dni w biurze w miesiącu.",
            "Model hybrydowy: 20% stacjonarnie, 80% zdalnie.",
        ):
            offer = _make_offer(locations=("Warszawa",), work_mode=WorkMode.HYBRID, description=ok_desc)
            decision = self.pf.evaluate(offer, now=self.now)
            self.assertTrue(decision.accepted, f"Powinno przepuscic: {ok_desc}")


class NfjEnrichmentTest(unittest.TestCase):
    def test_extracts_requirements_languages_tasks_and_hybrid_badge_before_similar(self) -> None:
        state_payload = {
            "/posting/test-offer": {
                "basics": {"seniority": ["Junior"]},
                "location": {"hybridDesc": ""},
                "requirements": {
                    "musts": [{"value": "Java"}],
                    "nices": [{"value": "Docker"}],
                    "description": "<ul><li>Minimum 3 lata na stanowisku Architekta.</li></ul>",
                    "languages": [{"type": "MUST", "code": "en", "level": "B1"}],
                },
                "specs": {"dailyTasks": ["Projektowanie API REST."]},
            }
        }
        ld_payload = {
            "@type": "JobPosting",
            "description": "<p>Opis firmy i benefity.</p>",
        }
        html = (
            "<html><body>"
            "<span>40% stacjonarnie, 60% zdalnie</span>"
            "<h2>Podobne oferty</h2>"
            "<span>10% stacjonarnie, 90% zdalnie</span>"
            f'<script type="application/ld+json">{json.dumps(ld_payload)}</script>'
            f'<script id="serverApp-state" type="application/json">{json.dumps(state_payload)}</script>'
            "</body></html>"
        )
        raw = _make_offer(
            "nfj-1",
            source=JobSource.NOFLUFFJOBS,
            locations=("Warszawa",),
            work_mode=WorkMode.UNKNOWN,
            seniority=(),
            description="",
        )
        enriched = enrich_nfj_offer_from_detail(raw, html)
        self.assertEqual(enriched.work_mode, WorkMode.HYBRID)
        self.assertEqual(enriched.seniority, ("Junior",))
        self.assertIn("Model hybrydowy: 40% stacjonarnie, 60% zdalnie", enriched.description)
        self.assertNotIn("10% stacjonarnie", enriched.description)
        self.assertIn("Minimum 3 lata na stanowisku Architekta.", enriched.description)
        self.assertIn("Wymagane jezyki: EN (B1, MUST)", enriched.description)
        self.assertIn("Projektowanie API REST.", enriched.description)
        self.assertIn("Java", enriched.skills)
        self.assertIn("Docker", enriched.skills)
        self.assertTrue(enriched.description.index("Wymagania:") < enriched.description.index("Opis firmy"))


class RepositoryBackfillMigrationTest(unittest.TestCase):
    def test_migrates_legacy_db_backfills_and_skips_empty_mid_in_eval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            # Tworzymy stary schemat bez detail_version i detail_attempts.
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                CREATE TABLE offers (
                    dedup_key TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    title TEXT NOT NULL,
                    company TEXT NOT NULL,
                    url TEXT NOT NULL,
                    locations_json TEXT NOT NULL,
                    work_mode TEXT NOT NULL,
                    seniority_json TEXT NOT NULL,
                    skills_json TEXT NOT NULL,
                    salary_text TEXT,
                    description TEXT NOT NULL DEFAULT '',
                    published_at TEXT,
                    fetched_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    prefilter_reason TEXT,
                    section TEXT,
                    score INTEGER,
                    justification TEXT,
                    missing_skills_json TEXT,
                    detected_experience_years REAL,
                    rejection_reason TEXT,
                    model_used TEXT,
                    evaluated_at TEXT,
                    reported_at TEXT
                )
                """
            )
            conn.close()

            with OfferRepository(db_path) as repo:
                jji_mid_empty = _make_offer(
                    "mid-empty",
                    title="ServiceNow Analyst",
                    seniority=("mid",),
                    description="",
                )
                jji_junior_empty = _make_offer(
                    "jr-empty",
                    title="Junior Python Dev",
                    seniority=("junior",),
                    description="",
                )
                nfj_legacy_partial = _make_offer(
                    "nfj-old",
                    source=JobSource.NOFLUFFJOBS,
                    title="Junior Developer",
                    seniority=("Junior",),
                    description="Opis firmy " * 30,
                )
                repo.save_offer(jji_mid_empty, OfferStatus.PENDING_EVALUATION)
                repo.save_offer(jji_junior_empty, OfferStatus.PENDING_EVALUATION)
                repo.save_offer(nfj_legacy_partial, OfferStatus.PENDING_EVALUATION)

                self.assertTrue(is_mid_only_without_description(jji_mid_empty))
                self.assertFalse(is_mid_only_without_description(jji_junior_empty))
                self.assertFalse(
                    has_substantial_description(
                        _make_offer("h1", description="Model hybrydowy: 2 dni w biurze")
                    )
                )

                eval_list = repo.list_pending_evaluation(10, skip_empty_mid=True)
                self.assertEqual(
                    {o.external_id for o in eval_list},
                    {"jr-empty", "nfj-old"},
                )

                backfill_list = repo.list_pending_for_backfill(
                    target_version=CURRENT_DETAIL_VERSION,
                    max_attempts=2,
                )
                self.assertEqual(
                    {o.external_id for o in backfill_list},
                    {"mid-empty", "jr-empty", "nfj-old"},
                )

                updated = jji_mid_empty.model_copy(
                    update={"description": "Minimum 3 years of experience with ServiceNow."}
                )
                repo.update_offer_after_backfill(
                    updated,
                    status=OfferStatus.PREFILTERED_OUT,
                    prefilter_reason="requires_over_1y_experience",
                    detail_version=CURRENT_DETAIL_VERSION,
                )
                repo.mark_backfill_attempt_failed(
                    jji_junior_empty.dedup_key,
                    mark_expired=True,
                )
                repo.mark_backfill_attempt_failed(nfj_legacy_partial.dedup_key)
                repo.mark_backfill_attempt_failed(nfj_legacy_partial.dedup_key)

                # Po 2 nieudanych probach oferta NFJ wypada z kolejki backfill.
                self.assertEqual(
                    repo.list_pending_for_backfill(
                        target_version=CURRENT_DETAIL_VERSION,
                        max_attempts=2,
                    ),
                    [],
                )


if __name__ == "__main__":
    unittest.main()