# Review TODO

Findings from the December 2026 code review, in priority order.
`[x]` fixed, `[~]` closed as won't fix, `[ ]` open.

## Data safety & persistence

- [x] 1. Empty-description ID3 `WXXX` (and `TXXX`) hygiene frames crash planning, writing, and undo (`tags.py` `_id3_field` checks `if encoded` instead of `if parts`).
- [x] 2. `_commit()` silently creates an audio-less ID3-only file if the target disappears mid-write (`tags.py`). Refuses with `TagStateChangedError` when `loaded_stat` is set and the path is gone.
- [x] 3. Symlinks are replaced by regular files via `os.replace`, destroying the symlink while leaving the target untouched (`tags.py`). Checks `os.lstat` and refuses symlinks with `TagWriteRefusedError`.
- [x] 4. Truncated/corrupt recognized containers hash 0 bytes (`e3b0c442...`) instead of falling back to whole-file SHA-256 (`hashing.py` `_ranges`).
- [x] 5. `WorkbenchStore.load()` can crash on corrupt rows (`UNIQUE constraint failed` / `TypeError` in `_rekey`) or unreadable files (`OSError` / `UnsupportedTagFormatError` in `relocate`, `_decode`, `_classify`, `_import_plan_enrichment`) (`state.py`).
- [x] 6. `_temporary_for()` can exceed `NAME_MAX` on long filenames and lacks `O_EXCL` uniqueness (`tags.py`). Now UTF-8 byte-clamped with random token and `O_CREAT | O_EXCL`.
- [x] 7. Mutagen `ID3.getall()`/`delall()` colon-prefix matching collides with frames containing colons (`tags.py`). Uses exact frame lookup/pop.
- [x] 8. `build_task_owned_values()` strands old genre header tags (`SETTAG_MODEL`, `SETTAG_ANALYZED_AT`, `SETTAG_CONFIG_SHA256`) after a provenance schema bump during non-genre partial runs (`tags.py`).
- [x] 9. Uncaught `UnicodeDecodeError` in `track_identity()` on non-UTF-8 MP4 `ISRC`/`BEATPORT_TRACK_ID` atoms (`tags.py`).
- [x] 10. `_mp4_ranges()` validates 64-bit extended atom size against `< 8` instead of `< 16` (`hashing.py`); tightened RIFF/IFF `sha256_untagged` framing and ID3v2/APEv2 header validation, and removed unused `_MP4_CONTAINER_ATOMS`.
- [x] 11. `state.py:_classify()` bypasses provenance staleness when `SETTAG_BEATPORT` is present and ignores `source_owned_sha256` changes when `stat` changed without audio changing (`state.py`).
- [x] 12. `inspect_track()` classifies valid Beatport-only tracks (`SETTAG_BEATPORT` without audio analysis) as `"invalid"` (`workflow.py`).
- [x] 13. `apply_undo()` has a TOCTOU gap (reopens files separately without single-store check) and `_record_write()` calls `item.path.stat()` outside `suppress(Exception)` (`workflow.py`).
- [x] 14. `journal.py:prune()` uses an unbounded `IN (...)` parameter list; `WriteJournal` & `load_config` froze env-var defaults at import time; wrapped `WriteJournal` SQLite errors consistently and switched read-then-write transactions to `BEGIN IMMEDIATE` (`journal.py`, `state.py`, `config.py`).
- [x] 15. `load_plan()` deduplicates un-resolved paths (`plans.py`); `save_plan()` writes atomically (`workflow.py`); `stage_file_genre()` rejects empty strings (`plans.py`).
- [x] 16. `configs_match_for_task()` invalidates all EffNet tasks when `genre_sample` changes (`records.py`); `orphaned_tasks()` now checks orphaned `*_SCORES` as well as label fields (`records.py`).
- [x] 17. Low-priority core hardening: `tags.py` `_fsync_directory` `_full_fsync` + `ctypes` `argtypes`/`restype` + exclude `MP4_MEAN` from hygiene reads + normalize empty `[]` hygiene writes; `config.py` rejects unknown TOML sections/keys; `scanner.py` filters symlinks against resolved paths and skips `.Trashes`/`.Spotlight-V100`; `freshness.py` requires single-value tags (kept strict `<= now` per `test_freshness.py`); `policy.py` rejects `NaN` in `rank_predictions` and validates `sample_audio` strategy; `taxonomy.py` guards empty post-cleanup label.

## Analysis, Beatport, hygiene & quality

- [x] 18. Offline Beatport mode aborts the entire batch on the first cache miss (`beatport.py` now raises `TrackLookupFailed` so subsequent cached tracks still answer offline).
- [x] 19. Single delisted, mistyped, or non-ASCII-digit `BEATPORT_TRACK_ID` raises `LookupStopped` and stops Beatport for the rest of the batch (`beatport.py` validates ASCII digits and treats detail HTTP 404/410 as `TrackLookupFailed`).
- [x] 20. Worker termination lacks `SIGKILL` escalation and `close()` has a `_stopping` / lock shutdown race (`analysis_worker.py`).
- [x] 21. IPC pipe desynchronization on `BaseException` or `_timeout_for` error can assign Track A's result to Track B (`analysis_worker.py`).
- [x] 22. Empty (`raw.size == 0`) or non-finite (`NaN`/`Inf`) classifier outputs silently produce corrupt `NaN` predictions and invalid JSON tags (`analyzer.py`).
- [x] 23. `header_quality_notes()` falsely flags unknown bitrate (`0`) as `"low bitrate (0 kbps)"` and only exempts `"alac"` among lossless MP4 codecs (`quality.py`).
- [x] 24. Exhaustible `Iterable[AnalysisTask]` is consumed twice in `model_store.py` (`download_task_models`, `installed_task_manifests`, `require_task_models`).
- [x] 25. Model download & storage hardening: incremental SHA-256 while streaming with size cap, `https://` redirect enforcement, unique temp files, cleanup on manifest write error, merge valid `installed.json` tasks, catch `OSError` in `_file_matches` (`model_store.py`).
- [x] 26. Beatport cache & transport hardening: atomic UTF-8 best-effort cache I/O and pre-redirect `https` + host enforcement (`beatport.py`; kept single-attempt stop on read-phase connection errors per `test_beatport.py`).
- [x] 27. `EnrichmentLoader` Run-1 vs Run-2 inconsistency on `audio failed + no_match`, unresolved relative paths, and redundant per-track SHA-256/mutagen I/O (`enrichment.py`).
- [x] 28. `describe_evidence()` prints `"Verified Beatport genres take priority"` on stale/unverified Beatport evidence (`review_evidence.py`).
- [x] 29. Hygiene: `_WEB_ADDRESS` matches domains inside emails with subdomains/hyphens; reject duplicate findings/paths in `plan_hygiene_track()` / `preflight_hygiene()` (`hygiene.py`).
- [x] 30. Stale `analyzer.embedding` state leak across tracks and `_filter_tensorflow_startup_stderr()` `finally` / `EBADF` hazards (`analyzer.py`).

## TUI & CLI

- [x] 31. Library details summary never shows `"Beatport checked <date>"` for SQLite-backed tracks and can leak stale legacy tags (`tui/inspector.py`).
- [x] 32. No-op plans (`needs_write_review == False`) stay in `ReviewSession.review_indices`, producing phantom `"Ready to review"` items (`tui/session.py`, `tui/core.py`, `tui/table.py`, `tui/entries.py`, `tui/analysis_flow.py`).
- [x] 33. `ReviewSession.refresh_entry_metadata()` never clears `audio_failure` or `stale_tasks` (`tui/session.py`).
- [x] 34. Unsynchronized `_edit_saver` executor races with write/undo/re-analysis persistence and is never shut down (`tui/core.py`, `tui/app.py`, `tui/write_flow.py`, `tui/undo_flow.py`, `tui/analysis_flow.py`).
- [x] 35. `on_worker_state_changed` routes `"save"` worker crashes into `_write_failed`, corrupting active write state (`tui/app.py`, `tui/write_flow.py`, `tui/undo_flow.py`).
- [x] 36. `ReviewTree.sync()` ignores `preferred_index` whenever a prior cursor exists, breaking `Enter` on a track (`tui/review.py`).
- [x] 37. Cancelling/failing background analysis during an active write can yank the user out of Review and overwrite write status (`tui/analysis_flow.py`).
- [x] 38. `_normalize_argv()` scans all tokens for subcommand names, breaking `settag PATH --model-dir models` (`cli/commands.py`).
- [x] 39. `HygieneApp._rescan()` re-hashes the entire library's audio uncached in `"all"` mode and failed scans leave the tree stuck on `"scanning…"` (`tui/hygiene.py`).
- [x] 40. Undo does not recompute `_library_cutoffs` (`_rank_library()`) (`tui/undo_flow.py`).
- [x] 41. CLI & TUI polish: `_run_analyze` checks empty scan before loading models; `_run_apply --yes` skips redundant second preflight; `render.py` uses `settag` instead of `uv run settag` and writes `undo --list` to `stdout`; skips `--force` hint when all blocked entries are missing files; fixed stale `U` hint in Review, `I` focus theft in `HygieneApp`, and removed dead code (`STATUS_LABELS`, `entry_analyzed_at`, `_pending_prepared`).

## Packaging, CI, scripts, site, docs & tests

- [x] 42. PyPI sdist excludes `scripts/`, internal files (`TODO.md`, `docs/`, `Makefile`, `uv.lock`, `.gitignore`), and script-dependent tests, and CI/release workflows smoke-test both wheel and sdist (`pyproject.toml`, `.gitignore`, `.github/workflows/`).
- [x] 43. CI & release hardening: split `release.yml` `publish` into `publish-pypi` and `publish-github`, added `uv lock --check` to `release.yml` and `Makefile`, added explicit `contents: read` on `validate`/`build`, added `macos-latest` CI/release jobs, and added push-failure rollback in `scripts/release.py`.
- [x] 44. Scripts hardening: fixed `ZeroDivisionError`/`NaN`/unvalidated-arg/encoding bugs in `scripts/quality_validate.py`, `scripts/quality_check.py`, `scripts/muq_playlist_eval.py`, `scripts/muq_experiment.py`, and `scripts/beatport_lookup.py`.
- [x] 45. Marketing site: fixed `hero__lead`/`__root.tsx` default-task & Beatport copy, switched hero images to `<picture>` with descriptive `alt` text, added `site/public/_headers` and `favicon.svg`, ensured `pnpm run deploy` verifies prerender without double-building in `make deploy`, updated `scripts/render_site_app_image.py`, and regenerated both Booth Compass SVGs with external `cdnjs` font rules stripped.
- [x] 46. Documentation alignment: reconciled `DESIGN.md`, `README.md`, and `docs/beatport-lookup.md` with current Beatport auto-staging, removed House roll-up, `Enter`/`Esc` behavior, `Status` column wording, and non-expiring SQLite enrichment history.
- [x] 47. Test hygiene: moved `missing_task_files` out of import-time `pytestmark` in `tests/test_real_models.py`, blocked accidental live `OpenerDirector.open` network calls in `tests/conftest.py`, narrowed `pytest.raises(Exception)` to `RuntimeError` in `tests/test_flow_audit.py`, and removed stray `# ui-count:` from `src/settag/policy.py`.

---

## Archive: September 2026 code review

All 29 items from the September 2026 code review were completed (`[x]`) or closed (`[~]`) prior to this list (note: item #7's hard-link risk was later closed by refusing hard-linked files in `apply_metadata_tags`).
