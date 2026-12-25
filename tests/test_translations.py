"""Every text the integration shows exists in every language it ships."""

import json
import re
from pathlib import Path
from typing import Any

import pytest

from custom_components.bticino_intercom.config_flow import _options_schema

COMPONENT = Path(__file__).parent.parent / "custom_components" / "bticino_intercom"
LOCALES = sorted((COMPONENT / "translations").glob("*.json"))


def _texts(path: Path) -> dict[str, str]:
    """Return a file's texts by their dotted key."""

    def _flatten(node: dict[str, Any], prefix: str = "") -> dict[str, str]:
        texts: dict[str, str] = {}
        for key, value in node.items():
            texts.update(_flatten(value, f"{prefix}{key}.") if isinstance(value, dict) else {f"{prefix}{key}": value})
        return texts

    return _flatten(json.loads(path.read_text(encoding="utf-8")))


STRINGS = _texts(COMPONENT / "strings.json")


def test_the_english_locale_is_strings_json() -> None:
    """Home Assistant shows en.json, not strings.json."""
    assert _texts(COMPONENT / "translations" / "en.json") == STRINGS


@pytest.mark.parametrize("path", LOCALES, ids=lambda path: path.stem)
def test_a_locale_has_every_text_with_its_placeholders(path: Path) -> None:
    """A missing text shows up as a raw key; a missing placeholder hides what went wrong."""

    def _placeholders(texts: dict[str, str]) -> dict[str, list[str]]:
        return {key: sorted(re.findall(r"{\w+}", text)) for key, text in texts.items()}

    texts = _texts(path)
    assert _placeholders(texts) == _placeholders(STRINGS)
    assert all(texts.values())


@pytest.mark.parametrize("step", ["config.step.init_options", "options.step.init"])
def test_every_option_has_a_label(step: str) -> None:
    """The same form is shown at setup and in the options."""
    labels = {key.removeprefix(f"{step}.data.") for key in STRINGS if key.startswith(f"{step}.data.")}
    assert labels == {str(field) for field in _options_schema({}).schema}
