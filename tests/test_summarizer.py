from __future__ import annotations

from datetime import datetime, timezone
import json
from types import SimpleNamespace

from src.config import Settings
from src.models import EpochItem, ExtractedContent
from src.summarizer import ArticleSummarizer, build_fallback_summary, parse_structured_summary


class _FakeResponsesAPI:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self._handler(kwargs)


class _FakeChatCompletionsAPI:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self._handler(kwargs)


def _sample_item(*, feed_summary: str = "Official Epoch AI abstract about EBR-bench.") -> EpochItem:
    return EpochItem(
        id="https://epoch.ai/data-insights/ebr-bench-learning-from-practice",
        source="epoch_atom",
        category="Data Insight",
        title="AI can now learn from practice almost as much as humans on EBR-bench",
        url="https://epoch.ai/data-insights/ebr-bench-learning-from-practice",
        published_at=datetime(2026, 12, 7, 0, 0, tzinfo=timezone.utc),
        updated_at=datetime(2026, 12, 7, 0, 0, tzinfo=timezone.utc),
        date_only=True,
        authors=["Benjamin Ou"],
        tags=["Benchmarks", "Capabilities"],
        feed_summary=feed_summary,
    )


def _sample_extracted(*, text: str | None = None, subtitle: str = "") -> ExtractedContent:
    body = (
        "Frontier models now improve by 18.4 percentage points over repeated practice trials on EBR-bench, "
        "narrowing the gap with human participants who gained 21.0 percentage points.\n\n"
        "The evaluation covers 120 multi-step reasoning tasks with feedback between attempts. "
        "Performance gains remain sensitive to context-window limits and prompt scaffolding."
        if text is None
        else text
    )
    return ExtractedContent(
        text=body,
        word_count=len(body.split()),
        subtitle=subtitle,
        extraction_method="astro_primary",
    )


def test_summarizer_responses_api_success_and_max_output_tokens_retry() -> None:
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        if calls["n"] == 1:
            return SimpleNamespace(
                output_text="",
                incomplete_details=SimpleNamespace(reason="max_output_tokens"),
            )
        payload = {
            "what_happened": "Frontier AI models gained 18.4 percentage points from practice on EBR-bench, approaching the 21.0-point human gain.",
            "key_details": [
                "Evaluated across 120 multi-step reasoning tasks with iterative feedback.",
                "Gains remain constrained by context-window size and prompt scaffolding.",
            ],
            "why_it_matters": "Closing the in-context learning gap suggests models can increasingly adapt on the job without weight updates.",
        }
        return SimpleNamespace(output_text=json.dumps(payload), incomplete_details=None)

    fake_client = SimpleNamespace(responses=_FakeResponsesAPI(handler))
    settings = Settings(
        openai_api_key="sk-test",
        openai_model="gpt-5-nano",
        openai_reasoning_effort="low",
        openai_max_output_tokens=650,
    )
    summarizer = ArticleSummarizer(settings, client=fake_client)
    res = summarizer.summarize(_sample_item(), _sample_extracted())

    assert res.method == "openai_responses"
    assert res.model == "gpt-5-nano"
    assert "18.4 percentage points" in res.what_happened
    assert len(res.key_details) == 2
    assert "in-context learning" in res.why_it_matters
    assert len(fake_client.responses.calls) == 2
    assert fake_client.responses.calls[0]["store"] is False
    assert fake_client.responses.calls[0]["reasoning"] == {"effort": "low"}
    assert fake_client.responses.calls[0]["max_output_tokens"] == 650
    assert fake_client.responses.calls[1]["max_output_tokens"] == 650 * 3


def test_summarizer_retries_without_reasoning_when_model_rejects_param() -> None:
    def handler(req):
        if "reasoning" in req:
            raise RuntimeError("Unsupported parameter: 'reasoning' is not supported for this model")
        return SimpleNamespace(
            output_text=json.dumps(
                {
                    "what_happened": "Epoch AI published new compute spend findings.",
                    "key_details": ["Anthropic spend grew 4x/year.", "OpenAI spend grew 3x/year."],
                    "why_it_matters": "Indicates sustained capital intensity among frontier labs.",
                }
            ),
            incomplete_details=None,
        )

    fake_client = SimpleNamespace(responses=_FakeResponsesAPI(handler))
    settings = Settings(openai_api_key="sk-test", openai_model="gpt-4o-mini", openai_reasoning_effort="low")
    res = ArticleSummarizer(settings, client=fake_client).summarize(_sample_item(), _sample_extracted())

    assert res.method == "openai_responses"
    assert len(fake_client.responses.calls) == 2
    assert "reasoning" in fake_client.responses.calls[0]
    assert "reasoning" not in fake_client.responses.calls[1]


def test_summarizer_truncates_input_cleanly_to_max_input_chars() -> None:
    seen_inputs: list[str] = []

    def handler(req):
        seen_inputs.append(req["input"])
        return SimpleNamespace(
            output_text=json.dumps(
                {
                    "what_happened": "Long report summarized.",
                    "key_details": ["Detail A.", "Detail B."],
                    "why_it_matters": "Matters for AI forecasting.",
                }
            ),
            incomplete_details=None,
        )

    fake_client = SimpleNamespace(responses=_FakeResponsesAPI(handler))
    settings = Settings(openai_api_key="sk-test", openai_max_input_chars=1200)
    long_text = ("This is a detailed empirical finding on AI hardware efficiency. " * 200).strip()
    res = ArticleSummarizer(settings, client=fake_client).summarize(
        _sample_item(), _sample_extracted(text=long_text)
    )

    assert res.method == "openai_responses"
    assert len(seen_inputs) == 1
    assert len(seen_inputs[0]) <= 1200


def test_summarizer_custom_base_url_falls_back_to_chat_completions() -> None:
    def failing_responses(req):
        raise RuntimeError("404 /responses endpoint not supported by OpenRouter")

    def chat_handler(req):
        payload = {
            "what_happened": "OpenRouter model summarized the Epoch AI report.",
            "key_details": ["Covers inference capacity growth.", "Benchmarks 14 providers."],
            "why_it_matters": "Shows inference scaling is outpacing raw hardware growth.",
        }
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content=f"```json\n{json.dumps(payload)}\n```"),
                )
            ]
        )

    fake_client = SimpleNamespace(
        responses=_FakeResponsesAPI(failing_responses),
        chat=SimpleNamespace(completions=_FakeChatCompletionsAPI(chat_handler)),
    )
    settings = Settings(
        openai_api_key="or-test",
        openai_base_url="https://openrouter.ai/api/v1",
        openai_model="openai/gpt-5-nano",
    )
    res = ArticleSummarizer(settings, client=fake_client).summarize(_sample_item(), _sample_extracted())

    assert res.method == "openai_chat_completions"
    assert res.model == "openai/gpt-5-nano"
    assert "OpenRouter model" in res.what_happened
    assert len(fake_client.responses.calls) == 1
    assert "safety_identifier" not in fake_client.responses.calls[0]
    assert len(fake_client.chat.completions.calls) == 1


def test_summarizer_zero_drop_fallback_when_api_key_missing_or_api_fails() -> None:
    # Missing API key -> fallback_excerpt
    no_key_settings = Settings(openai_api_key="")
    res_no_key = ArticleSummarizer(no_key_settings).summarize(_sample_item(), _sample_extracted())
    assert res_no_key.method == "fallback_excerpt"
    assert res_no_key.model == ""
    assert "Official Epoch AI abstract" in res_no_key.what_happened
    assert len(res_no_key.key_details) >= 2

    # API failure -> fallback_excerpt
    def boom(req):
        raise RuntimeError("429 quota exceeded")

    fake_client = SimpleNamespace(responses=_FakeResponsesAPI(boom))
    err_settings = Settings(openai_api_key="sk-test")
    res_err = ArticleSummarizer(err_settings, client=fake_client).summarize(
        _sample_item(), _sample_extracted()
    )
    assert res_err.method == "fallback_excerpt"
    assert "Official Epoch AI abstract" in res_err.what_happened


def test_summarizer_zero_drop_fallback_link_only_when_no_text() -> None:
    empty_item = _sample_item(feed_summary="")
    empty_extracted = ExtractedContent(text="", word_count=0, subtitle="", extraction_method="link_only")
    res = build_fallback_summary(empty_item, empty_extracted)
    assert res.method == "fallback_link_only"
    assert res.key_details == []
    assert "could not be extracted" in res.what_happened.lower()


def test_parse_structured_summary_supports_labeled_text_fallback() -> None:
    labeled = (
        "Bottom line: Inference capacity rose 4.6x in a year.\n"
        "Key takeaways:\n"
        "- Compute capacity grew 2.6x over the same period.\n"
        "- Software optimizations drove the remaining gains.\n"
        "Why it matters: Effective serving capacity is scaling faster than chip supply."
    )
    parsed = parse_structured_summary(labeled)
    assert parsed is not None
    what, details, why = parsed
    assert "4.6x" in what
    assert len(details) == 2
    assert "chip supply" in why


def test_fallback_skips_pipe_table_rows_and_does_not_duplicate_subtitle() -> None:
    item = _sample_item(feed_summary="Anthropic compute spend grew 4x per year, outpacing OpenAI.")
    body = (
        "Lab | Period | Annualized Compute Spend\n\n"
        "OpenAI | Full year 2022 | $200M | Estimated from public filings.\n\n"
        "Anthropic | Full year 2025 | $4B | High uncertainty range.\n\n"
        "Anthropic increased its R&D and inference compute expenditure by roughly 4x per year between 2024 and 2026.\n\n"
        "OpenAI maintained roughly 3x annual compute spend growth across training and serving clusters."
    )
    extracted = _sample_extracted(
        text=body,
        subtitle="New estimates compare frontier lab compute budgets across training and inference.",
    )
    res = build_fallback_summary(item, extracted)
    assert res.method == "fallback_excerpt"
    assert len(res.key_details) == 2
    assert all(" | " not in bullet for bullet in res.key_details)
    assert all("New estimates compare" not in bullet for bullet in res.key_details)

    # When body has no usable sentences, subtitle is used as a fallback takeaway
    no_body_res = build_fallback_summary(
        item,
        _sample_extracted(
            text="Lab | Year | Spend",
            subtitle="Distinct editorial subtitle with enough length to serve as a fallback.",
        ),
    )
    assert no_body_res.key_details == [
        "Distinct editorial subtitle with enough length to serve as a fallback."
    ]


def test_summarizer_retries_partial_truncated_output_and_handles_safety_identifier_typeerror() -> None:
    calls = {"n": 0}

    def responses_handler(req):
        if "safety_identifier" in req:
            raise TypeError("Responses.create() got an unexpected keyword argument 'safety_identifier'")
        calls["n"] += 1
        if calls["n"] == 1:
            return SimpleNamespace(
                output_text="Bottom line: Partial truncated headline.\nKey takeaways:\n- Truncated",
                incomplete_details=SimpleNamespace(reason="max_output_tokens"),
            )
        return SimpleNamespace(
            output_text=json.dumps(
                {
                    "what_happened": "Complete retried summary with 4.6x figure.",
                    "key_details": ["Full detail 1.", "Full detail 2."],
                    "why_it_matters": "Complete significance statement.",
                }
            ),
            incomplete_details=None,
        )

    fake_client = SimpleNamespace(responses=_FakeResponsesAPI(responses_handler))
    settings = Settings(openai_api_key="sk-test", openai_model="gpt-5-nano", openai_max_output_tokens=500)
    res = ArticleSummarizer(settings, client=fake_client).summarize(_sample_item(), _sample_extracted())

    assert res.method == "openai_responses"
    assert "Complete retried summary" in res.what_happened
    assert len(res.key_details) == 2
    # Call 1 failed TypeError -> call 2 truncated -> call 3 succeeded with 3x tokens (no safety_identifier)
    assert len(fake_client.responses.calls) == 3
    assert "safety_identifier" not in fake_client.responses.calls[-1]
    assert fake_client.responses.calls[-1]["max_output_tokens"] == 1500

    # If retry fails after an initially parseable partial truncation, keep initial partial result
    def partial_then_error(req):
        if req["max_output_tokens"] == 500:
            return SimpleNamespace(
                output_text="Bottom line: Partial but valid headline.",
                incomplete_details=SimpleNamespace(reason="max_output_tokens"),
            )
        raise RuntimeError("503 backend unavailable on retry")

    client2 = SimpleNamespace(responses=_FakeResponsesAPI(partial_then_error))
    res2 = ArticleSummarizer(settings, client=client2).summarize(_sample_item(), _sample_extracted())
    assert res2.method == "openai_responses"
    assert res2.what_happened == "Partial but valid headline."


def test_chat_completions_retries_when_finish_reason_is_length() -> None:
    calls = {"n": 0}

    def chat_handler(req):
        calls["n"] += 1
        if calls["n"] == 1:
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        finish_reason="length",
                        message=SimpleNamespace(content="Bottom line: Truncated chat headline."),
                    )
                ]
            )
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(
                        content=json.dumps(
                            {
                                "what_happened": "Complete chat summary.",
                                "key_details": ["Point A.", "Point B."],
                                "why_it_matters": "Important context.",
                            }
                        )
                    ),
                )
            ]
        )

    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=_FakeChatCompletionsAPI(chat_handler)),
    )
    settings = Settings(
        openai_api_key="or-test",
        openai_base_url="https://openrouter.ai/api/v1",
        openai_model="openai/gpt-5-nano",
        openai_max_output_tokens=500,
    )
    res = ArticleSummarizer(settings, client=fake_client).summarize(_sample_item(), _sample_extracted())
    assert res.method == "openai_chat_completions"
    assert res.what_happened == "Complete chat summary."
    assert len(fake_client.chat.completions.calls) == 2
    assert fake_client.chat.completions.calls[1]["max_tokens"] == 1500


def test_summarizer_logs_safe_warning_and_redacts_secrets_on_fallback(caplog) -> None:
    class FakeAuthError(RuntimeError):
        status_code = 401
        code = "invalid_api_key"

    def fail_handler(req):
        raise FakeAuthError("Incorrect API key provided: sk-secret1234567890abcdef")

    fake_client = SimpleNamespace(responses=_FakeResponsesAPI(fail_handler))
    settings = Settings(openai_api_key="sk-secret1234567890abcdef", openai_model="gpt-5-nano")
    with caplog.at_level("WARNING", logger="src.summarizer"):
        res = ArticleSummarizer(settings, client=fake_client).summarize(_sample_item(), _sample_extracted())

    assert res.method == "fallback_excerpt"
    warning_text = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "error_type=FakeAuthError" in warning_text
    assert "status_code=401" in warning_text
    assert "code=invalid_api_key" in warning_text
    assert "[REDACTED]" in warning_text
    assert "sk-secret1234567890abcdef" not in warning_text


def test_summarizer_ignores_empty_openai_base_url_env(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", "")
    settings = Settings(openai_api_key="sk-test", openai_base_url=None)
    summarizer = ArticleSummarizer(settings)
    assert summarizer.client is not None
    base_url = str(getattr(summarizer.client, "base_url", ""))
    assert base_url.startswith("https://api.openai.com/v1")
