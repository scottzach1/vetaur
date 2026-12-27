"""Reads the user's settings, and says where vetaur keeps its own files."""

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]*")
EFFORTS = ("low", "medium", "high", "xhigh", "max")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    model: str = "opus"
    effort: str = "medium"


def load_config() -> Config:
    path = own_directory("XDG_CONFIG_HOME", ".config") / "config.toml"
    try:
        values = tomllib.loads(path.read_text())
    except FileNotFoundError:
        return Config()
    except (OSError, ValueError) as error:
        raise ConfigError(f"cannot use {path}: {error}") from error
    if unknown := values.keys() - {"model", "effort"}:
        raise ConfigError(f"unknown setting in {path}: {', '.join(sorted(unknown))}")
    config = Config(**values)
    if not isinstance(config.model, str) or not MODEL.fullmatch(config.model):
        raise ConfigError(f"model is not valid in {path}")
    if config.effort not in EFFORTS:
        raise ConfigError(f"effort in {path} must be one of: {', '.join(EFFORTS)}")
    return config


def own_directory(variable: str, default: str) -> Path:
    """Return vetaur's directory below an XDG base directory."""
    base = Path(os.environ.get(variable, ""))
    if not base.is_absolute():  # Relative would mean inside the package.
        base = Path.home() / default
    return base / "vetaur"
