from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Optional

from .article_extractor import extract_article
from .config import Settings, load_settings
from .http_client import ResilientHttpClient
from .mailer import GmailMailer, build_subject, render_item_html, render_item_text
from .models import EpochItem
from .pipeline import run_alert_cycle
from .sources import fetch_all_sources
from .state import AlertStateStore, GitState
from .summarizer import ArticleSummarizer


def _detect_git_remote(repo_dir: Path | None = None) -> str:
    cwd = repo_dir or Path.cwd()
    result = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    remote = result.stdout.strip()
    if not remote:
        raise RuntimeError("Could not determine git origin remote URL")
    return remote


def _slugify(text: str, max_len: int = 48) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (slug[:max_len].rstrip("-")) or "item"


def _latest_sort_key(item: EpochItem) -> tuple[float, str]:
    dt = item.published_at or item.updated_at or datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (-dt.astimezone(timezone.utc).timestamp(), item.id)


def run_preview_latest(
    settings: Settings,
    count: int,
    *,
    out_dir: Optional[str] = None,
) -> int:
    """Fetch the latest N live items, extract, summarize, and print/save previews without sending or touching state."""
    limit = max(1, count)
    summarizer = ArticleSummarizer(settings)
    output_path: Optional[Path] = Path(out_dir) if out_dir else None
    if output_path is not None:
        output_path.mkdir(parents=True, exist_ok=True)

    with ResilientHttpClient(timeout=settings.request_timeout_seconds) as client:
        items, source_errors = fetch_all_sources(client, settings)
        for src, err in source_errors.items():
            print(f"[preview] WARNING: source {src} failed: {err}", flush=True)

        if not items:
            print("[preview] No items fetched from Epoch AI sources.", flush=True)
            return 1

        ordered = sorted(items, key=_latest_sort_key)[:limit]
        print(
            f"[preview] Fetched {len(items)} total items; rendering latest {len(ordered)} "
            f"(AI enabled={bool(settings.openai_api_key)}, model={settings.openai_model})",
            flush=True,
        )

        for idx, item in enumerate(ordered, start=1):
            extracted = extract_article(item, client)
            summary = summarizer.summarize(item, extracted)
            subject = build_subject(item)
            text_body = render_item_text(
                item,
                extracted,
                summary,
                display_timezone=settings.display_timezone,
            )
            html_body = render_item_html(
                item,
                extracted,
                summary,
                display_timezone=settings.display_timezone,
            )

            print("=" * 78, flush=True)
            print(f"PREVIEW {idx}/{len(ordered)}: {subject}", flush=True)
            print(
                f"Source: {item.source} | Category: {item.category} | "
                f"Extraction: {extracted.extraction_method} ({extracted.word_count} words) | "
                f"Summary: {summary.method} ({summary.model or 'fallback'})",
                flush=True,
            )
            if extracted.arxiv_url:
                print(f"arXiv: {extracted.arxiv_url}", flush=True)
            if extracted.youtube_url:
                print(f"YouTube: {extracted.youtube_url}", flush=True)
            print("-" * 78, flush=True)
            print(text_body, flush=True)

            if output_path is not None:
                filename = f"{idx:02d}_{_slugify(item.title)}.html"
                html_file = output_path / filename
                html_file.write_text(html_body, encoding="utf-8")
                print(f"\n[preview] Saved HTML preview -> {html_file}", flush=True)

    print("=" * 78, flush=True)
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Epoch AI email alert service (Atom feed + Substack Brief)"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch, extract, and summarize without sending emails or mutating state",
    )
    parser.add_argument(
        "--preview-latest",
        type=int,
        default=0,
        metavar="N",
        help="Fetch latest N live items, extract, summarize, and render preview without sending or mutating state",
    )
    parser.add_argument(
        "--out-dir",
        type=str,
        default=None,
        help="Optional directory to write rendered HTML files when using --preview-latest",
    )
    parser.add_argument(
        "--baseline",
        action="store_true",
        help="Mark all current items from enabled sources as seen in state without sending emails",
    )
    parser.add_argument(
        "--git-state",
        action="store_true",
        help="Persist state.json on the orphan Git state branch (default: alert-state)",
    )
    parser.add_argument(
        "--state-path",
        type=str,
        default=None,
        help="Local JSON state file path (used when --git-state is not enabled)",
    )
    parser.add_argument(
        "--remote",
        type=str,
        default=None,
        help="Optional Git remote URL for --git-state (defaults to git remote origin)",
    )
    parser.add_argument(
        "--max-items",
        type=int,
        default=None,
        help="Override max alert emails to send in this run",
    )
    parser.add_argument(
        "--env-file",
        type=str,
        default=None,
        help="Optional path to .env file",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    settings = load_settings(
        env_file=args.env_file,
        dry_run=True if args.dry_run else None,
        require_email=False,
    )
    if args.max_items is not None:
        settings.max_items_per_run = args.max_items

    if args.preview_latest > 0:
        return run_preview_latest(settings, args.preview_latest, out_dir=args.out_dir)

    if settings.alerts_paused:
        print("Alerts are paused (ALERTS_PAUSED=true); exiting cleanly.", flush=True)
        return 0

    mailer: Optional[GmailMailer] = None
    if not settings.dry_run and not args.baseline:
        settings.validate_email_config()
        mailer = GmailMailer(settings)

    if args.git_state:
        remote = args.remote or _detect_git_remote()
        with tempfile.TemporaryDirectory(prefix="epoch-ai-state-") as tmp_dir:
            git_store = GitState(
                tmp_dir,
                remote,
                branch=settings.state_branch,
                filename=settings.state_file,
            )
            stats = run_alert_cycle(
                settings,
                state_store=git_store,
                mailer=mailer,
                baseline_only=args.baseline,
            )
    else:
        local_store = AlertStateStore(args.state_path or settings.state_file)
        stats = run_alert_cycle(
            settings,
            state_store=local_store,
            mailer=mailer,
            baseline_only=args.baseline,
        )

    print(
        f"Run complete: fetched={stats.fetched}, baselined={stats.baselined}, "
        f"skipped_seen={stats.skipped_seen}, skipped_stale={stats.skipped_stale}, "
        f"sent={stats.sent}, errors={len(stats.errors)}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
