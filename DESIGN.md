# settag design

## Product boundary

```text
audio files → metadata scan → choose → analysis → staged plan → verified write
             │           │                                      ↑
             │           └→ hygiene review → cleanup plan ──────┘
             └────────────── Textual UI ─────────────────────────┤
                                  │      ↕
                                  │ local SQLite workbench
                                  plain CLI / JSONL ─────────────┘
```

SetTag is independent from SetPath. SetPath may consume the resulting metadata
but should not install, invoke, bundle, or write through SetTag.

## One workflow, two presentations

`src/settag/workflow.py` owns the reusable application operations:

- inspect existing standard and SetTag metadata without loading the model
- classify metadata as never analyzed, up to date, needing reanalysis, or incomplete
- prepare a track and its evidence
- build a batch while isolating analysis errors
- preflight saved or in-memory plans
- apply and verify prepared writes, journaling each completed one
- preflight and apply an undo of a previous write
- persist compact plans

`src/settag/hygiene.py` owns the independent, model-free cleanup operations:

- inspect supported comment-like and generated text fields
- attach header-only audio quality notes from `quality.py`
- turn deterministic rules into individually reviewable findings
- preflight selected field-level cleanup plans
- apply, verify, and journal cleanup writes

The Textual app and plain CLI are presentation and input adapters over those
operations. Metadata policy does not live in either UI.

Undo is deliberately built the same way: `preflight_undo` and `apply_undo`
mirror `preflight_plan` and `apply_prepared`, and both the `U` key in the app
and `settag undo` are adapters over them. Neither UI decides what an undo
restores, and the human-readable change lines come from one place
(`WriteRecord.readable_changes`, reusing `plans.friendly_change`) so the two
never drift.

### Where the presentations live

```text
settag/cli/     args      the accepted command grammar
                commands  dispatch and the work each command performs
                render    everything printed, prompted, or logged

settag/tui/     app       the concrete App: bindings and stylesheet, composed
                          from the core and the three flows below
                core      phases, widgets, selection actions, plan persistence
                session   Textual-free selection/review/write state and its rules
                inspector Textual-free details-panel text for one track
                analysis_flow   R/Esc: the analysis worker and progress
                write_flow      S/W: preflight, confirm, apply, verify, complete
                undo_flow       U: journal list, preflight, restore, complete
                hygiene   independent metadata-hygiene review
                screens   modal dialogs
                table     library column layout and row rendering
                review    stable review tree and read-only change/evidence nodes
                entries   the per-track state a row displays
                style     the stylesheet
```

Both are packages named for the modules they replaced, so `settag.cli:main`
and existing imports resolve unchanged.

Each flow is a subclass of `SetTagAppCore`, and `SetTagApp` inherits all
three. That is deliberate over mixins or controller objects: the flows read
and write the core's state as `self`, Textual's `@work` and `call_from_thread`
need `self` to be the app, and the type checker sees every attribute through
the subclass relationship. The core never calls into a flow; anything that
coordinates several flows, such as quitting or recovering from a worker error,
lives on `SetTagApp`, which sees them all.

The state the flows share is not theirs to reset by hand. `ReviewSession` owns
the track list, the analysis selection, the review set, the write selection,
and the running analysis queue, and every change goes through one of its
methods (`accept_result`, `accept_written`, `accept_reverted`, the toggles,
`dismiss_failure`, `stage_genre`). Rules such as "a track still being
re-enriched cannot be edited or written" are enforced there once and tested
without Textual. `busy` and the pending write and undo payloads stay on the
app: they coordinate background workers rather than describe the library.

Persistence of a completed analysis runs on the analysis worker thread; the
main thread only receives the staged plan and any storage error. Genre edits
are saved on one background thread, in order. Either way, a slow or locked
workbench cannot hold the event loop.

The rule that keeps the two honest: **no count or human-readable phrase
derived from `PlannedWrite`, `PreparedWrite`, `WriteRecord`, or
`MetadataTrack` belongs in `cli/` or `tui/`.** UI modules choose layout; the
domain layer decides what the numbers and words are. `WriteSummary` exists
because that rule was broken twice — the CLI counted genre evidence while the
app counted every task, so one batch reported two different totals in the
confirm dialog, `settag apply`, and `settag preview`.

`tests/test_architecture.py` enforces the count half of the rule: a `sum()`,
`len()`, or `Counter()` in `cli/` or `tui/` fails the suite unless it carries a
`# ui-count: <reason>` marker declaring that it aggregates the UI's own state
(rows in the current view, the current selection, terminal widths) rather than
domain objects. Aggregates over a batch or a track belong in
`summarize_writes`, `summarize_planned`, or a property on the domain object —
`PlannedWrite.evidence_score_count` is there for exactly that reason.

The phrasing half stays a convention: `plans.friendly_change` and
`WriteRecord.readable_changes` are the only places change text is produced,
but nothing mechanical stops a UI from writing its own wording.

When the first argument is a file or directory, it is normalized to
`run PATH`.

- If stdin and stdout are TTYs, `run` opens `SetTagApp`.
- If either is not a TTY, `run` is a plain dry run.
- `run --no-tui` explicitly selects the plain dry run.
- Named `analyze`, `inspect`, `preview`, and `apply` commands are always plain.
- `hygiene PATH` opens its independent Textual review in a TTY; `--no-tui`
  prints the same findings without writing.

There is no second interactive menu or per-track prompt workflow. Textual is
the single interactive product.

## Metadata hygiene workflow

Hygiene opens a tool chooser for metadata cleanup, duplicate detection, or both.
`T` returns to the chooser. `--scan metadata|duplicates|all` starts a chosen scan
directly; noninteractive runs default to metadata. Metadata scans do not hash
audio, and duplicate scans do not inspect cleanup tags. Duplicate groups are
read-only findings and never enter tag cleanup plans.

Metadata scans also attach header-only audio quality notes to each track
(`src/settag/quality.py`): low bitrate, low sample rate or bit depth, and contents
that do not match the extension. They reuse the Mutagen object the tags were read
from, so they cost no extra file open, and like duplicate groups they are review-only
rows that never enter a cleanup plan. When the extension does not match, only that
mismatch is reported, since the misread header's rates are meaningless.

Hygiene is a sibling workflow, not an analysis phase. It never constructs or
loads a model:

```text
scan tags → detect → select field-level findings → preflight → confirm → clean
```

Findings are deterministic suggestions: a web address in a comment-like field,
a generated encoder marker, an empty text value, or an exact duplicate. The
review tree groups fixes under expanded track branches. Track labels show
checked/total counts; child labels show the native field's user-facing label,
proposed operation, and reason. Details show exact before/after values and the
current inclusion state. Space toggles a fix or all fixes for a track; collapsing
a branch preserves its selections, and bulk selection preserves navigation.
Every finding is independently checked. A normal comment
with no matching rule is absent from review and cannot be changed by the plan.

`H` switches from the analysis app into hygiene after background analysis has
stopped. `settag hygiene PATH` opens hygiene directly without starting the
analyzer. Hygiene preflights the file size, mtime, native adapter, and exact
current values, then repeats preflight after confirmation. Its changes join the
same temporary-copy transaction, candidate verification, atomic replacement,
and write journal used by other metadata writes.

## Interactive state model

The app has two explicit phases:

1. **Choose:** read existing metadata, filter the library, and choose which
   tracks to analyze. No analyzer is constructed in this phase.
2. **Review:** inspect new ranked evidence, choose which staged changes to
   write, and optionally stage a conventional genre.

The choose phase classifies each track's audio metadata (`not_analyzed`,
`current`, `stale`, `invalid`, or `sample`) and presents one combined `Status`
in plain words. Tracks needing analysis are not preselected: nothing is, so work
runs only on tracks the user chose and a stray `R` cannot analyze a whole
library. The library can be filtered to all tracks, tracks needing analysis,
tracks missing a conventional genre, or up-to-date tracks. Analysis consumes the
intersection of the current filtered view and its selected tracks; hidden
selections are never silently included.

Analysis is a serial background job layered over both phases. Its input batch
is frozen at start. Each completed track is staged, persisted to the workbench,
and exposed to review before the next track begins. The user can navigate the
library, inspect details, enter review with `V`, edit or save completed plans,
and write the completed snapshot while later tracks continue analyzing. An
in-flight track has no plan and cannot enter a write. Track-level concurrency
is deliberately avoided so background operation does not multiply model load.

The table has one state column, `Status`, in plain words: `Not analyzed`,
`Ready to review`, `Up to date`, `Out of date · <tasks>`, `Needs analysis`,
`Incomplete`, `Failed`, `Keeps failing`, `Too short`, or `Unreadable`. The
details panel's summary uses the same words, so the two never disagree.
Freshness describes model/configuration validity, not agreement with the
conventional genre. The adjacent `Your genre` and `Suggested` columns show the
stored tag beside a genre-only suggestion, blank when there is none. Matches carry a muted checkmark; different or missing genres with
usable suggestions use amber, meaning review rather than error. The inspector
retains exact comparisons, including multiple tags that contain a match.
Stale/incomplete results cannot claim agreement. Genre relation is structured
state shared by the colors and filters, not parsed from display wording.
`G` cycles All, Needs review, Missing genre, and Matches independently of `F`.
Both filters intersect and remain visible above the table. Hidden selections
are preserved and cannot enter analysis through the current filtered view.
A staged target is displayed only in Review/details until it is written.
Genre comparison takes priority over dates and write-plan summaries at narrow widths.

The review phase has three distinct layers of state:

1. immutable ranked model evidence;
2. track inclusion in the pending write batch;
3. an optional staged standard-genre target for each track.

Changed tracks are checked for writing by default; `Space` checks or unchecks
the highlighted track. After a new analysis, a fresh verified Beatport match
stages its supplied genre label(s) by default (preserving an existing genre
first when Beatport also supplies it), while audio-model suggestions only fill
an empty conventional genre and never replace a non-empty genre automatically.
Manual genre choices are always preserved, and every staged edit still requires
explicit `W` + confirmation. No candidate above the review cutoff means no
audio-model default. `E` opens one genre screen where the user can enter or
clear a value, or explicitly use the suggestion. Audio-model suggestions strip
only the Discogs parent prefix (for example `Electronic---Progressive House →
Progressive House`), preserving the model's detailed genre; every edit is shown
as `before → after`.

Completed interactive analysis is persisted before review in a local SQLite
workbench. On startup, the library remains the default view: a matching plan
skips inference and appears as `Ready to review`, with `V` available to open
saved results in review. A mismatched plan appears as `Needs analysis`.
Returning to the library does not preselect ready plans, though the user may
select one for deliberate reanalysis.

The Library table stays primary at full terminal width for comparing tracks.
Review shows tracks with pending changes, plus analysis failures that need
attention. Unchanged genre rows and tracks with nothing to save are omitted.
Enrichment status/check dates are durable local metadata and never create new
file-tag changes. Plans changing only analysis timestamps, task provenance, or
writer version are omitted and excluded from interactive write/save selection.
Those remaining file fields accompany reviewed evidence or conventional genre
changes. Explicit legacy CLI plans retain their complete write semantics.
Genre edits show current → after write; excluded edits are labeled "If included"
and remain available to reselect. Unstaged suggestions never appear as the end
state. A collapsed Details branch summarizes evidence updates and
contains recommendations, catalog sources, ranked scores, and exact write
changes. Notices are flagged on Details and shown when expanded; analysis
failures stay visible at track level. Only track rows carry
write checkboxes; Space on a child toggles its owning track. Stored analysis
remains one coherent write, and candidate scores are never independent write
choices. Nodes retain identity, expansion, cursor, and scroll when results arrive.

The inspector is secondary, hidden by default, and toggled with `I`. Review
details lead with inclusion and planned changes, followed by candidate evidence
and file identity. Raw scores are ranking evidence, not calibrated confidence.
In the library, `Enter` opens the highlighted track in review if its result is
ready, or prompts to analyze just that track (`ConfirmAnalyzeScreen`); in
review, `Enter` expands/collapses a branch or opens change details. Only `R`
starts batch analysis and `W` opens write review. Confirmation dialogs still
accept `Enter`. The footer reflects the active bindings for the current phase:

```text
Choose: Space toggle · A all/none · I details · F library filter · G genre filter · V review (when ready) · R analyze · C refresh Beatport · U undo · H hygiene · Q quit
Analyzing in Library: I details · F library filter · G genre filter · V review completed · Esc stop after current
Analyzing in Review: Space toggle · A all/none · I details · E genre · S save · W write completed · B/Esc back to library
Review: Space toggle · A all/none · I details · E genre · S save · W write · B/Esc back to library · U undo · H hygiene · Q quit
```

SetTag follows SetPath's Booth Compass palette so both DJ tools read as one
family: green-tinted Booth Black and deck surfaces, cool equipment-like text,
and Ember Signal only for focus, action, and meaningful state. A selected
track is always marked with `✓`; color is supporting information, never the
only selection cue.

`W` performs preflight and opens one confirmation screen with `Write` focused
by default. The screen previews up to three filenames and states, for each,
whether SetTag evidence changes and whether the standard genre is unchanged or
staged as `before → after`; larger batches show the remaining track count and
one batch total. Narrow or short terminals preview one track so the reassurance
and actions remain visible. `Enter` confirms and `Esc` returns to review.
SetTag performs preflight again, then writes and verifies. Analysis errors
disable batch writing until each failed track is re-enriched or dismissed with
`Space`; a dismissed track leaves review but keeps its error in the library. When analysis is still running, preflight snapshots only
completed, checked plans; later results cannot enter an already-confirmed
write. A successful write does not exit the app: written tracks become current
library entries, while any unwritten tracks remain in review.

## Local workbench

The workbench and embedded tags have different ownership:

- SQLite holds SetTag's pending working plans and durable enrichment history.
- Audio tags are the portable published result consumed by other tools.
- JSONL plans are explicit export/apply artifacts.

The default SQLite path follows the platform application-data convention:

- macOS: `~/Library/Application Support/settag/state.sqlite3`
- Linux: `${XDG_DATA_HOME:-~/.local/share}/settag/state.sqlite3`
- Windows: `%LOCALAPPDATA%\settag\state.sqlite3`

`SETTAG_STATE_DB` changes the default and `run --state-db PATH` overrides one
invocation. Plain `run`/`enrich` and metadata inspection also use local enrichment
history; explicit plan preview/apply retains its file-based contract.

Working records reuse the validated `settag.plan/v6` representation. An upsert is
committed after every successful track analysis and after each staged standard
genre edit. A verified write deletes its corresponding entry. Persistence
failure leaves the in-memory review intact; cleanup failure after a verified
audio write is reported without reclassifying the audio write as failed.

Database schema 3 adds `enrichment_history`, keyed by audio SHA-256 and catalog
lookup identity, independently of `workbench_plans`. It retains the status,
observation time, and corresponding catalog evidence even if a plan is never
saved or is deleted after a write. `enrichment_files` caches audio digests against
path, size, and mtime; renames and changed files are hashed again. An unchanged
file's metadata scan reuses its digest. Lookup identity edits cannot reuse an
old match or miss. Checks do not expire; a refresh (`C` in the library) replaces
one, and a refresh that fails keeps it.

Scans import valid legacy `SETTAG_ENRICHMENT` tags whose lookup identity matches
the file. Existing local observations always take precedence over the legacy
tag. Restored legacy working plans move their status into the separate snapshot
and preserve the file's actual legacy tag value. New writes preserve that tag
exactly, including its absence. Freshness and recommendations use explicit
read-only evidence views; tag writes and source-metadata fingerprints use only
the actual file-tag bundle.

On metadata load, cached plans are validated against source size and mtime,
model identifier, evidence-configuration hash, and the currently observed
standard genre. Review-only changes to the score cutoff or displayed-result
limit reuse the existing evidence; changing how much audio the genre model
reads does not, because that changes the evidence itself. A true evidence
mismatch retains the old evidence for inspection but requires reanalysis. Current embedded SetTag
metadata is authoritative and causes an obsolete local entry to be removed.

A cached plan whose path no longer exists is not discarded on sight. The plan
carries the audio digest, so `WorkbenchStore.load` first looks for the file
among the paths being loaded: only candidates sharing the missing file's size,
directory, or name are hashed, which keeps the search near the hole the move
left rather than across the library. A plan moves when exactly one candidate
matches it and it matches exactly one candidate. Anything ambiguous is left to
be reported as missing, because attaching an analysis to the wrong track is far
worse than asking for a rescan. Size alone is never enough, because a rename
usually arrives together with the tag write that changed the length.

A row the running build cannot decode at all — a superseded plan schema after
an upgrade, or a corrupt record — is deleted and treated as a cache miss, so
the track simply needs reanalysis. Only the audio tags are irreplaceable, and
refusing to read the workbench instead refused to start the app, leaving no
recovery but deleting the database by hand. Bumping the plan schema therefore
needs no workbench migration.

## Write journal

The journal is durable history, not cache, so it is a separate database
(`journal.sqlite3`, `SETTAG_JOURNAL_DB`, `--journal-db PATH`) beside the
workbench. Clearing the workbench to recover from a problem must not destroy
the ability to undo a write.

One apply operation is one batch. Each entry stores the complete SetTag-owned
bundle, conventional genre, and any explicitly cleaned hygiene fields exactly
as they were before that file was written, plus the size and mtime immediately
after. The before-state is
captured during preflight and is trustworthy at write time because
`apply_prepared` rechecks the audio digest and `apply_metadata_tags` rechecks
the plan before saving.

An entry is recorded only after a file is written and verified, so the journal
never claims a change that did not land. Recording is failure-absorbing: a
journal that cannot be written is surfaced as a warning beside an otherwise
successful write, never as a failed write.

Undo restores by rewriting the recorded before-state through the same verified
`apply_metadata_tags` path a normal write uses. Files whose size or mtime no
longer match what was recorded are skipped with a reason rather than restored,
using the same staleness signal the workbench cache uses; `--force` overrides.
This restores tag values, not bytes: mutagen rewrites the tag block on save, so
a reverted file does not regain its pre-write SHA-256.

## Safety invariants

1. Analysis and the default plain mode never write.
2. Opening the interactive app reads metadata only and does not load the model.
3. Only visible tracks explicitly selected in the current library filter are
   sent to the analyzer.
4. Interactive writes require `W` plus a batch confirmation.
5. Plain writes require a reviewed plan through confirmed `apply` or
   `apply --yes`; `analyze` never writes.
6. `apply --yes` bypasses only confirmation, never validation.
7. Only formats with an approved native metadata adapter are writable.
8. Ranked evidence is immutable in review and always written to SetTag-owned
   fields.
9. A conventional genre changes only through a separate staged target.
10. New TUI analysis may stage an audio-model standard-genre suggestion only
    when the conventional genre is empty; a fresh, verified Beatport match may
    stage its catalog genre(s) over an existing tag while keeping manual
    choices untouched. In every case the user can edit or clear the staged
    value before confirming a write.
11. Predictions below the review cutoff are never suggested merely to force a
    result, but may remain in the bounded evidence bundle for consumers.
12. Artwork, titles, artists, and metadata owned by other tools are preserved.
    Comments and other hygiene fields change only when their individual cleanup
    suggestions are checked and confirmed in the separate hygiene workflow.
13. Every completed write is reopened and verified against all planned SetTag,
    conventional genre, and hygiene values.
14. Every completed interactive analysis is persisted for restart recovery.
15. Every input produces an analysis or error record when an output stream is
    requested.

## Pipeline

```text
scan → read tags → choose tracks → load model → infer → select → plan
                                                               ↓
                                    verify ← write ← confirm ← preflight
```

The Textual workflow starts one lightweight spawned analyzer process before
entering the terminal UI, then constructs the model there only on the first
analysis action and reuses it for later batches. Starting before Textual takes
over the terminal avoids platform-specific file-descriptor and thread hazards.
The Textual thread worker waits only on IPC so native inference cannot block
terminal rendering or input. The plain workflow constructs the model
immediately in its own process.
When MAEST and EffNet tasks are selected together, one 16 kHz decode feeds both
stacks; mood/theme, instrument, and mood-aggressive share a single EffNet
embedding pass. Every
required model artifact is verified against its pinned SHA-256 before the
analyzer is constructed.

MAEST embeds one 30-second patch at a time and its graph is fixed at batch one,
so its cost is strictly linear in patch count and it is the run: 15.5 s against
EffNet's 1.2 s on a 482-second track. Nothing else moves that number — thread
counts are already saturated and concurrent workers return under 1.2x — so the
`genre_sample` setting chooses how many patches MAEST reads: `full`, `middle` (4 from
the centre, the default) or `spaced` (6 across the track). It narrows the audio
handed to MAEST only. EffNet always reads the whole track, because it is cheap
and its taxonomies want whole-track averaging for the same reason the evidence
limit covers them completely. Because sampling changes which audio produced the
evidence, it lives in the evidence configuration and its digest, not in the
review policy beside the score cutoff.
Interactive cancellation is cooperative between tracks: the in-flight native
inference finishes, completed results remain reviewable, and unprocessed tracks
remain selected. Failures are isolated during analysis. A run returns non-zero
if any input fails. The app and plain `run` both analyse in one spawned worker
process. Each track has a time budget of 120 s plus 1 s per second of audio,
about 25x the slowest measured run; past it, or if the worker dies, the track is
recorded as failed and the next track starts a fresh worker. The raw `analyze`
export still runs in-process, since it reads the analyzer's embedding and
backend version directly.

Audio failures persist in the local metadata database, keyed by path, size,
mtime, and a setup digest of the SetTag version, model ids, and evidence
configuration, so any of those changing earns a fresh try. Each attempt is
recorded before it runs and settled after, which attributes an analyzer crash,
including one that takes SetTag down, to the file being read. Only failures that
belong to the file count: an error reported for it, or the analyzer dying while
reading it. Run-wide errors (a missing model, a worker that will not start, a
worker stopped by quitting) restore the previous record. After two consecutive
failures the library marks the track **Keeps failing**, but it stays selectable;
selecting it is the request to retry. Unattended runs
skip its audio analysis unless `--retry-failed` is given. Bookkeeping is
failure-absorbing and never fails the track it describes.

Preflight verifies for every included track:

- the source exists and its audio digest matches; a v4 plan predates the
  digest and falls back to the whole-file SHA-256 it was written with
- the observed conventional genre still matches
- the parsed metadata adapter still matches
- reconstructed SetTag-owned changes match the plan
- any staged conventional genre change matches the plan

Preflight is all-or-nothing. Native files cannot form one transaction across a
directory, so a failure after writes begin stops immediately and reports the
number already completed.

## Metadata adapters

| Adapter | Files | SetTag evidence | Standard genre | Hygiene fields |
|---|---|---|---|---|
| `id3` | MP3, AIFF, WAV | `TXXX:SETTAG_*` | `TCON` | `COMM`, `WXXX`, selected `TXXX`, `TSSE` |
| `vorbis-comments` | FLAC | `SETTAG_*` comments | `GENRE` | named comment/source/URL/encoder fields |
| `mp4-freeform` | M4A, M4B, MP4 | `----:com.lsdcapital.settag:*` | `©gen` | `©cmt`, `©too`, matching freeform atoms |

A combined write loads one native container, validates every planned layer,
updates SetTag fields plus the optional conventional genre and hygiene edits,
saves once, and reopens the file for verification.

The scanner accepts `.mp3`, `.flac`, `.m4a`, `.m4b`, `.mp4`, `.aif`, `.aiff`,
`.wav`, and `.wave`. A recognized extension whose parsed metadata container is
unsupported remains unwritable.

## SetTag evidence contract

The owned logical fields are:

- `SETTAG_GENRE`: the bounded Discogs519 evidence labels in ranked order
- `SETTAG_GENRE_SCORES`: compact JSON with the same labels, order, and scores
- `SETTAG_MOOD_THEME`: bounded EffNet mood/theme labels in ranked order
- `SETTAG_MOOD_THEME_SCORES`: compact JSON with the same labels, order, and scores
- `SETTAG_INSTRUMENT`: bounded EffNet instrument labels in ranked order
- `SETTAG_INSTRUMENT_SCORES`: compact JSON with the same labels, order, and scores
- `SETTAG_MOOD_AGGRESSIVE`: both EffNet mood-aggressive labels (`Aggressive`,
  `Not Aggressive`) in ranked order
- `SETTAG_MOOD_AGGRESSIVE_SCORES`: compact JSON with the same labels, order, and scores
- `SETTAG_VERSION`: SetTag version
- `SETTAG_MODEL`: model-pair identifier
- `SETTAG_ANALYZED_AT`: UTC analysis time
- `SETTAG_CONFIG_SHA256`: evidence-configuration fingerprint
- `SETTAG_PROVENANCE`: `settag.provenance/v3`, keyed by task with full model
  manifests, artifact digests, label taxonomy, configuration, thresholds, and
  timestamps

Each task's model manifest carries `vocabulary`, the name of the taxonomy its
labels are drawn from (`discogs519`, `mtg-jamendo-moodtheme`,
`mtg-jamendo-instrument`, `mood-aggressive`). It is declared rather than inferred: only the
producer knows which taxonomy it ran, field names do not change when a head is
swapped, and two taxonomies sharing a label spelling are not the same label.
`ModelSpec` owns the value so it moves with the head it describes. Consumers
should key semantic mapping on `(task, vocabulary, label)` and treat an
undeclared or unrecognized vocabulary as uninterpretable rather than assume
that labels spelled the same mean the same thing.

`PROVENANCE_SCHEMA` in `tags.py` is both the value written and the value
required when reading, so the pair cannot drift. Bumping it makes every earlier
record unreadable, which is the mechanism by which a record-shape change reaches
the user: those tracks report as stale and are offered for re-analysis. Bump it
for a change to the record's shape, not for a new model or evidence setting —
both of those are already compared field by field.

That mechanism reaches a track only through the tasks the run is configured for.
A task outside the configured list is regenerated by nothing, so a bump would
otherwise leave its labels on the file while discarding the record that explains
them — evidence still readable and still filterable, with no model or vocabulary
anyone can name. Two rules close this. `build_task_owned_values` drops the label
and score fields of any task with no provenance entry, so a write cannot produce
that state; the removal is an ordinary planned change and is shown before it is
applied. `records.orphaned_tasks` reports the state where it already exists, for
tasks the caller is not otherwise asking about — the metadata scan calls those
tracks incomplete, the workbench calls their cached plans stale, and either way
the next analysis clears it. A configured task with no record is left to
`read_task_provenance_status`, which calls it `MISSING` on better evidence.

Whether one task's provenance is out of date is decided in exactly one place,
`records.read_task_provenance_status`. The metadata scan and the workbench cache
both consume its `ProvenanceStatus` and phrase the result their own way; neither
re-derives it. A structural test enforces that the comparison stays there.

The default tasks are `genre`, `mood-theme`, and `mood-aggressive`
(`tasks.DEFAULT_TASKS`); `instrument` is opt-in. `genre` loads MAEST. `mood-theme`,
`instrument`, and `mood-aggressive` share one Discogs-EffNet embedding pass
and use their own heads. Genre evidence is exclusively MAEST-derived. EffNet output cannot write
the SetTag or conventional genre fields.

Task updates are independent. A partial run replaces only the requested task
records and preserves valid evidence and provenance for other tasks. Enrichment
uses this on its own: the metadata scan records which configured tasks are
missing or stale (`MetadataTrack.stale_tasks`), and `EnrichmentLoader` asks the
worker for just those, so a newly configured task or one changed model costs one
pass of that task rather than a full reanalysis. The worker loads every configured
model once and runs the requested subset per file; MAEST is skipped entirely when
genre is current. A file never analysed, or with a record that cannot say which
tasks are good, runs every task. The library labels a partial reanalysis with
the tasks it will run (`Out of date · Intensity`). Audio
metadata stores the top 60 ranked results for each task without applying the
review cutoff. `EVIDENCE_LIMIT` in `policy.py` is the single source of that
bound and records why it is 60 rather than a shortlist.

Scores are mean sigmoid activations across audio patches; `mood-aggressive` is a
two-class softmax head, so its two mean scores sum to one. They are suitable
for ranking and applying a score cutoff but are not demonstrated calibrated
confidence or probabilities.

Review ranks mood/theme, instrument, and mood-aggressive labels against the
library instead of the score cutoff: a label is shown when it is in the track's
top three and the track is in the library's top 40% for it. Label scales differ several-fold (on an
888-track library `Bass` averaged 0.518 and `Space` 0.054), so a single cutoff
admits only the loud labels. The rule matches SetPath's, the main consumer of the
same evidence, and was checked to select identically on that library. The library
ranking is recomputed after the scan and after each enrichment batch, not per
result, so other rows do not shift mid-batch. Below 20 analysed tracks, and for
genre, whose stored evidence is a censored top-60 slice of 519 labels, the score
cutoff applies. It affects review display only; files keep every score and the
plain `analyze` export keeps the cutoff-based `selected` list.

## Complete analysis record

`settag.analysis/v3` records the source fingerprint, analysis time, backend,
requested tasks, exact model files and SHA-256 values, evidence configuration,
review policy, task-keyed full predictions, bounded evidence, review-selected
subsets, and the native SetTag plan.

`analyze` never writes, so the record carries no write result. Every write goes
through a reviewed plan, `preflight_plan`, and `apply_prepared`.

Failed records use `settag.error/v1` and never claim analysis or writing
succeeded.

## Compact plan record

Current compact plans use `settag.plan/v6`:

```json
{
  "schema": "settag.plan/v6",
  "enrichment": null,
  "path": "/absolute/path/track.mp3",
  "source": {
    "sha256": "…",
    "audio_sha256": "…",
    "owned_sha256": "…",
    "size": 12345678,
    "mtime_ns": 1750000000000000000
  },
  "file_genre": [],
  "target_file_genre": ["Progressive House"],
  "evidence": [
    {"label": "Electronic---Progressive House", "score": 0.664},
    {"label": "Electronic---Techno", "score": 0.069}
  ],
  "selected": [
    {"label": "Electronic---Progressive House", "score": 0.664}
  ],
  "tasks": {
    "genre": {
      "evidence": [
        {"label": "Electronic---Progressive House", "score": 0.664},
        {"label": "Electronic---Techno", "score": 0.069}
      ],
      "provenance": {
        "analyzed_at": "2026-07-24T12:34:56Z",
        "config": {"evidence": {"…": "…"}, "selection": {"…": "…"}, "sha256": "…"},
        "model": {"files": {"…": "…"}, "id": "essentia/genre-discogs519-maest/v1"}
      }
    }
  },
  "metadata": {
    "fields": {
      "SETTAG_GENRE": ["Electronic---Progressive House", "Electronic---Techno"],
      "SETTAG_GENRE_SCORES": ["[{\"label\":\"Electronic---Progressive House\",\"score\":0.664},…]"],
      "SETTAG_MOOD_THEME": null,
      "…": "…"
    }
  },
  "metadata_format": "id3",
  "provenance": {
    "settag_version": "0.1.1",
    "model": "essentia/genre-discogs519-maest/v1",
    "analyzed_at": "2026-07-24T12:34:56Z",
    "config_sha256": "…"
  },
  "changes": {
    "settag": [
      "Genre labels: 0 → 2",
      "Ranked score data: add"
    ],
    "file_genre": "File genre: None → Progressive House"
  }
}
```

`source` carries three digests for the original file, audio identity, and exact
SetTag metadata state.
`owned_sha256` hashes the exact observed SetTag-owned field mapping using
`hashing.sha256_json`. Preflight compares this independently of the readable
change summary. Older records without it require the original whole-file
`sha256` to match before writing; the missing digest is never inferred from
current metadata.

`audio_sha256` covers only the audio samples, computed by `hashing.sha256_audio`
from the container's own layout rather than its extension, so it survives a tag
write and a rename while still changing on a re-encode, an edit, or a
truncation. It is what preflight compares and what the workbench uses to follow
a moved file. `sha256` is the whole file exactly as it was read, kept for the
write journal's record of what the write replaced. A v4 plan has no
`audio_sha256`; preflight falls back to comparing `sha256`, which is stricter
but never wrong.

`file_genre` is the observed safety precondition.
`target_file_genre` is either `null` (preserve it), an array of desired values,
or an empty array (explicitly clear it). SetTag and conventional changes are
serialized separately.

`evidence` and `selected` are the genre task's bounded evidence and the review
selection under the plan's policy. `tasks` repeats the evidence per task
together with that task's provenance entry, and `metadata.fields` is the
complete SetTag-owned bundle exactly as it will be written, so an applying
build reconstructs the write from the record rather than from a live model.
The separate `enrichment` object carries local lookup context for review and
identity validation; it is never part of `metadata.fields` to be written.

`analyze --plan` writes v6 with a null target. The Textual app may save an
explicit target. `READABLE_PLAN_SCHEMAS` in `plans.py` also accepts v5 and the
pre-release v4 that preceded the audio digest; no released build wrote anything
older. Any other schema in a *plan file* is rejected with an explicit error,
because it is user-supplied input that must not be silently ignored. The same
record in the *workbench* is discarded instead, because that is SetTag's own
restartable cache.

Failed tracks use `settag.plan-error/v1`. A file containing any error record
cannot be applied.

## Deferred work

- concurrent decoding with controlled model lifecycle
- Ogg Vorbis and Opus
- APEv2 formats such as WavPack, Monkey's Audio, and Musepack
- ASF/WMA
- analysis-only support for decodable but unwritable containers
- representative-library calibration of task-specific thresholds
- curated taxonomy search and aliases beyond direct user input

### Optional audio embedding exchange

`analyze --embeddings PATH` exports one independent `audio-embedding/v1` JSONL
record per successful track. This format is producer-neutral: it names evidence,
not a SetPath recommendation, a mandatory preparation stage, or a live provider.
It is excluded from metadata tags, saved write plans, and workbench state.

The record has:

- `producer: {id, version}` and UTC `analyzed_at`;
- `source: {path, sha256, audio_sha256, audio_hash_algorithm}`. Whole-file SHA-256
  is interoperable; the optional consumer use of audio identity must respect its
  declared algorithm (`settag.audio-sha256/v1` for this producer);
- `embedding.model: {id, sha256, output}`, identifying the actual embedding
  weights and output tensor independently of the classifier head;
- `embedding.preprocessing: {sample_rate, channels, resample_quality, audio_sample}`;
- `embedding.pooling`, `normalization`, `dimensions`, `patch_count`, and `vector`.

The initial implementation uses full-track mono audio at 16 kHz, resampling
quality 4, an arithmetic mean over the EffNet patch axis, then L2 normalization.
The vector must be finite and nonzero; invalid/empty output fails the track.
No dimensionality reduction or local-library calibration is fitted during export.
Comparability requires matching model weights, output, dimensions, preprocessing,
pooling and normalization; producer name alone neither establishes nor prevents
compatibility. Training a ranker or evaluating uplift remains the consumer's job.
