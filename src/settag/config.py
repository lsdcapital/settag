from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from settag.policy import AUDIO_SAMPLES, AudioSample
from settag.tasks import DEFAULT_TASKS, AnalysisTask, ordered_tasks


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class SetTagConfig:
    tasks: tuple[AnalysisTask, ...] = DEFAULT_TASKS
    genre_sample: AudioSample = "middle"
    catalog_offline: bool = False


def default_config_path() -> Path:
    override = os.environ.get("SETTAG_CONFIG")
    if override:
        return Path(override).expanduser().resolve()
    configured = os.environ.get("XDG_CONFIG_HOME")
    base = Path(configured).expanduser() if configured else Path.home() / ".config"
    return (base / "settag" / "config.toml").resolve()


DEFAULT_CONFIG_PATH = default_config_path()

_TOP_LEVEL_KEYS = frozenset({"analysis", "catalog"})
_ANALYSIS_KEYS = frozenset({"tasks", "genre_sample"})
_CATALOG_KEYS = frozenset({"offline"})


def load_config(path: Path | None = None) -> SetTagConfig:
    resolved = (path if path is not None else default_config_path()).expanduser().resolve()
    if not resolved.exists():
        return SetTagConfig()
    if not resolved.is_file():
        raise ConfigError(f"SetTag config is not a file: {resolved}")

    try:
        with resolved.open("rb") as source:
            value = tomllib.load(source)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"Could not read SetTag config {resolved}: {error}") from error

    unknown_sections = sorted(set(value) - _TOP_LEVEL_KEYS)
    if unknown_sections:
        raise ConfigError(f"{resolved}: unknown config section(s): {', '.join(unknown_sections)}")

    analysis = value.get("analysis", {})
    if not isinstance(analysis, dict):
        raise ConfigError(f"{resolved}: [analysis] must be a TOML table")
    unknown_analysis = sorted(set(analysis) - _ANALYSIS_KEYS)
    if unknown_analysis:
        raise ConfigError(f"{resolved}: unknown [analysis] key(s): {', '.join(unknown_analysis)}")
    raw_tasks: Any = analysis.get("tasks", list(SetTagConfig.tasks))
    if (
        not isinstance(raw_tasks, list)
        or not raw_tasks
        or not all(isinstance(task, str) and task for task in raw_tasks)
    ):
        raise ConfigError(f"{resolved}: analysis.tasks must be a non-empty array of task names")

    requested = tuple(raw_tasks)
    selected = ordered_tasks(requested)
    unknown = sorted(set(requested) - set(selected))
    if unknown:
        choices = "genre, mood-theme, instrument, mood-aggressive"
        raise ConfigError(
            f"{resolved}: unknown analysis task(s): {', '.join(unknown)}; choose from {choices}"
        )

    raw_sample: Any = analysis.get("genre_sample", SetTagConfig.genre_sample)
    if raw_sample not in AUDIO_SAMPLES:
        choices = ", ".join(AUDIO_SAMPLES)
        raise ConfigError(
            f"{resolved}: unknown analysis genre_sample {raw_sample!r}; choose from {choices}"
        )
    catalog = value.get("catalog", {})
    if not isinstance(catalog, dict):
        raise ConfigError(f"{resolved}: [catalog] must be a TOML table")
    unknown_catalog = sorted(set(catalog) - _CATALOG_KEYS)
    if unknown_catalog:
        raise ConfigError(f"{resolved}: unknown [catalog] key(s): {', '.join(unknown_catalog)}")
    offline: Any = catalog.get("offline", SetTagConfig.catalog_offline)
    if not isinstance(offline, bool):
        raise ConfigError(f"{resolved}: catalog.offline must be true or false")
    return SetTagConfig(tasks=selected, genre_sample=raw_sample, catalog_offline=offline)
