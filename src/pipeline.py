from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional, Protocol

from .article_extractor import extract_article
from .config import Settings
from .http_client import ResilientHttpClient
from .mailer import GmailMailer, build_subject
from .models import EpochItem, ExtractedContent, RunStats, SummaryResult, utc_now
from .sources import fetch_all_sources
from .state import AlertState, parse_iso_datetime
from .summarizer import ArticleSummarizer


class StateBackend(Protocol):
    def load(self) -> AlertState: ...

    def save(self, state: AlertState) -> bool: ...


FetchSourcesFn = Callable[[ResilientHttpClient, Settings], tuple[list[EpochItem], dict[str, str]]]
ExtractArticleFn = Callable[[EpochItem, Optional[ResilientHttpClient]], ExtractedContent]


def _cooldown_elapsed(last_alerted_iso: str | None, *, now: datetime, cooldown_hours: int) -> bool:
    if not last_alerted_iso:
        return True
    parsed = parse_iso_datetime(last_alerted_iso)
    if parsed is None:
        return True
    return (now.astimezone(timezone.utc) - parsed) >= timedelta(hours=cooldown_hours)


def _has_newer_update(item: EpochItem, seen_entry: dict[str, Any]) -> bool:
    if item.updated_at is None:
        return False
    item_updated = item.updated_at.astimezone(timezone.utc)
    stored_updated = parse_iso_datetime(seen_entry.get("updated_at"))
    if stored_updated is not None:
        return item_updated > stored_updated
    stored_published = parse_iso_datetime(seen_entry.get("published_at"))
    if stored_published is not None:
        return item_updated > stored_published
    return False


def is_item_stale(
    item: EpochItem,
    *,
    now: datetime,
    max_item_age_days: int,
    is_update: bool = False,
) -> bool:
    """Check whether an item is older than max_item_age_days, respecting date_only midnight UTC."""
    if max_item_age_days <= 0:
        return False
    ref_dt = item.updated_at if (is_update and item.updated_at is not None) else item.published_at
    if ref_dt is None:
        return False
    ref_utc = ref_dt.astimezone(timezone.utc)
    now_utc = now.astimezone(timezone.utc)
    if item.date_only:
        return (now_utc.date() - ref_utc.date()).days > max_item_age_days
    return (now_utc - ref_utc) > timedelta(days=max_item_age_days)


def _oldest_first_sort_key(
    candidate: tuple[EpochItem, bool],
    now_utc: datetime,
) -> tuple[float, str]:
    item, is_update = candidate
    ref_dt = item.updated_at if (is_update and item.updated_at is not None) else item.published_at
    ts = ref_dt.astimezone(timezone.utc).timestamp() if ref_dt is not None else now_utc.timestamp()
    return (ts, item.id)


def _enabled_sources(settings: Settings) -> list[str]:
    sources = ["epoch_atom"]
    if settings.include_substack_brief:
        sources.append("epoch_substack")
    return sources


def run_alert_cycle(
    settings: Settings,
    *,
    state: AlertState | None = None,
    state_store: StateBackend | None = None,
    http_client: ResilientHttpClient | None = None,
    summarizer: ArticleSummarizer | None = None,
    mailer: GmailMailer | None = None,
    fetch_sources_fn: FetchSourcesFn | None = None,
    extract_article_fn: ExtractArticleFn | None = None,
    now: datetime | None = None,
    baseline_only: bool = False,
) -> RunStats:
    """Execute one Epoch AI alert cycle: fetch -> baseline/filter -> extract -> summarize -> email -> persist."""
    stats = RunStats()

    if settings.alerts_paused:
        print("Alerts are paused (ALERTS_PAUSED=true); skipping run.", flush=True)
        return stats

    now_utc = (now or utc_now()).astimezone(timezone.utc)
    loaded_state = (
        state if state is not None else (state_store.load() if state_store is not None else AlertState())
    )
    # Never mutate a caller-supplied AlertState during dry runs.
    active_state = AlertState.from_dict(loaded_state.to_dict()) if settings.dry_run else loaded_state
    active_summarizer = summarizer if summarizer is not None else ArticleSummarizer(settings)
    active_fetch = fetch_sources_fn or fetch_all_sources
    active_extract = extract_article_fn or extract_article

    with ExitStack() as stack:
        if http_client is None:
            active_http = stack.enter_context(ResilientHttpClient(timeout=settings.request_timeout_seconds))
        else:
            active_http = http_client

        active_mailer = mailer
        if active_mailer is not None and not settings.dry_run and not baseline_only:
            if hasattr(active_mailer, "__enter__") and hasattr(active_mailer, "__exit__"):
                stack.enter_context(active_mailer)

        items, source_errors = active_fetch(active_http, settings)
        stats.fetched = len(items)

        items_by_source: dict[str, list[EpochItem]] = {}
        for item in items:
            items_by_source.setdefault(item.source, []).append(item)

        enabled = _enabled_sources(settings)
        # Include any unexpected extra source present in fetched items (defensive)
        for src in items_by_source:
            if src not in enabled:
                enabled.append(src)

        candidates: list[tuple[EpochItem, bool]] = []
        seen_in_cycle: set[str] = set()

        for source in enabled:
            if source in source_errors:
                err_text = source_errors[source]
                stats.errors.append(f"{source}: {err_text}")
                failures = active_state.record_source_failure(source, err_text, now_utc)
                print(
                    f"[{source}] FETCH FAILED (consecutive={failures}): {err_text}",
                    flush=True,
                )
                health = active_state.get_source_health(source)
                if failures >= settings.health_alert_threshold and _cooldown_elapsed(
                    health.get("last_health_alert_at"),
                    now=now_utc,
                    cooldown_hours=settings.health_alert_cooldown_hours,
                ):
                    if settings.dry_run or baseline_only or active_mailer is None:
                        print(f"[{source}] [dry-run] Would send health alert", flush=True)
                    else:
                        try:
                            active_mailer.send_health_alert(
                                source,
                                failures,
                                err_text,
                                cooldown_hours=settings.health_alert_cooldown_hours,
                                now=now_utc,
                            )
                            active_state.mark_health_alert_sent(source, now_utc)
                            print(f"[{source}] Health alert email sent", flush=True)
                        except Exception as mail_exc:
                            msg = f"{source} health alert mail failed: {mail_exc}"
                            stats.errors.append(msg)
                            print(f"[{source}] {msg}", flush=True)
                continue

            # Source succeeded
            was_alert_active, prior_failures = active_state.record_source_success(source, now_utc)
            if was_alert_active:
                if settings.dry_run or baseline_only or active_mailer is None:
                    print(f"[{source}] [dry-run] Would send recovery email", flush=True)
                else:
                    try:
                        active_mailer.send_recovery_alert(
                            source,
                            previous_failures=prior_failures,
                            now=now_utc,
                        )
                        active_state.mark_recovery_alert_sent(source)
                        print(f"[{source}] Recovery email sent", flush=True)
                    except Exception as mail_exc:
                        msg = f"{source} recovery alert mail failed: {mail_exc}"
                        stats.errors.append(msg)
                        print(f"[{source}] {msg}", flush=True)

            src_items = items_by_source.get(source, [])

            # Per-source first-run baselining (or explicit --baseline)
            if baseline_only or not active_state.is_baselined(source):
                if source == "epoch_atom" and not src_items and not baseline_only:
                    print(f"[{source}] Returned 0 items on first run; deferring baselining", flush=True)
                    continue
                added = 0
                for item in src_items:
                    if not active_state.is_seen(item.id):
                        if not settings.dry_run:
                            active_state.mark_seen(item, status="baseline", now=now_utc)
                        added += 1
                if not settings.dry_run:
                    active_state.mark_baselined(source)
                stats.baselined += added
                prefix = "[dry-run] Would baseline" if settings.dry_run else "Baselined"
                print(
                    f"[{source}] {prefix} {added} existing items (total fetched={len(src_items)})",
                    flush=True,
                )
                continue

            # Already baselined: detect new items (and optional updated items)
            new_for_source = 0
            for item in src_items:
                if item.id in seen_in_cycle:
                    continue
                seen_in_cycle.add(item.id)

                existing = active_state.get_seen(item.id)
                if existing is None:
                    candidates.append((item, False))
                    new_for_source += 1
                elif settings.alert_on_updates and _has_newer_update(item, existing):
                    candidates.append((item, True))
                    new_for_source += 1
                else:
                    stats.skipped_seen += 1

            print(
                f"[{source}] OK: total={len(src_items)}, candidates={new_for_source}",
                flush=True,
            )

        # Filter stale items before ordering & capping
        fresh_candidates: list[tuple[EpochItem, bool]] = []
        for item, is_update in candidates:
            if is_item_stale(
                item,
                now=now_utc,
                max_item_age_days=settings.max_item_age_days,
                is_update=is_update,
            ):
                if not settings.dry_run:
                    active_state.mark_seen(item, status="stale_skipped", now=now_utc)
                stats.skipped_stale += 1
                print(
                    f"[{item.source}] Skipped stale item ({item.published_at.date() if item.published_at else 'unknown'}): {item.id}",
                    flush=True,
                )
                continue
            fresh_candidates.append((item, is_update))

        # Send oldest-first up to settings.max_items_per_run
        ordered_candidates = sorted(
            fresh_candidates,
            key=lambda cand: _oldest_first_sort_key(cand, now_utc),
        )

        max_per_run = max(0, settings.max_items_per_run)
        batch = ordered_candidates[:max_per_run]
        if len(ordered_candidates) > max_per_run:
            print(
                f"Reached max_items_per_run ({max_per_run}); deferring "
                f"{len(ordered_candidates) - max_per_run} remaining item(s) to next run.",
                flush=True,
            )

        for item, is_update in batch:
            try:
                extracted = active_extract(item, active_http)
            except Exception as exc:
                print(f"[{item.source}] Extraction error for {item.id}: {exc}; using fallback", flush=True)
                extracted = ExtractedContent(
                    text=item.feed_summary,
                    word_count=len(item.feed_summary.split()) if item.feed_summary else 0,
                    extraction_method="feed_summary_only" if item.feed_summary else "link_only",
                )

            summary: SummaryResult = active_summarizer.summarize(item, extracted)
            subject = build_subject(item, is_update=is_update)

            if settings.dry_run or active_mailer is None:
                print(
                    f"[dry-run] WOULD SEND: {subject} | {item.url} | "
                    f"extraction={extracted.extraction_method} ({extracted.word_count}w) | "
                    f"summary={summary.method} ({summary.model or 'fallback'})",
                    flush=True,
                )
                continue

            try:
                active_mailer.send_item_alert(
                    item,
                    extracted,
                    summary,
                    is_update=is_update,
                    detected_at=now_utc,
                )
            except Exception as exc:
                err_msg = f"SMTP send failed for {item.id}: {exc}"
                stats.errors.append(err_msg)
                print(f"[{item.source}] {err_msg} (kept unseen for retry)", flush=True)
                continue

            # CRITICAL: Mark seen ONLY AFTER SMTP delivery succeeds!
            active_state.mark_seen(
                item,
                status="sent_update" if is_update else "sent",
                now=now_utc,
            )
            stats.sent += 1
            print(
                f"[{item.source}] SENT: {subject} | {item.url} | summary={summary.method}",
                flush=True,
            )

    if state_store is not None and not settings.dry_run:
        saved = state_store.save(active_state)
        print(f"State checkpoint saved={saved}", flush=True)

    return stats
