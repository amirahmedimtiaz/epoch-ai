# Epoch AI Email Alerts

Automated email alert service for new **Epoch AI** research publications, Data Insights, Reports, Gradient Updates, Papers, Updates, Podcasts, Topic Overviews, and Substack-exclusive **The Epoch Brief** newsletters.

## Monitored Sources

1. **Epoch AI Unified Atom Feed (`epoch_atom`)** — `https://epoch.ai/atom.xml` (enabled by default)
   - Covers Data Insights (`/data-insights/*`), Reports (`/publications/*`), Gradient Updates (`/gradient-updates/*`), Updates (`/latest/*`), Papers (`/MirrorCode`, `/frontiermath/*`, paper pages), Topic Overviews (`/publications/*-topic-overview`), and Epoch After Hours podcasts (`/epoch-after-hours/*`).
   - Full server-rendered Astro article text (including Data Insights `section-learn-more` Q&A/methodology, subtitles, and optional `arXiv` / `YouTube` links) is extracted directly from each page.
2. **Epoch AI Substack (`epoch_substack`)** — `https://epochai.substack.com/feed` (opt-in via `INCLUDE_SUBSTACK_BRIEF=true`, default `false`)
   - Strictly filtered to Substack-exclusive **The Epoch Brief** roundups so cross-posted `epoch.ai` articles never generate duplicate alerts.
   - Extracts full HTML directly from RSS `<content:encoded>` without extra HTTP fetches.
   - Disabled by default because Substack's Cloudflare WAF blocks GitHub Actions datacenter runner IPs with HTTP 403 challenges; enable `INCLUDE_SUBSTACK_BRIEF=true` only for local/residential runs (or subscribe directly to *The Epoch Brief* via Substack email).

## Architecture & Reliability

- **Scheduled polling:** GitHub Actions workflow ([`.github/workflows/epoch-alert.yml`](.github/workflows/epoch-alert.yml)) runs every **30 minutes** (`*/30 * * * *`) on Python 3.12 with an offline `pytest -q` gate before polling, plus `workflow_dispatch` support (`dry_run`, `max_items`).
- **Structured AI quick summaries with zero-drop fallback:** Uses the OpenAI Responses API (`gpt-5-nano`, `reasoning.effort=low`, `store=False`) — with optional custom `OPENAI_BASE_URL` Chat Completions fallback — to generate a grounded ~100–160 word summary (**Bottom Line**, **Key Takeaways**, **Why It Matters**). If `OPENAI_API_KEY` is missing or the API fails, alerts still deliver with a deterministic excerpt or link-only fallback.
- **Responsive Gmail HTML + plain-text cards:** Single reused `SMTP_SSL` session per run, deterministic `Message-ID` per canonical URL, category-colored badges, `Asia/Tokyo` (JST) + UTC timestamps (preserving date-only `YYYY-MM-DD` items without inventing clock times), and optional `arXiv PDF` / `Watch on YouTube` buttons.
- **Orphan state branch (`alert-state`):** Stores `state.json` outside `main` using atomic writes (`os.replace`), fast-forward pushes with exponential retry + conflict merge (never force-pushed), and hourly-bucketed `last_ok_at` timestamps when idle.
- **Zero-flood & zero-drop guarantees:**
  - **First-run per-source baselining:** On the first run for a source, all existing feed items are recorded as seen without emailing.
  - **Canonical URL deduplication:** Living Topic Overviews that bump `updated` do not re-alert by default (`ALERT_ON_UPDATES=false`).
  - **Stale-item guard:** Skips items older than `MAX_ITEM_AGE_DAYS` (default `14`, respecting date-only UTC midnight).
  - **Oldest-first delivery & strict seen-after-SMTP:** Delivers up to `MAX_ITEMS_PER_RUN` (default `10`) oldest-first and marks an item seen **only after** SMTP accepts it.
  - **Health & recovery alerts:** Sends a warning after `HEALTH_ALERT_THRESHOLD` (default `3`) consecutive fetch failures (at most once per `HEALTH_ALERT_COOLDOWN_HOURS`, default `6`), followed by an automatic recovery notice.

## Local Usage

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# Run offline unit tests
.venv/bin/python -m pytest -q

# Preview the latest 3 live Epoch AI posts (no emails sent, no state touched)
.venv/bin/python -m src.main --preview-latest 3 --out-dir /tmp/epoch-previews

# Dry-run an alert cycle against a local state file
.venv/bin/python -m src.main --dry-run --state-path state.json

# Explicitly baseline all current items into local state without emailing
.venv/bin/python -m src.main --baseline --state-path state.json
```

## GitHub Actions Configuration

### Required Repository Secrets

- `EMAIL_SENDER` — Gmail address sending alerts
- `EMAIL_PASSWORD` — Gmail App Password
- `EMAIL_RECEIVER` — recipient email(s), comma-separated
- `OPENAI_API_KEY` — optional for fallback-only mode, required for AI summaries

### Optional Repository Variables

- `ALERTS_PAUSED` — set to `true` to pause scheduled runs cleanly (manual `workflow_dispatch` still works for dry runs)
- `OPENAI_MODEL` — default `gpt-5-nano`
- `OPENAI_REASONING_EFFORT` — default `low`
- `OPENAI_MAX_OUTPUT_TOKENS` — default `1500`
- `OPENAI_BASE_URL` — optional OpenAI-compatible endpoint (e.g. OpenRouter)
- `INCLUDE_SUBSTACK_BRIEF` — default `false` (opt-in `true` for local/residential runs; Substack blocks GitHub Actions runner IPs)
- `ALERT_ON_UPDATES` — default `false` (set `true` to re-alert with `[Updated]` when `updated_at` advances)
- `MAX_ITEM_AGE_DAYS` — default `14`
- `DISPLAY_TIMEZONE` — default `Asia/Tokyo`

### First-Run Baselining & Pausing

- On the very first run against an empty `alert-state` branch, the workflow automatically baselines all current items from enabled sources (`epoch_atom` by default) into `state.json` without emailing. Subsequent runs email only newly published items.
- To pause scheduled alerts temporarily without disabling the workflow, set the repository variable `ALERTS_PAUSED=true`.
