"""CSV export presets (Adobe Stock primary) with formula-injection protection."""

import csv
import io
from collections.abc import Sequence

from app.core.constants import ADOBE_STOCK_CATEGORIES, SHUTTERSTOCK_CATEGORY_MAP
from app.core.exceptions import DomainValidationError
from app.models import GenerationItem
from app.models.enums import ExportFormat

ADOBE_HEADERS = [
    "Filename",
    "Title",
    "Keywords",
    "Category",
    "Releases",
    "Content Type",
    "Additional Context",
    "AI Model",
    "Timestamp",
]
SHUTTERSTOCK_HEADERS = [
    "Filename",
    "Description",
    "Keywords",
    "Categories",
    "Editorial",
    "Mature content",
    "illustration",
]
FREEPIK_HEADERS = ["File name", "Title", "Keywords", "Prompt", "Model"]

_DANGEROUS = ("=", "+", "-", "@", "\t", "\r")


def neutralize(value: object) -> str:
    text = "" if value is None else str(value)
    if text and text[0] in _DANGEROUS:
        return "'" + text
    return text


def _row_cells(fmt: str, item: GenerationItem, user_context: str, stamp: str) -> list[str]:
    name = item.original_filename or "text_concept.txt"
    if fmt == ExportFormat.ADOBE_STOCK:
        return [
            name,
            item.title,
            item.keywords,
            str(ADOBE_STOCK_CATEGORIES.get(item.category, "")),
            "",
            item.content_type,
            user_context,
            item.model_label_used,
            stamp,
        ]
    if fmt == ExportFormat.SHUTTERSTOCK:
        category = SHUTTERSTOCK_CATEGORY_MAP.get(item.category, "")
        return [
            name,
            item.title,
            item.keywords,
            category,
            "no",
            "no",
            "yes" if item.content_type in {"Illustrations", "Vectors"} else "no",
        ]
    if fmt == ExportFormat.FREEPIK:
        return [name, item.title, item.keywords, user_context, item.model_label_used]
    raise DomainValidationError(f"Unknown export format: {fmt}")


def build_csv(items: Sequence[GenerationItem], fmt: str, user_context: str = "") -> str:
    try:
        fmt_enum = ExportFormat(fmt)
    except ValueError as exc:
        raise DomainValidationError(f"Unknown export format: {fmt}") from exc
    headers = {
        ExportFormat.ADOBE_STOCK: ADOBE_HEADERS,
        ExportFormat.SHUTTERSTOCK: SHUTTERSTOCK_HEADERS,
        ExportFormat.FREEPIK: FREEPIK_HEADERS,
    }[fmt_enum]
    buf = io.StringIO()
    writer = csv.writer(buf, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    writer.writerow(headers)
    for item in items:
        if item.status != "completed":
            continue
        stamp = (item.completed_at or item.updated_at).strftime("%Y-%m-%d %H:%M:%S")
        file_name, *other_cells = _row_cells(fmt, item, user_context, stamp)
        # The file name stays exactly as it is (SEC-5): agencies match a row to an upload by it.
        writer.writerow([file_name, *(neutralize(c) for c in other_cells)])
    return buf.getvalue()
