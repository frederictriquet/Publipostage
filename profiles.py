"""Publishing profiles: each profile maps to a set of accounts and media folders."""

import os
import tomllib

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.toml")

# Keys every [profiles.<name>] section must define.
REQUIRED_KEYS = (
    "instagram_account_id_env",
    "instagram_token_file",
    "tiktok_token_env",
    "youtube_token_file",
)


class ProfileError(RuntimeError):
    """Unknown or incomplete profile in config.toml."""


def load_config():
    """Load config.toml, or an empty dict when the file is missing."""
    if not os.path.isfile(CONFIG_PATH):
        return {}
    with open(CONFIG_PATH, "rb") as f:
        return tomllib.load(f)


def load_profile(name=None, config=None):
    """Return the settings of profile `name` (default_profile when None).

    Token file paths are resolved relative to the project directory.
    """
    config = load_config() if config is None else config
    profiles = config.get("profiles", {})
    if not profiles:
        raise ProfileError(f"aucune section [profiles.<nom>] dans {CONFIG_PATH}")

    if name is None:
        name = config.get("default_profile")
        if not name:
            raise ProfileError(
                f"default_profile absent de {CONFIG_PATH} : précise --profile "
                f"({', '.join(sorted(profiles))})"
            )

    if name not in profiles:
        raise ProfileError(
            f"profil inconnu : {name!r} (profils définis dans config.toml : "
            f"{', '.join(sorted(profiles))})"
        )

    profile = dict(profiles[name])
    missing = [key for key in REQUIRED_KEYS if not profile.get(key)]
    if missing:
        raise ProfileError(
            f"profil {name!r} incomplet dans config.toml : {', '.join(missing)} manquant(s)"
        )

    profile["name"] = name
    for key in ("instagram_token_file", "youtube_token_file"):
        profile[key] = os.path.join(BASE_DIR, os.path.expanduser(profile[key]))
    return profile
