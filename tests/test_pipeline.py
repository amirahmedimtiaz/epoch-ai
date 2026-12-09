from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.config import Settings
from src.main import main
from src.models import EpochItem, ExtractedContent, SummaryResult
from src.pipeline import is_item_stale, run_alert_cycle
from src.state import AlertState, AlertStateStore


def _settings(
    *,
    dry_run: bool = False,
    alerts_paused: bool = False,
    alert_on_updates: bool = False,
    include_substack_brief: bool = True,
    max_item_age_days: int = 14,
    max_items_per_run: int = 10,
    health_alert_threshold: int = 3,
    health_alert_cooldown_hours: int = 6,
) -> Settings:
    return Settings(
        email_sender="alerts@example.com",
        email_password="secret",
        email_receivers=["user@example.com"],
        openai_api_key="",
        dry_run=dry_run,
        alerts_paused=alerts_paused,
        alert_on_updates=alert_on_updates,
        include_substack_brief=include_substack_brief,
        max_item_age_days=max_item_age_days,
        max_items_per_run=max_items_per_run,
        health_alert_threshold=health_alert_threshold,
        health_alert_cooldown_hours=health_alert_cooldown_hours,
    )


def _item(
    url: str,
    *,
    source: str = "epoch_atom",
    category: str = "Data Insight",
    title: str = "Sample Finding",
    published_at: datetime | None = datetime(2026, 12, 7, 0, 0, tzinfo=timezone.utc),
    updated_at: datetime | None = None,
    date_only: bool = True,
) -> EpochItem:
    return EpochItem(
        id=url,
        source=source,
        category=category,
        title=title,
        url=url,
        published_at=published_at,
        updated_at=updated_at or published_at,
        date_only=date_only,
        feed_summary=f"Abstract for {title}",
    )


class _FakeSummarizer:
    def summarize(self, item: EpochItem, extracted: ExtractedContent) -> SummaryResult:
        return SummaryResult(
            what_happened=f"Headline for {item.title}.",
            key_details=["Finding 1.", "Finding 2."],
            why_it_matters="Relevant to AI forecasting.",
            method="openai_responses",
            model="gpt-5-nano",
        )


def _fake_extract(item: EpochItem, client) -> ExtractedContent:
    return ExtractedContent(
        text=f"Full article text for {item.title}.",
        word_count=6,
        extraction_method="epoch_astro",
    )


@dataclass
class _FakeMailer:
    fail_ids: set[str] = field(default_factory=set)
    sent: list[tuple[str, bool]] = field(default_factory=list)
    health_alerts: list[tuple[str, int]] = field(default_factory=list)
    recovery_alerts: list[str] = field(default_factory=list)
    entered: int = 0
    exited: int = 0

    def __enter__(self) -> "_FakeMailer":
        self.entered += 1
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.exited += 1

    def send_item_alert(
        self,
        item: EpochItem,
        extracted: ExtractedContent,
        summary: SummaryResult,
        *,
        is_update: bool = False,
        detected_at: datetime | None = None,
    ) -> str:
        if item.id in self.fail_ids:
            raise RuntimeError("SMTP 421 temporary failure")
        self.sent.append((item.id, is_update))
        return f"<msg-{len(self.sent)}@test>"

    def send_health_alert(
        self,
        source_name: str,
        consecutive_failures: int,
        error: str,
        *,
        cooldown_hours: int | None = None,
        now: datetime | None = None,
    ) -> str:
        self.health_alerts.append((source_name, consecutive_failures))
        return "<health@test>"

    def send_recovery_alert(
        self,
        source_name: str,
        *,
        previous_failures: int = 0,
        now: datetime | None = None,
    ) -> str:
        self.recovery_alerts.append(source_name)
        return "<recovery@test>"


def test_first_run_baselining_does_not_flood_inbox() -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    state = AlertState()
    mailer = _FakeMailer()
    items = [
        _item("https://epoch.ai/data-insights/old-1", published_at=now - timedelta(days=2)),
        _item("https://epoch.ai/publications/old-2", category="Report", published_at=now - timedelta(days=5)),
        _item(
            "https://epochai.substack.com/p/the-epoch-brief-nov-2026",
            source="epoch_substack",
            category="The Epoch Brief",
            published_at=now - timedelta(days=3),
            date_only=False,
        ),
    ]

    stats = run_alert_cycle(
        _settings(),
        state=state,
        http_client=object(),  # type: ignore[arg-type]
        summarizer=_FakeSummarizer(),  # type: ignore[arg-type]
        mailer=mailer,  # type: ignore[arg-type]
        fetch_sources_fn=lambda c, s: (items, {}),
        extract_article_fn=_fake_extract,
        now=now,
    )
    assert stats.fetched == 3
    assert stats.baselined == 3
    assert stats.sent == 0
    assert mailer.sent == []
    assert set(state.baselined_sources) == {"epoch_atom", "epoch_substack"}
    assert len(state.seen_ids) == 3


def test_updated_bump_does_not_realert_by_default_but_does_when_enabled() -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    url = "https://epoch.ai/publications/chips-topic-overview"
    original = _item(
        url,
        category="Topic Overview",
        title="What you need to know about AI chips",
        published_at=datetime(2026, 5, 1, 0, 0, tzinfo=timezone.utc),
        updated_at=datetime(2026, 11, 18, 0, 0, tzinfo=timezone.utc),
        date_only=True,
    )
    state = AlertState()
    state.mark_baselined("epoch_atom")
    state.mark_baselined("epoch_substack")
    state.mark_seen(original, status="baseline", now=now - timedelta(days=10))

    bumped = _item(
        url,
        category="Topic Overview",
        title="What you need to know about AI chips",
        published_at=datetime(2026, 5, 1, 0, 0, tzinfo=timezone.utc),
        updated_at=datetime(2026, 12, 7, 0, 0, tzinfo=timezone.utc),
        date_only=True,
    )

    # Default alert_on_updates=False -> MUST NOT re-alert
    mailer1 = _FakeMailer()
    s1 = run_alert_cycle(
        _settings(alert_on_updates=False),
        state=state,
        http_client=object(),  # type: ignore[arg-type]
        summarizer=_FakeSummarizer(),  # type: ignore[arg-type]
        mailer=mailer1,  # type: ignore[arg-type]
        fetch_sources_fn=lambda c, s: ([bumped], {}),
        extract_article_fn=_fake_extract,
        now=now,
    )
    assert s1.sent == 0
    assert s1.skipped_seen == 1
    assert mailer1.sent == []

    # alert_on_updates=True -> re-alerts ONCE with is_update=True, then skips on repeat
    mailer2 = _FakeMailer()
    s2 = run_alert_cycle(
        _settings(alert_on_updates=True),
        state=state,
        http_client=object(),  # type: ignore[arg-type]
        summarizer=_FakeSummarizer(),  # type: ignore[arg-type]
        mailer=mailer2,  # type: ignore[arg-type]
        fetch_sources_fn=lambda c, s: ([bumped], {}),
        extract_article_fn=_fake_extract,
        now=now,
    )
    assert s2.sent == 1
    assert mailer2.sent == [(url, True)]

    s3 = run_alert_cycle(
        _settings(alert_on_updates=True),
        state=state,
        http_client=object(),  # type: ignore[arg-type]
        summarizer=_FakeSummarizer(),  # type: ignore[arg-type]
        mailer=mailer2,  # type: ignore[arg-type]
        fetch_sources_fn=lambda c, s: ([bumped], {}),
        extract_article_fn=_fake_extract,
        now=now + timedelta(minutes=30),
    )
    assert s3.sent == 0
    assert s3.skipped_seen == 1


def test_stale_age_guard_respects_date_only_utc_midnight() -> None:
    now = datetime(2026, 12, 8, 22, 30, tzinfo=timezone.utc)
    # Exactly 14 calendar days ago -> NOT stale despite 14d + 22.5h elapsed
    edge_date_only = _item(
        "https://epoch.ai/data-insights/edge",
        published_at=datetime(2026, 11, 24, 0, 0, tzinfo=timezone.utc),
        date_only=True,
    )
    assert is_item_stale(edge_date_only, now=now, max_item_age_days=14) is False

    # 15 calendar days ago -> stale
    old_date_only = _item(
        "https://epoch.ai/data-insights/stale",
        published_at=datetime(2026, 11, 23, 0, 0, tzinfo=timezone.utc),
        date_only=True,
    )
    assert is_item_stale(old_date_only, now=now, max_item_age_days=14) is True

    state = AlertState()
    state.mark_baselined("epoch_atom")
    state.mark_baselined("epoch_substack")
    mailer = _FakeMailer()
    stats = run_alert_cycle(
        _settings(max_item_age_days=14),
        state=state,
        http_client=object(),  # type: ignore[arg-type]
        summarizer=_FakeSummarizer(),  # type: ignore[arg-type]
        mailer=mailer,  # type: ignore[arg-type]
        fetch_sources_fn=lambda c, s: ([edge_date_only, old_date_only], {}),
        extract_article_fn=_fake_extract,
        now=now,
    )
    assert stats.skipped_stale == 1
    assert stats.sent == 1
    assert mailer.sent == [(edge_date_only.id, False)]
    assert state.seen_ids[old_date_only.id]["status"] == "stale_skipped"


def test_oldest_first_delivery_max_items_cap_and_mark_seen_only_after_smtp() -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    state = AlertState()
    state.mark_baselined("epoch_atom")
    state.mark_baselined("epoch_substack")

    newest = _item("https://epoch.ai/data-insights/3-newest", published_at=now - timedelta(days=1))
    oldest = _item("https://epoch.ai/data-insights/1-oldest", published_at=now - timedelta(days=5))
    middle = _item("https://epoch.ai/data-insights/2-middle", published_at=now - timedelta(days=3))

    # SMTP fails on middle item; cap=2 -> oldest succeeds, middle fails (NOT marked seen!), newest deferred by cap
    mailer = _FakeMailer(fail_ids={middle.id})
    s1 = run_alert_cycle(
        _settings(max_items_per_run=2),
        state=state,
        http_client=object(),  # type: ignore[arg-type]
        summarizer=_FakeSummarizer(),  # type: ignore[arg-type]
        mailer=mailer,  # type: ignore[arg-type]
        fetch_sources_fn=lambda c, s: ([newest, oldest, middle], {}),
        extract_article_fn=_fake_extract,
        now=now,
    )
    assert mailer.entered == 1 and mailer.exited == 1
    assert s1.sent == 1
    assert len(s1.errors) == 1
    assert mailer.sent == [(oldest.id, False)]
    assert state.is_seen(oldest.id)
    assert not state.is_seen(middle.id)  # CRITICAL: NOT marked seen on SMTP failure!
    assert not state.is_seen(newest.id)

    # Next run with SMTP healed -> middle & newest send oldest-first!
    mailer.fail_ids.clear()
    s2 = run_alert_cycle(
        _settings(max_items_per_run=2),
        state=state,
        http_client=object(),  # type: ignore[arg-type]
        summarizer=_FakeSummarizer(),  # type: ignore[arg-type]
        mailer=mailer,  # type: ignore[arg-type]
        fetch_sources_fn=lambda c, s: ([newest, oldest, middle], {}),
        extract_article_fn=_fake_extract,
        now=now + timedelta(minutes=30),
    )
    assert s2.sent == 2
    assert mailer.sent == [(oldest.id, False), (middle.id, False), (newest.id, False)]
    assert state.is_seen(middle.id)
    assert state.is_seen(newest.id)


def test_alerts_paused_is_clean_noop() -> None:
    called = {"fetch": 0}

    def should_not_fetch(client, settings):
        called["fetch"] += 1
        return [], {}

    state = AlertState()
    stats = run_alert_cycle(
        _settings(alerts_paused=True),
        state=state,
        http_client=object(),  # type: ignore[arg-type]
        summarizer=_FakeSummarizer(),  # type: ignore[arg-type]
        mailer=_FakeMailer(),  # type: ignore[arg-type]
        fetch_sources_fn=should_not_fetch,
        extract_article_fn=_fake_extract,
    )
    assert called["fetch"] == 0
    assert stats.fetched == 0
    assert stats.sent == 0
    assert state.seen_ids == {}


def test_health_alert_threshold_cooldown_and_recovery_flow() -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    state = AlertState()
    state.mark_baselined("epoch_atom")
    state.mark_baselined("epoch_substack")
    mailer = _FakeMailer()

    # 4 consecutive failures of epoch_atom within 2 hours -> 1 health alert on failure #3, suppressed on #4
    for i in range(4):
        run_alert_cycle(
            _settings(include_substack_brief=False, health_alert_threshold=3, health_alert_cooldown_hours=6),
            state=state,
            http_client=object(),  # type: ignore[arg-type]
            summarizer=_FakeSummarizer(),  # type: ignore[arg-type]
            mailer=mailer,  # type: ignore[arg-type]
            fetch_sources_fn=lambda c, s: ([], {"epoch_atom": "HTTP 503"}),
            extract_article_fn=_fake_extract,
            now=now + timedelta(minutes=30 * i),
        )
    assert mailer.health_alerts == [("epoch_atom", 3)]
    assert state.consecutive_failures == 4
    assert mailer.recovery_alerts == []

    # Recovery -> sends recovery email and resets consecutive_failures to 0
    run_alert_cycle(
        _settings(include_substack_brief=False, health_alert_threshold=3, health_alert_cooldown_hours=6),
        state=state,
        http_client=object(),  # type: ignore[arg-type]
        summarizer=_FakeSummarizer(),  # type: ignore[arg-type]
        mailer=mailer,  # type: ignore[arg-type]
        fetch_sources_fn=lambda c, s: ([], {}),
        extract_article_fn=_fake_extract,
        now=now + timedelta(hours=3),
    )
    assert mailer.recovery_alerts == ["epoch_atom"]
    assert state.consecutive_failures == 0


def test_dry_run_does_not_mutate_state_or_send_emails(tmp_path: Path) -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    store = AlertStateStore(tmp_path / "state.json")
    initial = AlertState(baselined_sources=["epoch_atom", "epoch_substack"])
    store.save(initial)
    before = (tmp_path / "state.json").read_text(encoding="utf-8")

    fresh = _item("https://epoch.ai/data-insights/fresh", published_at=now - timedelta(hours=2))
    mailer = _FakeMailer()
    stats = run_alert_cycle(
        _settings(dry_run=True),
        state_store=store,
        http_client=object(),  # type: ignore[arg-type]
        summarizer=_FakeSummarizer(),  # type: ignore[arg-type]
        mailer=mailer,  # type: ignore[arg-type]
        fetch_sources_fn=lambda c, s: ([fresh], {}),
        extract_article_fn=_fake_extract,
        now=now,
    )
    assert stats.sent == 0
    assert mailer.sent == []
    assert (tmp_path / "state.json").read_text(encoding="utf-8") == before

    # Caller-supplied in-memory AlertState MUST ALSO remain completely unmutated on dry runs
    in_memory_state = AlertState(baselined_sources=["epoch_atom"])
    mem_before = in_memory_state.to_json()
    run_alert_cycle(
        _settings(dry_run=True),
        state=in_memory_state,
        http_client=object(),  # type: ignore[arg-type]
        summarizer=_FakeSummarizer(),  # type: ignore[arg-type]
        mailer=mailer,  # type: ignore[arg-type]
        fetch_sources_fn=lambda c, s: ([fresh], {"epoch_substack": "HTTP 503"}),
        extract_article_fn=_fake_extract,
        now=now,
    )
    assert in_memory_state.to_json() == mem_before


def test_cli_paused_exits_cleanly_without_email_secrets(monkeypatch) -> None:
    monkeypatch.setenv("ALERTS_PAUSED", "true")
    monkeypatch.delenv("EMAIL_SENDER", raising=False)
    monkeypatch.delenv("EMAIL_PASSWORD", raising=False)
    monkeypatch.delenv("EMAIL_RECEIVER", raising=False)
    assert main([]) == 0


def test_cli_baseline_and_preview_latest_offline(monkeypatch, tmp_path: Path) -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    sample_items = [
        _item("https://epoch.ai/data-insights/first", title="First Insight", published_at=now - timedelta(days=2)),
        _item("https://epoch.ai/publications/second", category="Report", title="Second Report", published_at=now - timedelta(days=1)),
    ]

    monkeypatch.setenv("ALERTS_PAUSED", "false")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.delenv("EMAIL_SENDER", raising=False)
    monkeypatch.delenv("EMAIL_PASSWORD", raising=False)
    monkeypatch.delenv("EMAIL_RECEIVER", raising=False)
    monkeypatch.setattr("src.pipeline.fetch_all_sources", lambda client, settings: (sample_items, {}))
    monkeypatch.setattr("src.main.fetch_all_sources", lambda client, settings: (sample_items, {}))
    monkeypatch.setattr("src.main.extract_article", _fake_extract)

    state_file = tmp_path / "local_state.json"
    assert main(["--baseline", "--state-path", str(state_file)]) == 0
    saved_state = AlertStateStore(state_file).load()
    assert set(saved_state.seen_ids.keys()) == {item.id for item in sample_items}
    assert "epoch_atom" in saved_state.baselined_sources

    out_dir = tmp_path / "previews"
    assert main(["--preview-latest", "2", "--out-dir", str(out_dir)]) == 0
    html_files = sorted(out_dir.glob("*.html"))
    assert len(html_files) == 2
    # Newest item ("Second Report") rendered first
    assert "Second Report" in html_files[0].read_text(encoding="utf-8")
    assert "First Insight" in html_files[1].read_text(encoding="utf-8")
