from __future__ import annotations

from datetime import datetime, timezone
from email.message import EmailMessage
import hashlib
import os
from html import escape
import re
import smtplib
import ssl
import time
from typing import Callable, Optional
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import Settings
from .models import EpochItem, ExtractedContent, SummaryResult, utc_now

CATEGORY_STYLES: dict[str, dict[str, str]] = {
    "Data Insight": {
        "pill_bg": "#e6f7f5",
        "pill_border": "#99e0d8",
        "pill_text": "#0f5c54",
        "accent": "#0d9488",
        "accent_bg": "#f0fdfa",
    },
    "Report": {
        "pill_bg": "#eef2ff",
        "pill_border": "#c7d2fe",
        "pill_text": "#3730a3",
        "accent": "#4f46e5",
        "accent_bg": "#f5f7ff",
    },
    "Gradient Update": {
        "pill_bg": "#f5f3ff",
        "pill_border": "#ddd6fe",
        "pill_text": "#5b21b6",
        "accent": "#7c3aed",
        "accent_bg": "#faf8ff",
    },
    "The Epoch Brief": {
        "pill_bg": "#fef3c7",
        "pill_border": "#fde68a",
        "pill_text": "#92400e",
        "accent": "#d97706",
        "accent_bg": "#fffbeb",
    },
    "Paper": {
        "pill_bg": "#ecfdf5",
        "pill_border": "#a7f3d0",
        "pill_text": "#065f46",
        "accent": "#059669",
        "accent_bg": "#f0fdf9",
    },
    "Update": {
        "pill_bg": "#e0f2fe",
        "pill_border": "#bae6fd",
        "pill_text": "#075985",
        "accent": "#0284c7",
        "accent_bg": "#f0f9ff",
    },
    "Podcast": {
        "pill_bg": "#ffe4e6",
        "pill_border": "#fecdd3",
        "pill_text": "#9f1239",
        "accent": "#e11d48",
        "accent_bg": "#fff1f2",
    },
    "Topic Overview": {
        "pill_bg": "#f1f5f9",
        "pill_border": "#cbd5e1",
        "pill_text": "#334155",
        "accent": "#475569",
        "accent_bg": "#f8fafc",
    },
    "Publication": {
        "pill_bg": "#f3f4f6",
        "pill_border": "#d1d5db",
        "pill_text": "#374151",
        "accent": "#4b5563",
        "accent_bg": "#f9fafb",
    },
}


def _resolve_timezone(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        return ZoneInfo("UTC")


def _safe_http_url(url: str | None) -> str | None:
    if not url:
        return None
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
        return cleaned
    return None


def deterministic_message_id(identity: str, domain: str = "epoch-ai-alerts.local") -> str:
    """Return a deterministic RFC 5322 Message-ID derived from a canonical identity."""
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
    return f"<{digest}@{domain}>"


def build_subject(item: EpochItem, *, is_update: bool = False, max_length: int = 140) -> str:
    """Build `[Epoch AI | {category}] {title}`, cleanly trimmed if very long."""
    category = re.sub(r"\s+", " ", (item.category or "Publication")).strip()
    title = re.sub(r"\s+", " ", (item.title or "New Publication")).strip()
    prefix = f"[Epoch AI | {category}]"
    if is_update:
        prefix = f"{prefix} [Updated]"
    full = f"{prefix} {title}"
    if len(full) <= max_length:
        return full
    available = max_length - len(prefix) - 2  # space + ellipsis
    if available <= 12:
        return full[: max_length - 1].rstrip() + "…"
    trimmed_title = title[:available].rsplit(" ", 1)[0].strip() or title[:available].strip()
    return f"{prefix} {trimmed_title.rstrip(',;:- ')}…"


def format_published_label(
    item: EpochItem,
    *,
    display_timezone: str = "Asia/Tokyo",
    detected_at: datetime | None = None,
) -> str:
    """Format published date cleanly, respecting date_only so no misleading JST clock is invented."""
    tz = _resolve_timezone(display_timezone)

    if item.published_at is not None:
        pub_utc = item.published_at.astimezone(timezone.utc)
        if item.date_only:
            label = f"Published {pub_utc.strftime('%Y-%m-%d')}"
            if item.updated_at is not None:
                upd_utc = item.updated_at.astimezone(timezone.utc)
                if upd_utc.date() > pub_utc.date():
                    label = f"{label} · Updated {upd_utc.strftime('%Y-%m-%d')}"
            return label

        pub_local = pub_utc.astimezone(tz)
        tz_abbr = pub_local.tzname() or display_timezone
        if pub_local.date() == pub_utc.date():
            label = f"Published {pub_local.strftime('%d %b %Y, %H:%M')} {tz_abbr} ({pub_utc.strftime('%H:%M UTC')})"
        else:
            label = (
                f"Published {pub_local.strftime('%d %b %Y, %H:%M')} {tz_abbr} "
                f"({pub_utc.strftime('%d %b %Y, %H:%M UTC')})"
            )
        if item.updated_at is not None:
            upd_utc = item.updated_at.astimezone(timezone.utc)
            if (upd_utc - pub_utc).total_seconds() >= 3600:
                upd_local = upd_utc.astimezone(tz)
                label = f"{label} · Updated {upd_local.strftime('%d %b %Y, %H:%M')} {tz_abbr}"
        return label

    det_utc = (detected_at or utc_now()).astimezone(timezone.utc)
    det_local = det_utc.astimezone(tz)
    tz_abbr = det_local.tzname() or display_timezone
    return f"Detected {det_local.strftime('%d %b %Y, %H:%M')} {tz_abbr} ({det_utc.strftime('%H:%M UTC')})"


def _primary_cta_label(item: EpochItem) -> str:
    if item.source == "epoch_substack" or "substack.com" in item.url.lower():
        return "Read on Substack"
    return "Read on Epoch AI"


def _fallback_footnote(summary: SummaryResult) -> str:
    if summary.method.startswith("fallback") and os.getenv("DEFER_TO_CODEX") == "1":
        return "Codex summary pending. It will follow in this thread."
    if summary.method == "fallback_link_only":
        return "Full article text was unavailable at fetch time; open the official link directly."
    if summary.method.startswith("fallback"):
        return "Automated excerpt shown (AI summary unavailable); open the official publication for full charts and analysis."
    return ""


def _should_show_subtitle(item: EpochItem, extracted: ExtractedContent, summary: SummaryResult) -> bool:
    sub = re.sub(r"\s+", " ", (extracted.subtitle or "")).strip()
    if not sub:
        return False
    norm_sub = sub.lower()
    if norm_sub == re.sub(r"\s+", " ", (item.title or "")).strip().lower():
        return False
    if norm_sub == re.sub(r"\s+", " ", (summary.what_happened or "")).strip().lower():
        return False
    return True


def render_item_text(
    item: EpochItem,
    extracted: ExtractedContent,
    summary: SummaryResult,
    *,
    display_timezone: str = "Asia/Tokyo",
    is_update: bool = False,
    detected_at: datetime | None = None,
) -> str:
    """Render plain-text version of an Epoch AI publication alert."""
    header_tag = f"Epoch AI · {item.category}"
    if is_update:
        header_tag += " · UPDATED"

    lines: list[str] = [header_tag, item.title]
    if _should_show_subtitle(item, extracted, summary):
        lines.append(extracted.subtitle.strip())
    lines.append("")

    lines.append(format_published_label(item, display_timezone=display_timezone, detected_at=detected_at))
    if item.authors:
        lines.append(f"Authors: {', '.join(item.authors)}")
    if item.tags:
        lines.append(f"Tags: {', '.join(item.tags[:8])}")
    safe_primary_url = _safe_http_url(item.url)
    if safe_primary_url:
        lines.append(f"Link: {safe_primary_url}")
    lines.append("")

    summary_heading = (
        f"QUICK SUMMARY ({summary.model})"
        if not summary.method.startswith("fallback") and summary.model
        else "QUICK SUMMARY (Excerpt)"
    )
    lines.append(summary_heading)
    lines.append(f"Bottom Line: {summary.what_happened.strip()}")

    if summary.key_details:
        lines.append("")
        lines.append("Key Takeaways:")
        for bullet in summary.key_details:
            lines.append(f"- {bullet.strip()}")

    if summary.why_it_matters.strip():
        lines.append("")
        lines.append(f"Why It Matters: {summary.why_it_matters.strip()}")

    footnote = _fallback_footnote(summary)
    if footnote:
        lines.append("")
        lines.append(f"Note: {footnote}")

    arxiv_url = _safe_http_url(extracted.arxiv_url)
    youtube_url = _safe_http_url(extracted.youtube_url)
    if safe_primary_url or arxiv_url or youtube_url:
        lines.append("")
    if safe_primary_url:
        lines.append(f"{_primary_cta_label(item)}: {safe_primary_url}")
    if arxiv_url:
        lines.append(f"arXiv PDF: {arxiv_url}")
    if youtube_url:
        lines.append(f"Watch on YouTube: {youtube_url}")

    return "\n".join(lines)


def render_item_html(
    item: EpochItem,
    extracted: ExtractedContent,
    summary: SummaryResult,
    *,
    display_timezone: str = "Asia/Tokyo",
    is_update: bool = False,
    detected_at: datetime | None = None,
) -> str:
    """Render responsive 600px inline-CSS HTML email card for an Epoch AI item."""
    style = CATEGORY_STYLES.get(item.category, CATEGORY_STYLES["Publication"])
    title_html = escape(item.title)
    category_html = escape(item.category or "Publication")
    safe_primary_url = _safe_http_url(item.url)
    published_html = escape(
        format_published_label(item, display_timezone=display_timezone, detected_at=detected_at)
    )
    preheader = escape(f"{item.category}: {item.title} — {summary.what_happened[:120]}")

    updated_badge = ""
    if is_update:
        updated_badge = (
            '<span style="display:inline-block;margin-left:8px;padding:3px 9px;'
            'background:#fef3c7;border:1px solid #f59e0b;color:#92400e;font-size:11px;'
            'font-weight:700;letter-spacing:0.05em;border-radius:999px;vertical-align:middle">'
            "UPDATED</span>"
        )

    subtitle_html = ""
    if _should_show_subtitle(item, extracted, summary):
        subtitle_html = (
            f'<p style="margin:0 0 12px;color:#475467;font-size:16px;line-height:1.5">'
            f"{escape(extracted.subtitle.strip())}</p>"
        )

    meta_parts = [published_html]
    if item.authors:
        meta_parts.append(f"By {escape(', '.join(item.authors))}")
    meta_html = " &nbsp;&middot;&nbsp; ".join(meta_parts)

    tags_html = ""
    if item.tags:
        chips = "".join(
            f'<span style="display:inline-block;margin:0 6px 6px 0;padding:3px 9px;'
            f'background:#f1f5f9;color:#475569;font-size:12px;font-weight:500;'
            f'border-radius:6px">{escape(tag)}</span>'
            for tag in item.tags[:6]
        )
        tags_html = f'<div style="margin:10px 0 0">{chips}</div>'

    is_fallback = summary.method.startswith("fallback")
    if is_fallback:
        summary_eyebrow = "Quick Summary &middot; Automated Excerpt"
    elif summary.model:
        summary_eyebrow = f"Quick Summary &middot; {escape(summary.model)}"
    else:
        summary_eyebrow = "Quick Summary"

    takeaways_html = ""
    if summary.key_details:
        bullets = "".join(
            f'<li style="margin:0 0 7px;color:#1e293b;font-size:14px;line-height:1.55">'
            f"{escape(detail.strip())}</li>"
            for detail in summary.key_details
            if detail.strip()
        )
        if bullets:
            takeaways_html = (
                f'<div style="margin:0 0 14px">'
                f'<p style="margin:0 0 6px;color:{style["pill_text"]};font-size:12px;'
                f'font-weight:700;letter-spacing:0.04em;text-transform:uppercase">Key Takeaways</p>'
                f'<ul style="margin:0;padding:0 0 0 18px">{bullets}</ul>'
                f"</div>"
            )

    why_html = ""
    if summary.why_it_matters.strip():
        why_html = (
            f'<div style="margin:0">'
            f'<p style="margin:0 0 4px;color:{style["pill_text"]};font-size:12px;'
            f'font-weight:700;letter-spacing:0.04em;text-transform:uppercase">Why It Matters</p>'
            f'<p style="margin:0;color:#1e293b;font-size:14px;line-height:1.6">'
            f"{escape(summary.why_it_matters.strip())}</p>"
            f"</div>"
        )

    footnote = _fallback_footnote(summary)
    footnote_html = ""
    if footnote:
        footnote_html = (
            f'<p style="margin:12px 0 0;color:#64748b;font-size:12px;line-height:1.45;'
            f'font-style:italic">{escape(footnote)}</p>'
        )

    cta_cells: list[str] = []
    if safe_primary_url:
        cta_label = escape(_primary_cta_label(item))
        cta_cells.append(
            f'<td align="center" bgcolor="#0f172a" style="border-radius:8px">'
            f'<a href="{escape(safe_primary_url, quote=True)}" style="display:inline-block;padding:13px 18px;color:#ffffff;font-size:14px;font-weight:700;line-height:1;text-decoration:none">{cta_label}&nbsp;&rarr;</a>'
            f"</td>"
        )
    arxiv_url = _safe_http_url(extracted.arxiv_url)
    if arxiv_url:
        pad = "padding-left:10px" if cta_cells else ""
        cta_cells.append(
            f'<td style="{pad}">'
            f'<a href="{escape(arxiv_url, quote=True)}" style="display:inline-block;padding:12px 15px;'
            f'background:#ffffff;border:1px solid #cbd5e1;border-radius:8px;color:#1e293b;'
            f'font-size:14px;font-weight:600;line-height:1;text-decoration:none">arXiv PDF</a>'
            f"</td>"
        )
    youtube_url = _safe_http_url(extracted.youtube_url)
    if youtube_url:
        pad = "padding-left:10px" if cta_cells else ""
        cta_cells.append(
            f'<td style="{pad}">'
            f'<a href="{escape(youtube_url, quote=True)}" style="display:inline-block;padding:12px 15px;'
            f'background:#ffffff;border:1px solid #cbd5e1;border-radius:8px;color:#1e293b;'
            f'font-size:14px;font-weight:600;line-height:1;text-decoration:none">Watch on YouTube</a>'
            f"</td>"
        )

    cta_block_html = ""
    if cta_cells:
        cta_block_html = (
            '<table role="presentation" cellpadding="0" cellspacing="0" border="0">'
            f'<tr>{"".join(cta_cells)}</tr>'
            "</table>"
        )

    footer_note = (
        "Automated Epoch AI research alert. The official publication remains the source of truth."
    )

    return f"""<!doctype html>
<html lang="en">
  <body style="margin:0;padding:0;background:#f3f5f8;color:#0f172a;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;-webkit-font-smoothing:antialiased">
    <div style="display:none;max-height:0;overflow:hidden;opacity:0;color:transparent">{preheader}</div>
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;background:#f3f5f8">
      <tr>
        <td align="center" style="padding:28px 16px">
          <table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0" style="width:100%;max-width:600px;background:#ffffff;border:1px solid #e2e8f0;border-radius:14px;overflow:hidden">
            <tr>
              <td style="padding:20px 28px;background:#0f172a">
                <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
                  <tr>
                    <td style="vertical-align:middle">
                      <span style="color:#f8fafc;font-size:15px;font-weight:700;letter-spacing:0.04em;text-transform:uppercase">Epoch AI</span>
                    </td>
                    <td align="right" style="vertical-align:middle">
                      <span style="display:inline-block;padding:4px 11px;background:{style['pill_bg']};border:1px solid {style['pill_border']};color:{style['pill_text']};font-size:12px;font-weight:700;letter-spacing:0.02em;border-radius:999px">{category_html}</span>{updated_badge}
                    </td>
                  </tr>
                </table>
              </td>
            </tr>
            <tr>
              <td style="padding:28px">
                <h1 style="margin:0 0 10px;color:#0f172a;font-size:22px;font-weight:700;line-height:1.3;letter-spacing:-0.01em">{title_html}</h1>
                {subtitle_html}
                <p style="margin:0;color:#64748b;font-size:13px;line-height:1.55">{meta_html}</p>
                {tags_html}

                <div style="margin:22px 0 24px;padding:18px 20px;background:{style['accent_bg']};border-left:4px solid {style['accent']};border-radius:0 10px 10px 0">
                  <p style="margin:0 0 12px;color:{style['pill_text']};font-size:11px;font-weight:700;letter-spacing:0.08em;text-transform:uppercase">{summary_eyebrow}</p>

                  <div style="margin:0 0 14px">
                    <p style="margin:0 0 4px;color:{style['pill_text']};font-size:12px;font-weight:700;letter-spacing:0.04em;text-transform:uppercase">Bottom Line</p>
                    <p style="margin:0;color:#0f172a;font-size:15px;line-height:1.6">{escape(summary.what_happened.strip())}</p>
                  </div>
                  {takeaways_html}
                  {why_html}
                  {footnote_html}
                </div>

                {cta_block_html}

                <p style="margin:24px 0 0;color:#94a3b8;font-size:12px;line-height:1.5">{footer_note}</p>
              </td>
            </tr>
          </table>
        </td>
      </tr>
    </table>
  </body>
</html>"""


def render_health_email(
    *,
    source_name: str,
    consecutive_failures: int,
    error: str,
    cooldown_hours: int = 6,
    display_timezone: str = "Asia/Tokyo",
    now: datetime | None = None,
) -> tuple[str, str, str]:
    """Render (subject, text, html) for a source health alert email."""
    tz = _resolve_timezone(display_timezone)
    ts_utc = (now or utc_now()).astimezone(timezone.utc)
    ts_local = ts_utc.astimezone(tz)
    tz_abbr = ts_local.tzname() or display_timezone
    ts_label = f"{ts_local.strftime('%d %b %Y, %H:%M')} {tz_abbr} ({ts_utc.strftime('%H:%M UTC')})"

    subject = f"[Epoch AI Alerts | Health Alert] {source_name} failed {consecutive_failures}x"
    text = "\n".join(
        [
            f"Source: {source_name}",
            f"Time: {ts_label}",
            f"Consecutive failures: {consecutive_failures}",
            f"Last error: {error}",
            "",
            f"Seen state was NOT modified. Next reminder suppressed for {cooldown_hours} hours unless recovered.",
        ]
    )
    html = f"""<!doctype html>
<html lang="en">
  <body style="margin:0;padding:24px;background:#f3f5f8;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Arial,sans-serif;color:#0f172a">
    <div style="max-width:560px;margin:0 auto;background:#ffffff;border:1px solid #fecaca;border-radius:12px;overflow:hidden">
      <div style="padding:18px 24px;background:#991b1b;color:#ffffff;font-weight:700;font-size:16px">Epoch AI Alerts &middot; Source Health Warning</div>
      <div style="padding:22px 24px;font-size:14px;line-height:1.6">
        <p style="margin:0 0 10px">Feed source <code>{escape(source_name)}</code> failed <strong>{consecutive_failures}</strong> consecutive polls as of {escape(ts_label)}.</p>
        <div style="margin:14px 0;padding:12px 14px;background:#fef2f2;border-left:4px solid #dc2626;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:13px;color:#7f1d1d">{escape(error)}</div>
        <p style="margin:0;color:#475569;font-size:13px">Seen state was preserved safely. Another health reminder will not be sent for at least {cooldown_hours} hours unless the source recovers.</p>
      </div>
    </div>
  </body>
</html>"""
    return subject, text, html


def render_recovery_email(
    *,
    source_name: str,
    previous_failures: int = 0,
    display_timezone: str = "Asia/Tokyo",
    now: datetime | None = None,
) -> tuple[str, str, str]:
    """Render (subject, text, html) for a source recovery alert email."""
    tz = _resolve_timezone(display_timezone)
    ts_utc = (now or utc_now()).astimezone(timezone.utc)
    ts_local = ts_utc.astimezone(tz)
    tz_abbr = ts_local.tzname() or display_timezone
    ts_label = f"{ts_local.strftime('%d %b %Y, %H:%M')} {tz_abbr} ({ts_utc.strftime('%H:%M UTC')})"

    subject = f"[Epoch AI Alerts | Recovered] {source_name} is healthy again"
    prior_note = f" after {previous_failures} consecutive failures" if previous_failures > 0 else ""
    text = (
        f"Source {source_name} has recovered{prior_note} as of {ts_label}.\n"
        f"Normal Epoch AI monitoring has resumed without any lost seen-state."
    )
    html = f"""<!doctype html>
<html lang="en">
  <body style="margin:0;padding:24px;background:#f3f5f8;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Arial,sans-serif;color:#0f172a">
    <div style="max-width:560px;margin:0 auto;background:#ffffff;border:1px solid #d1fae5;border-radius:12px;overflow:hidden">
      <div style="padding:18px 24px;background:#065f46;color:#ffffff;font-weight:700;font-size:16px">Epoch AI Alerts &middot; Source Recovered</div>
      <div style="padding:22px 24px;font-size:14px;line-height:1.6">
        <p style="margin:0 0 10px">Feed source <code>{escape(source_name)}</code> is responding normally again{escape(prior_note)} as of {escape(ts_label)}.</p>
        <p style="margin:0;color:#475569">Automated monitoring has resumed with all seen-state intact.</p>
      </div>
    </div>
  </body>
</html>"""
    return subject, text, html


class GmailMailer:
    """Gmail SMTP SSL mailer with single-session connection reuse per alert cycle."""

    def __init__(
        self,
        settings: Settings,
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
        timeout_seconds: int = 30,
    ) -> None:
        self.settings = settings
        self.sleep_fn = sleep_fn
        self.timeout_seconds = timeout_seconds
        self._smtp: Optional[smtplib.SMTP_SSL] = None
        self._in_context: bool = False

    def __enter__(self) -> "GmailMailer":
        self._in_context = True
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._in_context = False
        self.close()

    def close(self) -> None:
        if self._smtp is not None:
            try:
                self._smtp.quit()
            except Exception:
                try:
                    self._smtp.close()
                except Exception:
                    pass
            finally:
                self._smtp = None

    def _connect(self) -> smtplib.SMTP_SSL:
        if self._smtp is not None:
            return self._smtp
        self.settings.validate_email_config()
        ctx = ssl.create_default_context()
        conn = smtplib.SMTP_SSL(
            self.settings.smtp_host,
            self.settings.smtp_port,
            context=ctx,
            timeout=self.timeout_seconds,
        )
        try:
            conn.login(self.settings.email_sender, self.settings.email_password)
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            raise
        self._smtp = conn
        return conn

    def _build_message(self, *, subject: str, text: str, html: str, message_id: str) -> EmailMessage:
        receivers = (
            [r.strip() for r in self.settings.email_receivers if r.strip()]
            if isinstance(self.settings.email_receivers, (list, tuple))
            else [r.strip() for r in str(self.settings.email_receivers).split(",") if r.strip()]
        )
        msg = EmailMessage()
        msg["From"] = self.settings.email_sender
        msg["To"] = ", ".join(receivers)
        msg["Subject"] = subject
        msg["Message-ID"] = message_id
        msg.set_content(text)
        msg.add_alternative(html, subtype="html")
        return msg

    def _deliver(self, message: EmailMessage) -> None:
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                conn = self._connect()
                refused = conn.send_message(message)
                if refused:
                    raise smtplib.SMTPRecipientsRefused(refused)
                if not self._in_context:
                    self.close()
                return
            except (smtplib.SMTPException, OSError) as exc:
                last_exc = exc
                self.close()
                if attempt == 0:
                    self.sleep_fn(2.0)
        assert last_exc is not None
        raise last_exc

    def send_item_alert(
        self,
        item: EpochItem,
        extracted: ExtractedContent,
        summary: SummaryResult,
        *,
        is_update: bool = False,
        detected_at: datetime | None = None,
    ) -> str:
        """Send an Epoch AI publication alert email and return its Message-ID."""
        identity = item.id
        if is_update and item.updated_at is not None:
            identity = f"{item.id}#updated:{item.updated_at.astimezone(timezone.utc).isoformat()}"
        msg_id = deterministic_message_id(identity)
        subject = build_subject(item, is_update=is_update)
        text = render_item_text(
            item,
            extracted,
            summary,
            display_timezone=self.settings.display_timezone,
            is_update=is_update,
            detected_at=detected_at,
        )
        html = render_item_html(
            item,
            extracted,
            summary,
            display_timezone=self.settings.display_timezone,
            is_update=is_update,
            detected_at=detected_at,
        )
        self._deliver(self._build_message(subject=subject, text=text, html=html, message_id=msg_id))
        return msg_id

    def send_health_alert(
        self,
        source_name: str,
        consecutive_failures: int,
        error: str,
        *,
        cooldown_hours: int | None = None,
        now: datetime | None = None,
    ) -> str:
        """Send a source health failure warning email."""
        ts_now = now or utc_now()
        cd = cooldown_hours if cooldown_hours is not None else self.settings.health_alert_cooldown_hours
        subject, text, html = render_health_email(
            source_name=source_name,
            consecutive_failures=consecutive_failures,
            error=error,
            cooldown_hours=cd,
            display_timezone=self.settings.display_timezone,
            now=ts_now,
        )
        msg_id = deterministic_message_id(f"health:{source_name}:{ts_now.strftime('%Y%m%d%H')}")
        self._deliver(self._build_message(subject=subject, text=text, html=html, message_id=msg_id))
        return msg_id

    def send_recovery_alert(
        self,
        source_name: str,
        *,
        previous_failures: int = 0,
        now: datetime | None = None,
    ) -> str:
        """Send a source recovery confirmation email."""
        ts_now = now or utc_now()
        subject, text, html = render_recovery_email(
            source_name=source_name,
            previous_failures=previous_failures,
            display_timezone=self.settings.display_timezone,
            now=ts_now,
        )
        msg_id = deterministic_message_id(f"recovery:{source_name}:{ts_now.isoformat()}")
        self._deliver(self._build_message(subject=subject, text=text, html=html, message_id=msg_id))
        return msg_id
