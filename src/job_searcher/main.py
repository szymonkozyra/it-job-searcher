"""Punkt wejscia aplikacji IT Job Searcher (CLI)."""

import argparse
import logging
import re
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import IO, Literal

from pydantic import ValidationError

from job_searcher.config import Settings
from job_searcher.evaluator import (
    EvaluationError,
    EvaluationQuotaError,
    GeminiOfferEvaluator,
    list_available_models,
    load_candidate_profile,
)
from job_searcher.exceptions import JobRadarError, RateLimitError, ScraperError
from job_searcher.exclusions import import_exclusions_file
from job_searcher.logging_setup import configure_logging
from job_searcher.models import JobSource, OfferEvaluation, RawOffer, WorkMode
from job_searcher.notifier import NotificationError, SmtpNotifier
from job_searcher.prefilter import OfferPrefilter
from job_searcher.reporter import (
    RunSummary,
    build_report,
    build_test_report,
    save_report_preview,
)
from job_searcher.repository import (
    CURRENT_DETAIL_VERSION,
    OfferRepository,
    OfferStatus,
    has_substantial_description,
    is_mid_only_without_description,
)
from job_searcher.scrapers import (
    BaseScraper,
    BulldogjobScraper,
    HttpFetcher,
    JustJoinItScraper,
    NoFluffJobsScraper,
    run_scrapers,
)
from job_searcher.scrapers.justjoinit import (
    JJI_ALLOWED_HOSTS,
    JJI_DETAIL_HEADERS,
    enrich_jji_offer_from_detail,
)
from job_searcher.scrapers.nofluffjobs import (
    NFJ_ALLOWED_HOSTS,
    NFJ_DETAIL_HEADERS,
    enrich_nfj_offer_from_detail,
)
from job_searcher.text_utils import build_offer_fingerprint

_GEMINI_COOLDOWN_SECONDS = 90.0
_GEMINI_MAX_COOLDOWN_ROUNDS = 3
_GEMINI_MAX_COOLDOWN_WAIT_SECONDS = 180.0
_MAX_BACKFILL_ATTEMPTS = 2
_GONE_HTTP_RE = re.compile(r"\bHTTP\s+(?:404|410)\b")


class _InstanceLock:
    """Blokada jednej instancji procesu (Windows msvcrt / POSIX fcntl)."""

    def __init__(self, lock_path: Path) -> None:
        self._lock_path = lock_path
        self._handle: IO[bytes] | None = None

    def __enter__(self) -> "_InstanceLock":
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self._lock_path, "a+b")  # noqa: SIM115
        try:
            handle.seek(0)
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise JobRadarError(
                f"Inna instancja job-searcher juz dziala (blokada: {self._lock_path})."
            ) from exc
        self._handle = handle
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> Literal[False]:
        if self._handle is not None:
            try:
                self._handle.seek(0)
                if sys.platform == "win32":
                    import msvcrt

                    msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            finally:
                self._handle.close()
                self._handle = None
        return False


def _format_validation_error(exc: ValidationError) -> str:
    lines = ["Blad konfiguracji (.env / zmienne srodowiskowe):"]
    for error in exc.errors():
        loc = ".".join(str(part) for part in error["loc"])
        lines.append(f"  - {loc}: {error['msg']}")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="job-searcher",
        description="Lokalny pipeline ETL + Gemini API + SMTP do wyszukiwania ofert IT.",
    )
    parser.add_argument(
        "--import-exclusions",
        nargs="?",
        const="__DEFAULT__",
        metavar="PLIK",
        help="Importuje liste wykluczen (TXT/CSV) do SQLite i konczy dzialanie.",
    )
    parser.add_argument(
        "--stats",
        action="store_true",
        help="Wyswietla statystyki bazy SQLite i konczy dzialanie.",
    )
    parser.add_argument(
        "--list-models",
        action="store_true",
        help="Wypisuje modele Gemini dostepne dla klucza z .env i konczy dzialanie.",
    )
    parser.add_argument(
        "--backfill-only",
        action="store_true",
        help="Uruchamia tylko ponowny pre-filtr i backfill szczegolow dla kolejki PENDING_EVALUATION.",
    )
    parser.add_argument(
        "--eval-only",
        action="store_true",
        help="Pomija scraping i backfill; uruchamia ocene LLM (oraz ewentualny raport SMTP).",
    )
    parser.add_argument(
        "--skip-eval",
        action="store_true",
        help="Pomija ocene LLM.",
    )
    parser.add_argument(
        "--report-only",
        action="store_true",
        help="Pomija scraping i ocene LLM; buduje i wysyla raport z nieraportowanych ofert A/B.",
    )
    parser.add_argument(
        "--skip-email",
        action="store_true",
        help="Pomija wysylke e-mail i nie ustawia reported_at.",
    )
    parser.add_argument(
        "--dry-run-email",
        action="store_true",
        help="Zapisuje podglad HTML/TXT w logs/ bez wysylki SMTP i bez oznaczania reported_at.",
    )
    parser.add_argument(
        "--send-empty",
        action="store_true",
        help="Wysyla raport nawet przy 0 nowych ofert z sekcji A/B.",
    )
    parser.add_argument(
        "--test-email",
        action="store_true",
        help="Wysyla testowa wiadomosc SMTP i konczy dzialanie (bez dotykania bazy).",
    )
    parser.add_argument(
        "--eval-limit",
        type=int,
        default=None,
        metavar="N",
        help="Jednorazowo nadpisuje MAX_LLM_EVALUATIONS_PER_RUN.",
    )
    return parser


def _validate_args(args: argparse.Namespace) -> str | None:
    if args.eval_only and args.skip_eval:
        return "Nie mozna laczyc flag --eval-only i --skip-eval."
    if args.eval_only and args.report_only:
        return "Nie mozna laczyc flag --eval-only i --report-only."
    if args.backfill_only and (args.eval_only or args.report_only):
        return "Nie mozna laczyc flagi --backfill-only z --eval-only lub --report-only."
    if args.report_only and args.skip_email:
        return "Nie mozna laczyc flag --report-only i --skip-email."
    if args.dry_run_email and args.skip_email:
        return "Nie mozna laczyc flag --dry-run-email i --skip-email."
    if args.eval_limit is not None and args.eval_limit < 1:
        return "Wartosc --eval-limit musi byc >= 1."
    if args.test_email and any(
        (
            args.backfill_only,
            args.eval_only,
            args.report_only,
            args.dry_run_email,
            args.stats,
            args.list_models,
            args.import_exclusions is not None,
        )
    ):
        return "Flage --test-email nalezy uruchamiac samodzielnie."
    return None


def _build_notifier(settings: Settings) -> SmtpNotifier:
    return SmtpNotifier(
        host=settings.smtp_host,
        port=settings.smtp_port,
        security=settings.smtp_security,
        username=str(settings.smtp_username),
        password=settings.smtp_password.get_secret_value(),
        email_from=settings.resolved_email_from,
        email_to=[str(addr) for addr in settings.email_to],
        timeout_seconds=settings.smtp_timeout_seconds,
        max_retries=settings.smtp_max_retries,
    )


def _should_fetch_detail(
    offer: RawOffer,
    repo: OfferRepository,
    prefilter: OfferPrefilter,
    cross_source_dedup_days: int,
    fetched_accepted_fps: set[str],
) -> bool:
    if repo.exists_dedup_key(offer.dedup_key):
        return False
    if repo.is_manually_excluded(offer) is not None:
        return False
    if repo.find_cross_source_duplicate(offer, cross_source_dedup_days) is not None:
        return False

    fp = build_offer_fingerprint(offer.company, offer.title)
    if fp != "|" and fp in fetched_accepted_fps:
        return False

    decision = prefilter.evaluate(offer)
    if decision.accepted:
        if fp != "|":
            fetched_accepted_fps.add(fp)
        return True

    return (
        decision.reason == "warsaw_not_hybrid"
        and offer.work_mode == WorkMode.UNKNOWN
        and not offer.description.strip()
    )


def _build_scrapers(
    settings: Settings,
    fetcher: HttpFetcher,
    repo: OfferRepository,
    prefilter: OfferPrefilter,
    logger: logging.Logger,
) -> list[BaseScraper]:
    fetched_accepted_fps: set[str] = set()

    def detail_guard(offer: RawOffer) -> bool:
        return _should_fetch_detail(
            offer,
            repo,
            prefilter,
            settings.cross_source_dedup_days,
            fetched_accepted_fps,
        )

    scrapers: list[BaseScraper] = []
    for source in settings.enabled_sources:
        if source == JobSource.JUSTJOINIT:
            scrapers.append(
                JustJoinItScraper(
                    fetcher,
                    target_cities=settings.target_cities,
                    max_offer_age_hours=settings.max_offer_age_hours,
                    max_pages_per_query=settings.jji_max_pages_per_query,
                    should_fetch_details=detail_guard,
                    max_detail_fetches=settings.max_detail_fetches_per_source,
                )
            )
        elif source == JobSource.NOFLUFFJOBS:
            scrapers.append(
                NoFluffJobsScraper(
                    fetcher,
                    max_pages=settings.nfj_max_pages,
                    should_fetch_details=detail_guard,
                    max_detail_fetches=settings.max_detail_fetches_per_source,
                )
            )
        elif source == JobSource.BULLDOGJOB:
            scrapers.append(
                BulldogjobScraper(
                    fetcher,
                    should_fetch_details=detail_guard,
                    max_detail_fetches=settings.max_detail_fetches_per_source,
                )
            )
        elif source == JobSource.THEPROTOCOL:
            logger.warning(
                "Zrodlo 'theprotocol' pominiete (blokada Cloudflare Managed Challenge). "
                "Ustaw w .env: ENABLED_SOURCES=justjoinit,nofluffjobs,bulldogjob"
            )
    return scrapers


def _persist_offers(
    offers: Sequence[RawOffer],
    repo: OfferRepository,
    prefilter: OfferPrefilter,
    cross_source_dedup_days: int,
    logger: logging.Logger,
    source_name: str,
) -> int:
    counts: Counter[str] = Counter()
    reasons: Counter[str] = Counter()

    for offer in offers:
        if repo.exists_dedup_key(offer.dedup_key):
            counts["already_in_db"] += 1
            continue

        matched_excl = repo.is_manually_excluded(offer)
        if matched_excl is not None:
            repo.save_offer(
                offer,
                OfferStatus.EXCLUDED,
                prefilter_reason=f"manual:{matched_excl[:120]}",
            )
            counts["excluded"] += 1
            continue

        dup_key = repo.find_cross_source_duplicate(offer, cross_source_dedup_days)
        if dup_key is not None:
            repo.save_offer(
                offer,
                OfferStatus.DUPLICATE_CROSS_SOURCE,
                prefilter_reason=f"dup:{dup_key}",
            )
            counts["cross_dup"] += 1
            continue

        has_desc = has_substantial_description(offer)
        detail_ver = CURRENT_DETAIL_VERSION if has_desc else 0
        detail_att = 1 if has_desc else 0

        decision = prefilter.evaluate(offer)
        if decision.accepted:
            notes = ",".join(decision.notes) or None
            if repo.save_offer(
                offer,
                OfferStatus.PENDING_EVALUATION,
                prefilter_reason=notes,
                detail_version=detail_ver,
                detail_attempts=detail_att,
            ):
                counts["pending"] += 1
        else:
            reason = decision.reason or "filtered"
            if repo.save_offer(
                offer,
                OfferStatus.PREFILTERED_OUT,
                prefilter_reason=reason,
                detail_version=detail_ver,
                detail_attempts=detail_att,
            ):
                counts["prefiltered"] += 1
                reasons[reason] += 1

    top_reasons = dict(reasons.most_common(5)) if reasons else {}
    logger.info(
        "Zapis %s: nowe_do_LLM=%d | odrzucone_prefiltr=%d %s | wykluczone=%d | dup_miedzy_portalami=%d | juz_w_DB=%d",
        source_name,
        counts["pending"],
        counts["prefiltered"],
        top_reasons,
        counts["excluded"],
        counts["cross_dup"],
        counts["already_in_db"],
    )
    return counts["pending"]


def _reprefilter_existing_pending(
    repo: OfferRepository,
    prefilter: OfferPrefilter,
    logger: logging.Logger,
) -> int:
    """Przepuszcza istniejace oferty PENDING przez aktualny pre-filtr (bez wywolan HTTP)."""
    pending = repo.list_pending_evaluation(limit=10_000)
    rejected = 0
    reasons: Counter[str] = Counter()
    for offer in pending:
        decision = prefilter.evaluate(offer)
        if not decision.accepted:
            reason = decision.reason or "filtered"
            repo.update_offer_after_backfill(
                offer,
                status=OfferStatus.PREFILTERED_OUT,
                prefilter_reason=reason,
                detail_version=CURRENT_DETAIL_VERSION if has_substantial_description(offer) else 0,
                increment_attempts=False,
            )
            rejected += 1
            reasons[reason] += 1
    if rejected:
        logger.info(
            "Ponowny pre-filtr PENDING: odrzucono=%d %s",
            rejected,
            dict(reasons.most_common(5)),
        )
    return rejected


def _run_backfill(
    settings: Settings,
    repo: OfferRepository,
    prefilter: OfferPrefilter,
    fetcher: HttpFetcher,
    logger: logging.Logger,
) -> str | None:
    """Uzupelnia puste/niepelne opisy w kolejce PENDING_EVALUATION i ponownie je filtruje."""
    _reprefilter_existing_pending(repo, prefilter, logger)

    candidates = repo.list_pending_for_backfill(
        target_version=CURRENT_DETAIL_VERSION,
        max_attempts=_MAX_BACKFILL_ATTEMPTS,
        limit=max(20, settings.max_detail_fetches_per_source),
    )
    if not candidates:
        logger.info("Backfill szczegolow: brak ofert wymagajacych uzupelnienia.")
        return None

    counts: Counter[str] = Counter()
    reject_reasons: Counter[str] = Counter()
    waf_hit_sources: set[str] = set()

    for offer in candidates:
        src_name = offer.source.value
        if src_name in waf_hit_sources:
            continue
        if offer.source == JobSource.NOFLUFFJOBS:
            allowed_hosts = NFJ_ALLOWED_HOSTS
            headers = NFJ_DETAIL_HEADERS
        elif offer.source == JobSource.JUSTJOINIT:
            allowed_hosts = JJI_ALLOWED_HOSTS
            headers = JJI_DETAIL_HEADERS
        else:
            continue

        try:
            resp = fetcher.fetch(
                source=src_name,
                url=str(offer.url),
                allowed_hosts=allowed_hosts,
                extra_headers=headers,
            )
        except RateLimitError as exc:
            logger.warning("Zatrzymano backfill dla %s (limit/WAF): %s", src_name, exc)
            waf_hit_sources.add(src_name)
            counts["waf_stopped"] += 1
            continue
        except ScraperError as exc:
            if _GONE_HTTP_RE.search(str(exc)):
                repo.mark_backfill_attempt_failed(
                    offer.dedup_key,
                    mark_expired=True,
                    reason="expired_or_404_on_backfill",
                )
                counts["expired_404"] += 1
            else:
                repo.mark_backfill_attempt_failed(offer.dedup_key, mark_expired=False)
                counts["fetch_errors"] += 1
                logger.warning("Blad backfill (%s): %s", offer.url, exc)
            continue

        if offer.source == JobSource.NOFLUFFJOBS:
            enriched: RawOffer | None = enrich_nfj_offer_from_detail(offer, resp.text)
        else:
            enriched = enrich_jji_offer_from_detail(offer, resp.text)

        if enriched is None:
            repo.mark_backfill_attempt_failed(
                offer.dedup_key,
                mark_expired=True,
                reason="expired_valid_through_on_backfill",
            )
            counts["expired_404"] += 1
            continue

        if not has_substantial_description(enriched):
            repo.mark_backfill_attempt_failed(offer.dedup_key, mark_expired=False)
            counts["still_empty"] += 1
            logger.warning("Backfill nadal bez pelnego opisu (%s): %s", src_name, offer.url)
            continue

        decision = prefilter.evaluate(enriched)
        if decision.accepted:
            notes = ",".join(decision.notes) or None
            repo.update_offer_after_backfill(
                enriched,
                status=OfferStatus.PENDING_EVALUATION,
                prefilter_reason=notes,
                detail_version=CURRENT_DETAIL_VERSION,
            )
            counts["kept_pending"] += 1
        else:
            reason = decision.reason or "filtered"
            repo.update_offer_after_backfill(
                enriched,
                status=OfferStatus.PREFILTERED_OUT,
                prefilter_reason=reason,
                detail_version=CURRENT_DETAIL_VERSION,
            )
            counts["prefiltered_out"] += 1
            reject_reasons[reason] += 1

    logger.info(
        "Backfill zakonczony: kandydaci=%d | uzupelniono_PENDING=%d | odrzucono=%d %s | "
        "wygasle_404=%d | nadal_puste=%d | bledy_HTTP=%d",
        len(candidates),
        counts["kept_pending"],
        counts["prefiltered_out"],
        dict(reject_reasons.most_common(5)) if reject_reasons else {},
        counts["expired_404"],
        counts["still_empty"],
        counts["fetch_errors"],
    )
    if waf_hit_sources:
        return f"Backfill zatrzymany przez limit/WAF dla zrodel: {', '.join(sorted(waf_hit_sources))}."
    return None


def _run_evaluation(
    settings: Settings,
    repo: OfferRepository,
    logger: logging.Logger,
    limit: int,
) -> tuple[bool, int, int, str | None]:
    """Zwraca (czy_ok, ocenione_ok, nieudane, ewentualne_ostrzezenie)."""
    all_pending = repo.list_pending_evaluation(limit=10_000, skip_empty_mid=False)
    skipped_empty_mid = sum(1 for offer in all_pending if is_mid_only_without_description(offer))
    if skipped_empty_mid:
        logger.warning(
            "Pominieto %d ofert 'mid' bez pelnego opisu (nie wyslano do LLM).",
            skipped_empty_mid,
        )

    pending = repo.list_pending_evaluation(limit=limit, skip_empty_mid=True)
    if not pending:
        logger.info("Brak kwalifikujacych sie ofert PENDING_EVALUATION do oceny LLM.")
        return (True, 0, 0, None)

    profile_text = load_candidate_profile(settings.candidate_profile_path)
    evaluator = GeminiOfferEvaluator(
        api_key=settings.gemini_api_key.get_secret_value(),
        model=settings.gemini_model,
        fallback_models=settings.gemini_fallback_models,
        profile_text=profile_text,
        timeout_seconds=settings.gemini_timeout_seconds,
        max_retries=settings.gemini_max_retries,
        rate_limit_delay_seconds=settings.gemini_rate_limit_delay_seconds,
        batch_size=settings.gemini_batch_size,
        max_description_chars=settings.gemini_max_description_chars,
        cooldown_seconds=_GEMINI_COOLDOWN_SECONDS,
        max_cooldown_rounds=_GEMINI_MAX_COOLDOWN_ROUNDS,
        max_cooldown_wait_seconds=_GEMINI_MAX_COOLDOWN_WAIT_SECONDS,
    )

    section_counts: Counter[str] = Counter()
    model_counts: Counter[str] = Counter()

    def persist_batch(pairs: list[tuple[str, OfferEvaluation]]) -> None:
        for dedup_key, evaluation in pairs:
            repo.save_evaluation(dedup_key, evaluation)
            section_counts[evaluation.section.value] += 1
            model_counts[evaluation.model_used] += 1

    try:
        ok_pairs, failed_keys = evaluator.evaluate_offers(pending, on_batch_complete=persist_batch)
    except EvaluationQuotaError as exc:
        logger.error("Zatrzymano ocene LLM (quota/rate limit): %s", exc)
        saved_total = sum(section_counts.values())
        logger.info("Zapisano przed przerwaniem: %s", dict(section_counts) or "{}")
        return (
            False,
            saved_total,
            len(pending) - saved_total,
            "Ocena LLM zatrzymana (limit/quota Gemini API).",
        )
    except EvaluationError as exc:
        logger.error("Blad oceny LLM: %s", exc)
        saved_total = sum(section_counts.values())
        logger.info("Zapisano przed bledem: %s", dict(section_counts) or "{}")
        return (False, saved_total, len(pending) - saved_total, f"Blad oceny LLM: {exc}")

    logger.info(
        "Ocena LLM zakonczona: oceniono=%d | nieudane=%d | sekcje=%s | modele=%s",
        len(ok_pairs),
        len(failed_keys),
        dict(section_counts) or "{}",
        dict(model_counts) or "{}",
    )
    warn = (
        f"Nie udalo sie sparsowac oceny dla {len(failed_keys)} ofert (pozostaly PENDING)."
        if failed_keys
        else None
    )
    return (True, len(ok_pairs), len(failed_keys), warn)


def _run_reporting(
    settings: Settings,
    repo: OfferRepository,
    logger: logging.Logger,
    summary: RunSummary,
    *,
    dry_run: bool,
    send_empty: bool,
) -> bool:
    unreported = repo.list_unreported_evaluated()
    if not unreported and not send_empty and not dry_run:
        logger.info("Brak nowych ofert z sekcji A/B do wyslania w raporcie.")
        return True

    report = build_report(
        unreported,
        subject_prefix=settings.report_subject_prefix,
        run_summary=summary,
        max_offers=settings.max_offers_per_report,
    )

    if dry_run:
        html_path, text_path = save_report_preview(report, settings.log_dir)
        logger.info(
            "Podglad raportu zapisany (bez wysylki i bez reported_at): "
            "A=%d | B=%d | html=%s | txt=%s",
            report.count_a,
            report.count_b,
            html_path,
            text_path,
        )
        return True

    notifier = _build_notifier(settings)
    try:
        notifier.send(report)
    except NotificationError as exc:
        logger.error("Blad wysylki raportu e-mail (reported_at NIE zostal ustawiony): %s", exc)
        return False

    marked = repo.mark_reported(report.included_keys)
    logger.info(
        "Raport wyslany: A=%d | B=%d | oznaczono_reported_at=%d | pozostalo_niezglaszanych=%d",
        report.count_a,
        report.count_b,
        marked,
        max(0, report.total_available - len(report.included_keys)),
    )
    return True


def _log_stats(repo: OfferRepository, logger: logging.Logger) -> None:
    stats = repo.get_stats()
    logger.info(
        "Statystyki DB: oferty=%d | wykluczenia=%d | nieraportowane_AB=%d | statusy=%s | sekcje=%s",
        stats.total_offers,
        stats.manual_exclusions,
        stats.unreported_ab_offers,
        stats.by_status or "{}",
        stats.by_section or "{}",
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Uruchamia aplikacje i zwraca kod wyjscia dla Harmonogramu Zadan Windows."""
    args = _build_parser().parse_args(argv)
    arg_error = _validate_args(args)
    if arg_error is not None:
        print(arg_error, file=sys.stderr)
        return 2

    try:
        settings = Settings()  # type: ignore[call-arg]
    except ValidationError as exc:
        print(_format_validation_error(exc), file=sys.stderr)
        return 2

    settings.ensure_directories()
    logger = configure_logging(
        log_dir=settings.log_dir,
        level=settings.log_level,
        secrets=settings.get_secrets_for_redaction(),
    )

    if args.list_models:
        try:
            models = list_available_models(
                settings.gemini_api_key.get_secret_value(),
                timeout_seconds=settings.gemini_timeout_seconds,
            )
            print(f"Dostepne modele generateContent ({len(models)}):")
            for name in models:
                print(f"  - {name}")
            return 0
        except JobRadarError as exc:
            logger.error("Blad --list-models: %s", exc)
            return 1

    if args.test_email:
        try:
            test_report = build_test_report(subject_prefix=settings.report_subject_prefix)
            _build_notifier(settings).send(test_report)
            print(f"Wyslano testowy e-mail do: {', '.join(str(x) for x in settings.email_to)}")
            return 0
        except JobRadarError as exc:
            logger.error("Blad --test-email: %s", exc)
            return 1

    logger.info("Konfiguracja poprawna.")
    logger.info(
        "Zrodla=%s | Miasta=%s | Zdalna=%s | WarszawaHybryda=%s | Model=%s "
        "(fallback=%s, batch=%d, timeout=%.0fs) | SMTP=%s:%d (%s) | DB=%s",
        ",".join(s.value for s in settings.enabled_sources),
        ",".join(settings.target_cities) or "-",
        settings.include_remote,
        settings.allow_warsaw_hybrid,
        settings.gemini_model,
        ",".join(settings.gemini_fallback_models) or "-",
        settings.gemini_batch_size,
        settings.gemini_timeout_seconds,
        settings.smtp_host,
        settings.smtp_port,
        settings.smtp_security,
        settings.database_path,
    )

    try:
        if args.stats:
            with OfferRepository(settings.database_path) as repo:
                _log_stats(repo, logger)
            return 0

        with _InstanceLock(settings.log_dir / ".job_searcher.lock"):
            with OfferRepository(settings.database_path) as repo:
                if args.import_exclusions is not None:
                    excl_path = (
                        settings.exclusions_file
                        if args.import_exclusions == "__DEFAULT__"
                        else Path(args.import_exclusions)
                    )
                    summary = import_exclusions_file(repo, excl_path)
                    logger.info(
                        "Import wykluczen zakonczony (%s): lacznie=%d | dodano=%d | duplikaty=%d | bledy=%d",
                        excl_path,
                        summary.total_entries,
                        summary.inserted,
                        summary.skipped_duplicates,
                        summary.invalid_entries,
                    )
                    for err in summary.errors:
                        logger.warning("Pominieto wpis: %s", err)
                    _log_stats(repo, logger)
                    return 0

                warnings: list[str] = []
                new_pending = 0
                scrape_ok = True
                run_http_phase = not args.eval_only and not args.report_only

                if run_http_phase:
                    prefilter = OfferPrefilter(
                        target_cities=settings.target_cities,
                        include_remote=settings.include_remote,
                        allow_warsaw_hybrid=settings.allow_warsaw_hybrid,
                        max_offer_age_hours=settings.max_offer_age_hours,
                    )
                    with HttpFetcher(
                        user_agent=settings.http_user_agent,
                        timeout_seconds=settings.http_timeout_seconds,
                        delay_min_seconds=settings.request_delay_min_seconds,
                        delay_max_seconds=settings.request_delay_max_seconds,
                    ) as fetcher:
                        if not args.backfill_only:
                            scrapers = _build_scrapers(settings, fetcher, repo, prefilter, logger)
                            if not scrapers:
                                logger.error("Brak aktywnych obslugiwanych zrodel w ENABLED_SOURCES.")
                                return 1

                            any_ok = False
                            for scraper in scrapers:
                                result = run_scrapers([scraper], logger)[0]
                                if result.ok:
                                    any_ok = True
                                    new_pending += _persist_offers(
                                        result.offers,
                                        repo,
                                        prefilter,
                                        settings.cross_source_dedup_days,
                                        logger,
                                        result.source.value,
                                    )
                                else:
                                    warnings.append(
                                        f"Awaria scrapera {result.source.value}: {result.error}"
                                    )
                            scrape_ok = any_ok

                        backfill_warn = _run_backfill(settings, repo, prefilter, fetcher, logger)
                        if backfill_warn:
                            warnings.append(backfill_warn)

                if args.backfill_only:
                    _log_stats(repo, logger)
                    return 0

                eval_ok = True
                eval_done = 0
                eval_failed = 0
                if not args.skip_eval and not args.report_only:
                    eval_limit = (
                        args.eval_limit
                        if args.eval_limit is not None
                        else settings.max_llm_evaluations_per_run
                    )
                    eval_ok, eval_done, eval_failed, eval_warn = _run_evaluation(
                        settings,
                        repo,
                        logger,
                        eval_limit,
                    )
                    if eval_warn:
                        warnings.append(eval_warn)

                email_ok = True
                if not args.skip_email:
                    pending_remaining = repo.get_stats().by_status.get(
                        OfferStatus.PENDING_EVALUATION.value, 0
                    )
                    run_summary = RunSummary(
                        new_pending=new_pending,
                        evaluated_ok=eval_done,
                        evaluated_failed=eval_failed,
                        pending_remaining=pending_remaining,
                        warnings=tuple(warnings),
                    )
                    email_ok = _run_reporting(
                        settings,
                        repo,
                        logger,
                        run_summary,
                        dry_run=args.dry_run_email,
                        send_empty=args.send_empty or settings.send_empty_report,
                    )

                _log_stats(repo, logger)
                return 0 if (scrape_ok and eval_ok and email_ok) else 1
    except JobRadarError as exc:
        logger.error("Blad wykonania: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())