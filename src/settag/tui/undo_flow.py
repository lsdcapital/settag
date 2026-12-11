"""The undo flow: reverting a previous SetTag write from the journal."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path

from textual import work

from settag.journal import JournalBatch, JournalError, WriteRecord
from settag.tui.core import SetTagAppCore
from settag.tui.screens import ConfirmUndoScreen, ErrorScreen, UndoScreen
from settag.workflow import (
    PartialWriteError,
    UndoPreflight,
    apply_undo,
    preflight_undo,
)


class UndoFlow(SetTagAppCore):
    """Reads the write journal, previews a batch, and restores it."""

    def action_undo(self) -> None:
        if self.busy:
            return
        if self.analysis_running:
            hint = (
                "Return to the library (Esc) and press Esc again to stop it before undoing a write."
                if self.phase == "review"
                else "Press Esc to stop it before undoing a write."
            )
            self.notify(f"Analysis is still running. {hint}", severity="warning")
            return
        if self.journal is None:
            self.notify(
                "Undo is unavailable because no write journal is configured.",
                severity="warning",
            )
            return
        self.busy = True
        self._update_status("Reading the write journal…")
        self._load_undo_batches()

    @work(thread=True, exclusive=True, group="undo", exit_on_error=False)
    def _load_undo_batches(self) -> None:
        assert self.journal is not None
        try:
            batches = self.journal.recent(limit=20)
        except JournalError as error:
            self.call_from_thread(
                self._undo_failed,
                "Could not read the write journal",
                str(error),
            )
            return
        self.call_from_thread(self._choose_undo_batch, batches)

    def _choose_undo_batch(self, batches: Sequence[JournalBatch]) -> None:
        self.busy = False
        if not batches:
            self._update_status("There is nothing to undo yet")
            self.notify("No SetTag writes have been journaled yet.")
            return
        self.push_screen(UndoScreen(batches), self._undo_batch_chosen)

    def _undo_batch_chosen(self, batch_id: str | None) -> None:
        if not batch_id:
            self._update_status("Undo cancelled; nothing changed")
            return
        self.busy = True
        self._update_status("Checking every file in that write…")
        self._preflight_undo_batch(batch_id)

    @work(thread=True, exclusive=True, group="undo", exit_on_error=False)
    def _preflight_undo_batch(self, batch_id: str) -> None:
        assert self.journal is not None
        try:
            batch = self.journal.batch(batch_id)
        except JournalError as error:
            self.call_from_thread(
                self._undo_failed,
                "Could not read the write journal",
                str(error),
            )
            return
        if batch is None:
            self.call_from_thread(
                self._undo_failed,
                "Write batch is missing",
                f"The write journal no longer holds a batch named {batch_id}.",
            )
            return
        preflight = preflight_undo(batch.entries)
        self.call_from_thread(self._confirm_undo, batch, preflight)

    def _confirm_undo(self, batch: JournalBatch, preflight: UndoPreflight) -> None:
        self.busy = False
        self._pending_undo = preflight.restorable
        # A batch is marked reverted only when nothing in it is left for a forced retry.
        self._pending_undo_batch = batch.batch_id if preflight.restores_everything else None
        self._pending_undo_skipped = preflight.blocked_count
        if not preflight.restorable:
            blockers = "\n".join(
                f"{blocked.entry.path.name}: {blocked.reason}" for blocked in preflight.blocked
            )
            self._pending_undo = ()
            self._pending_undo_batch = None
            self._update_status("Nothing could be restored from that write")
            self.push_screen(
                ErrorScreen(
                    "Nothing can be restored",
                    f"No file from that write can be safely restored.\n\n{blockers}",
                )
            )
            return
        self.push_screen(
            ConfirmUndoScreen(batch=batch, preflight=preflight),
            self._undo_confirmation,
        )

    def _undo_confirmation(self, confirmed: bool | None) -> None:
        if not confirmed:
            self._pending_undo = ()
            self._pending_undo_batch = None
            self._update_status("Undo cancelled; nothing changed")
            return
        entries = self._pending_undo
        batch_id = self._pending_undo_batch
        self.busy = True
        self._update_status("Restoring the previous metadata…")
        self._apply_pending_undo(entries, batch_id)

    @work(thread=True, exclusive=True, group="undo", exit_on_error=False)
    def _apply_pending_undo(self, entries: tuple[WriteRecord, ...], batch_id: str | None) -> None:
        try:
            restored = apply_undo(entries, on_progress=self._undo_progress_from_worker)
        except PartialWriteError as error:
            self._flush_edit_saves()
            self._discard_restored(entries[: error.completed])
            self.call_from_thread(
                self._undo_partly_failed,
                str(error),
                entries[: error.completed],
            )
            return
        except Exception as error:
            self.call_from_thread(self._undo_failed, "Undo failed", str(error))
            return
        if self.journal is not None and batch_id is not None:
            try:
                self.journal.mark_reverted(batch_id)
            except JournalError as error:
                # The files are already restored, so this is not a failure of the undo. Say so
                # rather than swallowing it: the batch will still look undoable in the list,
                # and a DJ who is not told why would reasonably think the undo did not work.
                self.call_from_thread(
                    self.notify,
                    f"Files restored, but the journal could not be updated: {error}",
                    severity="warning",
                )
        self._flush_edit_saves()
        self._discard_restored(entries)
        self.call_from_thread(self._undo_complete, restored, entries)

    def _discard_restored(self, entries: Sequence[WriteRecord]) -> None:
        """Drop workbench plans made against the files as they were before the undo.

        Runs on the worker thread like the write flow's cleanup, so a locked workbench
        holds this thread rather than the event loop. Best effort: a leftover row is
        rejected as stale when it is next loaded.
        """
        if self.discard_plans is None or not entries:
            return
        with suppress(Exception):
            self.discard_plans([entry.path for entry in entries])

    def _undo_progress_from_worker(self, completed: int, total: int, path: Path) -> None:
        self.call_from_thread(
            self._update_status,
            f"Restoring {completed} of {total}: {path.name}",
        )

    def _undo_complete(self, restored: int, entries: Sequence[WriteRecord]) -> None:
        cleared = self._accept_reverted(entries)
        self._rank_library()
        self.busy = False
        self._pending_undo = ()
        self._pending_undo_batch = None
        self._show_library()
        message = f"Restored {restored} file{'s' if restored != 1 else ''} to their previous tags."
        if cleared:
            message += (
                f" {cleared} pending review{'s were' if cleared != 1 else ' was'} cleared"
                " because the file changed; analyze it again to review it."
            )
        skipped = self._pending_undo_skipped
        self._pending_undo_skipped = 0
        if skipped:
            message += (
                f" {skipped} skipped file{'s' if skipped != 1 else ''} still carr"
                f"{'y' if skipped != 1 else 'ies'} the write; it stays in the undo list."
            )
        self._update_status(message)
        self.notify(message, title="Undo complete", timeout=6)

    def _undo_partly_failed(self, message: str, restored: Sequence[WriteRecord]) -> None:
        self._accept_reverted(restored)
        self._rank_library()
        self._show_library()
        self._undo_failed("Undo stopped", message)

    def _undo_failed(self, title: str, message: str) -> None:
        self.busy = False
        self._pending_undo = ()
        self._pending_undo_batch = None
        self._update_status("Nothing else will be restored")
        self.push_screen(ErrorScreen(title, message))

    def _accept_reverted(self, entries: Sequence[WriteRecord]) -> int:
        """Show restored files as their previous state. Returns review plans cleared."""
        return self.session.accept_reverted(entries)
