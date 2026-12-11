from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import tempfile
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, BinaryIO

from settag.catalog import MODEL_SPECS_BY_TASK, ModelFile, ModelSpec
from settag.hashing import sha256_file
from settag.tasks import AnalysisTask, ordered_tasks

MAX_MODEL_BYTES = 1024 * 1024 * 1024  # 1 GiB safety cap per artifact


def default_model_dir() -> Path:
    configured = os.environ.get("XDG_CACHE_HOME")
    base = Path(configured).expanduser() if configured else Path.home() / ".cache"
    return base / "settag" / "models"


DEFAULT_MODEL_DIR = default_model_dir()

UrlOpen = Callable[[str], BinaryIO]


class MissingModelsError(RuntimeError):
    pass


# Model files are hundreds of megabytes, and one analyzer build checks each of them
# several times over (required, then per-task manifests), again on every retry when
# a file is missing. A verified digest is remembered for as long as the file keeps
# its size and mtime, which any download or edit changes.
_verified: dict[tuple[str, int, int], str] = {}


def _file_matches(path: Path, expected: str) -> bool:
    try:
        st = path.stat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    key = (str(path), st.st_size, st.st_mtime_ns)
    digest = _verified.get(key)
    if digest is None:
        try:
            digest = sha256_file(path)
        except OSError:
            return False
        _verified[key] = digest
    return digest == expected


def missing_files(
    model_dir: Path,
    spec: ModelSpec,
) -> list[ModelFile]:
    return [
        item for item in spec.files if not _file_matches(model_dir / item.filename, item.sha256)
    ]


def require_models(
    model_dir: Path,
    spec: ModelSpec,
) -> None:
    missing = missing_files(model_dir, spec)
    if not missing:
        return

    names = ", ".join(item.filename for item in missing)
    raise MissingModelsError(
        f"Missing or invalid model files in {model_dir}: {names}. "
        f"Run `settag models download --model-dir {model_dir}`."
    )


# Seconds without any bytes before a model download is abandoned. Each file is
# fetched in 1 MiB reads, so this bounds one silent stall, not the whole transfer.
DOWNLOAD_TIMEOUT_SECONDS = 60.0


def _check_https_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError(f"Refusing non-HTTPS model URL: {url}")


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(  # type: ignore[override]
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> Any:
        _check_https_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _default_urlopen(url: str) -> BinaryIO:
    _check_https_url(url)
    opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler())
    return opener.open(url, timeout=DOWNLOAD_TIMEOUT_SECONDS)


def _print_license_notice() -> None:
    print(
        "license: UPF publicly offers these Essentia models for non-commercial use, "
        "but its documentation conflicts on the exact CC variant. Professional or "
        "revenue-generating use may require separate permission; see "
        "https://essentia.upf.edu/licensing_information.html and "
        "https://essentia.upf.edu/models.html",
        file=sys.stderr,
    )


def _fetch_file(
    model_dir: Path,
    item: ModelFile,
    *,
    force: bool,
    urlopen: UrlOpen,
) -> None:
    destination = model_dir / item.filename
    if _file_matches(destination, item.sha256) and not force:
        print(f"exists: {destination}", file=sys.stderr)
        return

    fd, tmp_name = tempfile.mkstemp(prefix=f".{item.filename}.", suffix=".part", dir=model_dir)
    temporary = Path(tmp_name)
    print(f"download: {item.url}", file=sys.stderr)
    try:
        digest = hashlib.sha256()
        total = 0
        with urlopen(item.url) as response, os.fdopen(fd, "wb") as output:
            while chunk := response.read(1024 * 1024):
                total += len(chunk)
                if total > MAX_MODEL_BYTES:
                    raise RuntimeError(f"Download exceeded size limit for {item.filename}")
                digest.update(chunk)
                output.write(chunk)
        actual = digest.hexdigest()
        if actual != item.sha256:
            raise RuntimeError(
                f"SHA-256 mismatch for {item.filename}: expected {item.sha256}, got {actual}"
            )
        os.replace(temporary, destination)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _write_installed_manifest(model_dir: Path, manifest: dict[str, object]) -> None:
    manifest_path = model_dir / "installed.json"
    fd, tmp_name = tempfile.mkstemp(prefix=".installed.", suffix=".json.part", dir=model_dir)
    temporary_manifest = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        os.replace(temporary_manifest, manifest_path)
    except BaseException:
        temporary_manifest.unlink(missing_ok=True)
        raise


def installed_manifest(
    model_dir: Path,
    spec: ModelSpec,
) -> dict[str, object]:
    require_models(model_dir, spec)
    return {
        "schema": "settag.models/v1",
        "id": spec.id,
        "license": spec.license,
        "vocabulary": spec.vocabulary,
        "files": {
            item.role: {
                "name": item.filename,
                "sha256": item.sha256,
                "size_bytes": (model_dir / item.filename).stat().st_size,
                "url": item.url,
            }
            for item in spec.files
        },
    }


def task_specs(tasks: Iterable[AnalysisTask]) -> tuple[tuple[AnalysisTask, ModelSpec], ...]:
    return tuple((task, MODEL_SPECS_BY_TASK[task]) for task in ordered_tasks(tasks))


def missing_task_files(
    model_dir: Path,
    tasks: Iterable[AnalysisTask],
) -> dict[AnalysisTask, list[ModelFile]]:
    return {
        task: missing
        for task, spec in task_specs(tasks)
        if (missing := missing_files(model_dir, spec))
    }


def require_task_models(model_dir: Path, tasks: Iterable[AnalysisTask]) -> None:
    selected_tasks = ordered_tasks(tasks)
    missing = missing_task_files(model_dir, selected_tasks)
    if not missing:
        return
    details = "; ".join(
        f"{task}: {', '.join(item.filename for item in files)}" for task, files in missing.items()
    )
    requested = ",".join(selected_tasks)
    raise MissingModelsError(
        f"Missing model files in {model_dir}: {details}. "
        f"Run `settag models download --tasks {requested} --model-dir {model_dir}`."
    )


def installed_task_manifests(
    model_dir: Path,
    tasks: Iterable[AnalysisTask],
) -> dict[AnalysisTask, dict[str, object]]:
    selected_tasks = ordered_tasks(tasks)
    require_task_models(model_dir, selected_tasks)
    return {task: installed_manifest(model_dir, spec) for task, spec in task_specs(selected_tasks)}


def download_task_models(
    model_dir: Path,
    tasks: Iterable[AnalysisTask],
    *,
    force: bool = False,
    urlopen: UrlOpen = _default_urlopen,
) -> dict[str, object]:
    selected_tasks = ordered_tasks(tasks)
    selected = task_specs(selected_tasks)
    model_dir.mkdir(parents=True, exist_ok=True)
    _print_license_notice()

    files_by_name: dict[str, ModelFile] = {}
    for _, spec in selected:
        for item in spec.files:
            existing = files_by_name.get(item.filename)
            if existing is not None and existing != item:
                raise RuntimeError(f"Conflicting model file specification for {item.filename}")
            files_by_name[item.filename] = item

    for item in files_by_name.values():
        _fetch_file(model_dir, item, force=force, urlopen=urlopen)

    task_manifests: dict[str, object] = {}
    manifest_path = model_dir / "installed.json"
    if manifest_path.is_file():
        try:
            existing_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            existing_tasks = (
                existing_manifest.get("tasks") if isinstance(existing_manifest, dict) else None
            )
            if isinstance(existing_tasks, dict):
                task_manifests = {
                    task_key: entry
                    for task_key, entry in existing_tasks.items()
                    if task_key in MODEL_SPECS_BY_TASK
                    and not missing_files(model_dir, MODEL_SPECS_BY_TASK[task_key])
                }
        except (OSError, ValueError, TypeError):
            pass
    merged: dict[str, object] = {
        **task_manifests,
        **installed_task_manifests(model_dir, selected_tasks),
    }
    manifest: dict[str, object] = {
        "schema": "settag.models/v2",
        "tasks": merged,
    }
    _write_installed_manifest(model_dir, manifest)
    return manifest
