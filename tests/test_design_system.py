"""The K2 look (DESIGN.md) is the only one, and pages load nothing from other hosts."""

import re
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "app"

_OLD_CLASS = re.compile(r"(?<![\w-])ds-[a-z]|tailwind", re.IGNORECASE)
_REMOTE_ASSET = re.compile(
    r"""<script\b[^>]*?\bsrc\s*=\s*["'](?:https?:)?//[^"']*
      | <link\b[^>]*?\bhref\s*=\s*["'](?:https?:)?//[^"']*
      | (?:@import\s+|url\(\s*)["']?(?:https?:)?//[^"')\s]*
    """,
    re.IGNORECASE | re.VERBOSE,
)
_TURNSTILE = "https://challenges.cloudflare.com/turnstile/"


def _sources(*patterns: str) -> list[Path]:
    return [path for pattern in patterns for path in APP.glob(pattern) if "vendor" not in path.parts]


def test_no_page_uses_the_old_design_system() -> None:
    found = [
        f"{path.relative_to(APP)}: {match.group()}"
        for path in _sources("templates/**/*.html", "static/js/**/*.js", "static/css/**/*.css")
        for match in _OLD_CLASS.finditer(path.read_text(encoding="utf-8"))
    ]
    assert found == []


def test_pages_load_no_remote_script_or_style_except_turnstile() -> None:
    found = [
        f"{path.relative_to(APP)}: {match.group()}"
        for path in _sources("templates/**/*.html", "static/css/**/*.css")
        for match in _REMOTE_ASSET.finditer(path.read_text(encoding="utf-8"))
        if _TURNSTILE not in match.group()
    ]
    assert found == []
