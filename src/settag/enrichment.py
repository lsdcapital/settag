"""Beatport enrichment plans using the existing verified, journalled write path."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, replace
from pathlib import Path
from typing import Protocol, TypeVar

from settag.beatport import (
    Candidate,
    LookupStopped,
    PublicPageProvider,
    TrackIdentity,
    TrackLookupFailed,
    identity_conflicts,
    normalized,
)
from settag.freshness import EnrichmentState, catalog_current, enrichment_record, record_values
from settag.hashing import sha256_file, sha256_json
from settag.plans import PlannedWrite, friendly_change, stage_default_file_genre
from settag.policy import select_predictions
from settag.records import ProvenanceStatus, read_task_provenance_status
from settag.state import AudioFailure, WorkbenchError, WorkbenchStore, audio_setup_sha256
from settag.tags import (
    OWNED_DESCRIPTIONS,
    owned_tag_store,
    read_duration_seconds,
    read_task_provenance,
    task_evidence_from_owned,
    track_identity,
    track_identity_sha256,
)
from settag.tasks import AnalysisTask
from settag.workflow import (
    AnalysisBatch,
    AnalysisFailure,
    AudioAnalysisCrashed,
    CancelCallback,
    ProgressCallback,
    inspect_track,
    is_sample_length,
)


class AudioLoader(Protocol):
    """Analyzes files with ``tasks``, a subset of those it was set up for, or all of them."""

    def __call__(
        self,
        paths: Sequence[Path],
        on_progress: ProgressCallback,
        should_cancel: CancelCallback,
        tasks: Sequence[AnalysisTask] | None = None,
        /,
    ) -> AnalysisBatch: ...


class EnrichmentCancelled(Exception):
    pass


class EnrichmentProvider(Protocol):
    def candidates(self, track: TrackIdentity) -> Sequence[Candidate]: ...

    def details(self, candidate: Candidate) -> Sequence[Candidate]: ...


def genre_evidence(
    track: TrackIdentity,
    provider: EnrichmentProvider,
    should_cancel: CancelCallback | None = None,
) -> dict[str, object] | None:
    """Retain source disagreement without promoting alternatives to accepted genres."""
    if not track.title or not any(track.artists):
        return None
    matches = {
        c.track_id: c for c in provider.candidates(track) if not identity_conflicts(track, c)
    }
    if not matches:
        return None
    verified: list[Candidate] = []
    for candidate in matches.values():
        if should_cancel is not None and should_cancel():
            raise EnrichmentCancelled
        details = [candidate] if candidate.detail_page else provider.details(candidate)
        exact = [
            c
            for c in details
            if c.track_id == candidate.track_id
            and c.detail_page
            and not identity_conflicts(track, c)
        ]
        if len(exact) != 1 or not exact[0].genres:
            # A missing/conflicting detail cannot silently turn a split result into consensus.
            raise TrackLookupFailed("A matching release could not be verified on its detail page")
        verified.append(exact[0])
    verified.sort(key=lambda c: c.track_id)
    genre_sets = [{normalized(g) for g in c.genres} for c in verified]
    agreed = set.intersection(*genre_sets)
    labels = {normalized(g): g for c in verified for g in c.genres}
    consensus = all(g == genre_sets[0] for g in genre_sets)
    return {
        "schema": "settag.beatport/v1",
        "status": "consensus" if consensus else "conflicting_genres",
        "agreed_genres": [labels[g] for g in sorted(agreed)],
        "alternative_genres": [labels[g] for g in sorted(set(labels) - agreed)],
        "sources": [{**asdict(c), "url": c.url} for c in verified],
    }


def enrichment_plan(
    path: Path, provider: EnrichmentProvider, should_cancel: CancelCallback | None = None
) -> tuple[PlannedWrite | None, dict[str, object]]:
    path = path.expanduser().resolve()
    before = path.stat()
    digest = sha256_file(path)
    store = owned_tag_store(path)
    current = {key: store.read_value(key) for key in OWNED_DESCRIPTIONS}
    genres = store.genre_state().standard
    identity = track_identity(store)
    if isinstance(provider, PublicPageProvider):
        provider.oldest_observation = None
    evidence = genre_evidence(identity, provider, should_cancel)
    row: dict[str, object] = {
        "path": str(path),
        "existing_genres": list(genres),
        "identity": asdict(identity),
    }
    if evidence is None:
        if not identity.title or not any(identity.artists):
            return None, {
                **row,
                "status": "missing_identity",
                "reason": "Artist/title missing; catalog lookup could not run",
            }
        return None, {**row, "status": "unresolved", "reason": "No verified identity match"}
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or sha256_file(
        path
    ) != digest:
        raise ValueError("File changed during enrichment; run again")
    # Stable payload makes cached repeat runs no-ops. Observation times belong to page cache.
    desired = dict(current)
    desired["SETTAG_BEATPORT"] = [json.dumps(evidence, ensure_ascii=False, sort_keys=True)]
    changes = store.plan(desired)
    item = PlannedWrite(
        path=path,
        source_sha256=digest,
        source_size=before.st_size,
        source_mtime_ns=before.st_mtime_ns,
        file_genre=genres,
        evidence=task_evidence_from_owned(current).get("genre", ()),
        selected=(),
        desired=desired,
        metadata_format=changes.format,
        owned_changes=tuple(friendly_change(c) for c in changes.changes),
        source_owned_sha256=sha256_json(current),
    )
    return item, {**row, **evidence, "changes": list(item.readable_changes)}


_T = TypeVar("_T")


class EnrichmentLoader:
    """One source-independent operation for the app and unattended runs.

    Reuse current audio evidence, merge fresh catalog evidence, and keep either
    source's useful result if the other is unavailable. No tag writes occur here.
    """

    def __init__(
        self,
        audio_loader: AudioLoader,
        *,
        provider: EnrichmentProvider | None = None,
        expected_model_ids: Mapping[AnalysisTask, str] | None = None,
        expected_config: Mapping[str, object] | None = None,
        top: int = 5,
        threshold: float = 0.1,
        cached_audio: Callable[[Path], PlannedWrite | None] | None = None,
        state_store: WorkbenchStore | None = None,
        offline: bool = False,
        skip_failing: bool = False,
    ) -> None:
        self.audio_loader = audio_loader
        # Offline still answers from pages cached by earlier runs; it only never asks
        # Beatport, so no track identity leaves the machine.
        self.provider = provider or PublicPageProvider(
            default_cache_dir(), max_requests=300, offline=offline
        )
        self.expected_model_ids = expected_model_ids
        self.expected_config = expected_config
        self.top = top
        self.threshold = threshold
        self.stopped_reason = ""
        self.cached_audio = cached_audio
        self.state_store = state_store if state_store is not None else WorkbenchStore()
        # Unattended runs pass every scanned path, so they skip a file whose audio keeps
        # failing. The app needs no skip: the library leaves such files unselected, and
        # selecting one anyway is the request to try again.
        self.skip_failing = skip_failing
        # A catalog check never expires, so a stored one is reused until the user asks
        # for a refresh; begin_batch sets this for one batch.
        self.refresh_catalog = False
        self._audio_setup = (
            audio_setup_sha256(expected_model_ids, str(expected_config["sha256"]))
            if expected_model_ids is not None and expected_config is not None
            else None
        )

    def begin_batch(self, *, refresh_catalog: bool = False) -> None:
        self.stopped_reason = ""
        self.refresh_catalog = refresh_catalog
        if isinstance(self.provider, PublicPageProvider):
            self.provider.requests = 0
            self.provider.cache_hits = 0
            self.provider.refresh = refresh_catalog and not self.provider.offline

    def __call__(
        self, paths: Sequence[Path], on_progress: ProgressCallback, should_cancel: CancelCallback
    ) -> AnalysisBatch:
        planned: list[PlannedWrite] = []
        failures: list[AnalysisFailure] = []
        samples: list[Path] = []
        for index, path in enumerate(paths, 1):
            if should_cancel():
                break
            try:
                if self._is_sample(path):
                    # The app's scan never offers a sample for analysis; an unattended
                    # run passes every scanned path, so it is passed over here rather
                    # than failed by the analyzer and held against the file.
                    samples.append(path)
                else:
                    item = self._track(path, should_cancel)
                    if item is not None:
                        planned.append(item)
            except Exception as error:
                failures.append(AnalysisFailure(path, type(error).__name__, str(error)))
            on_progress(index, len(paths), path)
        return AnalysisBatch(
            tuple(planned), tuple(failures), cancelled=should_cancel(), samples=tuple(samples)
        )

    def _is_sample(self, path: Path) -> bool:
        tasks = self.expected_model_ids or {}
        return is_sample_length(read_duration_seconds(path), tasks)

    def _track(self, path: Path, should_cancel: CancelCallback) -> PlannedWrite | None:
        path = path.expanduser().resolve()
        notes: list[str] = []
        source_sha256 = sha256_file(path)
        store = owned_tag_store(path)
        file_owned = {key: store.read_value(key) for key in OWNED_DESCRIPTIONS}
        identity_hash = track_identity_sha256(store)
        history = self.state_store.load_enrichment(
            path, owned=file_owned, identity_sha256=identity_hash
        )
        item, stale_tasks = self._current_audio(path, source_sha256=source_sha256, store=store)
        if item is None:
            known = self._known_audio_failure(path)
            if self.skip_failing and known is not None and known.keeps_failing:
                notes.append(
                    f"Audio analysis skipped: it failed the last {known.attempts} times "
                    f"({known.error}); run with --retry-failed to try again"
                )
            else:
                item, cancelled = self._analyze_audio(path, should_cancel, notes, stale_tasks)
                if cancelled:
                    return None
        audio_complete = item is not None
        if should_cancel():
            return self._finish(
                item,
                audio_complete,
                {"status": "unavailable", "reason": "Cancelled"},
                notes,
                history=history,
            )
        catalog: PlannedWrite | None = None
        catalog_info: dict[str, object]
        current = item.evidence_view if item is not None else file_owned
        if history is not None:
            current = history.evidence_view(current)
        stored = catalog_current(current, identity_sha256=identity_hash)
        reuse = stored and not self.refresh_catalog
        if not reuse:
            if self.stopped_reason:
                catalog_info = {"status": "unavailable", "reason": self.stopped_reason}
                notes.append(
                    f"Beatport unavailable: {self.stopped_reason}; retry enrichment later."
                )
            else:
                try:
                    catalog, outcome = enrichment_plan(path, self.provider, should_cancel)
                    checked_at = getattr(self.provider, "oldest_observation", None)
                    catalog_info = {
                        "status": "matched" if catalog else "no_match",
                        "checked_at": time.time() if checked_at is None else checked_at,
                        "identity_sha256": identity_hash,
                    }
                    if outcome["status"] == "missing_identity":
                        catalog_info = {"status": "unavailable", "reason": outcome["reason"]}
                        notes.append(str(outcome["reason"]))
                    elif catalog is None:
                        notes.append(
                            "Beatport: no verified match found; existing evidence retained."
                        )
                except EnrichmentCancelled:
                    notes.append("Enrichment cancelled before catalog lookup completed.")
                    return self._finish(
                        item,
                        audio_complete,
                        {"status": "unavailable", "reason": "Cancelled"},
                        notes,
                        history=history,
                    )
                except LookupStopped as error:
                    self.stopped_reason = str(error)
                    catalog_info = {"status": "unavailable", "reason": str(error)}
                    notes.append(f"Beatport unavailable: {error}; retry enrichment later.")
                except Exception as error:
                    catalog_info = {"status": "unavailable", "reason": str(error)}
                    notes.append(f"Beatport lookup failed: {error}; existing evidence retained.")
            if stored and catalog_info["status"] == "unavailable":
                # A refresh that could not reach Beatport keeps the check it replaced.
                notes.append("Beatport refresh failed; the earlier check is kept.")
                reuse = True
        if reuse:
            record = enrichment_record(current)
            assert record is not None
            catalog_info = record["catalog"]
            if item is None:
                if catalog_info.get("status") == "matched":
                    stat = path.stat()
                    current_sha = sha256_file(path)
                    if current_sha != source_sha256:
                        raise ValueError("File changed during enrichment; run again")
                    item = PlannedWrite(
                        path=path,
                        source_sha256=current_sha,
                        source_size=stat.st_size,
                        source_mtime_ns=stat.st_mtime_ns,
                        file_genre=store.genre_state().standard,
                        evidence=task_evidence_from_owned(current).get("genre", ()),
                        selected=(),
                        desired=current,
                        metadata_format=store.format_name,
                        owned_changes=(),
                        source_owned_sha256=sha256_json(file_owned),
                    )
            else:
                item = replace(
                    item, desired={**item.desired, "SETTAG_BEATPORT": current["SETTAG_BEATPORT"]}
                )
        if catalog is not None:
            if item is None:
                item = catalog
            else:
                if item.source_sha256 != catalog.source_sha256:
                    raise ValueError("File changed between enrichment sources; retry this track")
                item = replace(
                    item,
                    desired={**item.desired, "SETTAG_BEATPORT": catalog.desired["SETTAG_BEATPORT"]},
                )
        if item is None:
            if sha256_file(path) != source_sha256:
                raise ValueError("File changed during enrichment; run again")
            self.state_store.save_enrichment(
                path,
                identity_hash,
                EnrichmentState(
                    json.loads(record_values(audio_complete=False, catalog=catalog_info)[0]),
                    current.get("SETTAG_BEATPORT"),
                ),
            )
            raise ValueError("; ".join(notes) or "No enrichment source returned a result")
        return self._finish(item, audio_complete, catalog_info, notes, history=history)

    def _analyze_audio(
        self,
        path: Path,
        should_cancel: CancelCallback,
        notes: list[str],
        tasks: tuple[AnalysisTask, ...] | None,
    ) -> tuple[PlannedWrite | None, bool]:
        """Run audio analysis once, keeping the file's failure record in step with it.

        ``tasks`` limits the run to what is out of date; the file keeps the rest.

        Only a failure that belongs to this file counts: one the analyzer reported for
        it, or an analyzer that died reading it. An error raised for the whole run (a
        missing model, a worker that will not start) is not held against any file.
        """
        previous = self._record_audio(lambda store, setup: store.begin_audio_attempt(path, setup))
        try:
            batch = self.audio_loader((path,), lambda *_args: None, should_cancel, tasks)
        except AudioAnalysisCrashed as error:
            self._record_audio(lambda store, _setup: store.audio_attempt_failed(path, str(error)))
            notes.append(f"Audio analysis unavailable: {error}")
            return None, False
        except Exception as error:
            self._abandon_audio(path, previous)
            notes.append(f"Audio analysis unavailable: {error}")
            return None, False
        except KeyboardInterrupt:
            # A quit, not the file's fault. Only a kill SetTag cannot catch stays on record.
            self._abandon_audio(path, previous)
            raise
        item = next(iter(batch.planned), None)
        notes.extend(f"Audio analysis: {f.description}" for f in batch.failures)
        if item is not None:
            self._record_audio(lambda store, _setup: store.audio_attempt_succeeded(path))
        elif batch.failures:
            error = batch.failures[0].description
            self._record_audio(lambda store, _setup: store.audio_attempt_failed(path, error))
        else:
            self._abandon_audio(path, previous)
        return item, batch.cancelled and item is None

    def _known_audio_failure(self, path: Path) -> AudioFailure | None:
        return self._record_audio(
            lambda store, setup: store.audio_failures((path,), setup).get(path.resolve())
        )

    def _abandon_audio(self, path: Path, previous: AudioFailure | None) -> None:
        self._record_audio(lambda store, setup: store.abandon_audio_attempt(path, previous, setup))

    def _record_audio(self, action: Callable[[WorkbenchStore, str], _T]) -> _T | None:
        """Failure bookkeeping never fails the track it describes."""
        if self._audio_setup is None:
            return None
        with suppress(WorkbenchError, OSError):
            return action(self.state_store, self._audio_setup)
        return None

    def _finish(
        self,
        item: PlannedWrite | None,
        audio_complete: bool,
        catalog_info: dict[str, object],
        notes: list[str],
        *,
        history: EnrichmentState | None = None,
    ) -> PlannedWrite | None:
        if item is None:
            return None
        store = owned_tag_store(item.path)
        if sha256_file(item.path) != item.source_sha256:
            raise ValueError("File changed during enrichment; run again")
        record = json.loads(record_values(audio_complete=audio_complete, catalog=catalog_info)[0])
        desired = {
            **item.desired,
            # Preserve the exact legacy value, including absence. New lookup
            # history belongs to SQLite and is never added to the write bundle.
            "SETTAG_ENRICHMENT": store.read_value("SETTAG_ENRICHMENT"),
        }
        self.state_store.save_enrichment(
            item.path,
            track_identity_sha256(store),
            EnrichmentState(
                record,
                desired.get("SETTAG_BEATPORT")
                or (history.evidence if history is not None else None),
            ),
        )
        changes = store.plan(desired)
        return stage_default_file_genre(
            replace(
                item,
                desired=desired,
                enrichment=record,
                notices=tuple(notes),
                owned_changes=tuple(friendly_change(c) for c in changes.changes),
            )
        )

    def _current_audio(
        self,
        path: Path,
        *,
        source_sha256: str | None = None,
        store: object | None = None,
    ) -> tuple[PlannedWrite | None, tuple[AnalysisTask, ...] | None]:
        """Current audio evidence as a plan, or None and the tasks that must run again.

        No tasks means every configured one: the file was never analyzed, or its record
        cannot say which of its tasks are still good.
        """
        if self.expected_model_ids is None or self.expected_config is None:
            return None, None
        resolved = path.expanduser().resolve()
        metadata = inspect_track(
            resolved,
            expected_model_ids=self.expected_model_ids,
            expected_config_sha256=str(self.expected_config["sha256"]),
            expected_config=self.expected_config,
            state_store=self.state_store,
        )
        file_sha = source_sha256 if source_sha256 is not None else sha256_file(resolved)
        cached = self.cached_audio(resolved) if self.cached_audio is not None else None
        if cached is not None and cached.source_sha256 == file_sha:
            provenance = read_task_provenance(cached.desired)
            if all(
                read_task_provenance_status(
                    provenance.get(task),
                    task=task,
                    expected_model_id=model,
                    expected_config_sha256=str(self.expected_config["sha256"]),
                    expected_config=self.expected_config,
                ).status
                is ProvenanceStatus.CURRENT
                for task, model in self.expected_model_ids.items()
            ):
                return replace(cached, source_owned_sha256=sha256_json(metadata.owned)), None
        if metadata.status != "current":
            return None, metadata.tasks_to_analyze
        before = resolved.stat()
        evidence = task_evidence_from_owned(metadata.owned).get("genre", ())
        format_name = (
            getattr(store, "format_name", None)
            if store is not None
            else owned_tag_store(resolved).format_name
        )
        return PlannedWrite(
            path=resolved,
            source_sha256=file_sha,
            source_size=before.st_size,
            source_mtime_ns=before.st_mtime_ns,
            file_genre=metadata.genre_state.standard,
            evidence=evidence,
            selected=tuple(select_predictions(evidence, top=self.top, threshold=self.threshold)),
            desired=metadata.owned,
            metadata_format=str(format_name),
            owned_changes=(),
            source_owned_sha256=sha256_json(metadata.owned),
        ), None


def default_cache_dir() -> Path:
    return Path(os.environ.get("SETTAG_BEATPORT_CACHE", "~/.cache/settag/beatport")).expanduser()
