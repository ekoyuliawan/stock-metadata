"""The Base Prompt and Prompt Modules a new database starts with, and that "Reset prompts" restores."""

from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from pydantic_core import PydanticCustomError

from app.core.config import Settings
from app.core.constants import BUILTIN_BASE_PROMPT, BUILTIN_PROMPT_MODULES


class DefaultPromptModule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: str = Field(min_length=1, max_length=48)
    title: str = Field(min_length=1, max_length=120)
    trigger_condition: str = Field(default="", max_length=255)
    content: str = Field(min_length=1)


class _PromptsFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_prompt: str = Field(min_length=20)
    modules: list[DefaultPromptModule]

    @field_validator("modules")
    @classmethod
    def _unique_slugs(cls, modules: list[DefaultPromptModule]) -> list[DefaultPromptModule]:
        if len({m.slug for m in modules}) != len(modules):
            raise PydanticCustomError("duplicate_slug", "Two modules have the same slug.")
        return modules


@dataclass(frozen=True, slots=True)
class DefaultPrompts:
    base_prompt: str
    modules: list[DefaultPromptModule]
    private: bool  # from the private file, not the generic built-in text


def _place(loc: tuple[int | str, ...]) -> str:
    """An unknown key is text from the file, so it is not named."""
    known = {*_PromptsFile.model_fields, *DefaultPromptModule.model_fields}
    return ".".join(str(p) if isinstance(p, int) or p in known else "(unknown key)" for p in loc) or "file"


def load_default_prompts(settings: Settings) -> DefaultPrompts:
    """The private prompts file, or the generic built-in prompts when there is no such file."""
    path = Path(settings.prompts_file) if settings.prompts_file.strip() else None
    if path is None or not path.is_file():
        modules = [DefaultPromptModule.model_validate(m) for m in BUILTIN_PROMPT_MODULES]
        return DefaultPrompts(BUILTIN_BASE_PROMPT, modules, private=False)
    try:
        data = _PromptsFile.model_validate_json(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"PROMPTS_FILE {path} cannot be read: {type(exc).__name__}") from None
    except ValidationError as exc:
        # Only known places and kinds of error: the full text would put the prompts into the log.
        problems = "; ".join(f"{_place(e['loc'])}: {e['type']}" for e in exc.errors())
        raise RuntimeError(f"PROMPTS_FILE {path} is not valid ({problems})") from None
    return DefaultPrompts(data.base_prompt, data.modules, private=True)
