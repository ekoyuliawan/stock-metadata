"""Single-phase prompt assembly, JSON schema and robust output parsing."""

import json
import re
from collections.abc import Sequence
from typing import Any

from pydantic import ValidationError

from app.core.constants import ADOBE_STOCK_CATEGORIES, DEFAULT_BASE_PROMPT
from app.domain.temporary_preview import SourceMediaKind, infer_source_media_kind, sanitize_original_filename
from app.models import PromptModule
from app.schemas.ai import GeneratedMetadata


def build_system_prompt(base_prompt: str, modules: Sequence[PromptModule]) -> str:
    base = base_prompt.strip() or DEFAULT_BASE_PROMPT
    parts = [
        "# SYSTEM ROLE & UNIVERSAL RULES",
        base,
        "",
        "# SPECIFIC MODULES",
        "Each module below applies ONLY when its trigger condition is true for this asset. "
        "List the ids of the modules you applied in pre_generation_audit.detected_modules. "
        "Ignore modules whose trigger does not apply.",
        "",
    ]
    active = [m for m in modules if m.is_active]
    if not active:
        parts.append("(No specific modules are configured. Follow the universal rules.)")
    for mod in active:
        parts.append(f'<module id="{mod.slug}" trigger="{mod.trigger_condition}">')
        parts.append(f"{mod.title}\n{mod.content}")
        parts.append("</module>")
        parts.append("")
    return "\n".join(parts).strip()


def _source_context_lines(original_filename: str) -> list[str]:
    if not original_filename.strip():
        return []
    safe_name = sanitize_original_filename(original_filename)
    return [
        f"<source_filename>{safe_name}</source_filename>",
        "Use <source_filename> strictly as format/subject context only; NEVER copy raw filenames, "
        "camera numbers, or file extensions into title or keywords.",
    ]


def build_user_text(*, text_input: str, user_context: str, has_image: bool, original_filename: str = "") -> str:
    lines: list[str] = []
    kind = infer_source_media_kind(original_filename, has_image=has_image)
    if kind == SourceMediaKind.VIDEO:
        lines.append(
            "The attached image is a single chronological 6-frame storyboard (#1 through #6) extracted "
            "from ONE continuous video clip. Analyze temporal progression, subject action, and camera "
            "movement across frames #1 to #6 as one unified video scene. Set content_type to 'Videos' and "
            "reflect video/footage motion accurately. NEVER describe or tag this asset as a collage, "
            "grid, split-screen, contact sheet, storyboard, or montage."
        )
        lines.extend(_source_context_lines(original_filename))
    elif kind == SourceMediaKind.VECTOR:
        lines.append(
            "The attached preview was rendered from a scalable vector graphic. Set content_type to "
            "'Vectors' and reflect vector graphic media accurately in the title and keywords."
        )
        lines.extend(_source_context_lines(original_filename))
    elif kind == SourceMediaKind.RASTER:
        lines.append("Generate Adobe Stock metadata for the attached asset.")
        lines.extend(_source_context_lines(original_filename))
    else:
        lines.append(f"Generate Adobe Stock metadata for this asset concept: {text_input.strip()}")
    if user_context.strip():
        lines.append(f'Additional Context from the contributor: "{user_context.strip()}"')
    return "\n\n".join(lines)


def build_json_schema() -> dict[str, Any]:
    audit_props = {
        "detected_modules": {"type": "array", "items": {"type": "string"}},
        "literal_visual_evidence": {"type": "string"},
        "ip_neutralization_check": {"type": "string"},
        "commercial_concept": {"type": "string"},
        "category_and_title_strategy": {"type": "string"},
        "keyword_strategy": {"type": "string"},
    }
    return {
        "type": "object",
        "properties": {
            "pre_generation_audit": {
                "type": "object",
                "description": "Complete this plan FIRST. Do not write the final title or keyword list here.",
                "properties": audit_props,
                "required": list(audit_props),
            },
            "content_type": {"type": "string", "enum": ["Photos", "Illustrations", "Vectors", "Videos"]},
            "category": {"type": "string", "enum": list(ADOBE_STOCK_CATEGORIES)},
            "title": {"type": "string", "description": "Execute the planned title strategy (45-150 chars)."},
            "keywords": {
                "type": "string",
                "description": "Comma-separated keywords (max 49), following the planned keyword strategy.",
            },
        },
        "required": ["pre_generation_audit", "content_type", "category", "title", "keywords"],
    }


def _extract_json_object(text: str) -> str:
    cleaned = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.IGNORECASE | re.MULTILINE).strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("No JSON object found in model output.")
    return cleaned[start : end + 1]


def parse_model_output(text: str) -> GeneratedMetadata:
    """Parse and validate model output; raises ValueError on unusable output."""
    raw = _extract_json_object(text)
    candidates = [raw, re.sub(r",\s*([\]}])", r"\1", re.sub(r"[\x00-\x1f\x7f]", " ", raw))]
    data: Any = None
    for candidate in candidates:
        try:
            data = json.loads(candidate)
            break
        except json.JSONDecodeError:
            continue
    if not isinstance(data, dict):
        raise ValueError("Model output is not valid JSON.")
    try:
        return GeneratedMetadata.model_validate(data)
    except ValidationError as exc:
        raise ValueError(f"Model output failed validation: {exc.errors()[0]['msg']}") from exc
