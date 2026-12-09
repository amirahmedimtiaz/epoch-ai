from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from src.config import Settings, load_settings
from src.http_client import HttpFetchError, HttpResponse, ResilientHttpClient, is_cloudflare_challenge
from src.sources import (
    canonicalize_url,
    fetch_all_sources,
    infer_epoch_category,
    parse_epoch_atom,
    parse_substack_rss,
)


SAMPLE_ATOM_XML = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Epoch AI</title>
  <entry>
    <id>https://epoch.ai/data-insights/ebr-bench-learning-from-practice/</id>
    <link href="https://epoch.ai/data-insights/ebr-bench-learning-from-practice/?utm_source=feed#top" rel="alternate"/>
    <title>AI can now learn from practice almost as much as humans on EBR-bench</title>
    <published>2026-12-07T00:00:00.000Z</published>
    <updated>2026-12-07T00:00:00.000Z</updated>
    <author><name>Benjamin Ou</name></author>
    <category term="Capabilities"/>
    <summary>On EBR-bench, frontier models improve significantly after practice games.</summary>
  </entry>
  <entry>
    <id>https://epoch.ai/publications/chips-topic-overview</id>
    <link href="https://epoch.ai/publications/chips-topic-overview"/>
    <title>What you need to know about AI chips</title>
    <published>2026-05-01T00:00:00Z</published>
    <updated>2026-11-18T00:00:00Z</updated>
    <category term="Chips"/>
    <summary>Living primer on AI chips &amp; supply chains.</summary>
  </entry>
  <entry>
    <id>https://epoch.ai/publications/open-weight-models-patch-gap</id>
    <link href="https://epoch.ai/publications/open-weight-models-patch-gap"/>
    <title>Open-weight models and the patch gap</title>
    <published>2026-10-29T21:40:00.000Z</published>
    <updated>2026-10-29T21:40:00.000Z</updated>
    <author><name>Alice Smith</name></author>
    <author><name>Bob Jones</name></author>
    <category term="Cybersecurity"/>
    <category term="Open models"/>
    <summary></summary>
  </entry>
  <entry>
    <id>https://epoch.ai/data-insights/ebr-bench-learning-from-practice</id>
    <link href="https://epoch.ai/data-insights/ebr-bench-learning-from-practice"/>
    <title>Duplicate entry with canonical match</title>
    <published>2026-12-07T00:00:00.000Z</published>
    <updated>2026-12-07T00:00:00.000Z</updated>
  </entry>
</feed>
"""


SAMPLE_SUBSTACK_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"
     xmlns:dc="http://purl.org/dc/elements/1.1/"
     xmlns:content="http://purl.org/rss/1.0/modules/content/">
  <channel>
    <title>Epoch AI</title>
    <item>
      <title>What Huawei&#8217;s Horinger data center reveals about China&#8217;s compute gap</title>
      <link>https://epochai.substack.com/p/what-huaweis-horinger-data-center?utm_source=substack</link>
      <guid>https://epochai.substack.com/p/what-huaweis-horinger-data-center</guid>
      <pubDate>Thu, 12 Nov 2026 16:03:15 GMT</pubDate>
      <dc:creator>Ben Cottier</dc:creator>
      <description>Teaser for our full report on China&#8217;s compute gap.</description>
      <content:encoded><![CDATA[<p>Read the full report at <a href="https://epoch.ai/publications/huawei-horinger-china-compute-gap">Epoch AI</a>.</p>]]></content:encoded>
    </item>
    <item>
      <title>The Epoch Brief - November 11, 2026</title>
      <link>https://epochai.substack.com/p/the-epoch-brief-november-11-2026/</link>
      <guid>https://epochai.substack.com/p/the-epoch-brief-november-11-2026</guid>
      <pubDate>Wed, 11 Nov 2026 17:18:46 GMT</pubDate>
      <dc:creator>Cathy Bogaart</dc:creator>
      <description>AI&#8217;s latest benchmarks, chips mapped by country, and hiring updates.</description>
      <content:encoded><![CDATA[<p>Welcome to the Epoch Brief. See our <a href="https://epoch.ai/publications/huawei-horinger-china-compute-gap">Horinger report</a> and more.</p>]]></content:encoded>
    </item>
    <item>
      <title>  the epoch brief - October 23, 2026 </title>
      <link>https://epochai.substack.com/p/the-epoch-brief-october-23-2026</link>
      <guid>https://epochai.substack.com/p/the-epoch-brief-october-23-2026</guid>
      <pubDate>Fri, 23 Oct 2026 19:29:17 GMT</pubDate>
      <dc:creator>Mike Mantell</dc:creator>
      <description>October roundup of Epoch research.</description>
      <content:encoded><![CDATA[<p>October roundup text.</p>]]></content:encoded>
    </item>
    <item>
      <title>An Exclusive Substack Essay</title>
      <link>https://epochai.substack.com/p/an-exclusive-substack-essay</link>
      <guid>https://epochai.substack.com/p/an-exclusive-substack-essay</guid>
      <pubDate>Tue, 20 Oct 2026 12:00:00 GMT</pubDate>
      <dc:creator>Epoch Team</dc:creator>
      <description>Only on Substack.</description>
      <content:encoded><![CDATA[<p>Independent commentary without an epoch.ai publication link.</p>]]></content:encoded>
    </item>
  </channel>
</rss>
"""


class FakeHttpClient:
    def __init__(self, responses: dict[str, HttpResponse | Exception]) -> None:
        self._responses = responses
        self.requested_urls: list[str] = []

    def get(self, url: str, *, accept: str | None = None) -> HttpResponse:
        self.requested_urls.append(url)
        outcome = self._responses[url]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def test_canonicalize_url_normalizes_scheme_host_slashes_query_and_fragment() -> None:
    assert (
        canonicalize_url("  HTTPS://WWW.Epoch.AI:443/data-insights/ebr-bench/?utm_source=rss&ref=1#chart  ")
        == "https://epoch.ai/data-insights/ebr-bench"
    )
    assert canonicalize_url("HTTP://Epoch.AI:80//MirrorCode/") == "http://epoch.ai/MirrorCode"
    assert canonicalize_url("https://epoch.ai/") == "https://epoch.ai"
    assert canonicalize_url("   ") == ""


@pytest.mark.parametrize(
    "unsafe_url",
    [
        "javascript:alert(1)",
        "JAVASCRIPT:alert(document.cookie)",
        "data:text/html,<script>alert(1)</script>",
        "file:///etc/passwd",
        "ftp://epoch.ai/data.csv",
        "mailto:team@epoch.ai",
        "https://",
        "https://user:pass@epoch.ai/publications/foo",
        "not-a-url-guid",
    ],
)
def test_canonicalize_url_rejects_non_http_and_malformed_urls(unsafe_url: str) -> None:
    assert canonicalize_url(unsafe_url) == ""


def test_parsers_reject_non_http_links_and_accept_utf8_bom() -> None:
    atom_with_bom_and_unsafe = "\ufeff" + """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>javascript:alert(1)</id>
    <link href="javascript:alert(1)" rel="alternate"/>
    <title>Malicious Entry</title>
    <published>2026-12-07T00:00:00Z</published>
  </entry>
  <entry>
    <id>data:text/html,evil</id>
    <link href="file:///etc/passwd"/>
    <title>File Entry</title>
    <published>2026-12-07T00:00:00Z</published>
  </entry>
  <entry>
    <id>https://epoch.ai/data-insights/safe-item</id>
    <link href="https://epoch.ai/data-insights/safe-item" rel="alternate"/>
    <title>Safe Atom Entry</title>
    <published>2026-12-07T00:00:00Z</published>
  </entry>
</feed>
"""
    atom_items = parse_epoch_atom(atom_with_bom_and_unsafe)
    assert [it.id for it in atom_items] == ["https://epoch.ai/data-insights/safe-item"]

    rss_with_bom_and_unsafe = "\ufeff" + """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
  <channel>
    <item>
      <title>The Epoch Brief - Malicious</title>
      <link>javascript:alert(1)</link>
      <guid>data:text/html,evil</guid>
      <pubDate>Wed, 11 Nov 2026 17:18:46 GMT</pubDate>
      <description>Bad link</description>
    </item>
    <item>
      <title>The Epoch Brief - Safe Issue</title>
      <link>https://epochai.substack.com/p/the-epoch-brief-safe</link>
      <guid>https://epochai.substack.com/p/the-epoch-brief-safe</guid>
      <pubDate>Wed, 11 Nov 2026 17:18:46 GMT</pubDate>
      <description>Good brief</description>
      <content:encoded><![CDATA[<p>Clean roundup body.</p>]]></content:encoded>
    </item>
  </channel>
</rss>
"""
    sub_items = parse_substack_rss(rss_with_bom_and_unsafe, brief_only=True)
    assert [it.id for it in sub_items] == ["https://epochai.substack.com/p/the-epoch-brief-safe"]


@pytest.mark.parametrize(
    ("url", "tags", "expected"),
    [
        ("https://epoch.ai/data-insights/ebr-bench-learning-from-practice", [], "Data Insight"),
        ("https://epoch.ai/gradient-updates/an-update-on-ais-most-important-number", [], "Gradient Update"),
        ("https://epoch.ai/latest/introducing-the-ai-chip-imports-explorer", [], "Update"),
        ("https://epoch.ai/epoch-after-hours/are-ai-benchmarks-doomed", [], "Podcast"),
        ("https://epoch.ai/publications/chips-topic-overview", ["Chips"], "Topic Overview"),
        ("https://epoch.ai/MirrorCode", [], "Paper"),
        ("https://epoch.ai/frontiermath/tiers-1-4/the-benchmark", [], "Paper"),
        ("https://epoch.ai/frontiermath/tiers-1-4/expert-perspectives", [], "Report"),
        ("https://epoch.ai/papers/scaling-laws", [], "Paper"),
        ("https://epoch.ai/publications/some-new-paper", [], "Paper"),
        ("https://epoch.ai/publications/how-good-are-fable-5-2", ["Capabilities"], "Report"),
        ("https://epochai.substack.com/p/the-epoch-brief-november-11-2026", [], "The Epoch Brief"),
        ("https://epoch.ai/some-other-page", [], "Publication"),
    ],
)
def test_infer_epoch_category(url: str, tags: list[str], expected: str) -> None:
    assert infer_epoch_category(url, tags) == expected


def test_parse_epoch_atom_dates_updates_dedup_and_metadata() -> None:
    items = parse_epoch_atom(SAMPLE_ATOM_XML)
    assert len(items) == 3  # Duplicate canonical URL dropped

    first = items[0]
    assert first.id == "https://epoch.ai/data-insights/ebr-bench-learning-from-practice"
    assert first.url == first.id
    assert first.source == "epoch_atom"
    assert first.category == "Data Insight"
    assert first.date_only is True
    assert first.published_at == datetime(2026, 12, 7, 0, 0, 0, tzinfo=timezone.utc)
    assert first.updated_at == datetime(2026, 12, 7, 0, 0, 0, tzinfo=timezone.utc)
    assert first.authors == ["Benjamin Ou"]
    assert first.tags == ["Capabilities"]
    assert "frontier models" in first.feed_summary

    overview = items[1]
    assert overview.category == "Topic Overview"
    assert overview.date_only is True
    assert overview.published_at == datetime(2026, 5, 1, 0, 0, 0, tzinfo=timezone.utc)
    assert overview.updated_at == datetime(2026, 11, 18, 0, 0, 0, tzinfo=timezone.utc)
    assert overview.updated_at != overview.published_at
    assert overview.feed_summary == "Living primer on AI chips & supply chains."

    exact_ts = items[2]
    assert exact_ts.category == "Report"
    assert exact_ts.date_only is False
    assert exact_ts.published_at == datetime(2026, 10, 29, 21, 40, 0, tzinfo=timezone.utc)
    assert exact_ts.authors == ["Alice Smith", "Bob Jones"]
    assert exact_ts.tags == ["Cybersecurity", "Open models"]
    assert exact_ts.feed_summary == ""


def test_parse_epoch_atom_rejects_invalid_xml() -> None:
    with pytest.raises(ValueError):
        parse_epoch_atom("")
    with pytest.raises(ValueError):
        parse_epoch_atom("<feed><broken>")


def test_parse_substack_rss_brief_only_filters_cross_posts() -> None:
    items = parse_substack_rss(
        SAMPLE_SUBSTACK_RSS,
        brief_only=True,
        known_epoch_urls={"https://epoch.ai/publications/huawei-horinger-china-compute-gap"},
        known_epoch_titles={"What Huawei’s Horinger data center reveals about China’s compute gap"},
    )
    assert [it.title for it in items] == [
        "The Epoch Brief - November 11, 2026",
        "the epoch brief - October 23, 2026",
    ]
    first = items[0]
    assert first.id == "https://epochai.substack.com/p/the-epoch-brief-november-11-2026"
    assert first.source == "epoch_substack"
    assert first.category == "The Epoch Brief"
    assert first.date_only is False
    assert first.published_at == datetime(2026, 11, 11, 17, 18, 46, tzinfo=timezone.utc)
    assert first.updated_at is None
    assert first.authors == ["Cathy Bogaart"]
    assert "AI’s latest benchmarks" in first.feed_summary
    assert "Welcome to the Epoch Brief" in first.raw_html


def test_parse_substack_rss_non_brief_mode_still_excludes_epoch_cross_posts() -> None:
    items = parse_substack_rss(
        SAMPLE_SUBSTACK_RSS,
        brief_only=False,
        known_epoch_urls={"https://epoch.ai/publications/huawei-horinger-china-compute-gap"},
        known_epoch_titles={"What Huawei’s Horinger data center reveals about China’s compute gap"},
    )
    # Cross-post dropped, while both Epoch Brief issues AND Substack-exclusive essay are kept.
    titles = [it.title for it in items]
    assert "What Huawei’s Horinger data center reveals about China’s compute gap" not in titles
    assert "The Epoch Brief - November 11, 2026" in titles
    assert "An Exclusive Substack Essay" in titles


def test_fetch_all_sources_isolates_substack_and_atom_failures() -> None:
    defaults = Settings()
    assert defaults.include_substack_brief is False
    assert defaults.openai_max_output_tokens == 1500

    settings = Settings(include_substack_brief=True)

    # 1. Both succeed
    client_ok = FakeHttpClient({
        settings.atom_feed_url: HttpResponse(settings.atom_feed_url, 200, SAMPLE_ATOM_XML, {}, "fake"),
        settings.substack_feed_url: HttpResponse(settings.substack_feed_url, 200, SAMPLE_SUBSTACK_RSS, {}, "fake"),
    })
    items, errors = fetch_all_sources(client_ok, settings)
    assert errors == {}
    assert len(items) == 5  # 3 atom + 2 brief

    # 2. Substack outage does not block Atom
    client_sub_fail = FakeHttpClient({
        settings.atom_feed_url: HttpResponse(settings.atom_feed_url, 200, SAMPLE_ATOM_XML, {}, "fake"),
        settings.substack_feed_url: HttpFetchError("Substack 503", status_code=503),
    })
    items2, errors2 = fetch_all_sources(client_sub_fail, settings)
    assert len(items2) == 3
    assert "epoch_substack" in errors2
    assert "epoch_atom" not in errors2

    # 3. Atom outage does not block Substack
    client_atom_fail = FakeHttpClient({
        settings.atom_feed_url: HttpFetchError("Atom timeout"),
        settings.substack_feed_url: HttpResponse(settings.substack_feed_url, 200, SAMPLE_SUBSTACK_RSS, {}, "fake"),
    })
    items3, errors3 = fetch_all_sources(client_atom_fail, settings)
    assert len(items3) == 2
    assert "epoch_atom" in errors3
    assert "epoch_substack" not in errors3

    # 4. Substack disabled skips Substack fetch completely
    settings_no_sub = Settings(include_substack_brief=False)
    client_no_sub = FakeHttpClient({
        settings_no_sub.atom_feed_url: HttpResponse(settings_no_sub.atom_feed_url, 200, SAMPLE_ATOM_XML, {}, "fake"),
    })
    items4, errors4 = fetch_all_sources(client_no_sub, settings_no_sub)
    assert len(items4) == 3
    assert errors4 == {}
    assert client_no_sub.requested_urls == [settings_no_sub.atom_feed_url]


def test_load_settings_and_env_parsing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "EMAIL_SENDER=sender@example.com\n"
        "EMAIL_PASSWORD=app-pass\n"
        "EMAIL_RECEIVER=a@example.com, b@example.com , \n"
        "INCLUDE_SUBSTACK_BRIEF=true\n"
        "ALERT_ON_UPDATES=true\n"
        "MAX_ITEM_AGE_DAYS=21\n"
        "OPENAI_BASE_URL=https://openrouter.ai/api/v1\n",
        encoding="utf-8",
    )
    for var in (
        "EMAIL_SENDER",
        "EMAIL_PASSWORD",
        "EMAIL_RECEIVER",
        "INCLUDE_SUBSTACK_BRIEF",
        "ALERT_ON_UPDATES",
        "MAX_ITEM_AGE_DAYS",
        "OPENAI_BASE_URL",
        "OPENAI_MAX_OUTPUT_TOKENS",
        "DRY_RUN",
    ):
        monkeypatch.delenv(var, raising=False)

    settings = load_settings(env_file=env_file, require_email=True)
    assert settings.email_sender == "sender@example.com"
    assert settings.email_receivers == ["a@example.com", "b@example.com"]
    assert settings.include_substack_brief is True
    assert settings.openai_max_output_tokens == 1500
    assert settings.alert_on_updates is True
    assert settings.max_item_age_days == 21
    assert settings.openai_base_url == "https://openrouter.ai/api/v1"
    assert settings.display_timezone == "Asia/Tokyo"


def test_http_client_cloudflare_detection_utf8_and_404_fast_fail() -> None:
    assert is_cloudflare_challenge(403, {"cf-mitigated": "challenge"}, "") is True
    assert is_cloudflare_challenge(200, {}, "<title>Just a moment...</title>") is True
    assert is_cloudflare_challenge(200, {"content-type": "text/html"}, "<html><body>Hello Epoch</body></html>") is False

    # Verify UTF-8 decoding when Content-Type omits charset and fallback across strategies
    class DummyResp:
        def __init__(self, status: int, raw: bytes, headers: dict[str, str], url: str = "https://epoch.ai/test") -> None:
            self.status_code = status
            self.content = raw
            self.text = raw.decode("iso-8859-1")  # simulate requests default
            self.headers = headers
            self.url = url

    client = ResilientHttpClient(timeout=5, retry_delays=(0.0,), sleep_fn=lambda _: None)
    calls: list[str] = []

    def fail_strategy(url: str, headers: dict[str, str]) -> HttpResponse:
        calls.append("cffi")
        return HttpResponse(url, 503, "<title>Just a moment...</title>", {"cf-mitigated": "challenge"}, "cffi")

    def ok_requests(url: str, headers: dict[str, str]) -> HttpResponse:
        calls.append("requests")
        from src.http_client import _decode_response_text

        dummy = DummyResp(200, "That’s 4.6× faster".encode("utf-8"), {"Content-Type": "text/html"})
        return HttpResponse(url, 200, _decode_response_text(dummy), dummy.headers, "requests")

    client._strategies = lambda: [("cffi", fail_strategy), ("requests", ok_requests)]  # type: ignore[method-assign]
    resp = client.get("https://epoch.ai/test")
    assert calls == ["cffi", "requests"]
    assert resp.text == "That’s 4.6× faster"

    # 404 fails fast without trying second strategy
    calls_404: list[str] = []

    def not_found(url: str, headers: dict[str, str]) -> HttpResponse:
        calls_404.append("first")
        return HttpResponse(url, 404, "Not found", {}, "first")

    def second(url: str, headers: dict[str, str]) -> HttpResponse:
        calls_404.append("second")
        return HttpResponse(url, 200, "ok", {}, "second")

    client._strategies = lambda: [("first", not_found), ("second", second)]  # type: ignore[method-assign]
    with pytest.raises(HttpFetchError) as exc_info:
        client.get("https://epoch.ai/missing")
    assert exc_info.value.status_code == 404
    assert calls_404 == ["first"]
