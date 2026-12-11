from __future__ import annotations

from pathlib import Path


class UnsupportedInputError(ValueError):
    pass


# Marker in the name of the temporary copy a tag write is built in. It keeps the
# audio suffix so container detection matches the original, which means a copy
# abandoned by a hard kill would otherwise look like one more track to scan. The
# next write in that folder deletes it once it is stale; see `tags._temporary_for`.
WRITE_TEMPORARY_MARKER = ".settag-part"

SUPPORTED_EXTENSIONS = frozenset(
    {
        ".aif",
        ".aiff",
        ".flac",
        ".m4a",
        ".m4b",
        ".mp3",
        ".mp4",
        ".wav",
        ".wave",
    }
)


SKIPPED_DIRECTORIES = frozenset({".Trashes", ".Spotlight-V100"})


def _skip_entry(candidate: Path, root: Path) -> bool:
    try:
        rel_parts = candidate.relative_to(root).parts[:-1]
    except ValueError:
        rel_parts = ()
    if any(part in SKIPPED_DIRECTORIES for part in rel_parts):
        return True
    try:
        target = candidate.resolve()
    except OSError:
        return True
    for check in (candidate, target):
        if WRITE_TEMPORARY_MARKER in check.name or check.name.startswith("._"):
            return True
    return target.suffix.lower() not in SUPPORTED_EXTENSIONS or not _is_file(target)


def scan_audio(path: Path) -> list[Path]:
    resolved = path.expanduser().resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"Input does not exist: {resolved}")

    if resolved.is_file():
        if resolved.suffix.lower() not in SUPPORTED_EXTENSIONS:
            supported = ", ".join(sorted(SUPPORTED_EXTENSIONS))
            raise UnsupportedInputError(
                f"Unsupported audio extension for {resolved}. Supported: {supported}"
            )
        return [resolved]

    if not resolved.is_dir():
        raise UnsupportedInputError(f"Input is neither a file nor directory: {resolved}")

    # A set, because two symlinks to one file resolve to the same track, and queueing it
    # twice makes the second planned write stale the moment the first lands.
    found: set[Path] = set()
    for candidate in resolved.rglob("*"):
        if _skip_entry(candidate, resolved):
            continue
        found.add(candidate.resolve())
    return sorted(found)


def _is_file(path: Path) -> bool:
    # Before Python 3.14, a file in a directory that can be listed but not traversed
    # raises EACCES here, which would abort the whole scan over one unreadable entry.
    try:
        return path.is_file()
    except OSError:
        return False
