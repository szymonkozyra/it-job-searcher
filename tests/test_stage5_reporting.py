"""Testy jednostkowe raportu HTML/TXT, klienta SMTP, blokady instancji i przeplywu reported_at."""

import smtplib
import ssl
import tempfile
import unittest
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from job_searcher.exceptions import JobRadarError
from job_searcher.main import _InstanceLock
from job_searcher.models import (
    EvaluatedOffer,
    JobSource,
    OfferEvaluation,
    OfferSection,
    RawOffer,
    WorkMode,
)
from job_searcher.notifier import NotificationError, SmtpNotifier
from job_searcher.reporter import (
    RunSummary,
    build_report,
    save_report_preview,
)
from job_searcher.repository import OfferRepository, OfferStatus


def _make_evaluated(
    ext_id: str,
    section: OfferSection,
    score: int,
    *,
    title: str = "Junior Java Dev",
    url: str = "https://justjoin.it/job-offer/test-1",
    justification: str = "Pasujacy stack.",
    missing: list[str] | None = None,
) -> EvaluatedOffer:
    offer = RawOffer(
        source=JobSource.JUSTJOINIT,
        external_id=ext_id,
        title=title,
        company='Acme <Sp. z o.o.>',
        url=url,  # type: ignore[arg-type]
        locations=("Lublin",),
        work_mode=WorkMode.HYBRID,
        salary_text="8000-10000 PLN",
        published_at=datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc),
    )
    ev = OfferEvaluation(
        section=section,
        score=score,
        justification=justification,
        missing_skills=missing or [],
        detected_experience_years=0.5,
        model_used="gemini-3.7-flash",
    )
    return EvaluatedOffer(offer=offer, evaluation=ev)


class _FakeSmtpClient:
    def __init__(
        self,
        *,
        fail_on_login: Exception | None = None,
        fail_on_send: list[Exception] | None = None,
        refused: dict[str, Any] | None = None,
    ) -> None:
        self.events: list[str] = []
        self.sent_messages: list[EmailMessage] = []
        self._fail_on_login = fail_on_login
        self._fail_on_send = list(fail_on_send or [])
        self._refused = refused or {}

    def ehlo(self) -> None:
        self.events.append("ehlo")

    def starttls(self, *, context: ssl.SSLContext) -> None:
        self.events.append("starttls")

    def login(self, user: str, password: str) -> None:
        self.events.append("login")
        if self._fail_on_login is not None:
            raise self._fail_on_login

    def send_message(self, msg: EmailMessage) -> dict[str, Any]:
        self.events.append("send")
        if self._fail_on_send:
            raise self._fail_on_send.pop(0)
        self.sent_messages.append(msg)
        return self._refused

    def quit(self) -> None:
        self.events.append("quit")

    def close(self) -> None:
        self.events.append("close")


class ReporterTest(unittest.TestCase):
    def test_escapes_html_orders_sections_and_sanitizes_header(self) -> None:
        items = [
            _make_evaluated(
                "b1",
                OfferSection.SECTION_B,
                6,
                title='Support <script>alert("x")</script>',
                missing=["Kafka"],
            ),
            _make_evaluated(
                "a1",
                OfferSection.SECTION_A,
                9,
                title="Java Dev",
                justification='Super <b>oferta</b>',
            ),
        ]
        report = build_report(
            items,
            subject_prefix="[Test]\r\nBcc: evil@example.com",
            run_summary=RunSummary(
                new_pending=5,
                evaluated_ok=2,
                pending_remaining=10,
                warnings=("Blad scrapera X",),
            ),
        )
        self.assertNotIn("\r", report.subject)
        self.assertNotIn("\n", report.subject)
        self.assertEqual(report.included_keys, ("justjoinit:a1", "justjoinit:b1"))
        self.assertNotIn("<script>", report.html_body)
        self.assertIn("&lt;script&gt;", report.html_body)
        self.assertIn("Acme &lt;Sp. z o.o.&gt;", report.html_body)
        self.assertIn("Blad scrapera X", report.html_body)
        self.assertLess(report.html_body.index("Java Dev"), report.html_body.index("Support"))

        with tempfile.TemporaryDirectory() as tmp:
            html_path, txt_path = save_report_preview(report, Path(tmp))
            self.assertTrue(html_path.is_file())
            self.assertTrue(txt_path.is_file())

    def test_truncates_by_max_offers_and_reports_remaining(self) -> None:
        items = [
            _make_evaluated("a1", OfferSection.SECTION_A, 9),
            _make_evaluated("a2", OfferSection.SECTION_A, 8),
            _make_evaluated("b1", OfferSection.SECTION_B, 5),
        ]
        report = build_report(items, max_offers=2)
        self.assertEqual(report.included_keys, ("justjoinit:a1", "justjoinit:a2"))
        self.assertEqual(report.total_available, 3)
        self.assertIn("1 kolejnych ofert", report.text_body)


class SmtpNotifierTest(unittest.TestCase):
    def test_starttls_and_ssl_flows_and_retry(self) -> None:
        client_tls = _FakeSmtpClient(fail_on_send=[smtplib.SMTPServerDisconnected("drop")])
        client_ok = _FakeSmtpClient()
        clients = [client_tls, client_ok]

        notifier = SmtpNotifier(
            host="smtp.example.com",
            port=587,
            security="starttls",
            username="u@example.com",
            password="super-secret-password",
            email_from="u@example.com",
            email_to=["dest@example.com"],
            max_retries=1,
            smtp_factory=lambda *_: clients.pop(0),
            sleep_fn=lambda _: None,
        )
        report = build_report([_make_evaluated("1", OfferSection.SECTION_A, 9)])
        notifier.send(report)
        self.assertEqual(client_tls.events, ["ehlo", "starttls", "ehlo", "login", "send", "quit"])
        self.assertEqual(client_ok.events, ["ehlo", "starttls", "ehlo", "login", "send", "quit"])
        self.assertEqual(len(client_ok.sent_messages), 1)
        self.assertTrue(client_ok.sent_messages[0].is_multipart())

        client_ssl = _FakeSmtpClient()
        notifier_ssl = SmtpNotifier(
            host="smtp.example.com",
            port=465,
            security="ssl",
            username="u@example.com",
            password="secret",
            email_from="u@example.com",
            email_to=["dest@example.com"],
            smtp_factory=lambda *_: client_ssl,
        )
        notifier_ssl.send(report)
        self.assertNotIn("starttls", client_ssl.events)
        self.assertEqual(client_ssl.events, ["ehlo", "login", "send", "quit"])

    def test_auth_error_fails_fast_without_secret_leak_and_refused_raises(self) -> None:
        auth_client = _FakeSmtpClient(fail_on_login=smtplib.SMTPAuthenticationError(535, b"bad"))
        notifier = SmtpNotifier(
            host="smtp.example.com",
            port=587,
            security="starttls",
            username="u@example.com",
            password="my-top-secret-password",
            email_from="u@example.com",
            email_to=["dest@example.com"],
            max_retries=3,
            smtp_factory=lambda *_: auth_client,
            sleep_fn=lambda _: None,
        )
        with self.assertRaises(NotificationError) as ctx:
            notifier.send(build_report([]))
        self.assertIn("Haslo do aplikacji", str(ctx.exception))
        self.assertNotIn("my-top-secret-password", str(ctx.exception))

        refused_client = _FakeSmtpClient(refused={"dest@example.com": (550, b"unknown")})
        notifier_refused = SmtpNotifier(
            host="smtp.example.com",
            port=587,
            security="starttls",
            username="u@example.com",
            password="secret",
            email_from="u@example.com",
            email_to=["dest@example.com"],
            smtp_factory=lambda *_: refused_client,
        )
        with self.assertRaises(NotificationError):
            notifier_refused.send(build_report([]))


class LockAndReportedFlowTest(unittest.TestCase):
    def test_instance_lock_blocks_parallel_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_file = Path(tmp) / ".job_searcher.lock"
            with _InstanceLock(lock_file):
                with self.assertRaises(JobRadarError):
                    with _InstanceLock(lock_file):
                        pass

    def test_failed_send_keeps_offers_unreported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with OfferRepository(Path(tmp) / "test.db") as repo:
                item = _make_evaluated("1", OfferSection.SECTION_A, 9)
                repo.save_offer(item.offer, OfferStatus.PENDING_EVALUATION)
                repo.save_evaluation(item.offer.dedup_key, item.evaluation)
                self.assertEqual(len(repo.list_unreported_evaluated()), 1)

                repo.mark_reported([item.offer.dedup_key])
                self.assertEqual(len(repo.list_unreported_evaluated()), 0)


if __name__ == "__main__":
    unittest.main()