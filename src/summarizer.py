from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any
from urllib.parse import urlparse

from .config import Settings
from .models import EpochItem, ExtractedContent, SummaryResult

logger = logging.getLogger(__name__)

_SECRET_REDACT_RE = re.compile(
    r"(?i)(?:sk-[a-z0-9_-]{8,}|bearer\s+[a-z0-9._-]{8,}|api[_-]?key\s*[:=]\s*[^\s,;\"']+)"
)

_SYSTEM_INSTRUCTIONS = (
    "You are a concise, technically accurate AI research editor summarizing official Epoch AI "
    "publications for an informed reader. Use ONLY facts present in the supplied text; never "
    "invent numbers, benchmarks, dates, model names, or external claims. Return valid JSON only."
)

_FALLBACK_LINK_ONLY_MESSAGE = (
    "Full article text could not be extracted automatically. "
    "Open the official link below to read this Epoch AI publication."
)

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])")


def _clean_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _strip_markdown(text: str) -> str:
    cleaned = text.strip()
    cleaned = re.sub(r"^[-*•]\s+", "", cleaned)
    cleaned = re.sub(r"^\d+[.)]\s+", "", cleaned)
    cleaned = cleaned.replace("**", "").replace("__", "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _truncate_cleanly(text: str, max_chars: int) -> str:
    """Truncate text cleanly without exceeding max_chars."""
    if max_chars <= 0:
        return ""
    stripped = (text or "").strip()
    if len(stripped) <= max_chars:
        return stripped

    candidate = stripped[:max_chars]
    floor = int(max_chars * 0.6)

    for sep in ("\n\n", "\n", ". ", "! ", "? "):
        idx = candidate.rfind(sep)
        if idx >= floor:
            end = idx + (1 if sep in (". ", "! ", "? ") else 0)
            return candidate[:end].strip()

    space_idx = candidate.rfind(" ")
    if space_idx >= floor:
        return candidate[:space_idx].strip()

    return candidate.strip()


def _truncate_sentence(text: str, max_chars: int) -> str:
    cleaned = _clean_whitespace(text)
    if len(cleaned) <= max_chars:
        return cleaned
    cut = cleaned[: max_chars - 1].rsplit(" ", 1)[0].strip()
    if not cut:
        cut = cleaned[: max_chars - 1].strip()
    return cut.rstrip(",;:") + "…"


def _extract_clean_sentences(text: str) -> list[str]:
    if not text or not text.strip():
        return []
    punctuated: list[str] = []
    other: list[str] = []
    for paragraph in re.split(r"\n\s*\n+", text.strip()):
        para_clean = _clean_whitespace(paragraph)
        if len(para_clean) < 20:
            continue
        # Skip pipe-delimited table rows extracted from HTML charts/tables (kept in full text for the LLM).
        if para_clean.count(" | ") >= 2 or (
            " | " in para_clean and not re.search(r"[.!?][\"')”’]?$", para_clean)
        ):
            continue
        parts = _SENTENCE_SPLIT_RE.split(para_clean)
        for part in parts:
            sent = _clean_whitespace(part)
            if len(sent) < 20:
                continue
            if re.search(r"[.!?][\"')”’]?$", sent):
                punctuated.append(sent)
            else:
                other.append(sent)
    return punctuated if len(punctuated) >= 2 else (punctuated + other)


def _is_duplicate_text(candidate: str, existing: list[str]) -> bool:
    norm_c = re.sub(r"[^a-z0-9]+", " ", candidate.lower()).strip()
    if not norm_c:
        return True
    prefix_c = norm_c[:60]
    for prev in existing:
        norm_p = re.sub(r"[^a-z0-9]+", " ", prev.lower()).strip()
        if not norm_p:
            continue
        if norm_c in norm_p or norm_p in norm_c or prefix_c == norm_p[:60]:
            return True
    return False


def build_fallback_summary(item: EpochItem, extracted: ExtractedContent) -> SummaryResult:
    """Build a deterministic, grounded fallback summary so no alert is ever dropped."""
    feed_summary = _clean_whitespace(item.feed_summary)
    subtitle = _clean_whitespace(extracted.subtitle)
    body_sentences = _extract_clean_sentences(extracted.text)

    if not feed_summary and not subtitle and not body_sentences:
        return SummaryResult(
            what_happened=_FALLBACK_LINK_ONLY_MESSAGE,
            key_details=[],
            why_it_matters="",
            method="fallback_link_only",
            model="",
        )

    used_texts: list[str] = []
    if feed_summary:
        what_happened = _truncate_sentence(feed_summary, 320)
        used_texts.append(feed_summary)
    elif subtitle:
        what_happened = _truncate_sentence(subtitle, 320)
        used_texts.append(subtitle)
    else:
        lead_parts = [body_sentences[0]]
        if len(body_sentences) > 1 and len(lead_parts[0]) < 160:
            lead_parts.append(body_sentences[1])
        what_happened = _truncate_sentence(" ".join(lead_parts), 320)
        used_texts.extend(lead_parts)

    key_details: list[str] = []
    for cand in body_sentences:
        if len(key_details) >= 3:
            break
        if len(cand) < 25:
            continue
        if _is_duplicate_text(cand, used_texts):
            continue
        key_details.append(_truncate_sentence(cand, 220))
        used_texts.append(cand)

    # Only fall back to subtitle in key_details if body prose could not supply any takeaways
    # (prevents duplicating the subtitle shown directly under the headline).
    if not key_details and subtitle and len(subtitle) >= 25 and not _is_duplicate_text(subtitle, used_texts):
        key_details.append(_truncate_sentence(subtitle, 220))

    return SummaryResult(
        what_happened=what_happened,
        key_details=key_details,
        why_it_matters="",
        method="fallback_excerpt",
        model="",
    )


def _strip_code_fences(raw: str) -> str:
    text = raw.strip()
    fence = re.match(r"^```(?:json)?\s*\n?(.*?)\n?```$", text, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        return fence.group(1).strip()
    return text


def _normalize_key_details(raw_details: Any) -> list[str]:
    if isinstance(raw_details, list):
        items = [_strip_markdown(str(entry)) for entry in raw_details]
    elif isinstance(raw_details, str):
        lines = [line.strip() for line in raw_details.splitlines() if line.strip()]
        items = [_strip_markdown(line) for line in lines]
    else:
        items = []
    cleaned = [item for item in items if item]
    return cleaned[:4]


def _parse_json_summary(raw_text: str) -> tuple[str, list[str], str] | None:
    stripped = _strip_code_fences(raw_text)
    candidates = [stripped]
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start:
        sliced = stripped[start : end + 1]
        if sliced != stripped:
            candidates.append(sliced)

    for candidate in candidates:
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        what_happened = _strip_markdown(
            str(payload.get("what_happened") or payload.get("bottom_line") or "")
        )
        key_details = _normalize_key_details(
            payload.get("key_details") if "key_details" in payload else payload.get("key_takeaways")
        )
        why_it_matters = _strip_markdown(str(payload.get("why_it_matters") or ""))
        if what_happened:
            return what_happened, key_details, why_it_matters
    return None


def _parse_labeled_summary(raw_text: str) -> tuple[str, list[str], str] | None:
    what_parts: list[str] = []
    details: list[str] = []
    why_parts: list[str] = []
    section: str | None = None

    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        plain = line.replace("**", "").strip()
        match = re.match(
            r"^(What happened|Bottom line|Key details|Key takeaways|Why it matters)\s*:\s*(.*)$",
            plain,
            flags=re.IGNORECASE,
        )
        if match:
            heading = match.group(1).lower()
            rest = _strip_markdown(match.group(2))
            if heading in ("what happened", "bottom line"):
                section = "what"
                if rest:
                    what_parts.append(rest)
            elif heading in ("key details", "key takeaways"):
                section = "details"
                if rest:
                    details.append(rest)
            else:
                section = "why"
                if rest:
                    why_parts.append(rest)
            continue

        cleaned = _strip_markdown(line)
        if not cleaned:
            continue
        if section == "what":
            what_parts.append(cleaned)
        elif section == "details":
            details.append(cleaned)
        elif section == "why":
            why_parts.append(cleaned)

    what_happened = " ".join(what_parts).strip()
    why_it_matters = " ".join(why_parts).strip()
    if what_happened:
        return what_happened, details[:4], why_it_matters
    return None


def parse_structured_summary(raw_text: str) -> tuple[str, list[str], str] | None:
    """Parse JSON (preferred) or labeled plain-text summary into structured fields."""
    if not raw_text or not raw_text.strip():
        return None
    parsed = _parse_json_summary(raw_text)
    if parsed is not None:
        return parsed
    return _parse_labeled_summary(raw_text)


def _extract_responses_text(response: Any) -> str:
    direct = getattr(response, "output_text", None)
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    output = getattr(response, "output", None)
    if isinstance(output, list):
        chunks: list[str] = []
        for entry in output:
            content = getattr(entry, "content", None)
            if not isinstance(content, list):
                continue
            for block in content:
                text = getattr(block, "text", None)
                if isinstance(text, str) and text.strip():
                    chunks.append(text.strip())
        if chunks:
            return "\n".join(chunks).strip()
    return ""


def _extract_chat_text(response: Any) -> tuple[str, str | None]:
    choices = getattr(response, "choices", None)
    if not isinstance(choices, list) or not choices:
        return "", None
    first = choices[0]
    finish_reason = getattr(first, "finish_reason", None)
    message = getattr(first, "message", None)
    content = getattr(message, "content", None)
    if isinstance(content, str):
        return content.strip(), finish_reason
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]).strip())
            elif getattr(item, "text", None):
                parts.append(str(getattr(item, "text")).strip())
        return "\n".join(parts).strip(), finish_reason
    return "", finish_reason


def _is_custom_base_url(base_url: str | None) -> bool:
    if not base_url:
        return False
    host = urlparse(base_url.strip()).netloc.lower()
    return bool(host) and host != "api.openai.com"


def _format_usage_meta(response: Any) -> str:
    usage = getattr(response, "usage", None)
    if usage is None:
        return "usage=unknown"
    out_tokens = getattr(usage, "output_tokens", None)
    details = getattr(usage, "output_tokens_details", None)
    reasoning_tokens = getattr(details, "reasoning_tokens", None) if details is not None else None
    parts: list[str] = []
    if out_tokens is not None:
        parts.append(f"output_tokens={out_tokens}")
    if reasoning_tokens is not None:
        parts.append(f"reasoning_tokens={reasoning_tokens}")
    return ", ".join(parts) if parts else "usage=present"


def _safe_exc_meta(exc: Exception) -> str:
    parts = [f"error_type={type(exc).__name__}"]
    status_code = getattr(exc, "status_code", None)
    if status_code is not None:
        parts.append(f"status_code={status_code}")
    code = getattr(exc, "code", None)
    if code:
        parts.append(f"code={code}")
    raw_msg = _clean_whitespace(str(exc))
    if raw_msg:
        scrubbed = _SECRET_REDACT_RE.sub("[REDACTED]", raw_msg)
        parts.append(f"detail={scrubbed[:180]}")
    cause = getattr(exc, "__cause__", None)
    if cause is not None:
        cause_msg = _SECRET_REDACT_RE.sub("[REDACTED]", _clean_whitespace(str(cause)))
        parts.append(f"cause={type(cause).__name__}:{cause_msg[:120]}")
    return ", ".join(parts)


class ArticleSummarizer:
    """Summarize Epoch AI publications with OpenAI Responses API and zero-drop fallback."""

    def __init__(self, settings: Settings, *, client: object | None = None) -> None:
        self.settings = settings
        self.client = client
        api_key = (self.settings.openai_api_key or "").strip()
        if self.client is None and api_key:
            try:
                from openai import OpenAI
            except ImportError:  # pragma: no cover
                self.client = None
                return
            kwargs: dict[str, Any] = {
                "api_key": api_key,
                "base_url": (self.settings.openai_base_url or "").strip() or "https://api.openai.com/v1",
                "timeout": float(max(30, self.settings.request_timeout_seconds)),
                "max_retries": 2,
            }
            self.client = OpenAI(**kwargs)

    def _build_prompt(self, item: EpochItem, extracted: ExtractedContent) -> str:
        if item.published_at is None:
            published_label = "unknown"
        elif item.date_only:
            published_label = item.published_at.strftime("%Y-%m-%d")
        else:
            published_label = item.published_at.isoformat()

        meta_lines = [
            f"Category: {item.category}",
            f"Title: {item.title}",
            f"Published: {published_label}",
        ]
        if extracted.subtitle:
            meta_lines.append(f"Subtitle: {extracted.subtitle}")
        if item.authors:
            meta_lines.append(f"Authors: {', '.join(item.authors)}")
        if item.tags:
            meta_lines.append(f"Tags: {', '.join(item.tags)}")
        if extracted.arxiv_url:
            meta_lines.append(f"arXiv link: {extracted.arxiv_url}")
        if extracted.youtube_url:
            meta_lines.append(f"YouTube link: {extracted.youtube_url}")
        if item.feed_summary:
            meta_lines.append(f"Official abstract: {_clean_whitespace(item.feed_summary)}")

        instructions_block = (
            "Summarize this official Epoch AI publication for a busy reader tracking AI progress, "
            "compute, benchmarks, and policy.\n\n"
            "Requirements:\n"
            "- Strictly ground every statement in the supplied text; never add external facts or guess numbers.\n"
            "- Preserve exact figures, percentages, multipliers, dates, and model/benchmark names verbatim.\n"
            "- Return ONLY a single valid JSON object with exact keys:\n"
            '  {"what_happened": "...", "key_details": ["...", "..."], "why_it_matters": "..."}\n'
            "- what_happened: 1-2 crisp sentences capturing the headline finding or release.\n"
            "- key_details: array of 2-4 concise bullet strings (empirical results, methodology caveats, scope).\n"
            "- why_it_matters: 1-2 concise sentences on significance for AI progress, compute, policy, or industry.\n"
            "- Keep total summary across all fields concise (~100-160 words) with plain text (no Markdown).\n\n"
        )
        metadata_block = "\n".join(meta_lines) + "\n\nContent:\n"
        header = instructions_block + metadata_block

        max_input = max(500, self.settings.openai_max_input_chars)
        remaining = max_input - len(header)
        source_body = (extracted.text or extracted.subtitle or item.feed_summary or "").strip()
        if remaining <= 0:
            return _truncate_cleanly(header, max_input)
        truncated_body = _truncate_cleanly(source_body, remaining)
        return _truncate_cleanly(header + truncated_body, max_input)

    def _call_responses(self, request: dict[str, Any]) -> Any:
        assert self.client is not None
        while True:
            try:
                return self.client.responses.create(**request)  # type: ignore[attr-defined]
            except TypeError as exc:
                msg = str(exc).lower()
                if "safety_identifier" in request and "safety_identifier" in msg:
                    request.pop("safety_identifier", None)
                    continue
                if "reasoning" in request and "reasoning" in msg:
                    request.pop("reasoning", None)
                    continue
                raise
            except Exception as exc:
                msg = str(exc).lower()
                if "safety_identifier" in request and "safety_identifier" in msg:
                    request.pop("safety_identifier", None)
                    continue
                if "reasoning" in request and "reasoning" in msg:
                    request.pop("reasoning", None)
                    continue
                raise

    def _summarize_via_responses(
        self,
        item: EpochItem,
        prompt: str,
        *,
        custom_base_url: bool,
    ) -> SummaryResult | None:
        assert self.client is not None
        request: dict[str, Any] = {
            "model": self.settings.openai_model,
            "instructions": _SYSTEM_INSTRUCTIONS,
            "input": prompt,
            "max_output_tokens": self.settings.openai_max_output_tokens,
            "store": False,
        }
        if not custom_base_url:
            request["safety_identifier"] = hashlib.sha256(item.id.encode("utf-8")).hexdigest()[:32]
        if self.settings.openai_reasoning_effort:
            request["reasoning"] = {"effort": self.settings.openai_reasoning_effort}

        response = self._call_responses(request)
        raw_text = _extract_responses_text(response)
        parsed = parse_structured_summary(raw_text)
        incomplete_reason = getattr(getattr(response, "incomplete_details", None), "reason", None)
        final_resp = response
        final_text = raw_text
        final_incomplete = incomplete_reason

        if incomplete_reason == "max_output_tokens":
            retry_tokens = min(4000, self.settings.openai_max_output_tokens * 3)
            logger.warning(
                "OpenAI responses truncated (model=%s, incomplete_reason=%s, %s); retrying with max_output_tokens=%d",
                self.settings.openai_model,
                incomplete_reason,
                _format_usage_meta(response),
                retry_tokens,
            )
            retry_req = dict(request)
            retry_req["max_output_tokens"] = retry_tokens
            try:
                retry_resp = self._call_responses(retry_req)
                retry_text = _extract_responses_text(retry_resp)
                retry_parsed = parse_structured_summary(retry_text)
                final_resp = retry_resp
                final_text = retry_text
                final_incomplete = getattr(getattr(retry_resp, "incomplete_details", None), "reason", None)
                if retry_parsed is not None:
                    parsed = retry_parsed
            except Exception as exc:
                logger.warning(
                    "OpenAI responses retry failed (model=%s, %s)",
                    self.settings.openai_model,
                    _safe_exc_meta(exc),
                )
                if parsed is None:
                    raise

        if parsed is None:
            logger.warning(
                "OpenAI responses returned unparseable/empty summary (model=%s, status=%s, incomplete_reason=%s, text_len=%d, %s); falling back",
                self.settings.openai_model,
                getattr(final_resp, "status", None),
                final_incomplete,
                len(final_text),
                _format_usage_meta(final_resp),
            )
            return None

        what_happened, key_details, why_it_matters = parsed
        return SummaryResult(
            what_happened=what_happened,
            key_details=key_details,
            why_it_matters=why_it_matters,
            method="openai_responses",
            model=self.settings.openai_model,
        )

    def _call_chat_completions(self, prompt: str, *, max_tokens: int) -> Any:
        assert self.client is not None
        messages = [
            {"role": "system", "content": _SYSTEM_INSTRUCTIONS},
            {"role": "user", "content": prompt},
        ]
        try:
            return self.client.chat.completions.create(  # type: ignore[attr-defined]
                model=self.settings.openai_model,
                messages=messages,
                max_tokens=max_tokens,
            )
        except Exception as exc:
            if "max_tokens" in str(exc).lower() and "max_completion_tokens" in str(exc).lower():
                return self.client.chat.completions.create(  # type: ignore[attr-defined]
                    model=self.settings.openai_model,
                    messages=messages,
                    max_completion_tokens=max_tokens,
                )
            raise

    def _summarize_via_chat_completions(self, prompt: str) -> SummaryResult | None:
        response = self._call_chat_completions(prompt, max_tokens=self.settings.openai_max_output_tokens)
        raw_text, finish_reason = _extract_chat_text(response)
        parsed = parse_structured_summary(raw_text)

        if finish_reason == "length":
            retry_tokens = min(4000, self.settings.openai_max_output_tokens * 3)
            logger.warning(
                "OpenAI chat completions truncated (model=%s, finish_reason=%s); retrying with max_tokens=%d",
                self.settings.openai_model,
                finish_reason,
                retry_tokens,
            )
            try:
                retry_resp = self._call_chat_completions(prompt, max_tokens=retry_tokens)
                retry_text, finish_reason = _extract_chat_text(retry_resp)
                retry_parsed = parse_structured_summary(retry_text)
                if retry_parsed is not None:
                    parsed = retry_parsed
                    raw_text = retry_text
            except Exception as exc:
                logger.warning(
                    "OpenAI chat completions retry failed (model=%s, %s)",
                    self.settings.openai_model,
                    _safe_exc_meta(exc),
                )
                if parsed is None:
                    raise

        if parsed is None:
            logger.warning(
                "OpenAI chat completions returned unparseable/empty summary (model=%s, finish_reason=%s, text_len=%d); falling back",
                self.settings.openai_model,
                finish_reason,
                len(raw_text),
            )
            return None

        what_happened, key_details, why_it_matters = parsed
        return SummaryResult(
            what_happened=what_happened,
            key_details=key_details,
            why_it_matters=why_it_matters,
            method="openai_chat_completions",
            model=self.settings.openai_model,
        )

    def summarize(self, item: EpochItem, extracted: ExtractedContent) -> SummaryResult:
        """Summarize an Epoch AI item with guaranteed zero-drop fallback."""
        source_material = _clean_whitespace(
            " ".join(
                part
                for part in (extracted.text, extracted.subtitle, item.feed_summary)
                if part and part.strip()
            )
        )
        if not (self.settings.openai_api_key or "").strip() or self.client is None or len(source_material) < 40:
            return build_fallback_summary(item, extracted)

        prompt = self._build_prompt(item, extracted)
        custom_base = _is_custom_base_url(self.settings.openai_base_url)

        has_responses = hasattr(self.client, "responses") and hasattr(
            getattr(self.client, "responses"), "create"
        )
        has_chat = hasattr(self.client, "chat") and hasattr(
            getattr(self.client, "chat"), "completions"
        )

        if has_responses:
            try:
                result = self._summarize_via_responses(item, prompt, custom_base_url=custom_base)
                if result is not None:
                    return result
            except Exception as exc:
                logger.warning(
                    "OpenAI responses API failed (model=%s, %s); falling back",
                    self.settings.openai_model,
                    _safe_exc_meta(exc),
                )
                if not (custom_base and has_chat):
                    return build_fallback_summary(item, extracted)

        if custom_base and has_chat:
            try:
                result = self._summarize_via_chat_completions(prompt)
                if result is not None:
                    return result
            except Exception as exc:
                logger.warning(
                    "OpenAI chat completions API failed (model=%s, %s); falling back",
                    self.settings.openai_model,
                    _safe_exc_meta(exc),
                )
                return build_fallback_summary(item, extracted)

        return build_fallback_summary(item, extracted)
