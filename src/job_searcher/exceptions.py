"""Hierarchia wyjątków domenowych aplikacji."""


class JobRadarError(Exception):
    """Bazowy wyjątek aplikacji."""


class ConfigurationError(JobRadarError):
    """Błąd walidacji lub ładowania konfiguracji."""


class ScraperError(JobRadarError):
    """Błąd pobierania lub parsowania ofert z konkretnego źródła."""

    def __init__(self, source: str, message: str) -> None:
        self.source = source
        super().__init__(f"[{source}] {message}")


class RateLimitError(ScraperError):
    """Przekroczony limit zapytań lub blokada tymczasowa (HTTP 429/403)."""


class RepositoryError(JobRadarError):
    """Błąd operacji na warstwie persystencji SQLite."""


class EvaluatorError(JobRadarError):
    """Błąd oceny oferty przez API LLM."""


class NotificationError(JobRadarError):
    """Błąd wysyłki raportu e-mail."""