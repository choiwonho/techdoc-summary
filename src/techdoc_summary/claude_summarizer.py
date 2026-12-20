"""Claude API summarizer for version upgrade reports.

Reads the official release notes collected by a source adapter and asks Claude
to keep only two kinds of items:

- breaking changes: things that can stop working after the upgrade
- configuration changes: changed defaults, new/renamed/removed settings

Each item gets a Korean "what changed / what we must do" explanation and the
URL of the official document it came from.

The ``anthropic`` package is optional. When it is missing, when no credentials
are configured, or when the API call fails, callers fall back to the
rule-based ``version_reporter``.
"""

from __future__ import annotations

import json
import os
from datetime import date
from typing import Any, Optional

from techdoc_summary.models import SourceDocument, SummaryReport, SummarySection


CLAUDE_MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_OUTPUT_TOKENS = 64000

CATEGORY_BREAKING = "breaking"
CATEGORY_CONFIG = "config"

SYSTEM_PROMPT = """You help an operations team decide what to do before upgrading \
{product} from {from_version} to {to_version}.

You receive official release notes, breaking-change, deprecation and upgrade \
documents. Each document has an id and a URL.

Keep only two kinds of items:
- "breaking": a change that can make existing clusters, pipelines, clients, APIs, \
plugins or settings stop working or behave differently after the upgrade \
(removed or renamed APIs/settings, changed behaviour, dropped platform or Java support, \
required migrations).
- "config": a changed default value, a new setting operators should decide on, \
or a renamed/deprecated setting that still works for now.

Leave out new features, performance improvements, bug fixes and known issues \
unless they change a default or force operators to act.

Only report what the documents actually say, and only for versions in the range \
{from_version} to {to_version}. Do not invent setting names, versions or defaults. \
If the documents contain no such items, return an empty list.

Write what_changed_ko and action_ko in natural Korean for an operations engineer. \
Keep product, API, setting and class names in their original English form. \
action_ko must be concrete steps (what to check, what to change, what to test). \
Write what_changed_en and action_en as the same content in English.

For source_document_id, give the id of the document the item came from."""


class ClaudeSummarizerUnavailable(RuntimeError):
    """Raised when the Claude summarizer cannot run and the caller should fall back."""


def claude_credentials_configured() -> bool:
    """True when the Anthropic SDK has an obvious credential to use."""
    return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


def generate_claude_version_diff_report(
    source_id: str,
    display_name: str,
    from_version: str,
    to_version: str,
    documents: list[SourceDocument],
    client: Any = None,
    model: str = CLAUDE_MODEL,
    generated_on: Optional[date] = None,
) -> SummaryReport:
    documents = [document for document in documents if document.content.strip()]
    if not documents:
        raise ClaudeSummarizerUnavailable("No source documents to summarize.")

    if client is None:
        client = _default_client()

    items, overview = _extract_items(
        client=client,
        model=model,
        display_name=display_name,
        from_version=from_version,
        to_version=to_version,
        documents=documents,
    )
    range_label = f"{from_version} -> {to_version}"
    return SummaryReport(
        source_id=source_id,
        display_name=display_name,
        generated_on=generated_on or date.today(),
        sections=[
            _overview_section(display_name, range_label, items, overview),
            _items_section("Breaking Changes", CATEGORY_BREAKING, items),
            _items_section("Configuration Changes", CATEGORY_CONFIG, items),
        ],
        source_links=_unique_links(documents),
        title_en=f"{display_name} {range_label} Upgrade Impact Report",
        title_ko=f"{display_name} {range_label} 업그레이드 영향 리포트",
        file_label=f"{source_id}-{from_version}-to-{to_version}",
    )


def _default_client() -> Any:
    try:
        import anthropic
    except ImportError as exc:
        raise ClaudeSummarizerUnavailable(
            "The anthropic package is not installed. Run: pip install -e '.[claude]'"
        ) from exc
    return anthropic.Anthropic()


def _extract_items(
    client: Any,
    model: str,
    display_name: str,
    from_version: str,
    to_version: str,
    documents: list[SourceDocument],
) -> tuple[list[dict[str, str]], dict[str, str]]:
    doc_ids = [f"doc-{index}" for index in range(1, len(documents) + 1)]
    url_by_id = {doc_id: document.url for doc_id, document in zip(doc_ids, documents)}

    try:
        with client.beta.messages.stream(
            model=model,
            max_tokens=MAX_OUTPUT_TOKENS,
            betas=[FALLBACK_BETA],
            fallbacks="default",
            output_config={
                "effort": "medium",
                "format": {"type": "json_schema", "schema": _output_schema(doc_ids)},
            },
            system=SYSTEM_PROMPT.format(
                product=display_name, from_version=from_version, to_version=to_version
            ),
            messages=[
                {
                    "role": "user",
                    "content": _documents_prompt(doc_ids, documents),
                }
            ],
        ) as stream:
            response = stream.get_final_message()
    except ClaudeSummarizerUnavailable:
        raise
    except Exception as exc:  # anthropic.APIError, connection errors, auth errors
        raise ClaudeSummarizerUnavailable(f"Claude API call failed: {exc}") from exc

    if response.stop_reason == "refusal":
        raise ClaudeSummarizerUnavailable("Claude declined to summarize these documents.")
    if response.stop_reason == "max_tokens":
        raise ClaudeSummarizerUnavailable("Claude response was cut off (max_tokens).")

    text = "".join(block.text for block in response.content if block.type == "text")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ClaudeSummarizerUnavailable("Claude returned invalid JSON.") from exc

    items: list[dict[str, str]] = []
    for raw in payload.get("items", []):
        url = url_by_id.get(raw.get("source_document_id", ""))
        if not url or raw.get("category") not in (CATEGORY_BREAKING, CATEGORY_CONFIG):
            continue
        items.append(
            {
                "category": raw["category"],
                "title": raw.get("title", "").strip(),
                "version": raw.get("version", "").strip(),
                "what_changed_ko": raw.get("what_changed_ko", "").strip(),
                "action_ko": raw.get("action_ko", "").strip(),
                "what_changed_en": raw.get("what_changed_en", "").strip(),
                "action_en": raw.get("action_en", "").strip(),
                "url": url,
            }
        )
    overview = {
        "ko": str(payload.get("overview_ko", "")).strip(),
        "en": str(payload.get("overview_en", "")).strip(),
    }
    return items, overview


def _documents_prompt(doc_ids: list[str], documents: list[SourceDocument]) -> str:
    parts = []
    for doc_id, document in zip(doc_ids, documents):
        parts.append(
            f'<document id="{doc_id}" title="{document.title}" url="{document.url}">\n'
            f"{document.content}\n"
            "</document>"
        )
    parts.append(
        "Extract the breaking changes and configuration/default changes from the "
        "documents above."
    )
    return "\n\n".join(parts)


def _output_schema(doc_ids: list[str]) -> dict[str, Any]:
    item_fields = {
        "category": {"type": "string", "enum": [CATEGORY_BREAKING, CATEGORY_CONFIG]},
        "title": {"type": "string", "description": "Short name of the change, in English."},
        "version": {"type": "string", "description": "Version that introduced it, e.g. 8.17.0."},
        "what_changed_ko": {"type": "string"},
        "action_ko": {"type": "string"},
        "what_changed_en": {"type": "string"},
        "action_en": {"type": "string"},
        "source_document_id": {"type": "string", "enum": doc_ids},
    }
    return {
        "type": "object",
        "properties": {
            "overview_ko": {
                "type": "string",
                "description": "One or two Korean sentences: how risky this upgrade is and why.",
            },
            "overview_en": {"type": "string"},
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": item_fields,
                    "required": list(item_fields),
                    "additionalProperties": False,
                },
            },
        },
        "required": ["overview_ko", "overview_en", "items"],
        "additionalProperties": False,
    }


def _overview_section(
    display_name: str,
    range_label: str,
    items: list[dict[str, str]],
    overview: dict[str, str],
) -> SummarySection:
    breaking = sum(1 for item in items if item["category"] == CATEGORY_BREAKING)
    config = sum(1 for item in items if item["category"] == CATEGORY_CONFIG)
    body = (
        f"- {display_name} {range_label}: {breaking} breaking change(s), "
        f"{config} configuration/default change(s).\n"
        f"- {overview['en'] or 'No overview was returned.'}\n"
        "- Summarized by Claude from the official documents below. Check the source link before acting."
    )
    body_ko = (
        f"- {display_name} {range_label}: 깨지는 변경 {breaking}건, 설정·기본값 변경 {config}건\n"
        f"- {overview['ko'] or '요약이 반환되지 않았습니다.'}\n"
        "- 공식 문서를 Claude가 요약한 결과입니다. 조치 전에 각 항목의 원문 링크를 확인하세요."
    )
    return SummarySection(title="Conclusion", body=body, body_ko=body_ko)


def _items_section(title: str, category: str, items: list[dict[str, str]]) -> SummarySection:
    selected = [item for item in items if item["category"] == category]
    if not selected:
        return SummarySection(
            title=title,
            body="- None found in the collected official documents.",
            body_ko="- 수집된 공식 문서에서 해당 항목을 찾지 못했습니다.",
        )

    body_lines = [
        "| Item | Version | What changed | What we must do | Source |",
        "|---|---|---|---|---|",
    ]
    body_ko_lines = [
        "| 항목 | 버전 | 무엇이 바뀌었나 | 우리가 해야 할 일 | 원문 |",
        "|---|---|---|---|---|",
    ]
    for item in selected:
        link = f"[원문]({item['url']})"
        body_lines.append(
            "| "
            + " | ".join(
                _cell(value)
                for value in (
                    item["title"],
                    item["version"],
                    item["what_changed_en"],
                    item["action_en"],
                )
            )
            + f" | [source]({item['url']}) |"
        )
        body_ko_lines.append(
            "| "
            + " | ".join(
                _cell(value)
                for value in (
                    item["title"],
                    item["version"],
                    item["what_changed_ko"],
                    item["action_ko"],
                )
            )
            + f" | {link} |"
        )
    return SummarySection(
        title=title,
        body="\n".join(body_lines),
        body_ko="\n".join(body_ko_lines),
    )


def _cell(value: str) -> str:
    return " ".join(value.replace("|", "\\|").split()) or "-"


def _unique_links(documents: list[SourceDocument]) -> list[str]:
    links: list[str] = []
    for document in documents:
        if document.url not in links:
            links.append(document.url)
    return links
