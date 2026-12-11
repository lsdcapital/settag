import hashlib
from io import BytesIO
from pathlib import Path
from typing import cast

from settag import model_store
from settag.catalog import MODEL_SPECS_BY_TASK, ModelFile, ModelSpec
from settag.model_store import (
    default_model_dir,
    download_task_models,
    installed_manifest,
    missing_files,
)


def test_every_task_declares_its_label_taxonomy() -> None:
    """Pin the exact taxonomy names SetTag publishes.

    Consumers key semantic mapping on these strings, so changing one silently
    remaps every label a downstream tool has already stored. A head swap should
    change the value deliberately, and fail this test until it does.
    """
    assert {task: spec.vocabulary for task, spec in MODEL_SPECS_BY_TASK.items()} == {
        "genre": "discogs519",
        "mood-theme": "mtg-jamendo-moodtheme",
        "instrument": "mtg-jamendo-instrument",
        "mood-aggressive": "mood-aggressive",
    }


def test_mood_aggressive_reuses_the_effnet_embedding_files() -> None:
    """One EffNet download and one embedding pass serve every EffNet head."""
    instrument = MODEL_SPECS_BY_TASK["instrument"]
    aggressive = MODEL_SPECS_BY_TASK["mood-aggressive"]

    for role in ("embedding", "embedding_metadata"):
        assert aggressive.file(role) == instrument.file(role)
    assert aggressive.embedding_output == instrument.embedding_output
    assert aggressive.id == "essentia/mood-aggressive-discogs-effnet/v1"
    assert aggressive.classifier_output == "model/Softmax"
    assert aggressive.file("classifier").url.endswith(
        "/classification-heads/mood_aggressive/mood_aggressive-discogs-effnet-1.pb"
    )


def test_default_model_dir_respects_xdg_cache_home(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))

    assert default_model_dir() == tmp_path / "settag" / "models"


def test_download_validates_digest_and_records_pinned_manifest(
    tmp_path: Path,
    monkeypatch,
) -> None:
    content = b"pinned model"
    digest = hashlib.sha256(content).hexdigest()
    model_file = ModelFile(
        role="embedding",
        filename="model.pb",
        url="https://models.example/model.pb",
        sha256=digest,
    )
    spec = ModelSpec(
        id="example/model/v1",
        license="test license",
        vocabulary="example-taxonomy",
        embedding_output="embedding",
        classifier_input="input",
        classifier_output="output",
        sample_rate=16_000,
        files=(model_file,),
    )
    monkeypatch.setattr("settag.model_store.MODEL_SPECS_BY_TASK", {"genre": spec})

    manifest = download_task_models(
        tmp_path,
        ("genre",),
        urlopen=lambda _url: BytesIO(content),
    )

    assert missing_files(tmp_path, spec) == []
    assert manifest["schema"] == "settag.models/v2"
    raw_tasks = manifest["tasks"]
    assert isinstance(raw_tasks, dict)
    tasks = cast(dict[str, object], raw_tasks)
    raw_genre = tasks["genre"]
    assert raw_genre == installed_manifest(tmp_path, spec)
    assert isinstance(raw_genre, dict)
    assert all(isinstance(key, str) for key in raw_genre)
    genre = cast(dict[str, object], raw_genre)
    assert genre["id"] == "example/model/v1"
    assert genre["license"] == "test license"
    assert genre["vocabulary"] == "example-taxonomy"
    raw_files = genre["files"]
    assert isinstance(raw_files, dict)
    assert all(isinstance(key, str) for key in raw_files)
    files = cast(dict[str, object], raw_files)
    raw_embedding = files["embedding"]
    assert isinstance(raw_embedding, dict)
    assert all(isinstance(key, str) for key in raw_embedding)
    embedding = cast(dict[str, object], raw_embedding)
    assert embedding["sha256"] == digest


def test_wrong_digest_is_reported_as_missing(tmp_path: Path) -> None:
    path = tmp_path / "model.pb"
    path.write_bytes(b"wrong model")
    spec = ModelSpec(
        id="example/model/v1",
        license="test license",
        vocabulary="example-taxonomy",
        embedding_output="embedding",
        classifier_input="input",
        classifier_output="output",
        sample_rate=16_000,
        files=(
            ModelFile(
                role="embedding",
                filename=path.name,
                url="https://models.example/model.pb",
                sha256="0" * 64,
            ),
        ),
    )

    assert missing_files(tmp_path, spec) == [spec.files[0]]


def test_an_unchanged_model_file_is_hashed_once(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "model.pb"
    path.write_bytes(b"model")
    spec = ModelSpec(
        id="example/model/v1",
        license="test license",
        vocabulary="example-taxonomy",
        embedding_output="embedding",
        classifier_input="input",
        classifier_output="output",
        sample_rate=16_000,
        files=(
            ModelFile(
                role="embedding",
                filename=path.name,
                url="https://models.example/model.pb",
                sha256=hashlib.sha256(b"model").hexdigest(),
            ),
        ),
    )
    hashed: list[Path] = []
    real = model_store.sha256_file

    def counting(target: Path) -> str:
        hashed.append(target)
        return real(target)

    monkeypatch.setattr(model_store, "sha256_file", counting)

    assert missing_files(tmp_path, spec) == []
    assert missing_files(tmp_path, spec) == []
    assert hashed == [path]

    path.write_bytes(b"changed model!")
    assert missing_files(tmp_path, spec) == [spec.files[0]]
    assert hashed == [path, path]


def test_download_task_models_accepts_exhaustible_iterable(tmp_path: Path, monkeypatch) -> None:
    content = b"pinned model"
    digest = hashlib.sha256(content).hexdigest()
    spec = ModelSpec(
        id="example/model/v1",
        license="test license",
        vocabulary="example-taxonomy",
        embedding_output="embedding",
        classifier_input="input",
        classifier_output="output",
        sample_rate=16_000,
        files=(
            ModelFile(
                role="embedding",
                filename="model.pb",
                url="https://models.example/model.pb",
                sha256=digest,
            ),
        ),
    )
    monkeypatch.setattr("settag.model_store.MODEL_SPECS_BY_TASK", {"genre": spec})

    manifest = download_task_models(
        tmp_path,
        (task for task in ("genre",)),
        urlopen=lambda _url: BytesIO(content),
    )
    assert "genre" in cast(dict[str, object], manifest["tasks"])
