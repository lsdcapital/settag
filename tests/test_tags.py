import json
import os
import shutil
import subprocess
import sys
import time
import wave
from pathlib import Path
from typing import Any

import pytest
from mutagen.flac import FLAC
from mutagen.id3 import APIC, ID3, TCON, TIT2, TSIZ, TXXX, TYER, WXXX
from mutagen.mp4 import MP4, AtomDataType, MP4FreeForm
from mutagen.wave import WAVE

from settag import __version__
from settag import tags as tags_module
from settag.policy import Prediction
from settag.scanner import WRITE_TEMPORARY_MARKER
from settag.tags import (
    MP4_MEAN,
    OWNED_DESCRIPTIONS,
    PROVENANCE_SCHEMA,
    GenreState,
    Id3OwnedTagStore,
    Mp4OwnedTagStore,
    OwnedTagStore,
    TagStateChangedError,
    TagVerificationError,
    TagWriteRefusedError,
    UnsupportedTagFormatError,
    VorbisOwnedTagStore,
    _simple_hygiene_field,
    apply_metadata_tags,
    build_task_owned_values,
    owned_tag_store,
    plan_owned_tags,
    plan_standard_genres,
    read_genre_state,
    read_owned_values,
    task_evidence_from_owned,
)
from settag.tasks import AnalysisTask

FIXTURES = Path(__file__).parent / "fixtures"


class FakeAudio:
    def __init__(self, tags: dict[str, Any] | None = None) -> None:
        self.tags = tags
        self.pictures = [b"original artwork"]
        self.save_count = 0

    def add_tags(self) -> None:
        self.tags = {}

    def save(self) -> None:
        self.save_count += 1


def _silent_wav(path: Path, *, seconds: float = 35.0) -> None:
    """Write a silent WAV.

    The default is long enough to clear the genre model's 30s window, so a
    fixture is a track rather than a sample. Pass a shorter value to build one.
    """
    rate = 8_000
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(rate)
        output.writeframes(b"\0\0" * int(rate * seconds))


def _tagged_wav(path: Path) -> None:
    _silent_wav(path)
    audio = WAVE(path)
    audio.add_tags()
    assert isinstance(audio.tags, ID3)
    audio.tags.add(TIT2(encoding=3, text=["Original title"]))
    audio.tags.add(TCON(encoding=3, text=["Existing genre"]))
    audio.tags.add(TXXX(encoding=3, desc="OTHER_TOOL", text=["keep me"]))
    audio.tags.add(APIC(encoding=3, mime="image/jpeg", type=3, data=b"original artwork"))
    audio.save()


def _desired(
    selected: list[Prediction] | None = None,
    *,
    config_sha256: str = "abc123",
) -> dict[str, list[str] | None]:
    if selected is None:
        selected = [Prediction("Electronic---Deep House", 0.72)]
    return build_task_owned_values(
        dict.fromkeys(OWNED_DESCRIPTIONS),
        {"genre": selected},
        {
            "genre": {
                "model": {"schema": "settag.models/v1", "id": "model/v1", "files": {}},
                "analyzed_at": "2026-07-23T12:00:00Z",
                "config": {"sha256": config_sha256},
            }
        },
    )


def _copy_fixture(name: str, tmp_path: Path) -> Path:
    path = tmp_path / name
    shutil.copyfile(FIXTURES / name, path)
    return path


def test_provenance_schema_is_pinned() -> None:
    """Pin the schema so a bump is a deliberate act with a visible cost.

    Bumping makes every previously written record unreadable, which is the point —
    those tracks then read as stale and get offered for re-analysis. It also breaks
    any consumer parsing the old value, so the change must be intended rather than
    a side effect of editing the record's contents.
    """
    assert PROVENANCE_SCHEMA == "settag.provenance/v3"


def _task_record(task: str = "instrument") -> dict[str, object]:
    return {
        "model": {"schema": "settag.models/v1", "id": f"model/{task}/v1", "files": {}},
        "analyzed_at": "2026-07-23T12:00:00Z",
        "config": {"sha256": "abc123"},
    }


def _carrying_instrument(schema: str) -> dict[str, list[str] | None]:
    """A file holding instrument evidence recorded under ``schema``."""
    current: dict[str, list[str] | None] = dict.fromkeys(OWNED_DESCRIPTIONS)
    current["SETTAG_INSTRUMENT"] = ["Bass", "Synthesizer"]
    current["SETTAG_INSTRUMENT_SCORES"] = [
        json.dumps([{"label": "Bass", "score": 0.7}, {"label": "Synthesizer", "score": 0.6}])
    ]
    current["SETTAG_PROVENANCE"] = [
        json.dumps({"schema": schema, "tasks": {"instrument": _task_record()}})
    ]
    return current


def _genre_run(current: dict[str, list[str] | None]) -> dict[str, list[str] | None]:
    return build_task_owned_values(
        current,
        {"genre": [Prediction("Electronic---Deep House", 0.72)]},
        {"genre": _task_record("genre")},
    )


def test_a_run_drops_labels_whose_provenance_a_schema_bump_discarded() -> None:
    """Labels cannot outlive the record that explains them.

    A bump makes the whole envelope unreadable, so provenance for a task this run
    does not regenerate is dropped on read while its labels are carried forward from
    the file. That leaves evidence nothing can attribute — still scoreable, still
    filterable, and invisible to both scans because they iterate the configured tasks.
    The labels go with the record instead.
    """
    desired = _genre_run(_carrying_instrument("settag.provenance/v2"))

    assert desired["SETTAG_INSTRUMENT"] is None
    assert desired["SETTAG_INSTRUMENT_SCORES"] is None


def test_a_run_preserves_labels_of_a_readable_task_it_did_not_analyze() -> None:
    """The rule above must not cost a task its evidence merely for sitting out a run.

    Analyzing one task while another's record is intact is ordinary use — the whole
    point of merging rather than replacing — so the drop has to key on provenance
    being gone, not on the task being absent from this run.
    """
    desired = _genre_run(_carrying_instrument(PROVENANCE_SCHEMA))

    assert desired["SETTAG_INSTRUMENT"] == ["Bass", "Synthesizer"]
    assert desired["SETTAG_INSTRUMENT_SCORES"] is not None
    serialized = desired["SETTAG_PROVENANCE"]
    assert serialized is not None
    assert set(json.loads(serialized[0])["tasks"]) == {"genre", "instrument"}


def test_owned_genres_and_scores_have_identical_membership_and_order() -> None:
    selected = [
        Prediction("Electronic---Deep House", 0.72),
        Prediction("Electronic---House", 0.51),
    ]

    desired = _desired(selected)
    serialized_scores = desired["SETTAG_GENRE_SCORES"]
    assert serialized_scores is not None
    scores = json.loads(serialized_scores[0])

    assert desired["SETTAG_GENRE"] == [item.label for item in selected]
    assert [item["label"] for item in scores] == desired["SETTAG_GENRE"]
    assert [item["score"] for item in scores] == [item.score for item in selected]
    assert desired["SETTAG_VERSION"] == [__version__]


def test_real_flac_round_trip_preserves_standard_tags_and_value_order(tmp_path: Path) -> None:
    path = _copy_fixture("tagged.flac", tmp_path)
    selected = [
        Prediction("Electronic---Deep House", 0.72),
        Prediction("Electronic---House", 0.51),
    ]
    desired = _desired(selected)
    before = FLAC(path)
    before_stream = (before.info.sample_rate, before.info.channels, before.info.total_samples)

    assert read_genre_state(path) == GenreState(
        standard=("Existing genre",),
        settag=(),
    )
    planned = plan_owned_tags(path, desired)
    applied = apply_metadata_tags(path, desired)
    audio = FLAC(path)

    assert applied == planned
    assert planned.format == "vorbis-comments"
    assert len(planned.changes) == 7
    assert audio["title"] == ["Original title"]
    assert audio["genre"] == ["Existing genre"]
    assert audio["SETTAG_GENRE"] == [item.label for item in selected]
    assert audio["SETTAG_VERSION"] == [__version__]
    assert audio["SETTAG_MODEL"] == ["model/v1"]
    scores = json.loads(audio["SETTAG_GENRE_SCORES"][0])
    assert [item["label"] for item in scores] == audio["SETTAG_GENRE"]
    assert (audio.info.sample_rate, audio.info.channels, audio.info.total_samples) == before_stream


def test_real_mp4_round_trip_preserves_standard_tags_and_value_order(tmp_path: Path) -> None:
    path = _copy_fixture("tagged.m4a", tmp_path)
    selected = [
        Prediction("Electronic---Deep House", 0.72),
        Prediction("Electronic---House", 0.51),
    ]
    desired = _desired(selected)
    before = MP4(path)
    assert before.info is not None
    before_stream = (before.info.sample_rate, before.info.channels, before.info.length)

    assert read_genre_state(path) == GenreState(
        standard=("Existing genre",),
        settag=(),
    )
    planned = plan_owned_tags(path, desired)
    applied = apply_metadata_tags(path, desired)
    audio = MP4(path)
    assert audio.tags is not None
    assert audio.info is not None
    genre_key = f"----:{MP4_MEAN}:GENRE"
    scores_key = f"----:{MP4_MEAN}:GENRE_SCORES"
    version_key = f"----:{MP4_MEAN}:VERSION"
    model_key = f"----:{MP4_MEAN}:MODEL"

    assert applied == planned
    assert planned.format == "mp4-freeform"
    assert len(planned.changes) == 7
    assert audio.tags["\xa9nam"] == ["Original title"]
    assert audio.tags["\xa9gen"] == ["Existing genre"]
    genres = [bytes(item).decode() for item in audio.tags[genre_key]]
    assert genres == [item.label for item in selected]
    assert [bytes(item).decode() for item in audio.tags[version_key]] == [__version__]
    assert [bytes(item).decode() for item in audio.tags[model_key]] == ["model/v1"]
    scores = json.loads(bytes(audio.tags[scores_key][0]).decode())
    assert [item["label"] for item in scores] == genres
    assert (audio.info.sample_rate, audio.info.channels, audio.info.length) == before_stream


def test_id3_write_preserves_standard_and_unowned_tags(tmp_path: Path) -> None:
    path = tmp_path / "track.wav"
    _tagged_wav(path)
    desired = _desired()

    before = read_genre_state(path)
    planned = plan_owned_tags(path, desired)
    applied = apply_metadata_tags(path, desired)
    after = read_genre_state(path)
    tags = WAVE(path).tags

    assert before == GenreState(standard=("Existing genre",), settag=())
    assert after == GenreState(
        standard=("Existing genre",),
        settag=("Electronic---Deep House",),
    )
    assert applied == planned
    assert planned.format == "id3"
    assert tags is not None
    assert tags["TIT2"].text == ["Original title"]
    assert tags["TCON"].text == ["Existing genre"]
    assert tags["TXXX:OTHER_TOOL"].text == ["keep me"]
    assert tags.getall("APIC:")[0].data == b"original artwork"
    assert tags["TXXX:SETTAG_GENRE"].text == ["Electronic---Deep House"]
    assert tags["TXXX:SETTAG_VERSION"].text == [__version__]
    assert tags["TXXX:SETTAG_MODEL"].text == ["model/v1"]


@pytest.mark.parametrize("fixture", [None, "tagged.flac", "tagged.m4a"])
def test_task_bundle_round_trips_across_supported_containers(
    tmp_path: Path,
    fixture: str | None,
) -> None:
    if fixture is None:
        path = tmp_path / "track.wav"
        _tagged_wav(path)
    else:
        path = _copy_fixture(fixture, tmp_path)
    current = read_owned_values(path)
    evidence: dict[AnalysisTask, list[Prediction]] = {
        "mood-theme": [
            Prediction("dark", 0.82),
            Prediction("deep", 0.61),
        ],
        "instrument": [
            Prediction("synthesizer", 0.91),
            Prediction("drummachine", 0.74),
        ],
    }
    provenance: dict[AnalysisTask, dict[str, object]] = {
        task: {
            "model": {
                "schema": "settag.models/v1",
                "id": f"model/{task}/v1",
                "files": {
                    "embedding": {"name": "effnet.pb", "sha256": "a" * 64},
                    "classifier": {"name": f"{task}.pb", "sha256": "b" * 64},
                },
            },
            "analyzed_at": "2026-07-24T12:00:00Z",
            "config": {
                "evidence": {"limit": 20, "tasks": [task]},
                "selection": {"top": 5, "score_cutoff": 0.1},
                "sha256": "c" * 64,
            },
        }
        for task in evidence
    }

    desired = build_task_owned_values(current, evidence, provenance)
    apply_metadata_tags(path, desired)
    stored = read_owned_values(path)

    assert stored["SETTAG_MOOD_THEME"] == ["dark", "deep"]
    assert stored["SETTAG_INSTRUMENT"] == ["synthesizer", "drummachine"]
    assert stored["SETTAG_GENRE"] is None
    serialized_provenance = stored["SETTAG_PROVENANCE"]
    assert serialized_provenance is not None
    task_provenance = json.loads(serialized_provenance[0])
    assert set(task_provenance["tasks"]) == {"mood-theme", "instrument"}
    assert read_genre_state(path).standard == ("Existing genre",)


def _native_values(path: Path, description: str) -> list[str]:
    """Read one SetTag field straight from the container, bypassing SetTag's stores."""
    suffix = path.suffix.casefold()
    if suffix == ".wav":
        audio = WAVE(path)
        assert audio.tags is not None
        return list(audio.tags[f"TXXX:{description}"].text)
    if suffix == ".flac":
        return list(FLAC(path)[description])
    audio = MP4(path)
    assert audio.tags is not None
    name = description.removeprefix("SETTAG_")
    return [bytes(item).decode("utf-8") for item in audio.tags[f"----:{MP4_MEAN}:{name}"]]


@pytest.mark.parametrize("fixture", [None, "tagged.flac", "tagged.m4a"])
def test_mood_aggressive_round_trips_both_labels_in_one_order(
    tmp_path: Path,
    fixture: str | None,
) -> None:
    """Both labels reach the file, the low `Aggressive` score included.

    A consumer ranking by aggression needs that score on calm tracks too, and pairs
    the labels field with the scores JSON by position, so both must list the same
    labels in the same order.
    """
    if fixture is None:
        path = tmp_path / "track.wav"
        _tagged_wav(path)
    else:
        path = _copy_fixture(fixture, tmp_path)
    evidence: dict[AnalysisTask, list[Prediction]] = {
        "mood-aggressive": [
            Prediction("Not Aggressive", 0.93),
            Prediction("Aggressive", 0.07),
        ],
    }
    provenance: dict[AnalysisTask, dict[str, object]] = {
        "mood-aggressive": {
            "model": {
                "schema": "settag.models/v1",
                "id": "essentia/mood-aggressive-discogs-effnet/v1",
                "vocabulary": "mood-aggressive",
                "files": {},
            },
            "analyzed_at": "2026-10-28T12:00:00Z",
            "config": {
                "evidence": {"limit": 60, "tasks": ["mood-aggressive"]},
                "selection": {"top": 5, "score_cutoff": 0.1},
                "sha256": "c" * 64,
            },
        }
    }

    desired = build_task_owned_values(read_owned_values(path), evidence, provenance)
    apply_metadata_tags(path, desired)

    labels = _native_values(path, "SETTAG_MOOD_AGGRESSIVE")
    scores = _native_values(path, "SETTAG_MOOD_AGGRESSIVE_SCORES")
    assert labels == ["Not Aggressive", "Aggressive"]
    assert len(scores) == 1
    assert json.loads(scores[0]) == [
        {"label": "Not Aggressive", "score": 0.93},
        {"label": "Aggressive", "score": 0.07},
    ]
    stored = read_owned_values(path)
    assert task_evidence_from_owned(stored)["mood-aggressive"] == tuple(evidence["mood-aggressive"])
    serialized_provenance = stored["SETTAG_PROVENANCE"]
    assert serialized_provenance is not None
    record = json.loads(serialized_provenance[0])
    assert record["schema"] == PROVENANCE_SCHEMA
    task = record["tasks"]["mood-aggressive"]
    assert task["model"]["id"] == "essentia/mood-aggressive-discogs-effnet/v1"
    assert task["model"]["vocabulary"] == "mood-aggressive"
    assert task["analyzed_at"] == "2026-10-28T12:00:00Z"
    assert read_genre_state(path).standard == ("Existing genre",)


def test_explicit_id3_genre_edit_is_planned_written_and_verified(tmp_path: Path) -> None:
    path = tmp_path / "track.wav"
    _tagged_wav(path)
    desired = _desired()
    owned_plan = plan_owned_tags(path, desired)
    standard_plan = plan_standard_genres(path, ("Deep House",))

    applied = apply_metadata_tags(
        path,
        desired,
        standard_genres=("Deep House",),
        expected_plan=owned_plan,
        expected_standard=("Existing genre",),
        expected_standard_change=standard_plan,
    )
    tags = WAVE(path).tags

    assert applied == owned_plan
    assert read_genre_state(path) == GenreState(
        standard=("Deep House",),
        settag=("Electronic---Deep House",),
    )
    assert standard_plan is not None
    assert standard_plan.field == "TCON"
    assert tags is not None
    assert tags["TIT2"].text == ["Original title"]
    assert tags["TXXX:OTHER_TOOL"].text == ["keep me"]
    assert tags.getall("APIC:")[0].data == b"original artwork"


@pytest.mark.parametrize(
    ("fixture", "expected_field"),
    [
        ("tagged.flac", "GENRE"),
        ("tagged.m4a", "\xa9gen"),
    ],
)
def test_explicit_genre_edit_uses_the_native_container_field(
    tmp_path: Path,
    fixture: str,
    expected_field: str,
) -> None:
    path = _copy_fixture(fixture, tmp_path)
    desired = _desired()
    owned_plan = plan_owned_tags(path, desired)
    standard_plan = plan_standard_genres(path, ("Deep House",))

    apply_metadata_tags(
        path,
        desired,
        standard_genres=("Deep House",),
        expected_plan=owned_plan,
        expected_standard=("Existing genre",),
        expected_standard_change=standard_plan,
    )

    assert standard_plan is not None
    assert standard_plan.field == expected_field
    assert read_genre_state(path).standard == ("Deep House",)


@pytest.mark.parametrize("fixture", [None, "tagged.flac", "tagged.m4a"])
def test_explicit_empty_genre_edit_removes_the_file_genre(
    tmp_path: Path, fixture: str | None
) -> None:
    # Undo restores `standard_before=()` for a file that had no genre, so clearing
    # must work in every container or the undo fails verification.
    if fixture is None:
        path = tmp_path / "track.wav"
        _tagged_wav(path)
    else:
        path = _copy_fixture(fixture, tmp_path)
    desired = _desired()
    standard_plan = plan_standard_genres(path, ())

    apply_metadata_tags(
        path,
        desired,
        standard_genres=(),
        expected_standard=("Existing genre",),
        expected_standard_change=standard_plan,
    )

    assert read_genre_state(path).standard == ()


def test_id3v23_file_keeps_its_version_and_v23_only_frames(tmp_path: Path) -> None:
    path = tmp_path / "track.wav"
    _silent_wav(path)
    audio = WAVE(path)
    audio.add_tags()
    assert isinstance(audio.tags, ID3)
    audio.tags.add(TIT2(encoding=1, text=["Original title"]))
    audio.tags.add(TCON(encoding=1, text=["Existing genre"]))
    audio.tags.add(TYER(encoding=1, text=["1999"]))
    audio.tags.add(TSIZ(encoding=1, text=["12345"]))
    audio.save(v2_version=3)

    apply_metadata_tags(
        path,
        _desired(),
        standard_genres=("Techno", "Deep/House"),
        expected_standard_change=plan_standard_genres(path, ("Techno", "Deep/House")),
    )
    tags = WAVE(path, v2_version=3).tags

    assert tags is not None
    assert tags.version[:2] == (2, 3)
    assert tags["TYER"].text == ["1999"]
    assert tags["TSIZ"].text == ["12345"]
    assert tags["TIT2"].text == ["Original title"]
    assert read_genre_state(path).standard == ("Techno", "Deep/House")
    assert tags["TXXX:SETTAG_GENRE"].text == ["Electronic---Deep House"]


def test_empty_result_removes_only_stale_owned_genre(tmp_path: Path) -> None:
    path = tmp_path / "track.wav"
    _tagged_wav(path)
    apply_metadata_tags(path, _desired())

    empty = _desired([], config_sha256="new")
    apply_metadata_tags(path, empty)
    tags = WAVE(path).tags

    assert tags is not None
    assert tags.get("TXXX:SETTAG_GENRE") is None
    assert tags.get("TXXX:SETTAG_GENRE_SCORES") is None
    assert tags["TCON"].text == ["Existing genre"]
    assert tags["TXXX:SETTAG_CONFIG_SHA256"].text == ["new"]


def test_vorbis_store_uses_namespaced_comments_and_preserves_other_fields(
    tmp_path: Path,
) -> None:
    audio = FakeAudio(
        {
            "TITLE": ["Original title"],
            "GENRE": ["Existing genre"],
            "SETTAG_MODEL": ["old/model"],
        }
    )
    store = VorbisOwnedTagStore(tmp_path / "track.flac", audio)

    before = store.genre_state()
    plan = store.apply(_desired())

    assert before == GenreState(standard=("Existing genre",), settag=())
    assert plan.format == "vorbis-comments"
    assert audio.tags is not None
    assert audio.tags["TITLE"] == ["Original title"]
    assert audio.tags["GENRE"] == ["Existing genre"]
    assert audio.pictures == [b"original artwork"]
    assert audio.tags["SETTAG_GENRE"] == ["Electronic---Deep House"]
    assert audio.tags["SETTAG_VERSION"] == [__version__]
    assert audio.tags["SETTAG_MODEL"] == ["model/v1"]
    assert audio.save_count == 1


def test_mp4_store_uses_namespaced_freeform_atoms(tmp_path: Path) -> None:
    audio = FakeAudio(
        {
            "\xa9nam": ["Original title"],
            "\xa9gen": ["Existing genre"],
            "covr": [b"original artwork"],
        }
    )
    store = Mp4OwnedTagStore(tmp_path / "track.m4a", audio)

    before = store.genre_state()
    plan = store.apply(_desired())
    genre_key = f"----:{MP4_MEAN}:GENRE"
    version_key = f"----:{MP4_MEAN}:VERSION"
    model_key = f"----:{MP4_MEAN}:MODEL"

    assert before == GenreState(standard=("Existing genre",), settag=())
    assert plan.format == "mp4-freeform"
    assert audio.tags is not None
    assert audio.tags["\xa9nam"] == ["Original title"]
    assert audio.tags["\xa9gen"] == ["Existing genre"]
    assert audio.tags["covr"] == [b"original artwork"]
    assert all(isinstance(item, MP4FreeForm) for item in audio.tags[genre_key])
    assert [bytes(item).decode() for item in audio.tags[genre_key]] == ["Electronic---Deep House"]
    assert [bytes(item).decode() for item in audio.tags[version_key]] == [__version__]
    assert [bytes(item).decode() for item in audio.tags[model_key]] == ["model/v1"]
    assert audio.save_count == 1


def test_a_non_utf8_owned_mp4_atom_is_reported_as_unsupported(tmp_path: Path) -> None:
    audio = FakeAudio({f"----:{MP4_MEAN}:GENRE": [MP4FreeForm(b"\xff\xfe")]})
    store = Mp4OwnedTagStore(tmp_path / "track.m4a", audio)

    with pytest.raises(UnsupportedTagFormatError, match="not UTF-8"):
        store.read_value("SETTAG_GENRE")


def test_mp4_hygiene_rewrite_keeps_an_implicit_atom_implicit(tmp_path: Path) -> None:
    key = "----:com.apple.iTunes:COMMENT"
    audio = FakeAudio(
        {
            key: [
                MP4FreeForm(b"keep", dataformat=AtomDataType.IMPLICIT),
                MP4FreeForm(b"https://spam.example", dataformat=AtomDataType.IMPLICIT),
            ]
        }
    )
    store = Mp4OwnedTagStore(tmp_path / "track.m4a", audio)

    store.write_hygiene_value(_simple_hygiene_field("MP4", key), ["keep"])

    assert audio.tags is not None
    assert [(bytes(item), item.dataformat) for item in audio.tags[key]] == [
        (b"keep", AtomDataType.IMPLICIT)
    ]


def test_unchanged_owned_values_do_not_rewrite_file(tmp_path: Path) -> None:
    desired = _desired()
    audio = FakeAudio({key: value for key, value in desired.items() if value is not None})
    store = VorbisOwnedTagStore(tmp_path / "track.flac", audio)

    plan = store.apply(desired)

    assert plan.changes == ()
    assert audio.save_count == 0


def test_expected_state_is_checked_before_writing(tmp_path: Path) -> None:
    path = tmp_path / "track.wav"
    _silent_wav(path)
    desired = _desired()
    planned = plan_owned_tags(path, desired)

    audio = WAVE(path)
    audio.add_tags()
    assert isinstance(audio.tags, ID3)
    audio.tags.add(TCON(encoding=3, text=["Changed elsewhere"]))
    audio.save()

    with pytest.raises(TagStateChangedError, match="File genre tag changed"):
        apply_metadata_tags(
            path,
            desired,
            expected_plan=planned,
            expected_standard=(),
        )

    tags = WAVE(path).tags
    assert tags is not None
    assert tags.get("TXXX:SETTAG_GENRE") is None


def test_unrecognized_container_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "track.mp3"
    path.write_text("not audio", encoding="utf-8")

    with pytest.raises(UnsupportedTagFormatError, match="metadata container"):
        plan_owned_tags(path, _desired())


def test_successful_write_leaves_no_temporary_beside_the_original(tmp_path: Path) -> None:
    path = _copy_fixture("tagged.flac", tmp_path)

    apply_metadata_tags(path, _desired())

    assert sorted(item.name for item in tmp_path.iterdir()) == [path.name]


@pytest.mark.parametrize("fixture", ["tagged.flac", "tagged.m4a"])
def test_failed_write_leaves_the_original_byte_identical(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fixture: str,
) -> None:
    """The whole point of committing through a copy: a failure must not touch the original."""
    path = _copy_fixture(fixture, tmp_path)
    before = path.read_bytes()

    def explode(self: OwnedTagStore, *args: object, **kwargs: object) -> None:
        raise RuntimeError("interrupted mid-write")

    monkeypatch.setattr(OwnedTagStore, "_verify_candidate", explode)

    with pytest.raises(RuntimeError, match="interrupted mid-write"):
        apply_metadata_tags(path, _desired())

    assert path.read_bytes() == before
    assert sorted(item.name for item in tmp_path.iterdir()) == [path.name]


def test_an_external_write_during_the_commit_is_not_overwritten(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another tool saving the file while SetTag verifies its candidate must win."""
    path = _copy_fixture("tagged.flac", tmp_path)
    real_verify = OwnedTagStore._verify_candidate

    def external_write_then_verify(self: OwnedTagStore, *args: Any, **kwargs: Any) -> None:
        other = FLAC(path)
        other["TITLE"] = ["Edited in another app"]
        other.save()
        real_verify(self, *args, **kwargs)

    monkeypatch.setattr(OwnedTagStore, "_verify_candidate", external_write_then_verify)

    with pytest.raises(TagStateChangedError, match="changed on disk"):
        apply_metadata_tags(path, _desired())

    assert FLAC(path)["TITLE"] == ["Edited in another app"]
    assert sorted(item.name for item in tmp_path.iterdir()) == [path.name]


def test_committed_candidate_is_flushed_before_it_replaces_the_original(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rename alone is not crash-safe: power loss can truncate an unflushed candidate."""
    path = _copy_fixture("tagged.flac", tmp_path)
    events: list[str] = []
    real_fsync = tags_module._full_fsync
    real_replace = os.replace

    def record_fsync(fd: int) -> None:
        events.append("fsync")
        real_fsync(fd)

    def record_replace(src, dst, *args, **kwargs):
        events.append("replace")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(tags_module, "_full_fsync", record_fsync)
    monkeypatch.setattr(os, "replace", record_replace)

    apply_metadata_tags(path, _desired())

    assert events[:2] == ["fsync", "replace"]


@pytest.mark.skipif(sys.platform != "darwin", reason="copy2 already keeps xattrs on Linux")
def test_a_write_keeps_macos_extended_attributes(tmp_path: Path) -> None:
    """Finder colour tags live in an xattr, which a copy-and-replace would otherwise drop."""
    path = _copy_fixture("tagged.flac", tmp_path)
    subprocess.run(["xattr", "-w", "user.settag-test", "keep me", str(path)], check=True)

    apply_metadata_tags(path, _desired())

    kept = subprocess.run(
        ["xattr", "-p", "user.settag-test", str(path)], capture_output=True, text=True
    )
    assert kept.stdout.strip() == "keep me"


def _also_on_the_candidate(
    monkeypatch: pytest.MonkeyPatch,
    store: type[OwnedTagStore],
    damage: Any,
) -> None:
    """Make every save also apply ``damage`` to the candidate, as a library bug would."""
    real_save = store._save

    def save_then_damage(self: OwnedTagStore, target: Path | None = None) -> None:
        real_save(self, target)
        assert target is not None
        damage(target)

    monkeypatch.setattr(store, "_save", save_then_damage)


def test_a_write_that_drops_an_unrelated_frame_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Artwork and Serato's GEOB cue frames are not SetTag's, so losing one is a failure."""
    path = tmp_path / "track.wav"
    _tagged_wav(path)
    before = path.read_bytes()

    def drop_artwork(target: Path) -> None:
        audio = WAVE(target)
        assert isinstance(audio.tags, ID3)
        audio.tags.delall("APIC")
        audio.save()

    _also_on_the_candidate(monkeypatch, Id3OwnedTagStore, drop_artwork)

    with pytest.raises(TagVerificationError, match="also have changed APIC"):
        apply_metadata_tags(path, _desired())

    assert path.read_bytes() == before
    assert sorted(item.name for item in tmp_path.iterdir()) == [path.name]


def test_a_write_that_changes_an_unrelated_comment_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _copy_fixture("tagged.flac", tmp_path)

    def retitle(target: Path) -> None:
        audio = FLAC(target)
        audio["TITLE"] = ["Not the original title"]
        audio.save()

    _also_on_the_candidate(monkeypatch, VorbisOwnedTagStore, retitle)

    with pytest.raises(TagVerificationError, match="also have changed title"):
        apply_metadata_tags(path, _desired())


def test_a_write_that_changes_the_audio_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "track.wav"
    _tagged_wav(path)
    before = path.read_bytes()

    def flip_a_sample(target: Path) -> None:
        data = bytearray(target.read_bytes())
        data[data.index(b"data") + 8] ^= 0xFF
        target.write_bytes(bytes(data))

    _also_on_the_candidate(monkeypatch, Id3OwnedTagStore, flip_a_sample)

    with pytest.raises(TagVerificationError, match="audio data"):
        apply_metadata_tags(path, _desired())

    assert path.read_bytes() == before


@pytest.mark.skipif(not hasattr(os, "link"), reason="needs hard links")
def test_a_hard_linked_file_is_not_split_from_its_other_names(tmp_path: Path) -> None:
    """Replacing one name would leave the other with the old tags."""
    path = _copy_fixture("tagged.flac", tmp_path)
    other = tmp_path / "linked.flac"
    os.link(path, other)
    before = path.read_bytes()

    with pytest.raises(TagWriteRefusedError, match="2 hard links"):
        apply_metadata_tags(path, _desired())

    assert path.read_bytes() == before
    assert os.path.samefile(path, other)


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX ownership")
def test_a_file_owned_by_another_user_is_not_taken_over(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _copy_fixture("tagged.flac", tmp_path)
    before = path.read_bytes()
    owner = path.stat().st_uid
    monkeypatch.setattr(os, "geteuid", lambda: owner + 1)

    with pytest.raises(TagWriteRefusedError, match="another user"):
        apply_metadata_tags(path, _desired())

    assert path.read_bytes() == before


@pytest.mark.skipif(sys.platform != "darwin", reason="only macOS can set a creation date")
def test_a_write_keeps_the_original_creation_date(tmp_path: Path) -> None:
    """Finder's Date Created would otherwise become the original's last-modified time.

    That is what the copy alone produces: `copy2` gives the candidate the original's
    modification time, which pulls a later creation date back to it.
    """
    # The skipif above is invisible to ty, which checks this on Linux too, where
    # `st_birthtime` does not exist. This assert narrows the platform for it.
    assert sys.platform == "darwin"
    path = _copy_fixture("tagged.flac", tmp_path)
    # Moving the modification time before the creation date moves the creation date too,
    # so set the creation date first and then a later modification time.
    created = 1_577_836_800.0  # 2020-01-01
    modified = created + 365 * 24 * 60 * 60
    os.utime(path, (created, created))
    os.utime(path, (modified, modified))
    assert (path.stat().st_birthtime, path.stat().st_mtime) == (created, modified)

    apply_metadata_tags(path, _desired())

    assert path.stat().st_birthtime == created
    assert path.stat().st_mtime > modified


def test_a_write_builds_its_candidate_under_a_hidden_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A candidate a hard kill leaves behind must not show up in Finder or a DJ app."""
    path = _copy_fixture("tagged.flac", tmp_path)
    seen: list[str] = []
    real_verify = OwnedTagStore._verify_candidate

    def record(self: OwnedTagStore, candidate: Path, *args: Any) -> None:
        seen.append(candidate.name)
        real_verify(self, candidate, *args)

    monkeypatch.setattr(OwnedTagStore, "_verify_candidate", record)

    apply_metadata_tags(path, _desired())

    assert len(seen) == 1
    assert seen[0].startswith(f".tagged{WRITE_TEMPORARY_MARKER}-{os.getpid()}-")
    assert seen[0].endswith(".flac")


def test_a_write_sweeps_candidates_a_crashed_write_left_behind(tmp_path: Path) -> None:
    path = _copy_fixture("tagged.flac", tmp_path)
    abandoned = tmp_path / f".other{WRITE_TEMPORARY_MARKER}-4242.flac"
    legacy = tmp_path / f"other{WRITE_TEMPORARY_MARKER}.flac"
    in_progress = tmp_path / f".third{WRITE_TEMPORARY_MARKER}-4343.flac"
    not_ours = tmp_path / ".other.flac"
    two_hours_ago = time.time() - 2 * 60 * 60
    for leftover in (abandoned, legacy, in_progress, not_ours):
        leftover.write_bytes(b"copy")
    for old in (abandoned, legacy, not_ours):
        os.utime(old, (two_hours_ago, two_hours_ago))

    apply_metadata_tags(path, _desired())

    remaining = sorted(item.name for item in tmp_path.iterdir())
    assert remaining == sorted([path.name, in_progress.name, not_ours.name])


def test_empty_description_id3_wxxx_hygiene_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "track.wav"
    _silent_wav(path)
    audio = WAVE(path)
    audio.add_tags()
    assert audio.tags is not None
    audio.tags.add(WXXX(encoding=3, desc="", url="https://example.com/promo"))
    audio.save()

    store = owned_tag_store(path)
    hygiene_tags = store.read_hygiene_tags()
    assert len(hygiene_tags) == 1
    field = hygiene_tags[0].field
    assert field == "ID3:WXXX:"
    assert tags_module.hygiene_field_label(field) == "URL"

    apply_metadata_tags(path, {}, hygiene_values={field: None})
    assert owned_tag_store(path).read_hygiene_value(field) is None


def test_commit_refuses_disappeared_file_instead_of_creating_tag_only_stub(
    tmp_path: Path,
) -> None:
    path = tmp_path / "track.wav"
    _silent_wav(path)
    store = owned_tag_store(path)
    path.unlink()

    with pytest.raises(TagStateChangedError, match="disappeared"):
        store.apply(_desired())
    assert not path.exists()


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_commit_refuses_symlink_instead_of_replacing_it(tmp_path: Path) -> None:
    target = _copy_fixture("tagged.flac", tmp_path)
    link = tmp_path / "link.flac"
    link.symlink_to(target)

    with pytest.raises(TagWriteRefusedError, match="symlink"):
        apply_metadata_tags(link, _desired())
    assert link.is_symlink()


def test_temporary_name_clamps_long_filenames_within_name_max(tmp_path: Path) -> None:
    long_path = tmp_path / ("a" * 245 + ".flac")
    candidate = tags_module._temporary_for(long_path)
    assert len(os.fsencode(candidate.name)) <= 255
    assert candidate.suffix == ".flac"
    assert WRITE_TEMPORARY_MARKER in candidate.name


def test_id3_colon_prefix_does_not_collide_with_unrelated_txxx_frames(tmp_path: Path) -> None:
    path = tmp_path / "track.wav"
    _silent_wav(path)
    audio = WAVE(path)
    audio.add_tags()
    assert audio.tags is not None
    audio.tags.add(TXXX(encoding=3, desc="SETTAG_GENRE:custom", text=["Keep"]))
    audio.save()

    store = owned_tag_store(path)
    assert store.read_value("SETTAG_GENRE") is None
    apply_metadata_tags(path, _desired())
    reloaded = WAVE(path)
    assert reloaded.tags is not None
    assert reloaded.tags["TXXX:SETTAG_GENRE:custom"].text == ["Keep"]
