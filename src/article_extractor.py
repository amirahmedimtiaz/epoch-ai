from __future__ import annotations

import json
import re
from typing import Any, Optional
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup, Tag

from .http_client import ResilientHttpClient
from .models import EpochItem, ExtractedContent


_BOILERPLATE_SELECTORS = (
    "aside.content-sidebar-left",
    "aside.content-sidebar-right",
    "script",
    "style",
    "svg",
    "noscript",
    ".license-note",
    "section.download-this-data",
    "section.related-topics",
    "nav.toc-mobile",
)

_BOILERPLATE_ASTRO_COMPONENTS = (
    "feedbackwidget",
    "surveywrapper",
    "cookiepopup",
    "citemodal",
)

_SUBSTACK_BOILERPLATE_SELECTORS = (
    "script",
    "style",
    "svg",
    "noscript",
    "form",
    ".subscription-widget-wrap",
    ".subscribe-widget",
    ".captioned-button-wrap",
    ".button-wrapper",
)

_LEAF_BLOCK_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "p", "figcaption", "caption"})
_CONTAINER_BLOCK_TAGS = frozenset({"li", "blockquote"})
_NESTED_BLOCK_CHECK_TAGS = (
    "h1", "h2", "h3", "h4", "h5", "p", "ul", "ol", "blockquote", "table", "figcaption", "caption",
)

_PAPER_LINK_TEXT_RE = re.compile(
    r"\b(?:read\s+(?:the\s+)?paper|full\s+paper|paper|arxiv|pdf|preprint)\b",
    flags=re.IGNORECASE,
)

_ARXIV_PATH_RE = re.compile(r"^/(?:abs|pdf|html)/", flags=re.IGNORECASE)

_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,}$")
_SPACE_BEFORE_PUNCT_RE = re.compile(r"\s+([,.;:!?])")
_SPACE_AFTER_OPEN_PAREN_RE = re.compile(r"\(\s+")
_SPACE_BEFORE_CLOSE_PAREN_RE = re.compile(r"\s+\)")


def _clean_whitespace(text: str) -> str:
    cleaned = " ".join(text.split()).strip()
    cleaned = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", cleaned)
    cleaned = _SPACE_AFTER_OPEN_PAREN_RE.sub("(", cleaned)
    cleaned = _SPACE_BEFORE_CLOSE_PAREN_RE.sub(")", cleaned)
    return cleaned


def _count_words(text: str) -> int:
    return len(text.split()) if text.strip() else 0


def _truncate_text(text: str, max_chars: Optional[int]) -> str:
    if max_chars is None or len(text) <= max_chars:
        return text
    if max_chars <= 0:
        return ""
    if text[max_chars].isspace():
        return text[:max_chars].rstrip()
    truncated = text[:max_chars]
    if " " in truncated:
        truncated = truncated.rsplit(" ", 1)[0]
    return truncated.strip()


def _extract_jsonld_description(soup: BeautifulSoup) -> str:
    """Extract description from application/ld+json, preferring Article/PodcastEpisode over WebPage."""
    preferred = ""
    fallback = ""

    def _walk(node: Any) -> None:
        nonlocal preferred, fallback
        if isinstance(node, list):
            for entry in node:
                _walk(entry)
            return
        if not isinstance(node, dict):
            return

        node_type = node.get("@type")
        types = [node_type] if isinstance(node_type, str) else (node_type if isinstance(node_type, list) else [])
        lower_types = {str(t).lower() for t in types}
        desc = node.get("description")
        if isinstance(desc, str):
            cleaned = _clean_whitespace(desc)
            if cleaned:
                if lower_types & {"article", "scholarlyarticle", "newsarticle", "blogposting", "report", "podcastepisode"}:
                    if not preferred:
                        preferred = cleaned
                elif not fallback:
                    fallback = cleaned

        graph = node.get("@graph")
        if graph is not None:
            _walk(graph)

    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string or script.get_text()
        if not raw or not raw.strip():
            continue
        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            continue
        _walk(payload)

    return preferred or fallback


def _extract_subtitle(soup: BeautifulSoup, item: Optional[EpochItem] = None) -> str:
    subtitle_tag = soup.select_one(".content-header p.subtitle") or soup.select_one("p.subtitle")
    if subtitle_tag is not None:
        cleaned = _clean_whitespace(subtitle_tag.get_text(" ", strip=True))
        if cleaned:
            return cleaned

    ld_desc = _extract_jsonld_description(soup)
    if ld_desc:
        if item is None or _clean_whitespace(item.title).lower() != ld_desc.lower():
            return ld_desc
    return ""


def _is_arxiv_url(href: str) -> bool:
    parts = urlsplit(href)
    if parts.scheme.lower() not in ("http", "https"):
        return False
    host = parts.netloc.lower()
    if host not in ("arxiv.org", "www.arxiv.org", "export.arxiv.org"):
        return False
    return bool(_ARXIV_PATH_RE.match(parts.path or ""))


def _is_prominent_arxiv_anchor(anchor: Tag) -> bool:
    cls_str = " ".join(str(c) for c in (anchor.get("class") or [])).lower()
    if "button" in cls_str or "btn" in cls_str:
        return True

    link_text = _clean_whitespace(anchor.get_text(" ", strip=True))
    if link_text and _PAPER_LINK_TEXT_RE.search(link_text):
        return True

    for parent in anchor.parents:
        if not isinstance(parent, Tag):
            continue
        if parent.name == "header":
            return True
        p_classes = {str(c).lower() for c in (parent.get("class") or [])}
        if p_classes & {"content-header", "header-inner", "actions", "actions-row", "mirrorcode-actions", "mirrorcode-hero"}:
            return True
    return False


def _detect_arxiv_url(soup: BeautifulSoup, item: Optional[EpochItem] = None, base_url: str = "https://epoch.ai/") -> Optional[str]:
    first_any: Optional[str] = None
    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if not href:
            continue
        full_url = urljoin(base_url, href)
        if not _is_arxiv_url(full_url):
            continue
        if first_any is None:
            first_any = full_url
        if _is_prominent_arxiv_anchor(anchor):
            return full_url

    if item is not None and item.category == "Paper" and first_any:
        return first_any
    return None


def _normalize_youtube_url(raw_url: str) -> Optional[str]:
    cleaned = raw_url.strip()
    if not cleaned:
        return None
    if cleaned.startswith("//"):
        cleaned = "https:" + cleaned
    parts = urlsplit(cleaned)
    host = parts.netloc.lower()
    path_segs = [seg for seg in (parts.path or "").split("/") if seg]

    video_id: Optional[str] = None
    if host in ("youtu.be", "www.youtu.be") and path_segs:
        candidate = path_segs[0]
        if _YOUTUBE_ID_RE.match(candidate):
            video_id = candidate
    elif host in ("youtube.com", "www.youtube.com", "m.youtube.com", "youtube-nocookie.com", "www.youtube-nocookie.com"):
        if len(path_segs) >= 2 and path_segs[0] in ("embed", "shorts", "live", "v"):
            candidate = path_segs[1]
            if _YOUTUBE_ID_RE.match(candidate):
                video_id = candidate
        elif path_segs and path_segs[0] == "watch":
            qs = parse_qs(parts.query)
            vals = qs.get("v") or []
            if vals and _YOUTUBE_ID_RE.match(vals[0]):
                video_id = vals[0]

    if video_id:
        return f"https://www.youtube.com/watch?v={video_id}"
    return None


def _detect_youtube_url(soup: BeautifulSoup) -> Optional[str]:
    for iframe in soup.find_all("iframe", src=True):
        normalized = _normalize_youtube_url(str(iframe["src"]))
        if normalized:
            return normalized

    # Check anchors inside main content (avoid channel links; _normalize_youtube_url only matches video IDs)
    for anchor in soup.find_all("a", href=True):
        normalized = _normalize_youtube_url(str(anchor["href"]))
        if normalized:
            return normalized
    return None


def _strip_epoch_boilerplate(soup: BeautifulSoup) -> None:
    for selector in _BOILERPLATE_SELECTORS:
        for tag in soup.select(selector):
            tag.decompose()

    for island in list(soup.find_all("astro-island")):
        comp_url = str(island.get("component-url") or "").lower()
        if any(marker in comp_url for marker in _BOILERPLATE_ASTRO_COMPONENTS):
            island.decompose()


def _extract_blocks(container: Tag) -> list[str]:
    """Extract clean paragraph/heading/list/table blocks in DOM order without duplicating nested nodes."""
    blocks: list[str] = []

    def _emit(text: str) -> None:
        cleaned = _clean_whitespace(text)
        if not cleaned:
            return
        if not blocks or blocks[-1] != cleaned:
            blocks.append(cleaned)

    def _walk(node: Tag) -> None:
        for child in node.children:
            if not isinstance(child, Tag):
                continue
            name = (child.name or "").lower()
            if name in ("button", "script", "style", "svg", "noscript"):
                continue

            if name in _LEAF_BLOCK_TAGS:
                _emit(child.get_text(" ", strip=True))
                continue

            if name == "tr":
                cells = [
                    _clean_whitespace(cell.get_text(" ", strip=True))
                    for cell in child.find_all(["th", "td"], recursive=False)
                ]
                cells = [c for c in cells if c]
                if cells:
                    _emit(" | ".join(cells))
                continue

            if name in _CONTAINER_BLOCK_TAGS:
                has_nested = child.find(_NESTED_BLOCK_CHECK_TAGS) is not None
                if not has_nested:
                    _emit(child.get_text(" ", strip=True))
                else:
                    _walk(child)
                continue

            _walk(child)

    _walk(container)

    if not blocks:
        raw_text = container.get_text("\n", strip=True)
        for line in raw_text.splitlines():
            _emit(line)

    return blocks


def _is_descendant_of(candidate: Tag, ancestor: Optional[Tag]) -> bool:
    if ancestor is None:
        return False
    if candidate is ancestor:
        return True
    return any(parent is ancestor for parent in candidate.parents)


def _fallback_from_item(
    item: Optional[EpochItem],
    *,
    subtitle: str = "",
    arxiv_url: Optional[str] = None,
    youtube_url: Optional[str] = None,
    max_chars: Optional[int] = None,
) -> ExtractedContent:
    summary = _clean_whitespace(item.feed_summary) if item and item.feed_summary else ""
    if summary:
        text = _truncate_text(summary, max_chars)
        return ExtractedContent(
            text=text,
            word_count=_count_words(text),
            subtitle=subtitle,
            arxiv_url=arxiv_url,
            youtube_url=youtube_url,
            extraction_method="feed_summary_only",
        )
    return ExtractedContent(
        text="",
        word_count=0,
        subtitle=subtitle,
        arxiv_url=arxiv_url,
        youtube_url=youtube_url,
        extraction_method="link_only",
    )


def extract_epoch_html(
    html: str,
    *,
    item: Optional[EpochItem] = None,
    max_chars: Optional[int] = None,
) -> ExtractedContent:
    """Extract clean article text and metadata from an Epoch AI Astro HTML page."""
    if not html or not html.strip():
        return _fallback_from_item(item, max_chars=max_chars)

    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        return _fallback_from_item(item, max_chars=max_chars)

    base_url = item.url if item and item.url else "https://epoch.ai/"
    subtitle = _extract_subtitle(soup, item=item)
    arxiv_url = _detect_arxiv_url(soup, item=item, base_url=base_url)
    youtube_url = _detect_youtube_url(soup)

    _strip_epoch_boilerplate(soup)

    # 1. Primary Astro layout: .content-page-content .content-body-and-sidebar-left > .content-main
    #    plus Data Insights Q&A / methodology in .content-main .article-content section.section-learn-more
    primary = soup.select_one(".content-page-content .content-body-and-sidebar-left > .content-main")
    learn_more_sections = soup.select(".content-main .article-content section.section-learn-more")
    if not learn_more_sections:
        learn_more_sections = soup.select("section.section-learn-more")

    astro_blocks: list[str] = []
    if primary is not None:
        astro_blocks.extend(_extract_blocks(primary))

    for section in learn_more_sections:
        if _is_descendant_of(section, primary):
            continue
        section_blocks = _extract_blocks(section)
        for blk in section_blocks:
            if not astro_blocks or astro_blocks[-1] != blk:
                astro_blocks.append(blk)

    if astro_blocks:
        text = _truncate_text("\n\n".join(astro_blocks), max_chars)
        return ExtractedContent(
            text=text,
            word_count=_count_words(text),
            subtitle=subtitle,
            arxiv_url=arxiv_url,
            youtube_url=youtube_url,
            extraction_method="epoch_astro",
        )

    # 2. Custom page fallback (e.g. /MirrorCode or custom benchmark landing pages)
    fallback_container = (
        soup.select_one("main.content-page")
        or soup.find("main")
        or soup.find("article")
    )
    if fallback_container is not None:
        for noise in fallback_container.find_all(["header", "nav", "footer", "aside", "form"]):
            noise.decompose()
        custom_blocks = _extract_blocks(fallback_container)
        if custom_blocks:
            text = _truncate_text("\n\n".join(custom_blocks), max_chars)
            return ExtractedContent(
                text=text,
                word_count=_count_words(text),
                subtitle=subtitle,
                arxiv_url=arxiv_url,
                youtube_url=youtube_url,
                extraction_method="custom_main",
            )

    # 3. Final fallback: feed summary or link-only
    return _fallback_from_item(
        item,
        subtitle=subtitle,
        arxiv_url=arxiv_url,
        youtube_url=youtube_url,
        max_chars=max_chars,
    )


def extract_substack_html(
    raw_html: str,
    *,
    item: Optional[EpochItem] = None,
    max_chars: Optional[int] = None,
) -> ExtractedContent:
    """Extract clean article text directly from Substack RSS <content:encoded> HTML."""
    if not raw_html or not raw_html.strip():
        return _fallback_from_item(item, max_chars=max_chars)

    try:
        soup = BeautifulSoup(raw_html, "html.parser")
    except Exception:
        return _fallback_from_item(item, max_chars=max_chars)

    youtube_url = _detect_youtube_url(soup)

    for selector in _SUBSTACK_BOILERPLATE_SELECTORS:
        for tag in soup.select(selector):
            tag.decompose()

    blocks = _extract_blocks(soup)
    if blocks:
        text = _truncate_text("\n\n".join(blocks), max_chars)
        return ExtractedContent(
            text=text,
            word_count=_count_words(text),
            subtitle="",
            arxiv_url=None,
            youtube_url=youtube_url,
            extraction_method="substack_rss",
        )

    return _fallback_from_item(item, youtube_url=youtube_url, max_chars=max_chars)


def extract_article(
    item: EpochItem,
    client: Optional[ResilientHttpClient] = None,
    *,
    max_chars: Optional[int] = None,
) -> ExtractedContent:
    """Extract full text and metadata for an EpochItem without crashing on errors."""
    # Substack items already include full HTML inside <content:encoded> — avoid extra HTTP fetches.
    if item.source == "epoch_substack" and item.raw_html and item.raw_html.strip():
        return extract_substack_html(item.raw_html, item=item, max_chars=max_chars)

    if client is None or not item.url:
        return _fallback_from_item(item, max_chars=max_chars)

    try:
        resp = client.get(item.url)
        return extract_epoch_html(resp.text, item=item, max_chars=max_chars)
    except Exception:
        return _fallback_from_item(item, max_chars=max_chars)
