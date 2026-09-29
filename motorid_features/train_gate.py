"""Decide whether a pass table is allowed to train a classifier."""

from collections import Counter

from motorid_features.constants import TRAIN_HANDFUL


def training_block_reason(rows: list[dict]) -> str | None:
    """Return why training must not run, or None when the gate is open.

    The gate opens only when wavs are on disk and at least two engine
    families each have TRAIN_HANDFUL resolved passes. This file's night
    does not meet that bar, so no model is fit.
    """
    if not rows:
        return "No takes."
    reasons: list[str] = []
    wavs = sum(1 for row in rows if row.get("wav_resolved"))
    if wavs == 0:
        reasons.append("No wav files on disk, so motor measurements cannot be checked.")
    counts = Counter(
        row.get("engine_family")
        for row in rows
        if row.get("label_resolved") and row.get("engine_family")
    )
    ready = {family: count for family, count in counts.items() if count >= TRAIN_HANDFUL}
    if len(ready) < 2:
        observed = dict(counts) if counts else {}
        reasons.append(
            f"Need two engine families with at least {TRAIN_HANDFUL} passes each. "
            f"Resolved counts: {observed or 'none'}."
        )
    if not reasons:
        return None
    return " ".join(reasons)
