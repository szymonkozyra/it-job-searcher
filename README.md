# it-job-searcher
Automated local Python ETL pipeline for monitoring Junior, Intern, and Entry-Level IT job postings in Poland. It separates deterministic scraping, deduplication, and rule-based filtering from batched Google Gemini LLM evaluation, reducing quota usage and ensuring predictable behavior before sending transactional summaries of job opportunities by email.

## Key Features
- **Multi-source scraping with failure isolation**: Collects listings from Just Join IT, No Fluff Jobs, and Bulldogjob. A single portal failure logs a warning without aborting the run.
- **Zero-cost pre-filter and detail-fetch guard**: Rejects outdated, expired, unpaid, sales/call-center, 24/7 or night shift (handling negations), senior, `> 1 year` experience, and disallowed location listings before fetching details or spending LLM tokens.
- **Deduplication and manual exclusions**: Imports already-applied offers from TXT/CSV matching canonical URL or normalized `company|title`. Cross-source deduplication uses the same fingerprint.
- **SQLite WAL persistence and backfill**: Automatic schema migration (`detail_version`, `detail_attempts`), transactional per-batch evaluation commits, and JJI/NFJ detail backfill (up to 2 attempts; marks 404/410 or expired `validThrough` as `PREFILTERED_OUT`).
- **Resilient Gemini evaluation**: Structured Outputs, fallback model rotation, circuit breaker cooldowns (up to 3 rounds), HTTP 429 retry-delay parsing, daily quota detection, and recursive batch splitting on truncation, schema errors, safety blocks, or batch timeouts (including HTTP 504). Empty `mid`-only postings are skipped.
- **Transactional SMTP reporting**: Generates UTF-8 plain-text and inline-CSS HTML digests, supports `--dry-run-email` previews, and updates `reported_at` only after SMTP succeeds.

## Preview
### Pipeline run (scraping & filtering)
![Terminal output showing sequential portal scraping and offer counts](docs/images/cli-scraping-run.png)

### HTML email digest
![Preview of the generated HTML job report](docs/images/email-report-preview.png)

## Security & Reliability
- **Prompt-injection mitigation**: Wraps untrusted listings in `<OFFERS_JSON>...</OFFERS_JSON>` with closing-tag escaping, 50 KiB profile cap, strict Pydantic schema validation, exact `offer_id` matching, and defense-in-depth guards for empty descriptions.
- **HTTP / SSRF hardening**: Per-source host allowlists, `follow_redirects=False` with manual GET-only redirect checks (max 5 hops), slug regex validation, 10 MiB streaming response limit, and WAF/challenge fast-fail detection (`cf-mitigated`, `x-datadome`, challenge markers).
- **Email, DB, and secret hygiene**: HTML escaping (`quote=True`), `http`/`https` link allowlisting, CRLF header stripping, TLS verification via `ssl.create_default_context()`, parameterized SQLite queries, `SecretStr` config validation, `SecretRedactingFormatter` masking (literal secrets, `AIza...` keys, query/`.env`/YAML pairs, JSON/dict/escaped JSON keys, and `Authorization: Bearer/Basic` headers), redacted `STDERR`/`STDOUT` capture in `scheduler.log` (including sensitive Pydantic `input_value` lines), and `.gitignore` exclusion of `.env`, `data/*`, `logs/*`, and `*.db*`.
- **Concurrency and fault tolerance**: Cross-platform single-instance lock (`msvcrt` on Windows, `fcntl` on POSIX), `tenacity` HTTP retries with jitter and `Retry-After` support, SMTP retries for transient errors, and per-batch persistence to survive mid-run quota exhaustion.

## Tech Stack & Structure
- **Core**: Python `>=3.11`, `pydantic[email]`, `pydantic-settings`, `httpx`, `tenacity`, `beautifulsoup4`, `google-genai`.
- **Stdlib & tooling**: `sqlite3` (WAL), `smtplib`/`ssl`, `logging` (`RotatingFileHandler`), `argparse`, `zoneinfo`, `unittest`; `ruff` and `mypy` (`strict = true`) configured in `pyproject.toml`.
- **Automation & CI**: PowerShell, Windows Task Scheduler, and GitHub Actions (`.github/workflows/tests.yml` running offline unit tests on Python `3.12` on push/PR to `main`).

| Path | Responsibility |
| --- | --- |
| `src/job_searcher/` | Pipeline orchestration (`main.py`), Pydantic config/models (`config.py`, `models.py`, `exceptions.py`), logging (`logging_setup.py`), normalization & filtering (`text_utils.py`, `exclusions.py`, `prefilter.py`), SQLite (`repository.py`), Gemini (`evaluator.py`), email (`reporter.py`, `notifier.py`). |
| `src/job_searcher/scrapers/` | `HttpFetcher`, WAF/SSRF guards, HTML/JSON helpers, isolation runner (`base.py`), and portal scrapers (`justjoinit.py`, `nofluffjobs.py`, `bulldogjob.py`). |
| `scripts/` | Task Scheduler setup/wrapper (`setup_task.ps1`, `run_job_searcher.ps1` with redacted `STDERR`/failure-`STDOUT` capture and 2 MB log rotation) and live diagnostic probes (`probe_sources.py`, `probe_jji_and_extras.py`, `verify_stage3b.py`). |
| `.github/workflows/` | Offline GitHub Actions test workflow (`tests.yml`). |
| `data/` | Anonymized templates (`candidate_profile.example.md`, `excluded_offers.example.txt`). |
| `tests/` | 8 offline `unittest` modules (50 tests). |

**SQLite tables (`repository.py`)**: `offers` (lifecycle states: `PENDING_EVALUATION`, `PREFILTERED_OUT`, `EXCLUDED`, `DUPLICATE_CROSS_SOURCE`, `EVALUATED` with `A`/`B`/`REJECT` and `reported_at`) and `manual_exclusions`.

## Quick Start (Windows PowerShell)
```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-lock.txt
pip install --no-deps -e .

Copy-Item .env.example .env
Copy-Item data\candidate_profile.example.md data\candidate_profile.md
Copy-Item data\excluded_offers.example.txt data\excluded_offers.txt

job-searcher --list-models
job-searcher --import-exclusions
job-searcher --test-email
job-searcher --dry-run-email
```

## Configuration (`.env`)
- **Required**: `GEMINI_API_KEY`, `SMTP_USERNAME`, `SMTP_PASSWORD` (16-char Google App Password for Gmail), `EMAIL_TO`.
- **Key defaults**: `GEMINI_MODEL=gemini-3.7-flash`, `GEMINI_FALLBACK_MODELS=gemini-3.5-flash,gemini-3.8-flash`, `GEMINI_BATCH_SIZE=3`, `ENABLED_SOURCES=justjoinit,nofluffjobs,bulldogjob`, `TARGET_CITIES=lublin,radom`, `INCLUDE_REMOTE=true`, `ALLOW_WARSAW_HYBRID=true`, `MAX_OFFER_AGE_HOURS=72`, `MAX_LLM_EVALUATIONS_PER_RUN=60`, `CROSS_SOURCE_DEDUP_DAYS=30`, `SMTP_HOST=smtp.gmail.com`, `SMTP_PORT=587` (`starttls`), `MAX_OFFERS_PER_REPORT=50`.
- See `.env.example` and `src/job_searcher/config.py` for all options and validation bounds.

## CLI & Windows Scheduling
| Flag | Description |
| --- | --- |
| `--list-models` | List Gemini `generateContent` models accessible with `GEMINI_API_KEY`. |
| `--import-exclusions [PLIK]` | Import TXT/CSV exclusion list into SQLite (defaults to `EXCLUSIONS_FILE`). |
| `--test-email` | Send a standalone SMTP test email without touching SQLite. |
| `--stats` | Log database counts by status and section. |
| `--backfill-only` | Re-prefilter and backfill incomplete JJI/NFJ `PENDING_EVALUATION` rows. |
| `--eval-only` / `--skip-eval` | Run only LLM evaluation (+ reporting), or skip LLM evaluation. |
| `--report-only` / `--skip-email` | Send report from unreported `A`/`B` offers, or skip SMTP delivery. |
| `--dry-run-email` | Save preview to `logs/last_report.html` and `.txt` without sending or marking `reported_at`. |
| `--send-empty` / `--eval-limit N` | Send report with 0 offers / override `MAX_LLM_EVALUATIONS_PER_RUN`. |

Exit codes: `0` success, `1` runtime/phase failure (all scrapers failed, quota/eval/SMTP error, lock held), `2` invalid CLI args or `.env`.

Register daily unattended execution (wrapper writes start/end entries, redacted `STDERR`, and `STDOUT` on non-zero exit to `logs/scheduler.log` with 2 MB rotation; defaults: `-TaskName "IT-Job-Searcher-Daily"`, `-RunAt "09:15"`):

```powershell
.\scripts\setup_task.ps1
.\scripts\setup_task.ps1 -RunAt "10:00"
.\scripts\setup_task.ps1 -Uninstall
```

## Tests
```powershell
python -m unittest discover -s tests -v
```

Runs 50 unit tests across 8 modules (`test_logging_setup`, `test_scrapers_base`, `test_nofluffjobs`, `test_stage2`, `test_stage3b_scrapers`, `test_stage4_evaluator`, `test_stage5_reporting`, `test_stage6_backfill_and_filters`) fully offline using mocked HTTP/Gemini/SMTP clients and temporary SQLite databases. The same suite runs automatically in GitHub Actions (`.github/workflows/tests.yml`) on every push and pull request to `main`.