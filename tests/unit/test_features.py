# Feature flag tests (services/features): what counts as on, the default without a row, and that a switch is saved as a
# PUBLIC setting and applies at once. The repo and the snapshot are faked -- no db.

import pytest

from src.constants import ConfigName, UserLanguage
from src.services import features

_KEY = ConfigName.FEATURE_SHOW_PRICES


@pytest.fixture
def settings_rows(monkeypatch):
    state = {"rows": {}, "upserts": [], "reloads": 0}

    async def get(name, default=None):
        return state["rows"].get(name, default)

    async def upsert(name, value, *, is_private, meta):
        state["upserts"] = [*state["upserts"], (name, value, is_private, meta)]
        state["rows"] = {**state["rows"], name: value}

    async def force_load():
        state["reloads"] += 1

    monkeypatch.setattr(features.system_config, "get", get)
    monkeypatch.setattr(features.system_config, "force_load", force_load)
    monkeypatch.setattr(features.system_configurations, "upsert", upsert)
    return state


@pytest.mark.parametrize(("rows", "is_on"), [({}, False), ({_KEY: True}, True), ({_KEY: False}, False), ({_KEY: "false"}, False)])  # fmt: skip
async def test_prices_show_only_when_the_row_says_true(settings_rows, rows, is_on):
    settings_rows["rows"] = rows
    assert await features.is_enabled(_KEY) is is_on


async def test_switching_is_public_and_applies_at_once(settings_rows):
    await features.set_enabled("FEATURE_SHOW_PRICES", True, admin_id=1)
    assert settings_rows["upserts"] == [("FEATURE_SHOW_PRICES", True, False, {"updated_by": 1})]
    assert settings_rows["reloads"] == 1
    assert {feature["key"]: feature["enabled"] for feature in await features.list_features()}[_KEY] is True


async def test_every_language_but_english_and_vietnamese_has_a_flag_on_by_default(settings_rows):
    assert set(features.LANGUAGE_FEATURES.values()) == set(UserLanguage) - {UserLanguage.EN, UserLanguage.VI}
    for key, language in features.LANGUAGE_FEATURES.items():
        # The app and the landing page build the name from the code, so it has to follow the pattern.
        assert key == f"FEATURE_LANGUAGE_{language.upper()}"
        assert await features.is_enabled(key) is True
        await features.set_enabled(key, False, admin_id=1)
        assert await features.is_enabled(key) is False


async def test_flags_come_grouped(settings_rows):
    groups = [feature["group"] for feature in await features.list_features()]
    assert groups == ["Pricing", *["Languages"] * len(features.LANGUAGE_FEATURES)]


@pytest.mark.parametrize("key", ["FEATURE_LANGUAGE_EN", "FEATURE_LANGUAGE_VI"])
async def test_english_and_vietnamese_cannot_be_switched(settings_rows, key):
    with pytest.raises(features.UnknownFeature):
        await features.set_enabled(key, False, admin_id=1)
    assert settings_rows["upserts"] == []


async def test_only_known_flags_can_be_switched(settings_rows):
    with pytest.raises(features.UnknownFeature):
        await features.set_enabled("AI_MODEL_PRICES", True, admin_id=1)
    assert settings_rows["upserts"] == []
