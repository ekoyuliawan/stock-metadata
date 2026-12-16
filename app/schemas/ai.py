"""AI structured output contract."""

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.core.constants import ADOBE_STOCK_CATEGORIES


class PreGenerationAudit(BaseModel):
    detected_modules: list[str] = Field(default_factory=list)
    literal_visual_evidence: str = ""
    ip_neutralization_check: str = ""
    commercial_concept: str = ""
    category_and_title_strategy: str = ""
    keyword_strategy: str = ""

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        data = dict(value)
        if "ip_neutralization_check" not in data:
            for alias in ("ip_sweep", "intellectual_property_sweep", "intellectual_property_check", "ip_check"):
                if alias in data:
                    data["ip_neutralization_check"] = data.pop(alias)
                    break
        if "literal_visual_evidence" not in data and "visual_evidence" in data:
            data["literal_visual_evidence"] = data.pop("visual_evidence")
        if "category_and_title_strategy" not in data and "title_strategy" in data:
            data["category_and_title_strategy"] = data.pop("title_strategy")
        return data

    @field_validator(
        "literal_visual_evidence",
        "ip_neutralization_check",
        "commercial_concept",
        "category_and_title_strategy",
        "keyword_strategy",
        mode="before",
    )
    @classmethod
    def _coerce_text_fields(cls, value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, list):
            return "; ".join(str(v).strip() for v in value if str(v).strip())
        if isinstance(value, dict):
            return "; ".join(f"{k}: {v}" for k, v in value.items() if v)
        return str(value)

    @field_validator("detected_modules", mode="before")
    @classmethod
    def _coerce_modules(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            return [s.strip() for s in value.split(",") if s.strip()]
        if isinstance(value, list):
            return [str(v).strip() for v in value if str(v).strip()]
        return []


class GeneratedMetadata(BaseModel):
    pre_generation_audit: PreGenerationAudit = Field(default_factory=PreGenerationAudit)
    content_type: Literal["Photos", "Illustrations", "Vectors", "Videos"]
    category: str
    title: str = Field(min_length=1, max_length=200)
    keywords: str = Field(min_length=1)

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        data = dict(value)
        if ("content_type" not in data or data["content_type"] in (None, "")) and "media_type" in data:
            data["content_type"] = data.pop("media_type")
        return data

    @field_validator("content_type", mode="before")
    @classmethod
    def _normalize_content_type(cls, value: Any) -> str:
        raw = str(value or "").strip().lower()
        if raw in ("video", "videos", "footage", "clip", "movie"):
            return "Videos"
        if raw in ("photo", "photos", "photograph", "photography"):
            return "Photos"
        if raw in ("vector", "vectors", "svg"):
            return "Vectors"
        if raw in ("illustration", "illustrations", "graphic", "graphics", "3d render", "render"):
            return "Illustrations"
        return str(value or "").strip()

    @field_validator("title", mode="before")
    @classmethod
    def _normalize_title(cls, value: Any) -> str:
        text = " ".join(str(value or "").split()).strip()
        if len(text) > 200:
            text = text[:200].rsplit(" ", 1)[0].rstrip(" ,;:-") or text[:200]
        return text

    @field_validator("category")
    @classmethod
    def _valid_category(cls, value: str) -> str:
        for name in ADOBE_STOCK_CATEGORIES:
            if name.lower() == value.strip().lower():
                return name
        raise ValueError(f"Unknown Adobe Stock category: {value}")

    @field_validator("keywords", mode="before")
    @classmethod
    def _keywords_to_string(cls, value: Any) -> Any:
        if isinstance(value, list):
            return ", ".join(str(v).strip() for v in value if str(v).strip())
        return value

    @field_validator("keywords")
    @classmethod
    def _limit_keywords(cls, value: str) -> str:
        seen: list[str] = []
        for kw in (k.strip() for k in value.split(",")):
            if kw and kw.lower() not in {s.lower() for s in seen}:
                seen.append(kw)
        return ", ".join(seen[:49])

    @property
    def category_id(self) -> int:
        return ADOBE_STOCK_CATEGORIES[self.category]
