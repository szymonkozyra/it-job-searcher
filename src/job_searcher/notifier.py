"""Wysylka raportow e-mail przez SMTP (STARTTLS / SSL) z retry i walidacja TLS."""

import logging
import smtplib
import ssl
import time
from collections.abc import Callable, Mapping, Sequence
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Any, Literal, Protocol

from job_searcher.exceptions import JobRadarError
from job_searcher.reporter import RenderedReport

logger = logging.getLogger("job_searcher.notifier")


class NotificationError(JobRadarError):
    """Blad wysylki e-mail SMTP."""


class _SmtpClientProtocol(Protocol):
    def ehlo(self) -> Any: ...
    def starttls(self, *, context: ssl.SSLContext) -> Any: ...
    def login(self, user: str, password: str) -> Any: ...
    def send_message(self, msg: EmailMessage) -> Mapping[str, Any]: ...
    def quit(self) -> Any: ...
    def close(self) -> Any: ...


SmtpFactory = Callable[[str, int, Literal["starttls", "ssl"], float, ssl.SSLContext], _SmtpClientProtocol]


def _default_smtp_factory(
    host: str,
    port: int,
    security: Literal["starttls", "ssl"],
    timeout: float,
    context: ssl.SSLContext,
) -> _SmtpClientProtocol:
    if security == "ssl":
        return smtplib.SMTP_SSL(host=host, port=port, timeout=timeout, context=context)
    return smtplib.SMTP(host=host, port=port, timeout=timeout)


def _clean_header(value: str) -> str:
    return value.replace("\r", " ").replace("\n", " ").strip()


def _extract_domain(email_addr: str) -> str | None:
    if "@" not in email_addr:
        return None
    domain = email_addr.rsplit("@", 1)[1].strip()
    return domain or None


def _is_retryable_smtp_error(exc: Exception) -> bool:
    if isinstance(
        exc,
        (
            smtplib.SMTPServerDisconnected,
            smtplib.SMTPConnectError,
            smtplib.SMTPHeloError,
            TimeoutError,
            OSError,
        ),
    ):
        return True
    if isinstance(exc, smtplib.SMTPResponseException):
        return 400 <= exc.smtp_code < 500
    return False


class SmtpNotifier:
    """Bezpieczny klient SMTP z obsluga STARTTLS/SSL oraz ponowieniami."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        security: Literal["starttls", "ssl"],
        username: str,
        password: str,
        email_from: str,
        email_to: Sequence[str],
        timeout_seconds: float = 20.0,
        max_retries: int = 2,
        smtp_factory: SmtpFactory | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        cleaned_to = tuple(_clean_header(addr) for addr in email_to if _clean_header(addr))
        if not cleaned_to:
            raise NotificationError("Lista odbiorcow EMAIL_TO jest pusta.")
        self._host = host.strip()
        self._port = port
        self._security = security
        self._username = username.strip()
        self._password = password
        self._email_from = _clean_header(email_from)
        self._email_to = cleaned_to
        self._timeout = timeout_seconds
        self._max_retries = max(0, max_retries)
        self._smtp_factory: SmtpFactory = smtp_factory or _default_smtp_factory
        self._sleep = sleep_fn

    def _build_message(self, report: RenderedReport) -> EmailMessage:
        msg = EmailMessage()
        msg["Subject"] = _clean_header(report.subject)
        msg["From"] = self._email_from
        msg["To"] = ", ".join(self._email_to)
        msg["Date"] = formatdate(localtime=False)
        msg["Message-ID"] = make_msgid(domain=_extract_domain(self._email_from))
        msg.set_content(report.text_body, subtype="plain", charset="utf-8")
        msg.add_alternative(report.html_body, subtype="html", charset="utf-8")
        return msg

    def _deliver_once(self, msg: EmailMessage) -> None:
        tls_context = ssl.create_default_context()
        client: _SmtpClientProtocol | None = None
        try:
            client = self._smtp_factory(
                self._host,
                self._port,
                self._security,
                self._timeout,
                tls_context,
            )
            client.ehlo()
            if self._security == "starttls":
                client.starttls(context=tls_context)
                client.ehlo()
            client.login(self._username, self._password)
            refused = client.send_message(msg)
            if refused:
                refused_addrs = sorted(str(addr) for addr in refused.keys())
                if len(refused) >= len(self._email_to):
                    raise NotificationError(
                        f"Serwer SMTP odrzucil wszystkich odbiorcow: {', '.join(refused_addrs)}"
                    )
                logger.error(
                    "Czesciowa odmowa odbiorcow SMTP (pozostali otrzymali raport): %s",
                    ", ".join(refused_addrs),
                )
        finally:
            if client is not None:
                try:
                    client.quit()
                except Exception:
                    try:
                        client.close()
                    except Exception:
                        pass

    def send(self, report: RenderedReport) -> None:
        """Wysyla wyrenderowany raport. Przy bledzie zglasza NotificationError."""
        msg = self._build_message(report)
        for attempt in range(self._max_retries + 1):
            try:
                self._deliver_once(msg)
                logger.info(
                    "Wyslano e-mail '%s' do %d odbiorcow (%s:%d, %s).",
                    report.subject,
                    len(self._email_to),
                    self._host,
                    self._port,
                    self._security,
                )
                return
            except smtplib.SMTPAuthenticationError as exc:
                raise NotificationError(
                    "Blad uwierzytelniania SMTP (sprawdz SMTP_USERNAME i SMTP_PASSWORD; "
                    "dla Gmaila z 2FA wymagane jest 16-znakowe Haslo do aplikacji)."
                ) from exc
            except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused) as exc:
                raise NotificationError(f"Serwer SMTP odrzucil nadawce/odbiorcow: {exc}") from exc
            except NotificationError:
                raise
            except Exception as exc:
                if not _is_retryable_smtp_error(exc) or attempt >= self._max_retries:
                    raise NotificationError(
                        f"Nie udalo sie wyslac e-maila SMTP ({self._host}:{self._port}) "
                        f"po {attempt + 1} probach: {type(exc).__name__}: {exc}"
                    ) from exc
                delay = min(15.0, 2.0 * (2**attempt))
                logger.warning(
                    "Przejsciowy blad SMTP (%s, proba %d/%d) - czekam %.1fs.",
                    type(exc).__name__,
                    attempt + 1,
                    self._max_retries + 1,
                    delay,
                )
                self._sleep(delay)