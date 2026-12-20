import json
from datetime import date
from types import SimpleNamespace

import pytest

from techdoc_summary.claude_summarizer import (
    CLAUDE_MODEL,
    ClaudeSummarizerUnavailable,
    generate_claude_version_diff_report,
)
from techdoc_summary.models import SourceDocument
from techdoc_summary.renderer import render_markdown


DOCUMENTS = [
    SourceDocument(
        title="Elasticsearch breaking changes",
        url="https://www.elastic.co/docs/release-notes/elasticsearch/breaking-changes",
        section="source-material",
        content="8.17.0: The _knn_search endpoint was removed.",
    ),
    SourceDocument(
        title="Elasticsearch release notes",
        url="https://www.elastic.co/docs/release-notes/elasticsearch",
        section="source-material",
        content="8.17.0: xpack.security.enabled now defaults to true.",
    ),
]


class FakeStream:
    def __init__(self, response):
        self._response = response

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self._response


class FakeClient:
    def __init__(self, payload, stop_reason="end_turn"):
        text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        self.response = SimpleNamespace(
            stop_reason=stop_reason,
            content=[SimpleNamespace(type="text", text=text)],
        )
        self.calls = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))

    def _stream(self, **kwargs):
        self.calls.append(kwargs)
        return FakeStream(self.response)


def _item(category, doc_id, title):
    return {
        "category": category,
        "title": title,
        "version": "8.17.0",
        "what_changed_ko": f"{title} 변경 | 설명",
        "action_ko": f"{title} 대응",
        "what_changed_en": f"{title} changed",
        "action_en": f"Handle {title}",
        "source_document_id": doc_id,
    }


PAYLOAD = {
    "overview_ko": "보안 기본값이 바뀌어 주의가 필요합니다.",
    "overview_en": "Security defaults changed.",
    "items": [
        _item("breaking", "doc-1", "_knn_search removed"),
        _item("config", "doc-2", "xpack.security.enabled"),
        _item("config", "doc-99", "Unknown document"),
    ],
}


def _report(client):
    return generate_claude_version_diff_report(
        source_id="elasticsearch",
        display_name="Elasticsearch",
        from_version="8.16",
        to_version="8.17",
        documents=DOCUMENTS,
        client=client,
        generated_on=date(2026, 12, 20),
    )


def test_korean_report_lists_breaking_and_config_changes_with_source_links():
    report = _report(FakeClient(PAYLOAD))
    markdown = render_markdown(report, language="ko")

    assert markdown.startswith("# Elasticsearch 8.16 -> 8.17 업그레이드 영향 리포트")
    assert "깨지는 변경 1건, 설정·기본값 변경 1건" in markdown
    assert "## 호환성 깨짐 변경 사항" in markdown
    assert "## 설정·기본값 변경 사항" in markdown
    assert "| 항목 | 버전 | 무엇이 바뀌었나 | 우리가 해야 할 일 | 원문 |" in markdown
    assert (
        "| _knn_search removed | 8.17.0 | _knn_search removed 변경 \\| 설명 | "
        "_knn_search removed 대응 | "
        "[원문](https://www.elastic.co/docs/release-notes/elasticsearch/breaking-changes) |"
    ) in markdown
    assert "[원문](https://www.elastic.co/docs/release-notes/elasticsearch) |" in markdown
    assert "Unknown document" not in markdown
    assert report.file_label == "elasticsearch-8.16-to-8.17"


def test_english_report_uses_english_fields():
    markdown = render_markdown(_report(FakeClient(PAYLOAD)), language="en")
    assert "## Configuration Changes" in markdown
    assert "Handle xpack.security.enabled" in markdown
    assert "[source](https://www.elastic.co/docs/release-notes/elasticsearch) |" in markdown


def test_request_uses_latest_model_structured_output_and_document_ids():
    client = FakeClient(PAYLOAD)
    _report(client)
    call = client.calls[0]

    assert call["model"] == CLAUDE_MODEL == "claude-opus-5-5"
    assert call["output_config"]["format"]["type"] == "json_schema"
    schema = call["output_config"]["format"]["schema"]
    doc_enum = schema["properties"]["items"]["items"]["properties"]["source_document_id"]["enum"]
    assert doc_enum == ["doc-1", "doc-2"]
    prompt = call["messages"][0]["content"]
    assert 'id="doc-1"' in prompt and "_knn_search endpoint was removed" in prompt
    assert "8.16 to 8.17" in call["system"]


def test_empty_sections_say_nothing_was_found():
    markdown = render_markdown(
        _report(FakeClient({"overview_ko": "", "overview_en": "", "items": []})),
        language="ko",
    )
    assert "수집된 공식 문서에서 해당 항목을 찾지 못했습니다." in markdown


@pytest.mark.parametrize(
    "client",
    [
        FakeClient("not json"),
        FakeClient(PAYLOAD, stop_reason="refusal"),
        FakeClient(PAYLOAD, stop_reason="max_tokens"),
    ],
)
def test_bad_responses_raise_unavailable(client):
    with pytest.raises(ClaudeSummarizerUnavailable):
        _report(client)


def test_api_errors_raise_unavailable():
    class ExplodingClient(FakeClient):
        def _stream(self, **kwargs):
            raise RuntimeError("401 invalid x-api-key")

    with pytest.raises(ClaudeSummarizerUnavailable, match="401"):
        _report(ExplodingClient(PAYLOAD))


def _cli_runner(stdout, calls, stderr=""):
    def runner(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=0)

    return runner


def _cli_report(backend):
    return generate_claude_version_diff_report(
        source_id="elasticsearch",
        display_name="Elasticsearch",
        from_version="8.16",
        to_version="8.17",
        documents=DOCUMENTS,
        backend=backend,
        generated_on=date(2026, 12, 20),
    )


def test_cli_backend_uses_subscription_cli_without_tools():
    from techdoc_summary.claude_summarizer import ClaudeCliBackend

    calls = []
    stdout = json.dumps({"is_error": False, "structured_output": PAYLOAD})
    report = _cli_report(ClaudeCliBackend("/bin/claude", runner=_cli_runner(stdout, calls)))

    args, kwargs = calls[0]
    assert args[:2] == ["/bin/claude", "-p"]
    assert args[args.index("--model") + 1] == "claude-opus-5-5"
    assert args[args.index("--tools") + 1] == ""
    assert "--no-session-persistence" in args
    schema = json.loads(args[args.index("--json-schema") + 1])
    assert "items" in schema["properties"]
    assert "_knn_search endpoint was removed" in kwargs["input"]
    assert "깨지는 변경 1건" in render_markdown(report, language="ko")


def test_cli_backend_reads_fenced_json_result():
    from techdoc_summary.claude_summarizer import ClaudeCliBackend

    stdout = json.dumps({"is_error": False, "result": "```json\n" + json.dumps(PAYLOAD) + "\n```"})
    report = _cli_report(ClaudeCliBackend("/bin/claude", runner=_cli_runner(stdout, [])))
    assert "설정·기본값 변경 1건" in render_markdown(report, language="ko")


@pytest.mark.parametrize(
    "stdout",
    [
        json.dumps({"is_error": True, "result": "Not logged in"}),
        "Error: something broke",
    ],
)
def test_cli_backend_errors_raise_unavailable(stdout):
    from techdoc_summary.claude_summarizer import ClaudeCliBackend

    with pytest.raises(ClaudeSummarizerUnavailable):
        _cli_report(ClaudeCliBackend("/bin/claude", runner=_cli_runner(stdout, [])))


def test_default_backend_prefers_api_key_then_cli(monkeypatch):
    from techdoc_summary import claude_summarizer as cs

    with pytest.raises(ClaudeSummarizerUnavailable):
        cs.default_backend()
    monkeypatch.setattr(cs, "find_claude_cli", lambda: "/bin/claude")
    assert isinstance(cs.default_backend(), cs.ClaudeCliBackend)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    assert isinstance(cs.default_backend(), cs.ClaudeApiBackend)
