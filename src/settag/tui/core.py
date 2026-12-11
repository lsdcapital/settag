"""The core SetTagApp state, rendering, and selection actions.

The undo, write, and analysis flows are mixed in from their own modules;
this module holds only what they all share.
"""

from __future__ import annotations

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from threading import Event

from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.coordinate import Coordinate
from textual.css.query import NoMatches
from textual.message import Message
from textual.widgets import (
    DataTable,
    Footer,
    Header,
    ProgressBar,
    Static,
    Tree,
)

from settag.journal import (
    WriteJournal,
    WriteRecord,
)
from settag.plans import (
    PlannedWrite,
)
from settag.policy import LibraryCutoffs
from settag.tasks import AnalysisTask, ordered_tasks
from settag.tui.entries import (
    NEXT_STEP_LABELS,
    TASK_LABELS,
    AnalysisLoader,
    AppPhase,
    GenreFilter,
    LibraryFilter,
    MetadataLoader,
    PlanDiscarder,
    PlanPersister,
    TrackEntry,
    TuiOutcome,
)
from settag.tui.inspector import MORE_DETAIL, display_path, metadata_inspector, review_inspector
from settag.tui.review import NodeKey, ReviewTree
from settag.tui.screens import (
    GenreEditScreen,
)
from settag.tui.session import ReviewSession, WriteToggle
from settag.tui.table import (
    GENRE_MATCH_STYLE,
    GENRE_REVIEW_STYLE,
    ResponsiveTrackTable,
    RowContext,
    TrackTableColumn,
    _track_table_layout,
    genre_check,
    visible_row_cells,
)
from settag.workflow import (
    AnalysisFailure,
    MetadataBatch,
    MetadataTrack,
)

FILTER_ORDER: tuple[LibraryFilter, ...] = (
    "all",
    "needs_analysis",
    "missing_genre",
    "current",
)

FILTER_LABELS: dict[LibraryFilter, str] = {
    "all": "All",
    "needs_analysis": "Needs analysis",
    "missing_genre": "Missing genre",
    "current": "Up to date",
}


GENRE_FILTER_ORDER: tuple[GenreFilter, ...] = ("all", "needs_review", "missing_genre", "matches")
GENRE_FILTER_LABELS: dict[GenreFilter, str] = {
    "all": "All",
    "needs_review": "Needs review",
    "missing_genre": "Missing genre",
    "matches": "Matches",
}


CHOOSE_ACTIONS = frozenset(
    {
        "toggle_track",
        "toggle_all",
        "toggle_details",
        "cycle_filter",
        "cycle_genre_filter",
        "review",
        "analyze",
        "refresh_catalog",
        "hygiene",
        "undo",
        "quit",
    }
)

REVIEW_ACTIONS = frozenset(
    {
        "toggle_track",
        "toggle_all",
        "toggle_details",
        "library",
        "edit_genre",
        "save",
        "write",
        "hygiene",
        "undo",
        "quit",
    }
)


class EditSaveFailed(Message):
    """A genre edit could not be saved to the workbench."""

    def __init__(self, error: str) -> None:
        super().__init__()
        self.error = error


class SetTagAppCore(App[TuiOutcome]):
    """Metadata-first library browser and explicit analysis/write workflow.

    Holds the state, rendering, and selection actions shared by every flow.
    Textual class attributes (BINDINGS, CSS, TITLE) live on the concrete
    ``SetTagApp`` in ``app.py``, since Textual reads them from the app class
    actually instantiated.
    """

    def __init__(
        self,
        *,
        source: Path,
        analysis_loader: AnalysisLoader,
        metadata_loader: MetadataLoader | None = None,
        initial_metadata: MetadataBatch | None = None,
        persist_plan: PlanPersister | None = None,
        discard_plans: PlanDiscarder | None = None,
        journal: WriteJournal | None = None,
        review_top: int = 5,
        score_cutoff: float = 0.10,
        analysis_tasks: Sequence[AnalysisTask] = ("genre",),
    ) -> None:
        super().__init__()
        if metadata_loader is None and initial_metadata is None:
            raise ValueError("SetTagApp requires a metadata loader or initial metadata")
        self.source = source.expanduser().resolve()
        self.metadata_loader = metadata_loader
        self.analysis_loader = analysis_loader
        self.initial_metadata = initial_metadata
        self.persist_plan = persist_plan
        self.discard_plans = discard_plans
        self.journal = journal
        self.review_top = review_top
        self.score_cutoff = score_cutoff
        self.analysis_tasks = ordered_tasks(analysis_tasks)
        if not self.analysis_tasks:
            raise ValueError("SetTagApp requires at least one analysis task")
        self.session = ReviewSession(self.analysis_tasks)
        self.visible_indices: list[int] = []
        self.phase: AppPhase = "choose"
        self.library_filter: LibraryFilter = "all"
        self.genre_filter: GenreFilter = "all"
        self.busy = False
        self._analysis_cancel_requested = Event()
        self._analysis_success_count = 0
        self._analysis_partial_count = 0
        self._analysis_failure_count = 0
        self._library_cutoffs: dict[AnalysisTask, LibraryCutoffs] = {}
        self._analysis_current_path: Path | None = None
        self._analysis_navigation_changed = False
        self._pending_write: tuple[PlannedWrite, ...] = ()
        self._pending_undo: tuple[WriteRecord, ...] = ()
        self._pending_undo_batch: str | None = None
        self._pending_undo_skipped = 0
        self._written_count = 0
        self._quit_during_analysis_requested = False
        # Created on the first genre edit; see _persist.
        self._edit_saver: ThreadPoolExecutor | None = None
        self._table_layout: tuple[tuple[TrackTableColumn, int], ...] = ()
        self._inspector_state: tuple[AppPhase, int, str] | None = None
        # The last outcome shown, kept while the cursor moves and the Enter hint changes.
        self._status_message: str | None = None
        self.sub_title = "Reading existing metadata"

    # The session owns this state; these names are how widgets, flows, and tests
    # read it. Changes go through the session's methods.

    @property
    def entries(self) -> list[TrackEntry]:
        return self.session.entries

    @property
    def analysis_selected(self) -> set[int]:
        return self.session.analysis_selected

    @analysis_selected.setter
    def analysis_selected(self, value: set[int]) -> None:
        self.session.analysis_selected = value

    @property
    def review_indices(self) -> set[int]:
        return self.session.review_indices

    @property
    def write_selected(self) -> set[int]:
        return self.session.write_selected

    @property
    def _pending_analysis_indices(self) -> tuple[int, ...]:
        return self.session.pending_analysis

    @property
    def _analysis_completed_count(self) -> int:
        return self.session.analysis_completed

    @property
    def analysis_running(self) -> bool:
        return self.session.analysis_running

    def _notify_awaiting_new_result(self) -> None:
        self.notify(
            "This track is being analyzed again. Review it when the new result arrives.",
            severity="warning",
        )

    def compose(self) -> ComposeResult:
        yield Header()
        with Vertical(id="loading"):
            yield Static("Reading existing metadata", markup=False, id="loading-title")
            yield Static(str(self.source), markup=False, id="loading-path")
            yield Static("Opening file tags…", markup=False, id="loading-status")
            yield ProgressBar(total=100, show_eta=False, id="metadata-progress")
        with Vertical(id="main"):
            yield Static("", markup=False, id="context")
            yield Static("", markup=False, id="library-filters")
            with Vertical(id="analysis-activity"):
                yield Static(
                    "Preparing analysis",
                    markup=False,
                    id="analysis-activity-title",
                )
                yield Static("", markup=False, id="analysis-activity-file")
                yield ProgressBar(
                    total=1,
                    show_eta=False,
                    id="analysis-progress",
                )
            with Horizontal(id="workspace"):
                with Vertical(id="tracks-pane"):
                    yield Static("Library", markup=False, classes="section-title")
                    yield Static(
                        "No tracks match these filters. Use F or G to change the view.",
                        markup=False,
                        id="library-empty",
                    )
                    yield ResponsiveTrackTable(
                        cursor_type="row",
                        zebra_stripes=True,
                        id="tracks",
                    )
                    yield ReviewTree()
                with Vertical(id="inspector-pane"):
                    yield Static(
                        "Track details",
                        markup=False,
                        classes="section-title",
                    )
                    with VerticalScroll(id="inspector-scroll"):
                        yield Static("", markup=False, id="inspector")
            yield Static("", markup=False, id="status")
        yield Footer(compact=True)

    def on_mount(self) -> None:
        self.set_class(self.size.width < 100, "narrow")
        self._sync_table_columns()
        if self.initial_metadata is not None:
            self._show_metadata(self.initial_metadata)
        else:
            self._load_metadata()

    def on_resize(self, event: events.Resize) -> None:
        self.set_class(event.size.width < 100, "narrow")
        self.call_after_refresh(self._sync_table_columns)

    @on(ResponsiveTrackTable.Resized)
    def track_table_resized(self) -> None:
        self.call_after_refresh(self._sync_table_columns)

    def _sync_table_columns(self) -> None:
        if self.phase != "choose":
            return
        table = self.query_one("#tracks", DataTable)
        layout = _track_table_layout(
            table.size.width,
            cell_padding=table.cell_padding,
        )
        if layout == self._table_layout:
            return

        preferred_index = self._current_index()
        self._table_layout = layout
        table.clear(columns=True)
        for column, width in layout:
            table.add_column(column.label, width=width, key=column.key)
        if self.entries:
            self._rebuild_table(
                preferred_index,
                refresh_surrounding=False,
                preserve_view=True,
            )

    def check_action(
        self,
        action: str,
        parameters: tuple[object, ...],
    ) -> bool | None:
        del parameters
        if action == "cancel_analysis":
            # In review, Esc goes back to the library; the analysis is stopped from there.
            if not self.analysis_running or self.phase == "review":
                return False
            return None if self._analysis_cancel_requested.is_set() else True
        if action == "review":
            return self.phase == "choose" and not self.busy and bool(self.review_indices)
        if (
            self.analysis_running
            and self.phase == "choose"
            and action in {"toggle_track", "toggle_all", "analyze", "refresh_catalog"}
        ):
            return False
        phase_actions = CHOOSE_ACTIONS if self.phase == "choose" else REVIEW_ACTIONS
        if action in CHOOSE_ACTIONS | REVIEW_ACTIONS:
            return action in phase_actions
        return True

    @work(thread=True, exclusive=True, group="metadata", exit_on_error=False)
    def _load_metadata(self) -> None:
        assert self.metadata_loader is not None
        try:
            metadata = self.metadata_loader(self._metadata_progress_from_worker)
        except Exception as error:
            self.call_from_thread(
                self._show_fatal_error,
                f"{type(error).__name__}: {error}",
            )
            return
        self.call_from_thread(self._show_metadata, metadata)

    def _metadata_progress_from_worker(
        self,
        completed: int,
        total: int,
        path: Path,
    ) -> None:
        self.call_from_thread(
            self._update_metadata_progress,
            completed,
            total,
            path.name,
        )

    def _update_metadata_progress(
        self,
        completed: int,
        total: int,
        name: str,
    ) -> None:
        self.query_one("#loading-status", Static).update(f"{completed} of {total} · {name}")
        self.query_one("#metadata-progress", ProgressBar).update(
            total=total,
            progress=completed,
        )

    def _show_fatal_error(self, message: str) -> None:
        self.exit(TuiOutcome(2, f"SetTag could not start: {message}"))

    def _show_metadata(self, metadata: MetadataBatch) -> None:
        entries = [
            TrackEntry(
                path=track.path,
                metadata=track,
                plan=self._ready_cached_plan(track),
                plan_cached=track.cache_status == "ready",
            )
            for track in metadata.tracks
        ]
        entries.extend(
            TrackEntry(path=failure.path, metadata_error=failure) for failure in metadata.failures
        )
        self.session.load(entries)
        self._rank_library()
        self.query_one("#loading").display = False
        self.query_one("#main").display = True
        self._show_library()
        if self.review_indices:
            # ui-count: the review selection restored from the local workbench
            restored = len(self.review_indices)
            self._update_status(
                f"Restored {restored} ready-to-review track"
                f"{'s' if restored != 1 else ''} from the local workbench"
                "  ·  Press V to review"
            )

    def _ready_cached_plan(self, track: MetadataTrack) -> PlannedWrite | None:
        if track.cache_status != "ready" or track.cached_plan is None:
            return None
        return replace(
            track.cached_plan,
            selected=tuple(self._row_context.select_for_review(track.cached_plan.evidence)),
        )

    @property
    def _row_context(self) -> RowContext:
        return RowContext(
            tasks=self.analysis_tasks,
            review_top=self.review_top,
            score_cutoff=self.score_cutoff,
            library_cutoffs=self._library_cutoffs,
        )

    def _rank_library(self) -> None:
        """Re-rank labels against the library. Run when its evidence changes in bulk:
        after the scan and after each enrichment batch, not per result, so labels on
        other rows do not shift while one batch is still arriving."""
        self._library_cutoffs = self.session.library_cutoffs(self.analysis_tasks)

    def _visible_cells(self, index: int) -> tuple[str | Text, ...]:
        """Supply one row's app state to the renderer in tui.table."""
        selected = (
            index in self.analysis_selected
            if self.phase == "choose"
            else index in self.write_selected
        )
        return visible_row_cells(
            self.entries[index],
            selected=selected,
            context=self._row_context,
            layout=self._table_layout,
        )

    def _show_library(self) -> None:
        preferred_index = self._current_index()
        self.phase = "choose"
        self.query_one("#review-tree").display = False
        self.query_one("#library-filters").display = True
        self.query_one("#tracks").display = True
        self.sub_title = "Choose tracks to analyze"
        self.refresh_bindings()
        self.query_one("#tracks-pane .section-title", Static).update(
            "Library · choose tracks to analyze"
        )
        self._rebuild_table(preferred_index)
        self.call_after_refresh(self._sync_table_columns)

    def _show_review(self) -> None:
        preferred_index = self._current_index()
        self.phase = "review"
        self.query_one("#tracks").display = False
        self.query_one("#library-filters").display = False
        self.query_one("#library-empty").display = False
        self.query_one("#review-tree").display = True
        self.sub_title = "Review results"
        self.refresh_bindings()
        self.query_one("#tracks-pane .section-title", Static).update(
            "Review · current → after write"
        )
        self._rebuild_table(preferred_index)

    def _filtered_indices(self) -> list[int]:
        if self.phase == "review":
            return [
                index
                for index in sorted(self.review_indices)
                if self.entries[index].needs_write_review
                or self.entries[index].analysis_error is not None
            ]

        # ui-count: enumerate the view entries for filtering
        indices = list(range(len(self.entries)))
        if self.library_filter == "needs_analysis":
            indices = [index for index in indices if self.entries[index].needs_analysis]
        elif self.library_filter == "missing_genre":
            indices = [index for index in indices if self.entries[index].is_missing_standard_genre]
        elif self.library_filter == "current":
            indices = [index for index in indices if self.entries[index].is_current_unplanned]
        if self.genre_filter == "all":
            return indices
        if self.genre_filter == "missing_genre":
            return [index for index in indices if self.entries[index].is_missing_standard_genre]
        relations = {"match"} if self.genre_filter == "matches" else {"different", "missing"}
        return [
            index
            for index in indices
            if genre_check(self.entries[index], self._row_context).relation in relations
        ]

    def _rebuild_table(
        self,
        preferred_index: int | None = None,
        *,
        refresh_surrounding: bool = True,
        preserve_view: bool = False,
    ) -> None:
        """Redraw every row.

        ``preserve_view`` is for redraws the user did not ask for, such as a
        background analysis finishing a track. ``clear`` resets the scroll
        offset and ``move_cursor`` then scrolls the cursor back into view, so an
        unrequested rebuild otherwise yanks a scrolled library back and steals
        focus from wherever it was.
        """
        if preferred_index is None:
            preferred_index = self._current_index()
        self.visible_indices = self._filtered_indices()
        if self.phase == "review":
            tree = self.query_one(ReviewTree)
            tree.sync(
                self.entries,
                self.visible_indices,
                self.write_selected,
                self._row_context,
                preferred_index=preferred_index,
                preserve_view=preserve_view,
            )
            if not preserve_view:
                tree.focus()
            if refresh_surrounding:
                self._update_context()
                self._update_status()
                index = (
                    preferred_index
                    if preferred_index in self.visible_indices
                    else next(iter(self.visible_indices), None)
                )
                if index is not None and not preserve_view:
                    self._update_inspector(index)
                elif index is None:
                    self._inspector_state = None
                    self.query_one("#inspector", Static).update("Nothing to change.")
            return
        table = self.query_one("#tracks", DataTable)
        scroll_y = table.scroll_y
        self.query_one("#library-empty").display = not self.visible_indices
        table.clear()
        for index in self.visible_indices:
            table.add_row(*self._visible_cells(index), key=str(index))

        if refresh_surrounding:
            self._update_context()
            self._update_status()
        if not self.visible_indices:
            if refresh_surrounding:
                self._inspector_state = None
                self.query_one("#inspector", Static).update("No tracks match this view.")
            return

        if preferred_index is None:
            cursor_row = 0
        else:
            try:
                cursor_row = self.visible_indices.index(preferred_index)
            except ValueError:
                cursor_row = 0
        if not preserve_view:
            table.focus()
        table.move_cursor(row=cursor_row, scroll=not preserve_view)
        if preserve_view:
            table.scroll_to(y=scroll_y, animate=False)
        if refresh_surrounding:
            self._update_inspector(self.visible_indices[cursor_row])

    def _update_context(self) -> None:
        if self.phase == "choose":
            filters = Text(
                f"F Library: {FILTER_LABELS[self.library_filter]}"
                f"  ·  G Genre: {GENRE_FILTER_LABELS[self.genre_filter]}  ·  "
            )
            filters.append("✓ match", style=GENRE_MATCH_STYLE)
            filters.append("  ·  ")
            filters.append("Review", style=GENRE_REVIEW_STYLE)
            self.query_one("#library-filters", Static).update(filters)
        task_text = ", ".join(TASK_LABELS[task] for task in self.analysis_tasks)
        if self.phase == "choose":
            # ui-count: rows in the library view, not a property of any batch
            needs = sum(entry.needs_analysis for entry in self.entries)
            # ui-count: tracks whose tags could not be read into this view
            errors = sum(entry.metadata_error is not None for entry in self.entries)
            # ui-count: rows left unselected because their audio keeps failing
            failing = sum(entry.audio_keeps_failing for entry in self.entries)
            failing_text = f"  ·  {failing} keep failing" if failing else ""
            # ui-count: the review selection built up in this session
            ready = len(self.review_indices)
            ready_text = f"  ·  {ready} ready to review" if ready else ""
            text = (
                # ui-count: every row this view has loaded
                f"{len(self.entries)} tracks"
                f"  ·  {needs} need analysis"
                f"{failing_text}"
                f"{ready_text}"
                f"  ·  {errors} metadata error{'s' if errors != 1 else ''}"
            )
        else:
            # ui-count: analysis failures in this session's review set
            failures = sum(
                self.entries[index].analysis_error is not None for index in self.review_indices
            )
            plans = [self.entries[index].plan for index in self.visible_indices]
            # ui-count: review entries with a usable result in this session
            ready = sum(plan is not None for plan in plans)
            # ui-count: partial results in the currently accumulated review set
            partial = sum(
                plan is not None and plan.enrichment_status != "current" for plan in plans
            )
            text = f"{ready} ready to review"
            if partial:
                text += f"  ·  {partial} partial"
            if failures:
                text += f"  ·  {failures} failed"

        self.query_one("#context", Static).update(
            f"{text}\nTasks: {task_text}  ·  {display_path(self.source)}"
            if self.phase == "choose"
            else text
        )

    @on(DataTable.RowHighlighted, "#tracks")
    def row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        value = event.row_key.value
        if self.phase == "choose" and value is not None:
            self._update_inspector(int(value))
            if not self.analysis_running:
                # The status line names what Enter does for this track.
                self._update_status(self._status_message)

    @on(Tree.NodeHighlighted, "#review-tree")
    def review_node_highlighted(self, event: Tree.NodeHighlighted[NodeKey]) -> None:
        if self.phase == "review" and event.node.data is not None:
            self._update_inspector(event.node.data[0])

    @on(Tree.NodeSelected, "#review-tree")
    def review_node_selected(self, event: Tree.NodeSelected[NodeKey]) -> None:
        if self.phase != "review" or event.node.data is None:
            return
        if event.node.children:
            event.node.toggle()
        else:
            self._open_details()

    def _open_details(self) -> None:
        if not self.has_class("details-open"):
            self.action_toggle_details()

    def _current_index(self) -> int | None:
        if self.phase == "review":
            return self.query_one(ReviewTree).current_index
        table = self.query_one("#tracks", DataTable)
        row = table.cursor_row
        # ui-count: rows currently visible under the active filter
        if 0 <= row < len(self.visible_indices):
            return self.visible_indices[row]
        return None

    def _update_inspector(self, index: int) -> None:
        entry = self.entries[index]
        if self.phase == "choose":
            lines = metadata_inspector(entry, context=self._row_context)
        else:
            lines = review_inspector(
                entry, index, checked=index in self.write_selected, context=self._row_context
            )
        try:
            inspector = self.query_one("#inspector", Static)
            inspector_scroll = self.query_one("#inspector-scroll", VerticalScroll)
        except NoMatches:
            # A queued row-highlight can arrive while the app screen is unmounting.
            return
        text = "\n".join(lines)
        state = (self.phase, index, text)
        if state == self._inspector_state:
            return
        self._inspector_state = state
        inspector.update(_inspector_text(lines) if self.phase == "choose" else text)
        inspector_scroll.scroll_home(animate=False)

    def _refresh_row(self, index: int, *, update_inspector: bool = True) -> None:
        if index not in self.visible_indices:
            return
        if self.phase == "review":
            if (
                not self.entries[index].needs_write_review
                and self.entries[index].analysis_error is None
            ):
                self._rebuild_table()
                return
            self.query_one(ReviewTree).update_track(
                index,
                self.entries[index],
                index in self.write_selected,
                self._row_context,
            )
            if update_inspector:
                self._update_inspector(index)
            self._update_status()
            return
        row = self.visible_indices.index(index)
        table = self.query_one("#tracks", DataTable)
        for column, value in enumerate(self._visible_cells(index)):
            table.update_cell_at(
                Coordinate(row, column),
                value,
            )
        if update_inspector:
            self._update_inspector(index)
        self._update_status()

    def _update_status(self, message: str | None = None) -> None:
        self._status_message = message
        if self.busy:
            if message is not None:
                self.query_one("#status", Static).update(message)
            return

        if self.analysis_running:
            if self._analysis_cancel_requested.is_set():
                progress = "Stopping after the current track"
            else:
                progress = (
                    "Analyzing in background"
                    f"  ·  {self._analysis_completed_count} of "
                    # ui-count: background tracks queued for this analysis run
                    f"{len(self._pending_analysis_indices)} complete"
                )

            if self.phase == "choose":
                review_hint = (
                    # ui-count: the review selection built up in this session
                    f"  ·  V review {len(self.review_indices)} ready" if self.review_indices else ""
                )
                base = (
                    f"{progress}{review_hint}  ·  I details  ·  F filter  ·  Esc stop after current"
                )
            else:
                # ui-count: rows checked for writing in the current view
                selected = len(self.write_selected)
                base = (
                    f"{progress}"
                    f"  ·  {selected} completed track"
                    f"{'s' if selected != 1 else ''} ready to write"
                    "  ·  W review completed writes"
                    "  ·  Esc back to library"
                )
            self.query_one("#status", Static).update(f"{message}  ·  {base}" if message else base)
            return

        if self.phase == "choose":
            # ui-count: how much of the current filtered view is selected
            selected = sum(index in self.analysis_selected for index in self.visible_indices)
            review_hint = (
                # ui-count: the review selection built up in this session
                f"  ·  V review {len(self.review_indices)} ready" if self.review_indices else ""
            )
            index = self._current_index()
            step = self.entries[index].next_step if index is not None else None
            enter_hint = f"Enter {NEXT_STEP_LABELS[step]}  ·  " if step is not None else ""
            base = (
                f"{enter_hint}R analyze selected  ·  {selected} selected in this view{review_hint}"
            )
        else:
            # ui-count: rows checked for writing in the current view
            selected = len(self.write_selected)
            # ui-count: staged edits among the currently checked rows, before any preflight
            genre_edits = sum(
                self.entries[index].has_standard_genre_change for index in self.write_selected
            )
            base = (
                f"W review write  ·  {selected} will be written"
                f"  ·  {genre_edits} standard genre edits"
                "  ·  Space toggles track"
                "  ·  Esc back to library"
            )
        self.query_one("#status", Static).update(f"{message}  ·  {base}" if message else base)

    def action_toggle_track(self) -> None:
        if self.busy:
            return
        if self.phase == "choose" and self.analysis_running:
            return
        index = self._current_index()
        if index is None:
            return
        if self.phase == "choose":
            entry = self.entries[index]
            if not entry.can_analyze:
                self.notify(
                    "This track's metadata could not be read safely.",
                    severity="warning",
                )
                return
            self.session.toggle_analysis(index)
            self._refresh_row(index)
            return

        failure = self.entries[index].analysis_error
        outcome = self.session.toggle_write(index)
        if outcome is WriteToggle.DISMISSED:
            assert failure is not None
            self._failure_dismissed(index, failure)
        elif outcome is WriteToggle.AWAITING_RESULT:
            self._notify_awaiting_new_result()
        elif outcome is WriteToggle.TOGGLED:
            self._refresh_row(index)

    def _failure_dismissed(self, index: int, failure: AnalysisFailure) -> None:
        entry = self.entries[index]
        self.notify(
            f"Dismissed {entry.path.name}: {failure.description}. "
            "It stays in the library with this error; press B to see it.",
            title="Failed track dismissed",
            timeout=10,
        )
        if self.review_indices:
            self._rebuild_table(preserve_view=True)
        else:
            self._show_library()

    def action_toggle_all(self) -> None:
        if self.busy:
            return
        if self.phase == "choose" and self.analysis_running:
            return
        if self.phase == "choose":
            self.session.toggle_all_analysis(self.visible_indices)
        else:
            self.session.toggle_all_write(self.visible_indices)
        self._rebuild_table(preserve_view=True)

    def action_toggle_details(self) -> None:
        visible = not self.has_class("details-open")
        self.set_class(visible, "details-open")
        track_view = (
            self.query_one(ReviewTree)
            if self.phase == "review"
            else self.query_one("#tracks", DataTable)
        )
        index = self._current_index()
        if visible and index is not None:
            self._update_inspector(index)
        track_view.focus()
        self.call_after_refresh(self._sync_table_columns)

    def action_cycle_filter(self) -> None:
        if self.busy:
            return
        if self.phase != "choose":
            self.notify("Filters apply to the library view. Press B first.")
            return
        position = FILTER_ORDER.index(self.library_filter)
        # ui-count: the fixed set of library filter options this view cycles through
        self.library_filter = FILTER_ORDER[(position + 1) % len(FILTER_ORDER)]
        self._rebuild_table()

    def action_cycle_genre_filter(self) -> None:
        if self.busy or self.phase != "choose":
            return
        position = GENRE_FILTER_ORDER.index(self.genre_filter)
        # ui-count: cycle the fixed genre filter options
        self.genre_filter = GENRE_FILTER_ORDER[(position + 1) % len(GENRE_FILTER_ORDER)]
        self._rebuild_table()

    def action_review(self) -> None:
        if self.busy or self.phase != "choose":
            return
        if not self.review_indices:
            self.notify("There are no results ready to review.")
            return
        if self.analysis_running:
            self._analysis_navigation_changed = True
        self._show_review()

    def action_library(self) -> None:
        if self.busy:
            return
        if self.phase == "choose":
            return
        if self.analysis_running:
            self._analysis_navigation_changed = True
        self.session.return_to_library()
        self._show_library()

    def action_edit_genre(self) -> None:
        if self.busy:
            return
        index = self._current_review_index()
        if index is None:
            return
        if self.session.awaiting_new_result(index):
            self._notify_awaiting_new_result()
            return
        item = self.entries[index].plan
        assert item is not None
        self.push_screen(
            GenreEditScreen(item),
            lambda result: self._genre_edited(index, result),
        )

    def _current_review_index(self) -> int | None:
        if self.phase != "review":
            self.notify("Analyze a track before editing its genre suggestion.")
            return None
        index = self._current_index()
        if index is None or self.entries[index].plan is None:
            self.notify("This track has no analysis result.", severity="warning")
            return None
        return index

    def _genre_edited(self, index: int, result: str | None) -> None:
        if result is None:
            return
        genres = tuple(value.strip() for value in result.split(",") if value.strip())
        if self.session.stage_genre(index, genres) is None:
            return
        self._persist(index)
        self._refresh_row(index)
        staged = ", ".join(genres) or "None"
        self._update_status(f"Staged standard file genre: {staged}")

    def _persist(self, index: int) -> None:
        """Save one entry's plan after a user edit, without blocking the UI.

        The analysis worker holds the workbench while it saves a result, and SQLite
        then waits up to its timeout, so saving on the event loop could freeze the app
        for seconds. Edits go to a single background thread instead, which also keeps
        two quick edits of one track from landing out of order.
        """
        item = self.entries[index].plan
        if item is None or self.persist_plan is None:
            return
        if self._edit_saver is None:
            self._edit_saver = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="settag-edit-save"
            )
        self._edit_saver.submit(self._save_edit, item)

    def _flush_edit_saves(self) -> None:
        """Wait for queued background genre-edit saves before mutating the workbench."""
        saver = self._edit_saver
        if saver is None:
            return
        with suppress(RuntimeError):
            saver.submit(lambda: None).result()

    def _shutdown_edit_saver(self) -> None:
        saver = self._edit_saver
        if saver is not None:
            self._edit_saver = None
            saver.shutdown(wait=True)

    def on_unmount(self) -> None:
        self._shutdown_edit_saver()

    def _save_edit(self, item: PlannedWrite) -> None:
        error = self._persist_item(item)
        if error is not None:
            # post_message rather than call_from_thread: it never waits on the event loop,
            # so a save finishing while the app shuts down cannot hang either side.
            self.post_message(EditSaveFailed(error))

    @on(EditSaveFailed)
    def _edit_save_failed(self, message: EditSaveFailed) -> None:
        self._report_persist_failure(message.error)

    def _persist_item(self, item: PlannedWrite) -> str | None:
        """Save one plan to the workbench; safe on any thread. Returns the failure, if any."""
        if self.persist_plan is None:
            return None
        try:
            self.persist_plan(item)
        except Exception as error:
            return f"{type(error).__name__}: {error}"
        return None

    def _report_persist_failure(self, error: str) -> None:
        self.notify(
            "The result is still available in this session, but could not "
            f"be saved to the local workbench: {error}",
            severity="warning",
            timeout=8,
        )

    def action_hygiene(self) -> None:
        if self.busy:
            return
        if self.analysis_running:
            self.notify(
                "Stop analysis before switching to metadata hygiene.",
                severity="warning",
            )
            return
        self.exit(TuiOutcome(0, "Opening metadata hygiene.", next_action="hygiene"))


def _inspector_text(lines: list[str]) -> Text:
    """The library panel with its summary leading: track name bold, the evidence dimmed."""
    styled: list[Text] = []
    dim = False
    for number, line in enumerate(lines):
        dim = dim or line == MORE_DETAIL
        styled.append(Text(line, style="bold" if number == 0 else "dim" if dim else ""))
    return Text("\n").join(styled)
