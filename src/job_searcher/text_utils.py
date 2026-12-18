"""Narzędzia normalizacji tekstu, nazw firm, lokalizacji oraz adresów URL."""

import re
import unicodedata
from collections.abc import Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_POLISH_TRANSLATION = str.maketrans({"ł": "l", "Ł": "L"})

_NON_ALNUM_RE = re.compile(r"[^\w\s]+")
_MULTI_SPACE_RE = re.compile(r"\s+")
_LOC_SPLIT_RE = re.compile(r"[,/|;]+")

_LEGAL_SUFFIX_RE = re.compile(
    r"\s+(?:sp\s+z\s+o\s+o|sp\s+zoo|s\s+a|sp\s+k|sp\s+j|sp\s+c|p\s+s\s+a|"
    r"s\s+k|gmbh|inc|ltd|llc|plc|corp|b\s+v|ag|ab|oy|as)$"
)
_COUNTRY_SUFFIX_RE = re.compile(r"\s+(?:polska|poland)$")

_MODE_PARENS_RE = re.compile(
    r"\(\s*(?:hybrydow\w*|hybryda|hybrid|stacjonarn\w*|onsite|on[\s-]+site|"
    r"zdalni\w*|zdalna|remote|biuro|praca\s+zdalna|polska|poland|pl|"
    r"cala\s+polska|caly\s+kraj|w\s+polsce|ok\s*\.?\s*i\s*okolice|i\s+okolice)\s*\)"
)
_COUNTRY_TOKEN_RE = re.compile(r"\b(?:polska|poland|pl)\b")
_LOCATION_NOISE_TOKENS = frozenset({"polska", "poland", "pl"})

_REMOTE_PHRASES = frozenset(
    {
        "remote",
        "fully remote",
        "full remote",
        "100 remote",
        "100 zdalnie",
        "100 zdalna",
        "zdalna",
        "zdalnie",
        "praca zdalna",
        "home office",
        "cala polska",
        "caly kraj",
        "anywhere",
        "dowolne miejsce",
        "poland remote",
        "remote poland",
    }
)
_REMOTE_MARKER_RE = re.compile(r"\b(?:zdaln\w*|remote|home\s+office|cala\s+polska|anywhere)\b")

_TRACKING_PARAM_PREFIXES = ("utm_", "tracking")
_TRACKING_PARAM_EXACT = frozenset(
    {"fbclid", "gclid", "mc_cid", "mc_eid", "ref", "source", "sid", "s", "offerref"}
)


def fold_polish_lower(text: str) -> str:
    """Usuwa znaki diakrytyczne (w tym ł/Ł) i zamienia tekst na małe litery."""
    translated = text.translate(_POLISH_TRANSLATION)
    decomposed = unicodedata.normalize("NFKD", translated)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return stripped.lower()


def normalize_text(text: str) -> str:
    """Normalizuje tekst do porównań (bez diakrytyków, interpunkcji i nadmiaru spacji)."""
    folded = fold_polish_lower(text)
    cleaned = _NON_ALNUM_RE.sub(" ", folded)
    return _MULTI_SPACE_RE.sub(" ", cleaned).strip()


def normalize_company(company: str) -> str:
    """Normalizuje nazwę pracodawcy (usuwa końcowe formy prawne i sufiks kraju)."""
    value = normalize_text(company)
    if not value:
        return ""

    while True:
        updated = _LEGAL_SUFFIX_RE.sub("", value).strip()
        if updated == value or len(updated) < 2:
            break
        value = updated

    without_country = _COUNTRY_SUFFIX_RE.sub("", value).strip()
    if len(without_country) >= 3:
        value = without_country

    return value


def normalize_title(title: str) -> str:
    """Normalizuje nazwę stanowiska."""
    return normalize_text(title)


def _canonical_city_alias(token: str) -> str:
    if token in _REMOTE_PHRASES:
        return "remote"
    if re.fullmatch(r"warszaw\w*|warsaw|wawa", token):
        return "warszawa"
    if re.fullmatch(r"lublin(?!iec)\w*", token):
        return "lublin"
    if re.fullmatch(r"radom(?!sk)\w*", token):
        return "radom"
    if re.fullmatch(r"krakow\w*|cracow", token):
        return "krakow"
    if re.fullmatch(r"wroclaw\w*", token):
        return "wroclaw"
    if re.fullmatch(r"poznan\w*", token):
        return "poznan"
    if re.fullmatch(r"gdansk\w*", token):
        return "gdansk"
    return token


def extract_location_tokens(locations: Iterable[str]) -> tuple[str, ...]:
    """Rozbija wpisy lokalizacji na znormalizowane, unikalne tokeny miast lub 'remote'."""
    result: list[str] = []
    for raw_loc in locations:
        if not raw_loc or not raw_loc.strip():
            continue
        folded_full = fold_polish_lower(raw_loc)
        has_remote_marker = bool(_REMOTE_MARKER_RE.search(folded_full))

        stripped_parens = _MODE_PARENS_RE.sub(" ", folded_full)
        for chunk in _LOC_SPLIT_RE.split(stripped_parens):
            normalized = normalize_text(chunk)
            if not normalized or normalized in _LOCATION_NOISE_TOKENS:
                continue

            # Najpierw sprawdzamy cale frazy zdalne (np. "cala polska"), przed wycieciem kraju.
            canonical = _canonical_city_alias(normalized)
            if canonical == "remote":
                result.append("remote")
                continue

            without_country = _MULTI_SPACE_RE.sub(
                " ", _COUNTRY_TOKEN_RE.sub(" ", normalized)
            ).strip()
            if not without_country or without_country in _LOCATION_NOISE_TOKENS:
                continue

            canonical = _canonical_city_alias(without_country)
            if canonical in _LOCATION_NOISE_TOKENS:
                continue

            canonical_clean = re.sub(
                r"\s+(?:hybryd\w*|hybrid|stacjonarn\w*|onsite|on\s+site|biuro)$",
                "",
                canonical,
            ).strip()
            final_token = _canonical_city_alias(canonical_clean) if canonical_clean else canonical
            if final_token and final_token not in _LOCATION_NOISE_TOKENS:
                result.append(final_token)

        if has_remote_marker:
            result.append("remote")

    return tuple(dict.fromkeys(result))


def build_offer_fingerprint(company: str, title: str) -> str:
    """Buduje klucz dopasowania firmy i stanowiska niezależny od portalu i lokalizacji."""
    return f"{normalize_company(company)}|{normalize_title(title)}"


def canonicalize_url(raw_url: str) -> str | None:
    """Normalizuje URL HTTP/HTTPS i usuwa parametry śledzące oraz fragmenty."""
    candidate = raw_url.strip()
    if not candidate:
        return None
    parts = urlsplit(candidate)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.netloc:
        return None

    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]

    path = parts.path.rstrip("/")
    kept_params = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_PARAM_EXACT
        and not any(k.lower().startswith(prefix) for prefix in _TRACKING_PARAM_PREFIXES)
    ]
    kept_params.sort()
    query = urlencode(kept_params)

    return urlunsplit((scheme, host, path, query, ""))