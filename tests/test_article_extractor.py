from __future__ import annotations

from src.article_extractor import extract_article, extract_epoch_html, extract_substack_html
from src.http_client import HttpFetchError, HttpResponse
from src.models import EpochItem


ASTRO_DATA_INSIGHT_HTML = """<!doctype html>
<html>
<head>
  <script type="application/ld+json">
  {
    "@context": "https://schema.org",
    "@graph": [
      {"@type": "WebPage", "description": "Generic webpage description"},
      {"@type": "Article", "description": "JSON-LD article summary of EBR-bench results."}
    ]
  }
  </script>
</head>
<body>
  <div class="content-header">
    <h1 class="title">AI learns from practice</h1>
    <p class="subtitle">Frontier models gain almost as much as humans after eight practice games.</p>
  </div>
  <div class="content-page-content">
    <div class="content-body-and-sidebar-left">
      <aside class="content-sidebar-left">TOC Sidebar Boilerplate</aside>
      <div class="content-main">
        <nav class="toc-mobile">Mobile TOC Junk</nav>
        <p>Gemini 4 Carbon completes seven more objectives on <a href="/ebr">EBR-bench</a> , our benchmark.</p>
        <astro-island component-url="/_astro/SelectableChart.abc.js">
          <button>Chart Selector Duplicate Title</button>
          <table>
            <caption>Objectives completed by model</caption>
            <tr><th>Model</th><th>Gain</th></tr>
            <tr><td>Gemini 4 Carbon</td><td>+7</td></tr>
          </table>
          <noscript>Enable JavaScript to see an interactive visualization.</noscript>
        </astro-island>
        <script>console.log("ignore me");</script>
        <style>.hidden { display: none; }</style>
        <svg><text>SVG Axis Noise</text></svg>
        <div class="license-note">CC BY 4.0 license boilerplate.</div>
        <section class="download-this-data">Download CSV data button.</section>
        <section class="related-topics">Related topics: Capabilities, Scaling.</section>
        <astro-island component-url="/_astro/FeedbackWidget.123.js">Was this helpful?</astro-island>
        <astro-island component-url="/_astro/SurveyWrapper.456.js">Take our reader survey!</astro-island>
        <astro-island component-url="/_astro/CookiePopup.789.js">Accept cookies</astro-island>
        <astro-island component-url="/_astro/CiteModal.000.js">BibTeX citation modal</astro-island>
      </div>
      <aside class="content-sidebar-right">Right Sidebar Boilerplate</aside>
    </div>
    <div class="content-main">
      <div class="article-content">
        <section class="section-learn-more">
          <h2>Learn more about this graph</h2>
          <astro-island component-url="/_astro/ArticleAccordion.xyz.js">
            <h3>Data</h3>
            <p>Each model runs eight unscored practice playthroughs followed by two scored runs.</p>
          </astro-island>
          <astro-island component-url="/_astro/ArticleAccordion.xyz.js">
            <h3>Assumptions and limitations</h3>
            <p>Score ceilings limit headroom for models already scoring 18 out of 21.</p>
          </astro-island>
        </section>
      </div>
    </div>
  </div>
</body>
</html>
"""


CUSTOM_MAIN_PAPER_HTML = """<!doctype html>
<html>
<head>
  <script type="application/ld+json">
  {"@context": "https://schema.org", "@type": "Article", "description": "MirrorCode long-horizon coding benchmark."}
  </script>
</head>
<body>
  <main class="content-page mirrorcode-page">
    <header class="mirrorcode-hero">
      <h1>MirrorCode</h1>
      <div class="mirrorcode-actions">
        <a class="button button-primary" href="https://arxiv.org/pdf/2606.30182">Read the paper</a>
      </div>
    </header>
    <nav>Top Nav Link Should Be Stripped</nav>
    <section>
      <h2>Overview</h2>
      <p>MirrorCode evaluates whether AI agents can reimplement real software repositories from specifications.</p>
      <ul>
        <li>Tests multi-file architecture decisions.</li>
        <li>Measures end-to-end test suite pass rates.</li>
      </ul>
    </section>
    <footer>Site Footer Copyright</footer>
  </main>
</body>
</html>
"""


REPORT_WITH_CITED_ARXIV_HTML = """<!doctype html>
<html>
<body>
  <div class="content-page-content">
    <div class="content-body-and-sidebar-left">
      <div class="content-main">
        <p>This empirical report evaluates frontier agents on realistic work tasks.</p>
        <ul>
          <li>See also <a href="https://arxiv.org/pdf/2310.18512">Roger and Greenblatt (2023)</a> for earlier methodology.</li>
        </ul>
      </div>
    </div>
  </div>
</body>
</html>
"""


PODCAST_HTML = """<!doctype html>
<html>
<body>
  <div class="content-header">
    <p class="subtitle">Pushing back on benchmark pessimism.</p>
  </div>
  <div class="content-page-content">
    <div class="content-body-and-sidebar-left">
      <div class="content-main">
        <iframe src="https://www.youtube.com/embed/8ftFeuO1jbc?rel=0"></iframe>
        <p>Greg Burnham and Tom Adamczewski discuss benchmark saturation and real-world evaluations.</p>
      </div>
    </div>
  </div>
</body>
</html>
"""


class FakeClient:
    def __init__(self, response: HttpResponse | Exception) -> None:
        self._response = response
        self.calls: list[str] = []

    def get(self, url: str, *, accept: str | None = None) -> HttpResponse:
        self.calls.append(url)
        if isinstance(self._response, Exception):
            raise self._response
        return self._response


def test_extract_epoch_astro_primary_plus_learn_more_and_boilerplate_removal() -> None:
    item = EpochItem(
        id="https://epoch.ai/data-insights/ebr-bench",
        source="epoch_atom",
        category="Data Insight",
        title="AI learns from practice",
        url="https://epoch.ai/data-insights/ebr-bench",
    )
    ext = extract_epoch_html(ASTRO_DATA_INSIGHT_HTML, item=item)

    assert ext.extraction_method == "epoch_astro"
    assert ext.subtitle == "Frontier models gain almost as much as humans after eight practice games."
    assert ext.arxiv_url is None
    assert ext.youtube_url is None
    assert ext.word_count > 40

    # Primary body + table + learn-more accordion Q&A all included, punctuation cleaned
    assert "EBR-bench, our benchmark." in ext.text
    assert "Gemini 4 Carbon | +7" in ext.text
    assert "Learn more about this graph" in ext.text
    assert "eight unscored practice playthroughs" in ext.text
    assert "Score ceilings limit headroom" in ext.text

    # Every boilerplate marker stripped cleanly
    for forbidden in (
        "TOC Sidebar Boilerplate",
        "Right Sidebar Boilerplate",
        "Mobile TOC Junk",
        "Chart Selector Duplicate Title",
        "Enable JavaScript",
        "ignore me",
        "display: none",
        "SVG Axis Noise",
        "CC BY 4.0 license boilerplate",
        "Download CSV data button",
        "Related topics: Capabilities",
        "Was this helpful?",
        "Take our reader survey",
        "Accept cookies",
        "BibTeX citation modal",
    ):
        assert forbidden not in ext.text


def test_learn_more_inside_primary_not_duplicated() -> None:
    html = """
    <div class="content-page-content">
      <div class="content-body-and-sidebar-left">
        <div class="content-main">
          <div class="article-content">
            <p>Lead paragraph explaining the main result.</p>
            <section class="section-learn-more">
              <p>Unique methodology note.</p>
            </section>
          </div>
        </div>
      </div>
    </div>
    """
    ext = extract_epoch_html(html)
    assert ext.extraction_method == "epoch_astro"
    assert ext.text.count("Unique methodology note.") == 1


def test_custom_main_page_fallback_and_arxiv_detection() -> None:
    item = EpochItem(
        id="https://epoch.ai/MirrorCode",
        source="epoch_atom",
        category="Paper",
        title="MirrorCode",
        url="https://epoch.ai/MirrorCode",
    )
    ext = extract_epoch_html(CUSTOM_MAIN_PAPER_HTML, item=item)

    assert ext.extraction_method == "custom_main"
    assert ext.subtitle == "MirrorCode long-horizon coding benchmark."
    assert ext.arxiv_url == "https://arxiv.org/pdf/2606.30182"
    assert "reimplement real software repositories" in ext.text
    assert "multi-file architecture decisions" in ext.text
    assert "Top Nav Link Should Be Stripped" not in ext.text
    assert "Site Footer Copyright" not in ext.text


def test_report_inline_arxiv_citation_not_flagged_as_paper_pdf() -> None:
    item = EpochItem(
        id="https://epoch.ai/publications/real-work",
        source="epoch_atom",
        category="Report",
        title="Real work",
        url="https://epoch.ai/publications/real-work",
    )
    ext = extract_epoch_html(REPORT_WITH_CITED_ARXIV_HTML, item=item)
    assert ext.extraction_method == "epoch_astro"
    assert ext.arxiv_url is None


def test_podcast_youtube_embed_normalized_to_watch_url() -> None:
    item = EpochItem(
        id="https://epoch.ai/epoch-after-hours/are-ai-benchmarks-doomed",
        source="epoch_atom",
        category="Podcast",
        title="Are AI benchmarks doomed?",
        url="https://epoch.ai/epoch-after-hours/are-ai-benchmarks-doomed",
    )
    ext = extract_epoch_html(PODCAST_HTML, item=item)
    assert ext.extraction_method == "epoch_astro"
    assert ext.youtube_url == "https://www.youtube.com/watch?v=8ftFeuO1jbc"
    assert ext.subtitle == "Pushing back on benchmark pessimism."
    assert "benchmark saturation" in ext.text


def test_substack_raw_html_extracted_without_http_fetch() -> None:
    item = EpochItem(
        id="https://epochai.substack.com/p/the-epoch-brief-november-11-2026",
        source="epoch_substack",
        category="The Epoch Brief",
        title="The Epoch Brief - November 11, 2026",
        url="https://epochai.substack.com/p/the-epoch-brief-november-11-2026",
        feed_summary="Fallback summary",
        raw_html=(
            "<p>Welcome to the Epoch Brief.</p>"
            "<div class='subscription-widget-wrap'><p>Subscribe now!</p></div>"
            "<p>We published new estimates on AI inference capacity.</p>"
            "<script>alert(1)</script>"
        ),
    )
    client = FakeClient(HttpFetchError("Should never be called!"))
    ext = extract_article(item, client)  # type: ignore[arg-type]

    assert client.calls == []
    assert ext.extraction_method == "substack_rss"
    assert "Welcome to the Epoch Brief." in ext.text
    assert "AI inference capacity" in ext.text
    assert "Subscribe now!" not in ext.text
    assert "alert(1)" not in ext.text
    assert ext.word_count == len(ext.text.split())


def test_graceful_fallbacks_on_http_error_and_empty_html() -> None:
    item_with_summary = EpochItem(
        id="https://epoch.ai/data-insights/example",
        source="epoch_atom",
        category="Data Insight",
        title="Example",
        url="https://epoch.ai/data-insights/example",
        feed_summary="Clean one-sentence Atom summary.",
    )
    failing_client = FakeClient(HttpFetchError("Connection timed out"))
    ext = extract_article(item_with_summary, failing_client)  # type: ignore[arg-type]
    assert ext.extraction_method == "feed_summary_only"
    assert ext.text == "Clean one-sentence Atom summary."
    assert ext.word_count == 4

    item_no_summary = EpochItem(
        id="https://epoch.ai/data-insights/no-summary",
        source="epoch_atom",
        category="Data Insight",
        title="No Summary",
        url="https://epoch.ai/data-insights/no-summary",
        feed_summary="",
    )
    ext_empty = extract_article(item_no_summary, failing_client)  # type: ignore[arg-type]
    assert ext_empty.extraction_method == "link_only"
    assert ext_empty.text == ""
    assert ext_empty.word_count == 0

    # Unextractable / empty HTML also falls back cleanly without crashing
    ext_blank = extract_epoch_html("<html><body><div></div></body></html>", item=item_no_summary)
    assert ext_blank.extraction_method == "link_only"
    assert ext_blank.word_count == 0


def test_max_chars_truncation_and_substack_helper() -> None:
    ext = extract_substack_html("<p>Alpha beta gamma delta epsilon zeta eta theta</p>", max_chars=22)
    assert ext.extraction_method == "substack_rss"
    assert len(ext.text) <= 22
    assert ext.text == "Alpha beta gamma delta"
    assert ext.word_count == 4

    ext_mid = extract_substack_html("<p>Alpha beta gamma delta epsilon</p>", max_chars=20)
    assert ext_mid.text == "Alpha beta gamma"
    assert ext_mid.word_count == 3
