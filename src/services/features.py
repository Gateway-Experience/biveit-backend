# Intentions: the feature flags -- what admins can switch on and off from the admin Features page without a deploy.
# FEATURES is the one list of them: the page shows whatever is in here, so a new flag is an entry here (plus a
# ConfigName) and the code that asks is_enabled.
#
# A flag's value is an ordinary system_configurations row, PUBLIC, so the app and the landing page read it through
# GET /system-configuration like any other setting. No row (or a disabled one) means the flag's `default`: the FE has
# to fall back the same way (useShowPrices: missing = hidden; useEnabledLanguages: missing = on).
# References: services/system_config.py (the cached reads), controllers/admin (who can switch them).

import pydash

from src.constants import USER_LANGUAGE_NAMES, ConfigName, UserLanguage
from src.repositories import system_configurations
from src.services import system_config

# The UI languages that can be switched off. English and Vietnamese aren't here, and that's what keeps them always on.
LANGUAGE_FEATURES = {
    ConfigName.FEATURE_LANGUAGE_KO: UserLanguage.KO,
    ConfigName.FEATURE_LANGUAGE_ZH: UserLanguage.ZH,
    ConfigName.FEATURE_LANGUAGE_JA: UserLanguage.JA,
    ConfigName.FEATURE_LANGUAGE_RU: UserLanguage.RU,
}

# `group` is the heading a flag sits under on the admin page; groups and flags show in the order they're listed here.
FEATURES = {
    # Off by default: a price shown by accident is worse than one shown late.
    ConfigName.FEATURE_SHOW_PRICES: {
        "group": "Pricing",
        "label": "Show prices",
        "description": "Prices on the landing page, the Pricing page, the Launch tab and in Help. When off, they say "
        "“Coming soon” and nobody can buy anything. People who already pay still see what they pay.",
        "default": False,
    },
    **{
        key: {
            "group": "Languages",
            "label": USER_LANGUAGE_NAMES[language],
            "description": f"{USER_LANGUAGE_NAMES[language]} in the language menus of the app and the landing page. When "
            "off, people who were using it see Vietnamese in Vietnam and English elsewhere. Their choice is kept for "
            "when it's back on.",
            "default": True,
        }
        for key, language in LANGUAGE_FEATURES.items()
    },
}


class UnknownFeature(Exception):
    """There's no such flag in FEATURES."""


async def is_enabled(key: ConfigName) -> bool:
    """Whether a flag is on right now. Anything but a real `true` in its row counts as off. [I/O: cached read]"""
    return await system_config.get(key, FEATURES[key]["default"]) is True


async def list_features() -> list[dict]:
    """Every flag as the admin page shows it: [{key, group, label, description, enabled}]. [I/O: cached read]"""
    return [
        {
            "key": key,
            **pydash.pick(feature, "group", "label", "description"),
            "enabled": await is_enabled(key),
        }
        for key, feature in FEATURES.items()
    ]


async def set_enabled(key: str, enabled: bool, admin_id: int) -> None:
    """Switch a flag, in effect at once: the snapshot is reloaded rather than waiting out its 15 minutes. Raises
    UnknownFeature. [I/O]"""
    if key not in FEATURES:
        raise UnknownFeature(key)
    await system_configurations.upsert(key, enabled, is_private=False, meta={"updated_by": admin_id})
    await system_config.force_load()
