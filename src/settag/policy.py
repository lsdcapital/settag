from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

import numpy as np

from settag.tasks import AnalysisTask

# Ranked evidence retained per task. This must cover a whole taxonomy, not a shortlist:
# a consumer computing a signed composite (high-arousal labels minus low-arousal ones)
# needs both ends, and truncating to a shortlist silently drops the low end because those
# labels rank last by construction. Measured at 20 on a 56-class mood taxonomy, `fast` and
# `slow` were never written at all and `calm`/`soft`/`powerful`/`heavy` landed on 2-4% of
# tracks, so any composite using them was computed against zeros.
#
# 60 covers the mood (56), instrument (40), and mood-aggressive (2) taxonomies completely
# and keeps the 519-class genre taxonomy bounded, where a ranked shortlist is what its
# consumer wants. Cost is a few KB per file. Changing this changes the evidence
# configuration digest, so previously analysed tracks are correctly reported as stale.
EVIDENCE_LIMIT = 60


@dataclass(frozen=True)
class Prediction:
    label: str
    score: float

    def to_dict(self) -> dict[str, object]:
        return {"label": self.label, "score": self.score}


def rank_predictions(
    labels: Iterable[str],
    scores: Iterable[float],
) -> list[Prediction]:
    predictions: list[Prediction] = []
    for label, score in zip(labels, scores, strict=True):
        numeric = float(score)
        if not math.isfinite(numeric):
            raise ValueError(f"Non-finite prediction score for {label!r}: {score!r}")
        predictions.append(Prediction(label=label, score=numeric))
    return sorted(predictions, key=lambda item: (-item.score, item.label))


def collect_evidence(
    predictions: Iterable[Prediction],
    *,
    limit: int = EVIDENCE_LIMIT,
) -> list[Prediction]:
    """Return a bounded, deterministic evidence set without a score cutoff."""
    if limit < 1:
        raise ValueError("evidence limit must be at least 1")
    return sorted(
        predictions,
        key=lambda item: (-item.score, item.label),
    )[:limit]


def select_predictions(
    predictions: Iterable[Prediction],
    *,
    threshold: float,
    top: int,
) -> list[Prediction]:
    if not 0 <= threshold <= 1:
        raise ValueError("threshold must be between 0 and 1")
    if top < 1:
        raise ValueError("top must be at least 1")

    return [item for item in predictions if item.score >= threshold][:top]


# The EffNet tasks' labels are picked against the library rather than an absolute
# score. EffNet head scales differ several-fold between labels (on an 888-track library
# `Bass` averaged 0.518 and `Space` 0.054), so a single cutoff admits only the loud ones:
# at 0.10 `Bass` and `Synthesizer` landed on 98-99% of tracks and told the reviewer
# nothing. A label is shown when it is prominent FOR the track (in its top three) and the
# track is strong ACROSS the library (in the top 40% for that label). Both legs are
# rank-based, so the rule needs no per-label tuning. It is the rule SetPath applies to the
# same evidence (`prediction-salience.ts`), kept identical so both show the same labels;
# change the two together. Genre keeps the absolute cutoff: its stored evidence is a
# top-60 slice of 519 labels, so a library ranking of it would be censored. The two-label
# mood-aggressive head always passes the per-track leg, so the library leg alone decides.
SALIENT_TASKS: frozenset[AnalysisTask] = frozenset({"mood-theme", "instrument", "mood-aggressive"})
TOP_LABELS_PER_TRACK = 3
LIBRARY_FRACTION = 0.4
# Below this many analysed tracks the library ranking is a handful of files, and the
# absolute cutoff is the better guess. A judgement, not a measurement.
MIN_LIBRARY_TRACKS = 20

LibraryCutoffs = Mapping[str, float]


def library_cutoffs(evidence_rows: Iterable[Sequence[Prediction]]) -> dict[str, float]:
    """Per label, the lowest score that still ranks in the library's top 40%.

    Each row is one analysed track's evidence for one task. A label missing from a row
    scored below the evidence limit there and ranks as zero. An empty result means the
    library is too small to rank against.
    """
    rows = [{item.label: item.score for item in row} for row in evidence_rows if row]
    covered = len(rows)
    if covered < MIN_LIBRARY_TRACKS:
        return {}
    rank = max(1, round(covered * LIBRARY_FRACTION))
    labels = {label for row in rows for label in row}
    return {
        label: sorted((row.get(label, 0.0) for row in rows), reverse=True)[rank - 1]
        for label in labels
    }


def select_salient(
    predictions: Iterable[Prediction],
    *,
    cutoffs: LibraryCutoffs,
    top: int,
) -> list[Prediction]:
    """The track's top labels that also rank in the library's top 40% for that label."""
    if top < 1:
        raise ValueError("top must be at least 1")
    ranked = sorted(predictions, key=lambda item: (-item.score, item.label))
    return [
        item
        for item in ranked[: min(top, TOP_LABELS_PER_TRACK)]
        if item.label in cutoffs and item.score >= cutoffs[item.label]
    ]


# How much of a track the genre model reads. MAEST embeds one 30s patch at a time and
# its graph is fixed at batch 1, so its cost is strictly linear in patch count and it is
# 92.7% of a run (15.54s against EffNet's 1.23s on a 482s track). Analyzing fewer patches
# is the only lever that moves the total.
#
# Measured over 14 library tracks against the full-track answer: `middle` is 2.22x faster
# and preserved the rolled-up conventional genre on 14/14, `spaced` is 1.62x and preserved
# it on 13/14. Both kept a Spearman rank correlation above 0.98 across all 519 labels, so
# the evidence keeps its shape; what churns is the densely packed 0.1-0.25 tail, where the
# model is not confident anyway. Fewer patches also means less averaging, so scores come
# out more peaked than a full-track run.
AudioSample = Literal["full", "middle", "spaced"]
AUDIO_SAMPLES: tuple[AudioSample, ...] = ("full", "middle", "spaced")

PATCH_SECONDS = 30
MIDDLE_PATCHES = 4
SPACED_PATCHES = 6

# A track shorter than a single patch produces no patches at all, and MAEST raises
# rather than returning nothing. That is a hard floor on what the genre model can
# read, so tracks below it are classified up front instead of failing mid-analysis.
MIN_GENRE_SECONDS = PATCH_SECONDS


def parse_audio_sample(value: str) -> AudioSample:
    requested = value.strip()
    if requested not in AUDIO_SAMPLES:
        choices = ", ".join(AUDIO_SAMPLES)
        raise ValueError(f"unknown audio sample {value!r}; choose from {choices}")
    return requested


def sample_audio(
    audio: np.ndarray,
    *,
    strategy: AudioSample,
    sample_rate: int,
) -> np.ndarray:
    """Return the portion of ``audio`` the genre model should read.

    Cutting on exact ``PATCH_SECONDS`` boundaries means a sampled chunk is a whole
    number of MAEST patches, so concatenated chunks never produce a patch that
    straddles a join. Audio shorter than the requested window is returned as-is
    rather than padded: a short track is cheap already.
    """
    if sample_rate <= 0:
        raise ValueError(f"sample_rate must be positive, got {sample_rate}")
    if strategy not in AUDIO_SAMPLES:
        choices = ", ".join(AUDIO_SAMPLES)
        raise ValueError(f"unknown audio sample {strategy!r}; choose from {choices}")
    if strategy == "full":
        return audio
    patch = sample_rate * PATCH_SECONDS
    count = MIDDLE_PATCHES if strategy == "middle" else SPACED_PATCHES
    if len(audio) <= patch * count:
        return audio

    if strategy == "middle":
        start = (len(audio) - patch * count) // 2
        return audio[start : start + patch * count]

    offsets = np.linspace(0, len(audio) - patch, count).astype(int)
    return np.concatenate([audio[offset : offset + patch] for offset in offsets])
