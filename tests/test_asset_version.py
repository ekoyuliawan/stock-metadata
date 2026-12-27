"""The version in static file addresses follows their contents, so browsers never keep a stale file."""

from pathlib import Path

from app.web.router import ASSET_VERSION, STATIC_DIR, asset_version


def test_version_is_stable_until_a_static_file_changes(tmp_path: Path) -> None:
    (tmp_path / "css").mkdir()
    sheet = tmp_path / "css" / "ui.css"
    sheet.write_text("body { color: red }", encoding="utf-8")
    first = asset_version(tmp_path)
    assert asset_version(tmp_path) == first

    sheet.write_text("body { color: blue }", encoding="utf-8")
    changed = asset_version(tmp_path)
    assert changed != first

    sheet.rename(tmp_path / "css" / "other.css")
    assert asset_version(tmp_path) != changed


def test_pages_use_the_version_of_the_served_static_files() -> None:
    assert asset_version(STATIC_DIR) == ASSET_VERSION
