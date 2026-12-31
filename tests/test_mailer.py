from __future__ import annotations

from datetime import datetime, timezone
import smtplib
from unittest.mock import patch

import pytest

from src.config import Settings
from src.mailer import (
    CATEGORY_STYLES,
    GmailMailer,
    build_subject,
    deterministic_message_id,
    format_published_label,
    render_health_email,
    render_item_html,
    render_item_text,
    render_recovery_email,
)
from src.models import EpochItem, ExtractedContent, SummaryResult


def _mailer_settings() -> Settings:
    return Settings(
        email_sender="alerts@example.com",
        email_password="app-password",
        email_receivers=["alice@example.com", "bob@example.com"],
        smtp_host="smtp.gmail.com",
        smtp_port=465,
        display_timezone="Asia/Tokyo",
        health_alert_cooldown_hours=6,
    )


def _sample_item(
    *,
    category: str = "Data Insight",
    source: str = "epoch_atom",
    url: str = "https://epoch.ai/data-insights/ebr-bench-learning-from-practice",
    published_at: datetime | None = datetime(2026, 12, 7, 0, 0, tzinfo=timezone.utc),
    updated_at: datetime | None = None,
    date_only: bool = True,
    title: str = "AI can now learn from practice <almost> as much as humans",
) -> EpochItem:
    return EpochItem(
        id=url,
        source=source,
        category=category,
        title=title,
        url=url,
        published_at=published_at,
        updated_at=updated_at,
        date_only=date_only,
        authors=["Benjamin Ou", "Jane Doe"],
        tags=["Benchmarks", "Capabilities"],
        feed_summary="Feed abstract text.",
    )


def _sample_summary(*, method: str = "openai_responses", model: str = "gpt-5-nano") -> SummaryResult:
    return SummaryResult(
        what_happened="Models improved by 18.4 percentage points through practice <script>alert(1)</script>.",
        key_details=[
            "Tested on 120 tasks in EBR-bench.",
            "Human gain was 21.0 percentage points.",
        ],
        why_it_matters="Shows rapid progress in test-time adaptation.",
        method=method,
        model=model,
    )


def test_subject_formatting_and_clean_trimming() -> None:
    short = build_subject(_sample_item(category="Report", title="China's Compute Gap"))
    assert short == "[Epoch AI | Report] China's Compute Gap"

    updated = build_subject(_sample_item(category="Topic Overview", title="AI Chips"), is_update=True)
    assert updated == "[Epoch AI | Topic Overview] [Updated] AI Chips"

    long_title = "Very long research title " * 12
    trimmed = build_subject(_sample_item(category="Data Insight", title=long_title), max_length=120)
    assert len(trimmed) <= 120
    assert trimmed.startswith("[Epoch AI | Data Insight] ")
    assert trimmed.endswith("…")


def test_date_only_vs_exact_timestamp_formatting() -> None:
    # date_only=True MUST NOT fabricate a misleading 09:00 JST time
    date_only_item = _sample_item(
        published_at=datetime(2026, 12, 7, 0, 0, tzinfo=timezone.utc),
        date_only=True,
    )
    label_date_only = format_published_label(date_only_item, display_timezone="Asia/Tokyo")
    assert label_date_only == "Published 2026-12-07"
    assert "09:00" not in label_date_only
    assert "JST" not in label_date_only

    # Living topic overview with updated_at > published_at
    updated_overview = _sample_item(
        category="Topic Overview",
        published_at=datetime(2026, 5, 1, 0, 0, tzinfo=timezone.utc),
        updated_at=datetime(2026, 11, 18, 0, 0, tzinfo=timezone.utc),
        date_only=True,
    )
    assert format_published_label(updated_overview) == "Published 2026-05-01 · Updated 2026-11-18"

    # Exact timestamp -> JST + UTC
    exact_item = _sample_item(
        category="The Epoch Brief",
        source="epoch_substack",
        url="https://epochai.substack.com/p/the-epoch-brief-november-11-2026",
        published_at=datetime(2026, 11, 11, 17, 18, 46, tzinfo=timezone.utc),
        date_only=False,
    )
    label_exact = format_published_label(exact_item, display_timezone="Asia/Tokyo")
    assert "12 Nov 2026, 02:18 JST" in label_exact
    assert "11 Nov 2026, 17:18 UTC" in label_exact


def test_html_and_text_rendering_escapes_and_includes_ctas() -> None:
    item = _sample_item(category="Paper", url="https://epoch.ai/MirrorCode")
    extracted = ExtractedContent(
        text="Paper body",
        word_count=2,
        subtitle="A benchmark for code verification",
        arxiv_url="https://arxiv.org/pdf/2606.30182",
        youtube_url="https://www.youtube.com/watch?v=abc123",
        extraction_method="custom_main",
    )
    summary = _sample_summary()

    html = render_item_html(item, extracted, summary)
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert "&lt;almost&gt;" in html
    assert "Bottom Line" in html
    assert "Key Takeaways" in html
    assert "Why It Matters" in html
    assert "A benchmark for code verification" in html
    assert "Benjamin Ou, Jane Doe" in html
    assert "Benchmarks" in html
    assert "Read on Epoch AI" in html
    assert "arXiv PDF" in html
    assert "https://arxiv.org/pdf/2606.30182" in html
    assert "Watch on YouTube" in html
    assert "https://www.youtube.com/watch?v=abc123" in html
    assert CATEGORY_STYLES["Paper"]["pill_bg"] in html

    text = render_item_text(item, extracted, summary)
    assert "Bottom Line:" in text
    assert "Key Takeaways:" in text
    assert "Why It Matters:" in text
    assert "arXiv PDF: https://arxiv.org/pdf/2606.30182" in text
    assert "Watch on YouTube: https://www.youtube.com/watch?v=abc123" in text


def test_substack_cta_and_fallback_footnote() -> None:
    item = _sample_item(
        category="The Epoch Brief",
        source="epoch_substack",
        url="https://epochai.substack.com/p/the-epoch-brief-november-11-2026",
        published_at=datetime(2026, 11, 11, 17, 18, tzinfo=timezone.utc),
        date_only=False,
    )
    extracted = ExtractedContent(text="Substack body", word_count=2, extraction_method="substack_rss")
    fallback_summary = SummaryResult(
        what_happened="Summary from RSS excerpt.",
        key_details=["First point."],
        why_it_matters="",
        method="fallback_excerpt",
        model="",
    )

    html = render_item_html(item, extracted, fallback_summary)
    assert "Read on Substack" in html
    assert "Automated excerpt shown" in html
    assert "Why It Matters" not in html

    text = render_item_text(item, extracted, fallback_summary)
    assert "Read on Substack:" in text
    assert "Automated excerpt shown" in text


def test_health_and_recovery_email_rendering() -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    subj, text, html = render_health_email(
        source_name="epoch_atom",
        consecutive_failures=3,
        error="HTTP 503 Service Unavailable",
        cooldown_hours=6,
        now=now,
    )
    assert "[Epoch AI Alerts | Health Alert]" in subj
    assert "epoch_atom" in subj
    assert "HTTP 503 Service Unavailable" in text
    assert "HTTP 503 Service Unavailable" in html
    assert "21:00 JST" in text

    r_subj, r_text, r_html = render_recovery_email(
        source_name="epoch_atom",
        previous_failures=4,
        now=now,
    )
    assert "[Epoch AI Alerts | Recovered]" in r_subj
    assert "4 consecutive failures" in r_text
    assert "Source Recovered" in r_html


def test_gmail_mailer_reuses_single_smtp_connection_in_context() -> None:
    sent_messages = []
    connections_opened = []

    class _FakeSMTP:
        def __init__(self, host, port, context=None, timeout=None):
            connections_opened.append((host, port))
            self.logged_in = False
            self.closed = False

        def login(self, user, pwd):
            self.logged_in = (user == "alerts@example.com" and pwd == "app-password")

        def send_message(self, msg):
            sent_messages.append(msg)
            return {}

        def quit(self):
            self.closed = True

    settings = _mailer_settings()
    extracted = ExtractedContent(text="Body", word_count=1)
    summary = _sample_summary()

    with patch("src.mailer.smtplib.SMTP_SSL", _FakeSMTP):
        with GmailMailer(settings, sleep_fn=lambda _: None) as mailer:
            id1 = mailer.send_item_alert(
                _sample_item(url="https://epoch.ai/data-insights/a"), extracted, summary
            )
            id2 = mailer.send_item_alert(
                _sample_item(url="https://epoch.ai/data-insights/b"), extracted, summary
            )
            id_health = mailer.send_health_alert("epoch_atom", 3, "timeout")
            id_rec = mailer.send_recovery_alert("epoch_atom", previous_failures=3)

    assert len(connections_opened) == 1
    assert connections_opened[0] == ("smtp.gmail.com", 465)
    assert len(sent_messages) == 4
    assert sent_messages[0]["To"] == "alice@example.com, bob@example.com"
    assert sent_messages[0]["Message-ID"] == id1
    assert id1 == deterministic_message_id("https://epoch.ai/data-insights/a")
    assert id1 != id2
    assert id_health.endswith("@epoch-ai-alerts.local>")
    assert id_rec.endswith("@epoch-ai-alerts.local>")


def test_gmail_mailer_retries_once_on_transient_smtp_error() -> None:
    attempts = {"send": 0, "connect": 0}
    sleeps: list[float] = []

    class _FlakySMTP:
        def __init__(self, host, port, context=None, timeout=None):
            attempts["connect"] += 1

        def login(self, user, pwd):
            return None

        def send_message(self, msg):
            attempts["send"] += 1
            if attempts["send"] == 1:
                raise smtplib.SMTPServerDisconnected("connection lost")
            return {}

        def quit(self):
            return None

    with patch("src.mailer.smtplib.SMTP_SSL", _FlakySMTP):
        mailer = GmailMailer(_mailer_settings(), sleep_fn=sleeps.append)
        mailer.send_item_alert(_sample_item(), ExtractedContent(text="x", word_count=1), _sample_summary())

    assert attempts["connect"] == 2
    assert attempts["send"] == 2
    assert sleeps == [2.0]


def test_gmail_mailer_raises_when_recipients_refused() -> None:
    class _RefusingSMTP:
        def __init__(self, host, port, context=None, timeout=None):
            pass

        def login(self, user, pwd):
            return None

        def send_message(self, msg):
            return {"alice@example.com": (550, b"User unknown")}

        def quit(self):
            return None

    with patch("src.mailer.smtplib.SMTP_SSL", _RefusingSMTP):
        mailer = GmailMailer(_mailer_settings(), sleep_fn=lambda _: None)
        with pytest.raises(smtplib.SMTPRecipientsRefused):
            mailer.send_item_alert(
                _sample_item(), ExtractedContent(text="x", word_count=1), _sample_summary()
            )


def test_unsafe_javascript_urls_rejected_in_primary_and_secondary_ctas() -> None:
    item = _sample_item(url="javascript:alert(1)")
    extracted = ExtractedContent(
        text="Body text.",
        word_count=2,
        arxiv_url="javascript:alert(2)",
        youtube_url="javascript:alert(3)",
    )
    summary = _sample_summary()

    html = render_item_html(item, extracted, summary)
    assert "javascript:" not in html.lower()
    assert "Read on Epoch AI" not in html
    assert "arXiv PDF" not in html
    assert "Watch on YouTube" not in html

    text = render_item_text(item, extracted, summary)
    assert "javascript:" not in text.lower()
    assert "Read on Epoch AI" not in text
    assert "arXiv PDF" not in text
    assert "Watch on YouTube" not in text


def test_deferred_alert(monkeypatch):
    monkeypatch.setenv("DEFER_TO_CODEX", "1")
    for method in ("fallback_excerpt", "fallback_link_only"):
        for render in (render_item_html, render_item_text):
            content = render(_sample_item(), ExtractedContent(text="x", word_count=1),
                             _sample_summary(method=method))
            assert "Codex summary pending." in content
