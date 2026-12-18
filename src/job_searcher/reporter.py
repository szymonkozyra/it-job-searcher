"""Budowanie raportow e-mail (plain-text + HTML inline CSS) z ofert sekcji A i B."""

import html
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from job_searcher.models import EvaluatedOffer, OfferSection, WorkMode, utc_now

_MAX_HTML_BYTES = 95_000  # Bezpieczny margines ponizej progu przycinania Gmail (~102 KB).
_HEADER_CTRL_RE = re.compile(r"[\r\n\t]+")
_MULTI_SPACE_RE = re.compile(r"\s{2,}")

_WORK_MODE_LABELS: dict[WorkMode, str] = {
    WorkMode.REMOTE: "Zdalna",
    WorkMode.HYBRID: "Hybryda",
    WorkMode.ONSITE: "Stacjonarna",
    WorkMode.UNKNOWN: "Do weryfikacji",
}


@dataclass(frozen=True)
class RunSummary:
    """Podsumowanie przebiegu pipeline do dolaczenia w raporcie."""

    new_pending: int = 0
    evaluated_ok: int = 0
    evaluated_failed: int = 0
    pending_remaining: int = 0
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class RenderedReport:
    """Gotowa tresc wiadomosci oraz klucze ofert uwzglednionych w raporcie."""

    subject: str
    text_body: str
    html_body: str
    included_keys: tuple[str, ...]
    count_a: int
    count_b: int
    total_available: int
    generated_at: datetime


def _get_display_tz() -> tzinfo:
    try:
        return ZoneInfo("Europe/Warsaw")
    except ZoneInfoNotFoundError:
        return datetime.now().astimezone().tzinfo or timezone.utc


def _sanitize_header(value: str) -> str:
    cleaned = _HEADER_CTRL_RE.sub(" ", value)
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned).strip()
    return cleaned


def _safe_href(raw_url: str) -> str | None:
    candidate = raw_url.strip()
    if not candidate:
        return None
    parts = urlsplit(candidate)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return None
    return candidate


def _esc(value: str) -> str:
    return html.escape(value, quote=True)


def _format_dt(value: datetime | None, tz: tzinfo) -> str:
    if value is None:
        return "brak daty"
    aware = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
    return aware.astimezone(tz).strftime("%Y-%m-%d %H:%M")


def _format_exp_years(years: float | None) -> str | None:
    if years is None:
        return None
    if years == 0:
        return "0 lat"
    if years == 1:
        return "1 rok"
    return f"{years:g} lat"


def _sort_offers(offers: Sequence[EvaluatedOffer]) -> list[EvaluatedOffer]:
    def sort_key(item: EvaluatedOffer) -> tuple[int, int, float]:
        section_rank = 0 if item.evaluation.section == OfferSection.SECTION_A else 1
        ref_dt = item.offer.published_at or item.offer.fetched_at
        return (section_rank, -item.evaluation.score, -ref_dt.timestamp())

    return sorted(
        (item for item in offers if item.evaluation.section in (OfferSection.SECTION_A, OfferSection.SECTION_B)),
        key=sort_key,
    )


def _render_offer_text(idx: int, item: EvaluatedOffer, tz: tzinfo) -> str:
    offer = item.offer
    ev = item.evaluation
    locs = ", ".join(offer.locations) if offer.locations else "nie podano"
    mode = _WORK_MODE_LABELS.get(offer.work_mode, "Do weryfikacji")
    exp = _format_exp_years(ev.detected_experience_years)

    meta_parts = [
        offer.company,
        offer.source.value,
        mode,
        locs,
        _format_dt(offer.published_at, tz),
    ]
    if offer.salary_text:
        meta_parts.append(f"Stawka: {offer.salary_text}")
    if exp:
        meta_parts.append(f"Doswiadczenie: {exp}")

    lines = [
        f"{idx}. [{ev.section.value} | {ev.score}/10] {offer.title}",
        f"   {' | '.join(meta_parts)}",
        f"   Link: {str(offer.url)}",
        f"   Uzasadnienie: {ev.justification}",
    ]
    if ev.missing_skills:
        lines.append(f"   Braki/do weryfikacji: {', '.join(ev.missing_skills[:12])}")
    return "\n".join(lines)


def _render_offer_html(item: EvaluatedOffer, tz: tzinfo) -> str:
    offer = item.offer
    ev = item.evaluation
    is_a = ev.section == OfferSection.SECTION_A
    accent = "#0f766e" if is_a else "#b45309"
    badge_bg = "#ccfbf1" if is_a else "#fef3c7"
    badge_fg = "#115e59" if is_a else "#92400e"

    safe_url = _safe_href(str(offer.url))
    title_html = _esc(offer.title)
    if safe_url is not None:
        title_block = (
            f'<a href="{_esc(safe_url)}" '
            f'style="color:#0f172a;text-decoration:none;font-size:15px;font-weight:700;">'
            f"{title_html}</a>"
        )
    else:
        title_block = f'<span style="color:#0f172a;font-size:15px;font-weight:700;">{title_html}</span>'

    locs = ", ".join(offer.locations) if offer.locations else "nie podano"
    mode = _WORK_MODE_LABELS.get(offer.work_mode, "Do weryfikacji")
    exp = _format_exp_years(ev.detected_experience_years)

    meta_items = [
        f"<strong>{_esc(offer.company)}</strong>",
        _esc(offer.source.value),
        _esc(mode),
        _esc(locs),
        _esc(_format_dt(offer.published_at, tz)),
    ]
    if offer.salary_text:
        meta_items.append(f"<strong>{_esc(offer.salary_text)}</strong>")
    if exp:
        meta_items.append(f"Wymagane: {_esc(exp)}")

    missing_html = ""
    if ev.missing_skills:
        pills = " ".join(
            '<span style="display:inline-block;margin:2px 4px 2px 0;padding:2px 7px;'
            'background:#f1f5f9;color:#334155;border-radius:10px;font-size:11px;">'
            f"{_esc(skill)}</span>"
            for skill in ev.missing_skills[:12]
        )
        missing_html = (
            '<div style="margin-top:8px;font-size:12px;color:#475569;">'
            f"<strong>Braki / do weryfikacji:</strong> {pills}</div>"
        )

    link_footer = ""
    if safe_url is not None:
        link_footer = (
            f'<div style="margin-top:8px;">'
            f'<a href="{_esc(safe_url)}" '
            f'style="color:{accent};font-size:12px;font-weight:600;text-decoration:underline;">'
            f"Otworz ogloszenie &rarr;</a></div>"
        )

    return (
        f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
        f'style="margin-bottom:12px;border:1px solid #e2e8f0;border-left:4px solid {accent};'
        f'border-radius:6px;background:#ffffff;">'
        f'<tr><td style="padding:12px 14px;">'
        f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr>'
        f'<td style="vertical-align:top;">{title_block}</td>'
        f'<td style="vertical-align:top;text-align:right;white-space:nowrap;padding-left:10px;">'
        f'<span style="display:inline-block;padding:3px 9px;border-radius:12px;'
        f'background:{badge_bg};color:{badge_fg};font-size:12px;font-weight:700;">'
        f"{_esc(ev.section.value)} &middot; {ev.score}/10</span></td>"
        f"</tr></table>"
        f'<div style="margin-top:5px;font-size:12px;color:#475569;line-height:1.45;">'
        f"{' &bull; '.join(meta_items)}</div>"
        f'<div style="margin-top:8px;font-size:13px;color:#1e293b;line-height:1.5;">'
        f"{_esc(ev.justification)}</div>"
        f"{missing_html}{link_footer}"
        f"</td></tr></table>"
    )


def _assemble_text(
    *,
    subject: str,
    generated_label: str,
    selected: Sequence[EvaluatedOffer],
    total_available: int,
    summary: RunSummary,
    tz: tzinfo,
) -> str:
    sec_a = [x for x in selected if x.evaluation.section == OfferSection.SECTION_A]
    sec_b = [x for x in selected if x.evaluation.section == OfferSection.SECTION_B]
    lines: list[str] = [
        subject,
        f"Wygenerowano: {generated_label}",
        f"Nowe oferty w raporcie: Sekcja A = {len(sec_a)}, Sekcja B = {len(sec_b)} "
        f"(dostepne lacznie: {total_available})",
        f"Pipeline: nowe_do_LLM={summary.new_pending}, ocenione={summary.evaluated_ok}, "
        f"nieudane_LLM={summary.evaluated_failed}, pozostalo_PENDING={summary.pending_remaining}",
    ]

    if summary.warnings:
        lines.append("")
        lines.append("OSTRZEZENIA:")
        for warn in summary.warnings:
            lines.append(f"- {warn}")

    if not selected:
        lines.append("")
        lines.append("Brak nowych ofert z sekcji A/B do zaraportowania.")
    if sec_a:
        lines.append("")
        lines.append("=== SEKCJA A: NAJLEPSZE DOPASOWANIA ===")
        for idx, item in enumerate(sec_a, start=1):
            lines.append(_render_offer_text(idx, item, tz))
            lines.append("")
    if sec_b:
        lines.append("")
        lines.append("=== SEKCJA B: DO WERYFIKACJI / CZESCIOWE DOPASOWANIE ===")
        for idx, item in enumerate(sec_b, start=1):
            lines.append(_render_offer_text(idx, item, tz))
            lines.append("")

    remaining = total_available - len(selected)
    if remaining > 0:
        lines.append(
            f"Uwaga: {remaining} kolejnych ofert oczekuje w bazie (zostana wyslane w nastepnym raporcie)."
        )
    if summary.pending_remaining > 0:
        lines.append(
            f"Uwaga: {summary.pending_remaining} ofert nadal ma status PENDING_EVALUATION."
        )

    models_used = sorted({item.evaluation.model_used for item in selected if item.evaluation.model_used})
    if models_used:
        lines.append(f"Modele AI: {', '.join(models_used)}")
    return "\n".join(lines).strip() + "\n"


def _assemble_html(
    *,
    generated_label: str,
    selected: Sequence[EvaluatedOffer],
    total_available: int,
    summary: RunSummary,
    tz: tzinfo,
) -> str:
    sec_a = [x for x in selected if x.evaluation.section == OfferSection.SECTION_A]
    sec_b = [x for x in selected if x.evaluation.section == OfferSection.SECTION_B]

    warnings_html = ""
    if summary.warnings:
        warn_items = "".join(f"<li>{_esc(w)}</li>" for w in summary.warnings)
        warnings_html = (
            '<div style="margin:14px 0;padding:10px 14px;background:#fef2f2;'
            'border:1px solid #fecaca;border-radius:6px;color:#991b1b;font-size:13px;">'
            f'<strong>Ostrzezenia z przebiegu:</strong><ul style="margin:6px 0 0 18px;padding:0;">'
            f"{warn_items}</ul></div>"
        )

    body_blocks: list[str] = []
    if not selected:
        body_blocks.append(
            '<p style="font-size:14px;color:#475569;">'
            "Brak nowych ofert z sekcji A/B do zaraportowania.</p>"
        )
    if sec_a:
        body_blocks.append(
            f'<h2 style="margin:18px 0 10px 0;font-size:16px;color:#0f766e;'
            f'border-bottom:2px solid #99f6e4;padding-bottom:4px;">'
            f"Sekcja A: Najlepsze dopasowania ({len(sec_a)})</h2>"
        )
        body_blocks.extend(_render_offer_html(item, tz) for item in sec_a)
    if sec_b:
        body_blocks.append(
            f'<h2 style="margin:20px 0 10px 0;font-size:16px;color:#b45309;'
            f'border-bottom:2px solid #fde68a;padding-bottom:4px;">'
            f"Sekcja B: Do weryfikacji ({len(sec_b)})</h2>"
        )
        body_blocks.extend(_render_offer_html(item, tz) for item in sec_b)

    notes: list[str] = []
    remaining = total_available - len(selected)
    if remaining > 0:
        notes.append(
            f"{remaining} kolejnych ofert A/B pozostaje w bazie i trafi do nastepnego raportu."
        )
    if summary.pending_remaining > 0:
        notes.append(
            f"{summary.pending_remaining} ofert nadal czeka w kolejce PENDING_EVALUATION."
        )
    models_used = sorted({item.evaluation.model_used for item in selected if item.evaluation.model_used})
    if models_used:
        notes.append(f"Modele AI: {', '.join(models_used)}")
    notes_html = "<br>".join(_esc(n) for n in notes)

    return (
        '<!DOCTYPE html><html lang="pl"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"></head>'
        '<body style="margin:0;padding:16px;background:#f8fafc;'
        "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;"
        'color:#0f172a;">'
        '<div style="max-width:720px;margin:0 auto;">'
        '<div style="background:#0f172a;color:#f8fafc;padding:16px 20px;border-radius:8px;">'
        '<div style="font-size:18px;font-weight:700;">IT Job Searcher: Raport ofert</div>'
        f'<div style="margin-top:4px;font-size:12px;color:#cbd5e1;">'
        f"Wygenerowano: {_esc(generated_label)} | "
        f"Sekcja A: <strong>{len(sec_a)}</strong> | "
        f"Sekcja B: <strong>{len(sec_b)}</strong></div>"
        f'<div style="margin-top:4px;font-size:11px;color:#94a3b8;">'
        f"Nowe do LLM: {summary.new_pending} | Ocenione: {summary.evaluated_ok} | "
        f"Nieudane: {summary.evaluated_failed} | Kolejka PENDING: {summary.pending_remaining}"
        f"</div></div>"
        f"{warnings_html}"
        f"{''.join(body_blocks)}"
        '<div style="margin-top:18px;padding-top:10px;border-top:1px solid #cbd5e1;'
        'font-size:11px;color:#64748b;line-height:1.5;">'
        f"{notes_html}</div>"
        "</div></body></html>"
    )


def build_report(
    offers: Sequence[EvaluatedOffer],
    *,
    subject_prefix: str = "[IT Job Searcher]",
    run_summary: RunSummary | None = None,
    max_offers: int = 50,
    now: datetime | None = None,
) -> RenderedReport:
    """Buduje raport HTML + plain-text z limitem liczby kart i rozmiaru HTML."""
    summary = run_summary or RunSummary()
    tz = _get_display_tz()
    generated_at = now or utc_now()
    generated_local = generated_at.astimezone(tz)
    generated_label = generated_local.strftime("%Y-%m-%d %H:%M")

    sorted_offers = _sort_offers(offers)
    capped_candidates = sorted_offers[: max(1, max_offers)] if sorted_offers else []
    selected: list[EvaluatedOffer] = []

    for item in capped_candidates:
        trial = [*selected, item]
        trial_html = _assemble_html(
            generated_label=generated_label,
            selected=trial,
            total_available=len(sorted_offers),
            summary=summary,
            tz=tz,
        )
        if selected and len(trial_html.encode("utf-8")) > _MAX_HTML_BYTES:
            break
        selected.append(item)

    count_a = sum(1 for x in selected if x.evaluation.section == OfferSection.SECTION_A)
    count_b = sum(1 for x in selected if x.evaluation.section == OfferSection.SECTION_B)
    date_part = generated_local.strftime("%Y-%m-%d")
    subject = _sanitize_header(
        f"{subject_prefix} {date_part}: A={count_a}, B={count_b}"
    )

    text_body = _assemble_text(
        subject=subject,
        generated_label=generated_label,
        selected=selected,
        total_available=len(sorted_offers),
        summary=summary,
        tz=tz,
    )
    html_body = _assemble_html(
        generated_label=generated_label,
        selected=selected,
        total_available=len(sorted_offers),
        summary=summary,
        tz=tz,
    )

    return RenderedReport(
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        included_keys=tuple(item.offer.dedup_key for item in selected),
        count_a=count_a,
        count_b=count_b,
        total_available=len(sorted_offers),
        generated_at=generated_at,
    )


def build_test_report(subject_prefix: str = "[IT Job Searcher]") -> RenderedReport:
    """Buduje prosty e-mail testowy do weryfikacji konfiguracji SMTP."""
    now = utc_now()
    tz = _get_display_tz()
    stamp = now.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S")
    subject = _sanitize_header(f"{subject_prefix} Test konfiguracji SMTP ({stamp})")
    text_body = (
        f"Test polaczenia SMTP zakonczony powodzeniem.\n"
        f"Czas wysylki: {stamp}\n"
        "Ten e-mail nie modyfikuje bazy ofert ani znacznikow reported_at.\n"
    )
    html_body = (
        '<!DOCTYPE html><html lang="pl"><head><meta charset="utf-8"></head>'
        '<body style="font-family:Arial,sans-serif;color:#0f172a;padding:16px;">'
        '<div style="max-width:560px;padding:16px;border:1px solid #cbd5e1;border-radius:8px;">'
        '<h2 style="margin:0 0 8px 0;color:#0f766e;">Test SMTP zakonczony sukcesem</h2>'
        f'<p style="margin:0 0 6px 0;">Czas wysylki: <strong>{_esc(stamp)}</strong></p>'
        '<p style="margin:0;font-size:12px;color:#475569;">'
        "Ten e-mail nie modyfikuje bazy ofert ani znacznikow reported_at.</p>"
        "</div></body></html>"
    )
    return RenderedReport(
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        included_keys=(),
        count_a=0,
        count_b=0,
        total_available=0,
        generated_at=now,
    )


def save_report_preview(report: RenderedReport, output_dir: Path) -> tuple[Path, Path]:
    """Zapisuje podglad raportu do plikow last_report.html oraz last_report.txt."""
    output_dir.mkdir(parents=True, exist_ok=True)
    html_path = output_dir / "last_report.html"
    text_path = output_dir / "last_report.txt"
    html_path.write_text(report.html_body, encoding="utf-8")
    text_path.write_text(report.text_body, encoding="utf-8")
    return (html_path, text_path)