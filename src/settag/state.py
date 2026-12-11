from __future__ import annotations

import json
import os
import sqlite3
import sys
from collections import Counter
from collections.abc import Generator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from settag import __version__
from settag.freshness import (
    EnrichmentState,
    catalog_evidence,
    current_catalog_evidence,
    enrichment_record,
)
from settag.hashing import sha256_audio, sha256_file, sha256_json
from settag.plans import (
    PlanError,
    PlannedWrite,
    friendly_change,
    planned_write_from_record,
    planned_write_record,
)
from settag.records import ProvenanceStatus, orphaned_tasks, read_task_provenance_status
from settag.tags import (
    OWNED_DESCRIPTIONS,
    UnsupportedTagFormatError,
    owned_tag_store,
    read_task_provenance,
    track_identity_sha256,
)
from settag.tasks import AnalysisTask, checked_expected_models

STATE_SCHEMA_VERSION = 3
CacheStatus = Literal["ready", "stale"]

# How a cached plan describes provenance that no longer matches this build. The comparison
# itself lives in `records`; only the wording is the workbench's own.
STALE_REASONS = {
    ProvenanceStatus.MISSING: "analysis tasks changed",
    ProvenanceStatus.UNREADABLE: "analysis provenance is unreadable",
    ProvenanceStatus.MODEL_CHANGED: "analysis model changed",
    ProvenanceStatus.CONFIG_CHANGED: "evidence settings changed",
}


class WorkbenchError(RuntimeError):
    pass


@dataclass(frozen=True)
class WorkbenchEntry:
    plan: PlannedWrite
    status: CacheStatus
    reason: str | None = None


# A file whose audio analysis has failed this many times in a row, on the same file and
# setup, is no longer selected for enrichment by default. One failure is not enough: a
# quit or a one-off decoder hiccup should not hide a track.
AUDIO_RETRY_LIMIT = 2
# Recorded before each attempt and replaced once it ends, so an analyzer crash that takes
# SetTag down with it still leaves the file it was reading on record.
INTERRUPTED_AUDIO = "SetTag stopped while analysing this file"


@dataclass(frozen=True)
class AudioFailure:
    """Audio analysis that failed on one file, kept across sessions."""

    error: str
    attempts: int
    failed_at: str

    @property
    def keeps_failing(self) -> bool:
        return self.attempts >= AUDIO_RETRY_LIMIT


def audio_setup_sha256(model_ids: Mapping[AnalysisTask, str], config_sha256: str) -> str:
    """What a recorded failure was produced under; any change earns the file a fresh try.

    The SetTag version is part of it because a release may fix the failure.
    """
    return sha256_json(
        {"version": __version__, "models": dict(sorted(model_ids.items())), "config": config_sha256}
    )


def default_state_db() -> Path:
    override = os.environ.get("SETTAG_STATE_DB")
    if override:
        return Path(override).expanduser().resolve()

    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    elif os.name == "nt":
        configured = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        base = Path(configured).expanduser() if configured else Path.home() / "AppData" / "Local"
    else:
        configured = os.environ.get("XDG_DATA_HOME")
        base = Path(configured).expanduser() if configured else Path.home() / ".local" / "share"
    return (base / "settag" / "state.sqlite3").resolve()


DEFAULT_STATE_DB = default_state_db()


class WorkbenchStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = (path if path is not None else default_state_db()).expanduser().resolve()

    def _enrichment_audio(self, connection: sqlite3.Connection, path: Path) -> str:
        """Reuse the digest while the file's size and modification time agree."""
        path = path.resolve()
        before = path.stat()
        row = connection.execute(
            "SELECT size, mtime_ns, audio_sha256 FROM enrichment_files WHERE path = ?",
            (str(path),),
        ).fetchone()
        if row and (row["size"], row["mtime_ns"]) == (before.st_size, before.st_mtime_ns):
            return str(row["audio_sha256"])
        digest = sha256_audio(path)
        after = path.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise WorkbenchError(f"File changed while reading enrichment identity: {path}")
        connection.execute(
            "INSERT OR REPLACE INTO enrichment_files VALUES (?, ?, ?, ?)",
            (str(path), after.st_size, after.st_mtime_ns, digest),
        )
        return digest

    def load_enrichment(
        self,
        path: Path,
        *,
        owned: Mapping[str, list[str] | None],
        identity_sha256: str,
    ) -> EnrichmentState | None:
        """Read durable history, importing a matching legacy file tag once.

        Lookup identity includes the artist/title/ISRC query inputs; audio identity
        survives renames and tag writes. A newer local failure or miss must never
        fall back to an older matched tag.
        """
        legacy = enrichment_record(owned)
        catalog = legacy.get("catalog") if legacy else None
        if not isinstance(catalog, dict) or catalog.get("identity_sha256") != identity_sha256:
            legacy = None
        with self._write_transaction() as connection:
            if (
                legacy is None
                and connection.execute("SELECT 1 FROM enrichment_history LIMIT 1").fetchone()
                is None
            ):
                return None
            audio = self._enrichment_audio(connection, path)
            row = connection.execute(
                "SELECT record_json, evidence_json FROM enrichment_history "
                "WHERE audio_sha256 = ? AND identity_sha256 = ?",
                (audio, identity_sha256),
            ).fetchone()
            if row is not None:
                try:
                    record = enrichment_record({"SETTAG_ENRICHMENT": [row["record_json"]]})
                    evidence = json.loads(row["evidence_json"])
                    if record is not None and (
                        evidence is None
                        or (
                            isinstance(evidence, list) and all(isinstance(v, str) for v in evidence)
                        )
                    ):
                        return EnrichmentState(record, evidence)
                except (ValueError, TypeError):
                    pass
                return None
            if legacy is None:
                return None
            state = EnrichmentState(legacy, owned.get("SETTAG_BEATPORT"))
            self._put_enrichment(connection, audio, identity_sha256, state)
            return state

    @staticmethod
    def _put_enrichment(
        connection: sqlite3.Connection, audio: str, identity: str, state: EnrichmentState
    ) -> None:
        connection.execute(
            "INSERT OR REPLACE INTO enrichment_history VALUES (?, ?, ?, ?)",
            (audio, identity, json.dumps(state.record), json.dumps(state.evidence)),
        )

    def save_enrichment(self, path: Path, identity_sha256: str, state: EnrichmentState) -> None:
        """Persist an observation independently of whether file tags are ever written."""
        with self._write_transaction() as connection:
            audio = self._enrichment_audio(connection, path)
            self._put_enrichment(connection, audio, identity_sha256, state)

    def _import_plan_enrichment(self, plan: PlannedWrite) -> None:
        """Rescue history from old working plans before an obsolete plan is dropped."""
        if plan.enrichment is None:
            return
        try:
            identity = track_identity_sha256(owned_tag_store(plan.path))
        except (OSError, UnsupportedTagFormatError):
            return
        catalog = plan.enrichment.get("catalog")
        if not isinstance(catalog, dict) or catalog.get("identity_sha256") != identity:
            return
        try:
            with self._write_transaction() as connection:
                audio = self._enrichment_audio(connection, plan.path)
                connection.execute(
                    "INSERT OR IGNORE INTO enrichment_history VALUES (?, ?, ?, ?)",
                    (
                        audio,
                        identity,
                        json.dumps(plan.enrichment),
                        json.dumps(plan.desired.get("SETTAG_BEATPORT")),
                    ),
                )
        except (OSError, WorkbenchError):
            return

    def save(self, plan: PlannedWrite) -> None:
        record = planned_write_record(plan)
        serialized = json.dumps(
            record,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                INSERT INTO workbench_plans(
                    path, plan_json, updated_at, audio_sha256, source_size
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                    plan_json = excluded.plan_json,
                    updated_at = excluded.updated_at,
                    audio_sha256 = excluded.audio_sha256,
                    source_size = excluded.source_size
                """,
                (
                    str(plan.path.expanduser().resolve()),
                    serialized,
                    _utc_now(),
                    plan.source_audio_sha256,
                    plan.source_size,
                ),
            )

    def audio_failures(self, paths: Sequence[Path], setup_sha256: str) -> dict[Path, AudioFailure]:
        """Recorded failures that still describe these files as they are now."""
        if not paths:
            return {}
        found: dict[Path, AudioFailure] = {}
        with closing(self._connect()) as connection:
            if connection.execute("SELECT 1 FROM audio_failures LIMIT 1").fetchone() is None:
                return {}
            for path in paths:
                resolved = path.expanduser().resolve()
                failure = self._audio_failure(connection, resolved, setup_sha256)
                if failure is not None:
                    found[resolved] = failure
        return found

    def begin_audio_attempt(self, path: Path, setup_sha256: str) -> AudioFailure | None:
        """Count an attempt before it runs; returns the record it replaced.

        Pass that back to `abandon_audio_attempt` when the attempt never got as far as
        the file, so a missing model or a cancel is not held against it.
        """
        resolved = path.expanduser().resolve()
        stat = resolved.stat()
        with self._write_transaction() as connection:
            previous = self._audio_failure(connection, resolved, setup_sha256)
            connection.execute(
                "INSERT OR REPLACE INTO audio_failures VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    str(resolved),
                    stat.st_size,
                    stat.st_mtime_ns,
                    setup_sha256,
                    INTERRUPTED_AUDIO,
                    (previous.attempts if previous is not None else 0) + 1,
                    _utc_now(),
                ),
            )
        return previous

    def audio_attempt_failed(self, path: Path, error: str) -> None:
        with self._write_transaction() as connection:
            connection.execute(
                "UPDATE audio_failures SET error = ? WHERE path = ?",
                (error, str(path.expanduser().resolve())),
            )

    def audio_attempt_succeeded(self, path: Path) -> None:
        with self._write_transaction() as connection:
            connection.execute(
                "DELETE FROM audio_failures WHERE path = ?", (str(path.expanduser().resolve()),)
            )

    def abandon_audio_attempt(
        self, path: Path, previous: AudioFailure | None, setup_sha256: str
    ) -> None:
        if previous is None:
            self.audio_attempt_succeeded(path)
            return
        resolved = path.expanduser().resolve()
        try:
            stat = resolved.stat()
        except OSError:
            self.audio_attempt_succeeded(path)
            return
        with self._write_transaction() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO audio_failures VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    str(resolved),
                    stat.st_size,
                    stat.st_mtime_ns,
                    setup_sha256,
                    previous.error,
                    previous.attempts,
                    previous.failed_at,
                ),
            )

    @staticmethod
    def _audio_failure(
        connection: sqlite3.Connection, path: Path, setup_sha256: str
    ) -> AudioFailure | None:
        row = connection.execute(
            "SELECT size, mtime_ns, setup_sha256, error, attempts, failed_at "
            "FROM audio_failures WHERE path = ?",
            (str(path),),
        ).fetchone()
        if row is None:
            return None
        try:
            stat = path.stat()
        except OSError:
            return None
        if (row["size"], row["mtime_ns"], row["setup_sha256"]) != (
            stat.st_size,
            stat.st_mtime_ns,
            setup_sha256,
        ):
            return None
        return AudioFailure(str(row["error"]), int(row["attempts"]), str(row["failed_at"]))

    def delete(self, paths: Sequence[Path]) -> None:
        if not paths:
            return
        values = [(str(path.expanduser().resolve()),) for path in paths]
        with closing(self._connect()) as connection, connection:
            connection.executemany(
                "DELETE FROM workbench_plans WHERE path = ?",
                values,
            )

    def relocate(self, paths: Sequence[Path]) -> dict[Path, Path]:
        """Re-key plans whose file moved, matching on audio identity.

        A rename used to strand an analysis: the plan was keyed by path, the
        path no longer resolved, and the only report was "file is missing" for
        something sitting untouched one directory over. The audio digest
        identifies the track independently of where it lives, so the plan can
        follow it.

        Only a file that could plausibly be the missing one is hashed: same
        size, same directory, or same name. Size alone is not enough, because a
        rename often arrives together with a tag write that changes the file's
        length — that pairing is what a tag-based renamer does. Bounding the
        search by directory and name instead keeps the work near the hole the
        move left rather than scanning the library.

        A plan moves only when exactly one candidate matches it and it matches
        exactly one candidate. Anything ambiguous is left alone to be reported
        as before — a wrong relocation would attach an analysis to the wrong
        track, which is far worse than asking the user to rescan.

        Returns the ``{old: new}`` paths that moved, so callers can say so.
        """
        rows, claimed = self._identity_rows()
        orphans = [row for row in rows if not Path(row["path"]).is_file()]
        if not orphans:
            return {}

        candidates = [
            resolved
            for path in paths
            if (resolved := path.expanduser().resolve()) not in claimed and resolved.is_file()
        ]
        if not candidates:
            return {}

        by_size: dict[int, list[dict[str, Any]]] = {}
        by_parent: dict[Path, list[dict[str, Any]]] = {}
        by_name: dict[str, list[dict[str, Any]]] = {}
        for row in orphans:
            missing = Path(row["path"])
            by_size.setdefault(int(row["source_size"]), []).append(row)
            by_parent.setdefault(missing.parent, []).append(row)
            by_name.setdefault(missing.name, []).append(row)

        # Candidates per orphan and orphans per candidate, so a tie on either
        # side can be detected and skipped rather than resolved by luck.
        pairs: list[tuple[str, Path]] = []
        for candidate in candidates:
            try:
                candidate_size = candidate.stat().st_size
            except OSError:
                continue
            possible = {
                row["path"]: row
                for row in (
                    *by_size.get(candidate_size, ()),
                    *by_parent.get(candidate.parent, ()),
                    *by_name.get(candidate.name, ()),
                )
            }
            if not possible:
                continue
            digests: dict[str, str] = {}
            try:
                for row in possible.values():
                    kind = "audio" if row["audio_sha256"] else "file"
                    if kind not in digests:
                        digests[kind] = (
                            sha256_audio(candidate) if kind == "audio" else sha256_file(candidate)
                        )
                    expected = row["audio_sha256"] or row["source_sha256"]
                    if digests[kind] == expected:
                        pairs.append((str(row["path"]), candidate))
            except OSError:
                continue

        orphan_counts = Counter(old for old, _ in pairs)
        candidate_counts = Counter(new for _, new in pairs)
        moved = {
            Path(old): new
            for old, new in pairs
            if orphan_counts[old] == 1 and candidate_counts[new] == 1
        }
        if moved:
            self._rekey(moved)
        return moved

    def _identity_rows(self) -> tuple[list[dict[str, Any]], set[Path]]:
        """Read each row's identity, backfilling from plan_json for schema 1 rows."""
        rows: list[dict[str, Any]] = []
        claimed: set[Path] = set()
        with closing(self._connect()) as connection:
            for row in connection.execute(
                "SELECT path, plan_json, audio_sha256, source_size FROM workbench_plans"
            ):
                row_path = str(row["path"])
                claimed.add(Path(row_path))
                audio = row["audio_sha256"]
                size = row["source_size"]
                source_sha256 = None
                if audio is None or size is None:
                    try:
                        parsed = json.loads(str(row["plan_json"]))
                        source = parsed.get("source", {}) if isinstance(parsed, dict) else None
                    except (json.JSONDecodeError, AttributeError):
                        continue
                    if not isinstance(source, dict):
                        continue
                    audio = audio or source.get("audio_sha256")
                    size = size if size is not None else source.get("size")
                    source_sha256 = source.get("sha256")
                if isinstance(size, bool) or not isinstance(size, int):
                    continue
                rows.append(
                    {
                        "path": row_path,
                        "audio_sha256": audio if isinstance(audio, str) else None,
                        "source_sha256": source_sha256 if isinstance(source_sha256, str) else None,
                        "source_size": size,
                    }
                )
        return rows, claimed

    def _rekey(self, moved: Mapping[Path, Path]) -> None:
        """Point rows at their new paths, keeping the embedded path in step.

        ``_decode`` rejects a row whose stored plan disagrees with its key, so
        both have to move together or the relocation destroys the row it just
        rescued.
        """
        with self._write_transaction() as connection:
            for old, new in moved.items():
                if (
                    connection.execute(
                        "SELECT 1 FROM workbench_plans WHERE path = ?", (str(new),)
                    ).fetchone()
                    is not None
                ):
                    continue
                row = connection.execute(
                    "SELECT plan_json FROM workbench_plans WHERE path = ?", (str(old),)
                ).fetchone()
                if row is None:
                    continue
                try:
                    record = json.loads(str(row["plan_json"]))
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict):
                    continue
                record["path"] = str(new)
                connection.execute(
                    """
                    UPDATE workbench_plans
                    SET path = ?, plan_json = ?, updated_at = ?
                    WHERE path = ?
                    """,
                    (
                        str(new),
                        json.dumps(
                            record, ensure_ascii=False, separators=(",", ":"), sort_keys=True
                        ),
                        _utc_now(),
                        str(old),
                    ),
                )

    def load(
        self,
        paths: Sequence[Path],
        *,
        expected_config_sha256: str,
        expected_config: Mapping[str, object] | None = None,
        expected_model_ids: Mapping[AnalysisTask, str],
    ) -> dict[Path, WorkbenchEntry]:
        """Return the cached entry for every path the workbench can still read.

        A row this build cannot decode is dropped, not raised. The workbench is
        private, restartable working state whose only irreplaceable content is
        in the audio tags, so a superseded ``PLAN_SCHEMA`` or a corrupt row
        costs one reanalysis. Failing the load instead refused to start the app
        at all, and the only recovery was deleting the database by hand.
        """
        resolved_paths = tuple(path.expanduser().resolve() for path in paths)
        if not resolved_paths:
            return {}
        expected_models = checked_expected_models(expected_model_ids)
        # Done here rather than at each call site because every caller wants it
        # and none of them knew to ask: the store is the only thing that can see
        # both the stranded rows and the paths that were just scanned.
        self.relocate(resolved_paths)

        entries: dict[Path, WorkbenchEntry] = {}
        unreadable: list[Path] = []
        with closing(self._connect()) as connection:
            for start in range(0, len(resolved_paths), 400):
                chunk = resolved_paths[start : start + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = connection.execute(
                    f"""
                    SELECT path, plan_json
                    FROM workbench_plans
                    WHERE path IN ({placeholders})
                    """,
                    tuple(str(path) for path in chunk),
                )
                for row in rows:
                    path = Path(str(row["path"]))
                    try:
                        plan = self._decode(str(row["plan_json"]), path)
                    except WorkbenchError:
                        unreadable.append(path)
                        continue
                    entries[path] = _classify(
                        plan,
                        expected_model_ids=expected_models,
                        expected_config_sha256=expected_config_sha256,
                        expected_config=expected_config,
                    )
        for entry in entries.values():
            if entry.status == "ready":
                self._import_plan_enrichment(entry.plan)
        self.delete(unreadable)
        return entries

    @contextmanager
    def _write_transaction(self) -> Generator[sqlite3.Connection, None, None]:
        connection = self._connect(isolation_level=None)
        try:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            else:
                connection.execute("COMMIT")
        except (OSError, sqlite3.Error) as error:
            raise WorkbenchError(
                f"Could not update SetTag workbench database {self.path}: {error}"
            ) from error
        finally:
            connection.close()

    def _connect(
        self, *, isolation_level: Literal["DEFERRED", "EXCLUSIVE", "IMMEDIATE"] | None = "DEFERRED"
    ) -> sqlite3.Connection:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self.path, timeout=10, isolation_level=isolation_level)
            connection.row_factory = sqlite3.Row
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version > STATE_SCHEMA_VERSION:
                connection.close()
                raise WorkbenchError(
                    f"Workbench database schema {version} is newer than "
                    f"this SetTag supports ({STATE_SCHEMA_VERSION}): {self.path}"
                )
            existing_tables = {
                str(row[0])
                for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            has_all_tables = version == STATE_SCHEMA_VERSION and {
                "workbench_plans",
                "enrichment_history",
                "enrichment_files",
                "audio_failures",
            }.issubset(existing_tables)
            if not has_all_tables:
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS workbench_plans (
                        path TEXT PRIMARY KEY,
                        plan_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                # Schema 2 lifted the identity columns out of plan_json so a moved
                # file can be found without decoding every row. Added rather than
                # rebuilt: the existing rows are analyses the user paid for, and
                # they backfill themselves as each track is next saved.
                columns = {
                    str(row["name"])
                    for row in connection.execute("PRAGMA table_info(workbench_plans)")
                }
                if "audio_sha256" not in columns:
                    connection.execute("ALTER TABLE workbench_plans ADD COLUMN audio_sha256 TEXT")
                if "source_size" not in columns:
                    connection.execute("ALTER TABLE workbench_plans ADD COLUMN source_size INTEGER")
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS workbench_plans_audio "
                    "ON workbench_plans(audio_sha256)"
                )
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS enrichment_history ("
                    "audio_sha256 TEXT NOT NULL, identity_sha256 TEXT NOT NULL, "
                    "record_json TEXT NOT NULL, evidence_json TEXT NOT NULL, "
                    "PRIMARY KEY (audio_sha256, identity_sha256))"
                )
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS enrichment_files ("
                    "path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, "
                    "audio_sha256 TEXT NOT NULL)"
                )
                # Added without a schema bump: a SetTag that predates the table never reads
                # it, so an older build can still open this database after a downgrade.
                # Path and stat key it, so a moved or edited file simply gets a fresh try.
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS audio_failures ("
                    "path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, "
                    "setup_sha256 TEXT NOT NULL, error TEXT NOT NULL, attempts INTEGER NOT NULL, "
                    "failed_at TEXT NOT NULL)"
                )
                if version < STATE_SCHEMA_VERSION:
                    connection.execute(f"PRAGMA user_version = {STATE_SCHEMA_VERSION}")
                if isolation_level is not None:
                    connection.commit()
            return connection
        except (OSError, sqlite3.Error) as error:
            raise WorkbenchError(
                f"Could not open SetTag workbench database {self.path}: {error}"
            ) from error

    def _decode(self, serialized: str, path: Path) -> PlannedWrite:
        try:
            value = json.loads(serialized)
            plan = planned_write_from_record(
                value,
                location=f"{self.path}:{path}",
            )
        except (json.JSONDecodeError, PlanError) as error:
            raise WorkbenchError(f"Invalid cached analysis for {path}: {error}") from error
        if plan.path.expanduser().resolve() != path.expanduser().resolve():
            raise WorkbenchError(f"Cached analysis path does not match its database key: {path}")
        # Migrate pre-v6 working plans without turning their embedded lookup
        # history into a new file tag. Explicit user-supplied legacy plan files
        # retain their original, preflight-verified write semantics.
        legacy = enrichment_record(plan.desired) if plan.enrichment is None else None
        if legacy is not None and path.is_file():
            try:
                store = owned_tag_store(path)
                desired = {
                    **plan.desired,
                    "SETTAG_ENRICHMENT": store.read_value("SETTAG_ENRICHMENT"),
                }
                plan = replace(
                    plan,
                    desired=desired,
                    enrichment=legacy,
                    owned_changes=tuple(
                        friendly_change(change) for change in store.plan(desired).changes
                    ),
                )
            except (OSError, UnsupportedTagFormatError) as error:
                raise WorkbenchError(
                    f"Could not migrate cached analysis for {path}: {error}"
                ) from error
        return plan


def _audio_differs(plan: PlannedWrite) -> bool:
    """A v4 plan has no audio digest, so its whole-file one stands in."""
    if plan.source_audio_sha256 is None:
        return sha256_file(plan.path) != plan.source_sha256
    return sha256_audio(plan.path) != plan.source_audio_sha256


def _classify(
    plan: PlannedWrite,
    *,
    expected_model_ids: Mapping[AnalysisTask, str],
    expected_config_sha256: str,
    expected_config: Mapping[str, object] | None = None,
) -> WorkbenchEntry:
    if not plan.path.is_file():
        return WorkbenchEntry(plan, "stale", "source file is missing")

    # Size and mtime are the cheap prefilter, not the verdict. Any tag write moves
    # both without touching a sample, so confirm against the audio before
    # discarding an analysis that is still perfectly good.
    try:
        stat = plan.path.stat()
    except OSError:
        return WorkbenchEntry(plan, "stale", "source file is missing")
    stat_changed = stat.st_size != plan.source_size or stat.st_mtime_ns != plan.source_mtime_ns
    if stat_changed:
        try:
            if _audio_differs(plan):
                return WorkbenchEntry(plan, "stale", "source file changed")
        except OSError:
            return WorkbenchEntry(plan, "stale", "source file is missing")

    record = enrichment_record(plan.evidence_view)
    catalog = record.get("catalog") if record else None
    if stat_changed:
        try:
            store = owned_tag_store(plan.path)
        except (OSError, UnsupportedTagFormatError):
            return WorkbenchEntry(plan, "stale", "source metadata could not be read")
        if (
            isinstance(catalog, dict)
            and catalog.get("identity_sha256")
            and catalog["identity_sha256"] != track_identity_sha256(store)
        ):
            return WorkbenchEntry(plan, "stale", "catalog track identity changed")
        if plan.source_owned_sha256 is not None:
            current_owned = {
                description: store.read_value(description) for description in OWNED_DESCRIPTIONS
            }
            if (
                sha256_json(current_owned) != plan.source_owned_sha256
                and current_owned != plan.desired
            ):
                return WorkbenchEntry(plan, "stale", "SetTag metadata changed")

    # Checked before the per-task comparison below, which only sees configured tasks and
    # would pass a plan that still writes labels it cannot attribute.
    if orphaned_tasks(plan.desired, checked=expected_model_ids):
        return WorkbenchEntry(plan, "stale", "analysis labels have no provenance")

    provenance = read_task_provenance(plan.desired)
    if (
        current_catalog_evidence(plan.evidence_view)
        and record
        and record.get("audio") == "unavailable"
    ):
        # Partial enrichment preserves old audio without claiming it is current.
        return WorkbenchEntry(plan, "ready")
    if (
        plan.desired.get("SETTAG_PROVENANCE") is None
        and catalog_evidence(plan.desired) is not None
        and not provenance
    ):
        return WorkbenchEntry(plan, "ready")
    for task, expected_model_id in expected_model_ids.items():
        reading = read_task_provenance_status(
            provenance.get(task),
            task=task,
            expected_model_id=expected_model_id,
            expected_config_sha256=expected_config_sha256,
            expected_config=expected_config,
        )
        if reading.status is not ProvenanceStatus.CURRENT:
            return WorkbenchEntry(plan, "stale", STALE_REASONS[reading.status])

    return WorkbenchEntry(plan, "ready")


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
