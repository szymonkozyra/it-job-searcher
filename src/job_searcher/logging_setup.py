"""Konfiguracja logowania z rotacją plików, UTF-8 (Windows) i redakcją sekretów."""

import logging
import re
import sys
from collections.abc import Sequence
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_FORMAT = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
MAX_LOG_BYTES = 5 * 1024 * 1024
BACKUP_COUNT = 5

_SECRET_KEY_PATTERN = r"\b(?:[a-z0-9_-]{0,32}(?:api[_-]?key|token|password|secret)|key)"

_REGEX_REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    # JSON / dict z podwojnym cudzyslowem: "api_key": "sekret"
    (
        re.compile(
            rf'(?i)("{_SECRET_KEY_PATTERN}"[ \t]*:[ \t]*")((?:\\.|[^"\\\r\n])+)(")'
        ),
        r"\g<1>***REDACTED***\g<3>",
    ),
    # Python dict z pojedynczym cudzyslowem: 'api_key': 'sekret'
    (
        re.compile(
            rf"(?i)('{_SECRET_KEY_PATTERN}'[ \t]*:[ \t]*')((?:\\.|[^'\\\r\n])+)(')"
        ),
        r"\g<1>***REDACTED***\g<3>",
    ),
    # Zeskejpowany JSON w repr()/wyjatkach: \"api_key\": \"sekret\"
    (
        re.compile(
            rf'(?i)(\\"{_SECRET_KEY_PATTERN}\\"[ \t]*:[ \t]*\\")([^"\r\n]+?)(\\")'
        ),
        r"\g<1>***REDACTED***\g<3>",
    ),
    # Naglowki Authorization: Bearer / Basic (plain text, JSON, dict, escaped JSON)
    (
        re.compile(
            r"""(?i)((?:\\?['"])?\bauthorization(?:\\?['"])?[ \t]*[:=][ \t]*(?:\\?['"])?(?:bearer|basic)[ \t]+)([^\s'",;}\\]+)"""
        ),
        r"\g<1>***REDACTED***",
    ),
    # Klucz bez cudzyslowu + wartosc w cudzyslowie: api_key="my secret" / password: 'a b'
    (
        re.compile(
            rf"""(?i)({_SECRET_KEY_PATTERN}[ \t]*[=:][ \t]*")((?:\\.|[^"\\\r\n])+)(")"""
        ),
        r"\g<1>***REDACTED***\g<3>",
    ),
    (
        re.compile(
            rf"""(?i)({_SECRET_KEY_PATTERN}[ \t]*[=:][ \t]*')((?:\\.|[^'\\\r\n])+)(')"""
        ),
        r"\g<1>***REDACTED***\g<3>",
    ),
    # Query string, .env, YAML, plain text: key=val, api_key: val
    (
        re.compile(
            rf"""(?i)({_SECRET_KEY_PATTERN}[ \t]*[=:][ \t]*)(?!['"\\])([^\s&'",;#}}\]]+)"""
        ),
        r"\g<1>***REDACTED***",
    ),
    # Klucze Google API niezaleznie od nazwy pola
    (
        re.compile(r"AIza[0-9A-Za-z_\-]{20,}"),
        "***REDACTED_API_KEY***",
    ),
)


class SecretRedactingFormatter(logging.Formatter):
    """Formatter maskujący literalne sekrety oraz typowe tokeny w treści i tracebackach."""

    def __init__(
        self,
        fmt: str = LOG_FORMAT,
        datefmt: str = DATE_FORMAT,
        secrets: Sequence[str] = (),
    ) -> None:
        super().__init__(fmt=fmt, datefmt=datefmt)
        # Ignorujemy bardzo krótkie lub puste ciągi i sortujemy od najdłuższego,
        # aby uniknąć częściowego maskowania przy nakładających się sekretach.
        self._literal_secrets = tuple(
            sorted(
                {s for s in secrets if s and len(s.strip()) >= 6},
                key=len,
                reverse=True,
            )
        )

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        for secret in self._literal_secrets:
            if secret in rendered:
                rendered = rendered.replace(secret, "***REDACTED***")
        for pattern, replacement in _REGEX_REDACTIONS:
            rendered = pattern.sub(replacement, rendered)
        return rendered


def _configure_windows_stdout_utf8() -> None:
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def configure_logging(
    log_dir: Path,
    level: str = "INFO",
    secrets: Sequence[str] = (),
) -> logging.Logger:
    """Konfiguruje główny logger aplikacji (idempotentnie)."""
    _configure_windows_stdout_utf8()
    log_dir.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger("job_searcher")
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.propagate = False

    if logger.handlers:
        logger.handlers.clear()

    formatter = SecretRedactingFormatter(secrets=secrets)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)

    file_handler = RotatingFileHandler(
        filename=log_dir / "job_searcher.log",
        maxBytes=MAX_LOG_BYTES,
        backupCount=BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    for noisy_logger in ("httpx", "httpcore", "urllib3"):
        logging.getLogger(noisy_logger).setLevel(logging.WARNING)

    return logger