"""Deterministyczny pre-filtr ofert uruchamiany przed wysłaniem treści do API LLM."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from job_searcher.models import RawOffer, WorkMode, utc_now
from job_searcher.text_utils import extract_location_tokens, fold_polish_lower

_EXPIRED_RE = re.compile(
    r"\b(?:oferta\s+wygasla|ogloszenie\s+nieaktualne|rekrutacja\s+zakonczona|"
    r"oferta\s+archiwalna|job\s+expired|position\s+closed|no\s+longer\s+accepting)\b"
)

_UNPAID_RE = re.compile(
    r"\b(?:bezplatn\w*\s+(?:praktyk\w*|staz\w*)|nieodplatn\w*\s+(?:praktyk\w*|staz\w*)|"
    r"unpaid\s+(?:internship|intern|trainee))\b"
)

_SALES_TITLE_RE = re.compile(
    r"\b(?:call\s+center|telemarketer\w*|telesprzedaz\w*|przedstawiciel\s+handlow\w*|"
    r"cold\s+call\w*|sprzedawca\s+telefoniczn\w*|konsultant\s+telefoniczn\w*|"
    r"handlowiec|door[\s-]+to[\s-]+door)\b"
)

_ENTRY_LEVEL_KEYWORDS = frozenset(
    {
        "junior",
        "jr",
        "trainee",
        "intern",
        "internship",
        "staz",
        "stazysta",
        "praktykant",
        "praktyki",
        "entry",
        "entry-level",
        "graduate",
        "associate",
        "mlodszy",
        "mlodsza",
        "asystent",
        "apprentice",
        "bootcamp",
    }
)
_SENIOR_LEVEL_KEYWORDS = frozenset(
    {
        "senior",
        "sr",
        "lead",
        "tech lead",
        "team lead",
        "principal",
        "staff",
        "architect",
        "architekt",
        "expert",
        "ekspert",
        "head",
        "director",
        "dyrektor",
        "vp",
        "chief",
        "starszy",
        "starsza",
        "kierownik",
    }
)
_MID_LEVEL_KEYWORDS = frozenset({"mid", "regular", "middle", "specialist", "specjalista"})

_SENIOR_TITLE_RE = re.compile(
    r"\b(?:senior|sr\.?|tech\s+lead|team\s+lead|lead|principal|staff|"
    r"architect|architekt|expert|ekspert|head\s+of|director|dyrektor|"
    r"starsz(?:y|a)|kierownik)\b"
)
_ENTRY_TITLE_RE = re.compile(
    r"\b(?:junior|jr\.?|trainee|intern|internship|staz\w*|praktyk\w*|"
    r"graduate|associate|mlodsz(?:y|a)|asystent\w*|entry[\s-]+level)\b"
)

_SHIFT_WORK_RE = re.compile(
    r"\b(?:"
    r"prac(?:a|y|e|owac)?\s+zmianow\w*|"
    r"tryb(?:ie|u)?\s+zmianow\w*|"
    r"system(?:ie|u)?\s+zmianow\w*|"
    r"zmian(?:y|a|ach|owych|ami)\s+nocn\w*|"
    r"nocn(?:e|a|ych|ymi)\s+zmian\w*|"
    r"prac(?:a|y|e)\s+w\s+nocy|"
    r"dyzur\w*\s+nocn\w*|"
    r"3[\s-]+zmianow\w*|trzyzmianow\w*|dwuzmianow\w*|"
    r"rotacyjn\w*\s+zmian\w*|"
    r"night\s+shifts?|"
    r"shift\s+work|"
    r"rotating\s+shifts?|"
    r"24/7/365|"
    r"(?:praca|pracy|dyzur\w*|wsparcie|obsluga|model\w*|zmian\w*|shift\w*|support|operations)\s+24\s*[x/]\s*7"
    r")\b"
)
_NEGATION_BEFORE_RE = re.compile(
    r"\b(?:brak|bez|nie\s+ma|nie\s+wymag\w*|no|without|zero|not|never)\b[^.!?\n]{0,20}$"
)

_WARSAW_RE = re.compile(r"\bwarszawa\b")
_HYBRID_TEXT_RE = re.compile(r"\b(?:hybryd\w*|hybrid)\b")
_OFFICE_QUALIFIER_RE = (
    r"(?:(?:w\s+biurze|stacjonarn\w*|na\s+miejscu|"
    r"on[\s-]?site|in\s+(?:the\s+)?office)\s+)?"
)
_WARSAW_WEEKLY_OFFICE_RE = re.compile(
    r"\b(?:[2-5]|[2-4]\s*[-\u2013/]\s*[3-5])\s*(?:dni|days?)\s*"
    rf"{_OFFICE_QUALIFIER_RE}"
    r"(?:w\s+tygodniu|na\s+tydzien|tygodniowo|per\s+week|a\s+week|"
    r"/\s*(?:tyg|tydz)\w*|/\s*week)\b"
)
_WARSAW_WEEKLY_X_RE = re.compile(
    r"\b[2-5]\s*x\s*"
    rf"{_OFFICE_QUALIFIER_RE}"
    r"(?:w\s+tygodniu|/\s*(?:tyg|tydz)\w*|per\s+week|a\s+week|weekly)\b"
)
_WARSAW_MONTHLY_OFFICE_RE = re.compile(
    r"(?<!\d)(?:[6-9]|[12]\d)\s*(?:dni|days?)\s*"
    rf"{_OFFICE_QUALIFIER_RE}"
    r"(?:w\s+miesiacu|miesieczn\w*|per\s+month|a\s+month|/\s*mies\w*|/\s*month)\b"
)
_WARSAW_ONSITE_PCT_RE = re.compile(
    r"(?<!\d)(?:[3-9]\d|100)\s*%\s*(?:(?:czasu|pracy)\s+)?"
    r"(?:stacjonarn\w*|w\s+biurze|on[\s-]?site|in\s+(?:the\s+)?office)\b"
)
_WARSAW_ONSITE_PCT_REV_RE = re.compile(
    r"\b(?:stacjonarn\w*|w\s+biurze|on[\s-]?site|in\s+(?:the\s+)?office)"
    r"\s*[:=-]?\s*(?:[3-9]\d|100)\s*%"
)
_WARSAW_REMOTE_PCT_RE = re.compile(
    r"(?<!\d)(?:[1-6]?\d|70)\s*%\s*(?:(?:czasu|pracy)\s+)?(?:zdaln\w*|remote)\b"
)
_MONTHLY_CONTEXT_RE = re.compile(r"\b(?:miesiac\w*|miesieczn\w*|month\w*)\b")

_EXP_OVER_1Y_BEFORE_RE = re.compile(
    r"(?:doswiadcz\w*|experience|commercial\s+exp\w*)[^.!?\n]{0,25}?"
    r"(?:\b(?:min\.?|minimum|co\s+najmniej|nie\s+mniej\s+niz|at\s+least|powyzej|ponad)|>=?)\s*"
    r"(?:1[.,][5-9]|[1-9]\d|[2-9])(?:\s*[-\u2013/]\s*\d{1,2})?\s*\+?\s*"
    r"(?:lata?|lat|roku|rok|years?|yrs?)\b"
)
_EXP_OVER_1Y_MIN_ROLE_RE = re.compile(
    r"(?:\b(?:min\.?|minimum|co\s+najmniej|nie\s+mniej\s+niz|at\s+least|powyzej|ponad)|>=?)\s*"
    r"(?:1[.,][5-9]|[1-9]\d|[2-9])(?:\s*[-\u2013/]\s*\d{1,2})?\s*\+?\s*"
    r"(?:lata?|lat|roku|rok|years?|yrs?)(?:['\u2019]s?)?\s+"
    r"(?:(?:(?:of|in|with|as|w|z)\s+)?"
    r"(?:doswiadcz\w*|experience|exp\b|hands[\s-]+on|pracy|"
    r"komercyjn\w*|commercial|zawodow\w*|praktyczn\w*|udokumentowan\w*|relevant)|"
    r"na\s+(?:podobnym\s+|takim\s+|analogicznym\s+)?stanowisku|"
    r"w\s+(?:roli|projektach|obszarze|branzy|zakresie)|"
    r"z\s+zakresu|"
    r"in\s+(?:a\s+)?(?:similar\s+)?role|"
    r"in\s+(?:the\s+)?position|"
    r"as\s+(?:a|an)\b)"
)
_EXP_OVER_1Y_AFTER_RE = re.compile(
    r"(?<!\d)(?:1[.,][5-9]|[1-9]\d|[2-9])\s*\+?\s*(?:lata?|lat|roku|rok|years?|yrs?)"
    r"(?:['\u2019]s?)?"
    r"(?:(?:\s+of)?\s+"
    r"(?:komercyjn\w*\s+|commercial\s+|zawodow\w*\s+|praktyczn\w*\s+|"
    r"udokumentowan\w*\s+|relevant\s+|hands[\s-]+on\s+)*"
    r"(?:doswiadcz\w*|experience|exp\b|pracy\s+w|in\s+)"
    r"|\s+(?:na\s+(?:podobnym\s+|takim\s+|analogicznym\s+)?stanowisku|"
    r"w\s+roli|in\s+(?:a\s+)?(?:similar\s+)?role|as\s+(?:a|an)\b))"
)
_EXP_OVER_1Y_ADJECTIVE_RE = re.compile(
    r"(?<!\d)(?:[1-9]\d|[2-9])[\s-]+letni\w*\s+"
    r"(?:komercyjn\w*\s+|zawodow\w*\s+|praktyczn\w*\s+|udokumentowan\w*\s+)?"
    r"(?:doswiadcz\w*|pracy|staz\w*)\b"
)
_EXP_EXPLICIT_OVER_ONE_RE = re.compile(
    r"\b(?:powyzej|ponad|more\s+than|over)\s*(?:1|jednego|one)\s*(?:rok|roku|year)\b"
)
_EXP_RANGE_OR_CAP_PREFIX_RE = re.compile(
    r"(?:\bod\s+[01](?:\s+do)?|\bfrom\s+[01](?:\s+to)?|\bbetween\s+[01](?:\s+and)?|"
    r"\b[01]\s+(?:do|to)|\bdo|\bmax\.?|\bmaks\.?|\bup\s+to|\b[01]\s*[-\u2013/])\s*$"
)
_EXP_FLEXIBILITY_RE = re.compile(
    r"\b(?:mile\s+widzian\w*|nice\s+to\s+have|atutem|bedzie\s+atutem|"
    r"nie\s+jest\s+wymagan\w*|nie\s+wymagamy|elastyczn\w*|not\s+required|"
    r"is\s+a\s+plus|as\s+a\s+plus|preferred|lub\s+rownowazn\w*|"
    r"or\s+equivalent|optional|opcjonaln\w*)\b"
)


@dataclass(frozen=True)
class PrefilterDecision:
    """Wynik deterministycznego pre-filtra dla pojedynczej oferty."""

    accepted: bool
    reason: str | None = None
    notes: tuple[str, ...] = ()


class OfferPrefilter:
    """Filtruje oferty na podstawie twardych reguł przed wywołaniem LLM."""

    def __init__(
        self,
        target_cities: Sequence[str] = ("lublin", "radom"),
        include_remote: bool = True,
        allow_warsaw_hybrid: bool = True,
        max_offer_age_hours: int = 48,
    ) -> None:
        self._target_cities = frozenset(extract_location_tokens(target_cities))
        self._include_remote = include_remote
        self._allow_warsaw_hybrid = allow_warsaw_hybrid
        self._max_offer_age_hours = max_offer_age_hours

    def evaluate(self, offer: RawOffer, now: datetime | None = None) -> PrefilterDecision:
        """Ocenia ofertę i zwraca decyzję: przepuść do LLM lub odrzuć z powodem."""
        ref_now = now or utc_now()
        notes: list[str] = []

        if offer.published_at is not None:
            cutoff = ref_now - timedelta(hours=self._max_offer_age_hours)
            if offer.published_at < cutoff:
                return PrefilterDecision(accepted=False, reason="too_old")

        title_folded = fold_polish_lower(offer.title)
        desc_folded = fold_polish_lower(offer.description)
        combined_folded = f"{title_folded}\n{desc_folded}"

        if _EXPIRED_RE.search(combined_folded):
            return PrefilterDecision(accepted=False, reason="expired")

        if _UNPAID_RE.search(combined_folded):
            return PrefilterDecision(accepted=False, reason="unpaid_internship")

        if _SALES_TITLE_RE.search(title_folded):
            return PrefilterDecision(accepted=False, reason="sales_or_call_center")

        if self._has_shift_work(combined_folded):
            return PrefilterDecision(accepted=False, reason="shift_work_24_7_or_night")

        seniority_reason, seniority_note = self._check_seniority(offer, title_folded)
        if seniority_reason is not None:
            return PrefilterDecision(accepted=False, reason=seniority_reason)
        if seniority_note is not None:
            notes.append(seniority_note)

        if self._requires_over_one_year(combined_folded):
            return PrefilterDecision(accepted=False, reason="requires_over_1y_experience")

        loc_reason, loc_note = self._check_location(offer, combined_folded)
        if loc_reason is not None:
            return PrefilterDecision(accepted=False, reason=loc_reason)
        if loc_note is not None:
            notes.append(loc_note)

        return PrefilterDecision(accepted=True, reason=None, notes=tuple(notes))

    @staticmethod
    def _has_shift_work(text: str) -> bool:
        for match in _SHIFT_WORK_RE.finditer(text):
            prefix = text[max(0, match.start() - 30) : match.start()]
            if _NEGATION_BEFORE_RE.search(prefix):
                continue
            return True
        return False

    @staticmethod
    def _check_seniority(offer: RawOffer, title_folded: str) -> tuple[str | None, str | None]:
        has_entry_title = bool(_ENTRY_TITLE_RE.search(title_folded))
        has_senior_title = bool(_SENIOR_TITLE_RE.search(title_folded))

        normalized_levels = {fold_polish_lower(s).strip() for s in offer.seniority if s.strip()}
        has_entry_tag = any(
            any(kw in level for kw in _ENTRY_LEVEL_KEYWORDS) for level in normalized_levels
        )
        has_senior_tag = any(
            any(re.search(rf"\b{re.escape(kw)}\b", level) for kw in _SENIOR_LEVEL_KEYWORDS)
            for level in normalized_levels
        )
        has_mid_only_tag = (
            bool(normalized_levels)
            and not has_entry_tag
            and not has_senior_tag
            and all(
                any(kw in level for kw in _MID_LEVEL_KEYWORDS) for level in normalized_levels
            )
        )

        if has_senior_title and not has_entry_title:
            return ("senior_title", None)
        if has_senior_tag and not has_entry_tag and not has_entry_title:
            return ("senior_level_tag", None)
        if has_mid_only_tag and not has_entry_title:
            return (None, "mid_level_verify_experience")
        return (None, None)

    @staticmethod
    def _requires_over_one_year(text: str) -> bool:
        for pattern in (
            _EXP_OVER_1Y_BEFORE_RE,
            _EXP_OVER_1Y_MIN_ROLE_RE,
            _EXP_OVER_1Y_AFTER_RE,
            _EXP_OVER_1Y_ADJECTIVE_RE,
            _EXP_EXPLICIT_OVER_ONE_RE,
        ):
            for match in pattern.finditer(text):
                prefix = text[max(0, match.start() - 18) : match.start()]
                if _EXP_RANGE_OR_CAP_PREFIX_RE.search(prefix):
                    continue
                # Sprawdzamy elastyczność tylko w obrębie tego samego zdania/linii.
                clause_start = max(
                    text.rfind("\n", 0, match.start()),
                    text.rfind(".", 0, match.start()),
                )
                line_after = text.find("\n", match.end())
                dot_after = text.find(".", match.end())
                candidates = [p for p in (line_after, dot_after) if p != -1]
                clause_end = min(candidates) if candidates else len(text)
                window_start = max(clause_start + 1, match.start() - 35)
                window_end = min(clause_end, match.end() + 45)
                window = text[window_start:window_end]
                if _EXP_FLEXIBILITY_RE.search(window):
                    continue
                return True
        return False

    def _check_location(self, offer: RawOffer, combined_folded: str) -> tuple[str | None, str | None]:
        loc_tokens = set(extract_location_tokens(offer.locations))

        if self._include_remote and (offer.work_mode == WorkMode.REMOTE or "remote" in loc_tokens):
            return (None, None)

        if self._target_cities and (loc_tokens & self._target_cities):
            return (None, None)

        is_warsaw = bool(any(_WARSAW_RE.fullmatch(tok) for tok in loc_tokens))
        if self._allow_warsaw_hybrid and is_warsaw:
            is_hybrid = (
                offer.work_mode == WorkMode.HYBRID
                or (
                    offer.work_mode == WorkMode.UNKNOWN
                    and bool(_HYBRID_TEXT_RE.search(combined_folded))
                )
            )
            if not is_hybrid:
                return ("warsaw_not_hybrid", None)
            if self._has_excessive_warsaw_office(combined_folded):
                return ("warsaw_hybrid_too_frequent", None)
            return (None, "warsaw_hybrid_verify_office_days")

        return ("location_not_allowed", None)

    @staticmethod
    def _has_excessive_warsaw_office(text: str) -> bool:
        for pattern in (_WARSAW_WEEKLY_OFFICE_RE, _WARSAW_WEEKLY_X_RE):
            for match in pattern.finditer(text):
                after = text[match.end() : match.end() + 25]
                if _MONTHLY_CONTEXT_RE.search(after):
                    continue
                return True
        return any(
            pattern.search(text)
            for pattern in (
                _WARSAW_MONTHLY_OFFICE_RE,
                _WARSAW_ONSITE_PCT_RE,
                _WARSAW_ONSITE_PCT_REV_RE,
                _WARSAW_REMOTE_PCT_RE,
            )
        )