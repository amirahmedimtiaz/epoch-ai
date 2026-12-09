from __future__ import annotations

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import html
import re
from typing import Optional
from urllib.parse import urlsplit, urlunsplit
import xml.etree.ElementTree as ET

from bs4 import BeautifulSoup

from .config import Settings
from .http_client import ResilientHttpClient
from .models import EpochItem


_HOST_ALIASES = {
    "www.epoch.ai": "epoch.ai",
    "www.epochai.substack.com": "epochai.substack.com",
}

_DATE_ONLY_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}(?:[Tt ]00:00:00(?:\.0+)?(?:[Zz]|[+-]00:00))?$"
)

_PAPER_EXACT_PATHS = frozenset({
    "/mirrorcode",
    "/frontiermath/tiers-1-4/the-benchmark",
})

_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]+")
_EPOCH_URL_RE = re.compile(r"https?://(?:www\.)?epoch\.ai/[^\s\"'<>)]+", flags=re.IGNORECASE)
_SPACE_BEFORE_PUNCT_RE = re.compile(r"\s+([,.;:!?])")


def canonicalize_url(url: str) -> str:
    """Normalize HTTP(S) URL: lowercase scheme/host, drop default port/query/fragment & trailing slash.

    Returns "" for empty strings, non-HTTP(S) schemes (e.g. javascript:, data:, file:),
    or URLs without a valid host.
    """
    cleaned = url.strip()
    if not cleaned:
        return ""
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        return ""

    parts = urlsplit(cleaned)
    scheme = parts.scheme.lower()
    had_explicit_scheme = bool(scheme)
    if had_explicit_scheme:
        if scheme not in ("http", "https"):
            return ""
    else:
        if cleaned.startswith("//"):
            parts = urlsplit(f"https:{cleaned}")
        else:
            parts = urlsplit(f"https://{cleaned.lstrip('/')}")
        scheme = "https"

    host = parts.netloc.lower()
    if not host or "@" in host:
        return ""
    if scheme == "https" and host.endswith(":443"):
        host = host[:-4]
    elif scheme == "http" and host.endswith(":80"):
        host = host[:-3]
    host = _HOST_ALIASES.get(host, host)
    if not host:
        return ""
    if not had_explicit_scheme and "." not in host:
        return ""

    path = re.sub(r"/{2,}", "/", parts.path or "")
    path = path.rstrip("/")
    return urlunsplit((scheme, host, path, "", ""))


def _first_valid_http_url(*candidates: str) -> str:
    """Return the first candidate that explicitly uses http(s) and canonicalizes cleanly."""
    for candidate in candidates:
        raw = candidate.strip()
        if not raw:
            continue
        if not raw.lower().startswith(("http://", "https://")):
            continue
        canonical = canonicalize_url(raw)
        if canonical:
            return canonical
    return ""


def _title_from_slug(url: str) -> str:
    path = urlsplit(url).path.strip("/")
    if not path:
        return url
    slug = path.split("/")[-1]
    words = [w for w in re.split(r"[-_]+", slug) if w]
    if not words:
        return url
    return " ".join(w.capitalize() for w in words)


def _clean_text(raw: str | None) -> str:
    if not raw:
        return ""
    unescaped = html.unescape(raw)
    if "<" in unescaped and ">" in unescaped:
        unescaped = BeautifulSoup(unescaped, "html.parser").get_text(" ", strip=True)
        unescaped = html.unescape(unescaped)
    cleaned = " ".join(unescaped.split()).strip()
    return _SPACE_BEFORE_PUNCT_RE.sub(r"\1", cleaned)


def _normalize_title(title: str) -> str:
    cleaned = _clean_text(title).lower()
    cleaned = cleaned.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    cleaned = _NON_ALNUM_RE.sub(" ", cleaned)
    return " ".join(cleaned.split())


def _strip_xml_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def parse_datetime_utc(raw: str | None) -> tuple[Optional[datetime], bool]:
    """Parse ISO-8601 or RFC 2822 date strings into (utc_datetime, date_only)."""
    if not raw:
        return None, False
    cleaned = " ".join(raw.strip().split())
    if not cleaned:
        return None, False

    date_only = bool(_DATE_ONLY_RE.match(cleaned))

    # 1. ISO-8601 (with optional Z)
    iso_candidate = cleaned[:-1] + "+00:00" if cleaned.endswith(("Z", "z")) else cleaned
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc), date_only
    except ValueError:
        pass

    # 2. RFC 2822 (RSS pubDate)
    try:
        dt = parsedate_to_datetime(cleaned)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc), False
    except (TypeError, ValueError):
        pass

    # 3. Embedded YYYY-MM-DD fallback
    match = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", cleaned)
    if match:
        try:
            dt = datetime.strptime(match.group(1), "%Y-%m-%d").replace(tzinfo=timezone.utc)
            return dt, True
        except ValueError:
            pass

    return None, False


def infer_epoch_category(url: str, tags: list[str] | None = None) -> str:
    """Infer an Epoch AI content category from its canonical URL path and optional tags."""
    canonical = canonicalize_url(url)
    parsed = urlsplit(canonical)
    host = parsed.netloc.lower()
    path_lower = parsed.path.lower().rstrip("/")
    lowered_tags = {t.strip().lower() for t in (tags or []) if t and t.strip()}

    if host == "epochai.substack.com":
        if "the-epoch-brief" in path_lower:
            return "The Epoch Brief"
        return "Publication"

    if path_lower.startswith("/data-insights/") or path_lower == "/data-insights":
        return "Data Insight"
    if path_lower.startswith("/gradient-updates/") or path_lower == "/gradient-updates":
        return "Gradient Update"
    if path_lower.startswith("/latest/") or path_lower == "/latest":
        return "Update"
    if path_lower.startswith("/epoch-after-hours/") or path_lower == "/epoch-after-hours":
        return "Podcast"

    if path_lower in _PAPER_EXACT_PATHS or path_lower.startswith("/papers/") or path_lower.startswith("/paper/"):
        return "Paper"

    if path_lower.startswith("/publications/"):
        slug = path_lower[len("/publications/") :]
        if slug.endswith("-topic-overview") or slug == "topic-overview":
            return "Topic Overview"
        if slug.endswith("-paper") or "paper" in lowered_tags or "papers" in lowered_tags:
            return "Paper"
        return "Report"

    if path_lower.startswith("/frontiermath/"):
        if "benchmark" in path_lower and "perspectives" not in path_lower:
            return "Paper"
        return "Report"

    if "paper" in lowered_tags or "papers" in lowered_tags:
        return "Paper"

    return "Publication"


def parse_epoch_atom(xml_text: str) -> list[EpochItem]:
    """Parse https://epoch.ai/atom.xml into normalized EpochItem instances."""
    stripped = xml_text.strip().lstrip("\ufeff").strip()
    if not stripped:
        raise ValueError("Empty Epoch Atom XML")
    try:
        root = ET.fromstring(stripped)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid Epoch Atom XML: {exc}") from exc

    items: list[EpochItem] = []
    seen_ids: set[str] = set()

    for entry in root.iter():
        if _strip_xml_ns(entry.tag) != "entry":
            continue

        entry_id_raw = ""
        link_alternate = ""
        link_first = ""
        title_raw = ""
        published_raw = ""
        updated_raw = ""
        summary_raw = ""
        authors: list[str] = []
        tags: list[str] = []

        for child in entry:
            name = _strip_xml_ns(child.tag)
            if name == "id" and child.text and not entry_id_raw:
                entry_id_raw = child.text.strip()
            elif name == "link":
                href = (child.attrib.get("href") or (child.text or "")).strip()
                rel = (child.attrib.get("rel") or "alternate").strip().lower()
                if href:
                    if not link_first:
                        link_first = href
                    if rel == "alternate" and not link_alternate:
                        link_alternate = href
            elif name == "title" and child.text and not title_raw:
                title_raw = child.text
            elif name == "published" and child.text and not published_raw:
                published_raw = child.text.strip()
            elif name == "updated" and child.text and not updated_raw:
                updated_raw = child.text.strip()
            elif name == "summary" and not summary_raw:
                summary_raw = "".join(child.itertext())
            elif name == "author":
                for sub in child:
                    if _strip_xml_ns(sub.tag) == "name" and sub.text:
                        author_name = _clean_text(sub.text)
                        if author_name and author_name not in authors:
                            authors.append(author_name)
            elif name == "category":
                term = (child.attrib.get("term") or child.attrib.get("label") or (child.text or "")).strip()
                tag_clean = _clean_text(term)
                if tag_clean and tag_clean not in tags:
                    tags.append(tag_clean)

        canonical = _first_valid_http_url(link_alternate, link_first, entry_id_raw)
        if not canonical or canonical in seen_ids:
            continue
        seen_ids.add(canonical)

        published_at, pub_date_only = parse_datetime_utc(published_raw)
        updated_at, upd_date_only = parse_datetime_utc(updated_raw)
        if published_at is None and updated_at is not None:
            published_at = updated_at
            date_only = upd_date_only
        else:
            date_only = pub_date_only

        title = _clean_text(title_raw) or _title_from_slug(canonical)
        feed_summary = _clean_text(summary_raw)
        category = infer_epoch_category(canonical, tags)

        items.append(
            EpochItem(
                id=canonical,
                source="epoch_atom",
                category=category,
                title=title,
                url=canonical,
                published_at=published_at,
                updated_at=updated_at,
                date_only=date_only,
                authors=authors,
                tags=tags,
                feed_summary=feed_summary,
                raw_html="",
            )
        )

    return items


def _extract_epoch_links_from_html(raw_html: str) -> set[str]:
    if not raw_html:
        return set()
    urls: set[str] = set()
    for match in _EPOCH_URL_RE.findall(raw_html):
        cleaned = match.rstrip(".,;:!?\"'")
        canonical = canonicalize_url(cleaned)
        if canonical:
            urls.add(canonical)
    return urls


def parse_substack_rss(
    xml_text: str,
    *,
    brief_only: bool = True,
    known_epoch_urls: set[str] | None = None,
    known_epoch_titles: set[str] | None = None,
) -> list[EpochItem]:
    """Parse https://epochai.substack.com/feed.

    When brief_only=True (default), strictly keep Substack-exclusive
    "The Epoch Brief" issues and exclude cross-posts of epoch.ai articles.
    """
    stripped = xml_text.strip().lstrip("\ufeff").strip()
    if not stripped:
        raise ValueError("Empty Substack RSS XML")
    try:
        root = ET.fromstring(stripped)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid Substack RSS XML: {exc}") from exc

    norm_known_urls = {canonicalize_url(u) for u in (known_epoch_urls or set()) if u}
    norm_known_titles = {_normalize_title(t) for t in (known_epoch_titles or set()) if t}

    items: list[EpochItem] = []
    seen_ids: set[str] = set()

    for elem in root.iter():
        if _strip_xml_ns(elem.tag) != "item":
            continue

        title_raw = ""
        link_raw = ""
        guid_raw = ""
        pub_date_raw = ""
        description_raw = ""
        content_encoded = ""
        authors: list[str] = []
        tags: list[str] = []

        for child in elem:
            name = _strip_xml_ns(child.tag)
            text = child.text or ""
            if name == "title" and text and not title_raw:
                title_raw = text
            elif name == "link" and text.strip() and not link_raw:
                link_raw = text.strip()
            elif name == "guid" and text.strip() and not guid_raw:
                guid_raw = text.strip()
            elif name == "pubdate" and text.strip() and not pub_date_raw:
                pub_date_raw = text.strip()
            elif name == "description" and text and not description_raw:
                description_raw = text
            elif name == "encoded" and text and not content_encoded:
                content_encoded = text
            elif name in ("creator", "author") and text.strip():
                author_clean = _clean_text(text)
                if author_clean and author_clean not in authors:
                    authors.append(author_clean)
            elif name == "category" and text.strip():
                tag_clean = _clean_text(text)
                if tag_clean and tag_clean not in tags:
                    tags.append(tag_clean)

        canonical = _first_valid_http_url(link_raw, guid_raw)
        if not canonical or canonical in seen_ids:
            continue

        title = _clean_text(title_raw) or _title_from_slug(canonical)
        norm_title = _normalize_title(title)
        is_brief = title.lower().startswith("the epoch brief")

        if brief_only and not is_brief:
            continue

        if canonical in norm_known_urls:
            continue
        if norm_title and norm_title in norm_known_titles:
            continue

        # When brief_only=False, still drop non-Brief cross-posts that link directly
        # to a known epoch.ai article already present in atom.xml.
        if not is_brief and norm_known_urls:
            linked_epoch_urls = _extract_epoch_links_from_html(content_encoded or description_raw)
            if linked_epoch_urls & norm_known_urls:
                continue

        seen_ids.add(canonical)
        published_at, date_only = parse_datetime_utc(pub_date_raw)
        feed_summary = _clean_text(description_raw)
        raw_html = content_encoded.strip() if content_encoded.strip() else (
            description_raw.strip() if ("<" in description_raw and ">" in description_raw) else ""
        )

        items.append(
            EpochItem(
                id=canonical,
                source="epoch_substack",
                category="The Epoch Brief" if is_brief else "Publication",
                title=title,
                url=canonical,
                published_at=published_at,
                updated_at=None,
                date_only=date_only,
                authors=authors,
                tags=tags,
                feed_summary=feed_summary,
                raw_html=raw_html,
            )
        )

    return items


def fetch_all_sources(
    client: ResilientHttpClient,
    settings: Settings,
) -> tuple[list[EpochItem], dict[str, str]]:
    """Fetch enabled Epoch AI feeds independently so one outage does not block the other."""
    all_items: list[EpochItem] = []
    source_errors: dict[str, str] = {}
    atom_items: list[EpochItem] = []

    try:
        atom_resp = client.get(
            settings.atom_feed_url,
            accept="application/atom+xml,application/xml,text/xml,*/*;q=0.8",
        )
        atom_items = parse_epoch_atom(atom_resp.text)
        all_items.extend(atom_items)
    except Exception as exc:
        source_errors["epoch_atom"] = str(exc)

    if settings.include_substack_brief:
        try:
            sub_resp = client.get(
                settings.substack_feed_url,
                accept="application/rss+xml,application/xml,text/xml,*/*;q=0.8",
            )
            known_urls = {item.id for item in atom_items}
            known_titles = {item.title for item in atom_items}
            sub_items = parse_substack_rss(
                sub_resp.text,
                brief_only=True,
                known_epoch_urls=known_urls,
                known_epoch_titles=known_titles,
            )
            seen_ids = {item.id for item in all_items}
            for item in sub_items:
                if item.id not in seen_ids:
                    seen_ids.add(item.id)
                    all_items.append(item)
        except Exception as exc:
            source_errors["epoch_substack"] = str(exc)

    return all_items, source_errors
