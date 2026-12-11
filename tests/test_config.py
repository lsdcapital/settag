from pathlib import Path

import pytest

from settag.config import ConfigError, SetTagConfig, load_config


def test_missing_config_uses_genre_and_mood_default(tmp_path: Path) -> None:
    assert load_config(tmp_path / "missing.toml") == SetTagConfig(
        tasks=("genre", "mood-theme", "mood-aggressive")
    )


def test_config_loads_analysis_tasks_in_canonical_order(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        '[analysis]\ntasks = ["instrument", "genre", "mood-theme"]\n',
        encoding="utf-8",
    )

    assert load_config(path).tasks == ("genre", "mood-theme", "instrument")


def test_config_accepts_the_mood_aggressive_task(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        '[analysis]\ntasks = ["mood-aggressive", "genre", "instrument"]\n',
        encoding="utf-8",
    )

    assert load_config(path).tasks == ("genre", "instrument", "mood-aggressive")


@pytest.mark.parametrize(
    "contents",
    [
        "[analysis]\ntasks = []\n",
        '[analysis]\ntasks = "genre"\n',
        '[analysis]\ntasks = ["genre", "tempo"]\n',
        "analysis = 1\n",
        "[analysis\n",
    ],
)
def test_invalid_config_is_rejected_with_its_path(
    tmp_path: Path,
    contents: str,
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(contents, encoding="utf-8")

    with pytest.raises(ConfigError, match=str(path)):
        load_config(path)


def test_missing_config_defaults_to_the_middle_sample(tmp_path: Path) -> None:
    assert load_config(tmp_path / "missing.toml").genre_sample == "middle"


def test_config_loads_the_analysis_sample(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('[analysis]\ngenre_sample = "full"\n', encoding="utf-8")

    assert load_config(path).genre_sample == "full"


@pytest.mark.parametrize(
    "contents", ['[analysis]\ngenre_sample = "half"\n', "[analysis]\ngenre_sample = 4\n"]
)
def test_invalid_analysis_sample_is_rejected(tmp_path: Path, contents: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(contents, encoding="utf-8")

    with pytest.raises(ConfigError, match="choose from full, middle, spaced"):
        load_config(path)


def test_catalog_lookups_are_online_unless_configured_offline(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    assert load_config(tmp_path / "missing.toml").catalog_offline is False

    path.write_text("[catalog]\noffline = true\n", encoding="utf-8")
    assert load_config(path).catalog_offline is True

    path.write_text('[catalog]\noffline = "yes"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match=r"catalog\.offline"):
        load_config(path)


@pytest.mark.parametrize(
    "contents",
    [
        "[analisys]\ntasks = ['genre']\n",
        '[analysis]\nsample = "full"\n',
        "[catalog]\nenabled = false\n",
    ],
)
def test_unknown_config_sections_or_keys_are_rejected(tmp_path: Path, contents: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(contents, encoding="utf-8")
    with pytest.raises(ConfigError, match="unknown"):
        load_config(path)
