from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional


def utc_now() -> datetime:
    """Return the current UTC-aware datetime."""
    return datetime.now(timezone.utc)


@dataclass
class EpochItem:
    id: str
    source: str
    category: str
    title: str
    url: str
    published_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    date_only: bool = False
    authors: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    feed_summary: str = ""
    raw_html: str = ""


@dataclass
class ExtractedContent:
    text: str
    word_count: int
    subtitle: str = ""
    arxiv_url: Optional[str] = None
    youtube_url: Optional[str] = None
    extraction_method: str = ""


@dataclass
class SummaryResult:
    what_happened: str
    key_details: list[str]
    why_it_matters: str
    method: str
    model: str = ""


@dataclass
class RunStats:
    fetched: int = 0
    baselined: int = 0
    skipped_seen: int = 0
    skipped_stale: int = 0
    sent: int = 0
    errors: list[str] = field(default_factory=list)
