"""Open-set engine-family prototypes. Identity fields are not model inputs.

Embeddings, ICAO-type heads, fine-tuning, and tail-number classes are human decisions.
"""

import json
import math
import multiprocessing
from collections import Counter, defaultdict
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, Never

import numpy as np

from motorid_features.build import wav_worker_count
from motorid_features.executors import shutdown_executor
from motorid_features.constants import TRAIN_HANDFUL
from motorid_features.telemetry import parse_time, wav_start_utc

QUEUE_DELAY_MAX_S = 5.0
CLIP_FRACTION_MAX = 0.05
REJECT_PERCENTILE = 95.0
MIN_HEXES = 3
MIN_DATES = 2
MIN_FAMILIES = 2
_STD_FLOOR = 1e-12
_DISTANCE_EPSILON = 1e-8
DEFAULT_ACQUISITION_CUTOFF = datetime(2026, 9, 29, tzinfo=timezone.utc)
SCORE_PROTOCOL = "acquisition-era-v1"
SCHEMA_VERSION = 2
_CURVE_MULTIPLIERS = (0.5, 1.0, 1.5, 2.0)
_CLOSED_SPLITS = ("leave-one-hex-out", "leave-one-day-out")

ModelName = Literal["audio", "telemetry"]
AcquisitionEra = Literal["pre_cutoff", "post_cutoff"]
EvaluationScope = Literal["pre_cutoff", "post_cutoff", "mixed_diagnostic"]
_SCOPE_ROLE = {
    "pre_cutoff": "historical",
    "post_cutoff": "current",
    "mixed_diagnostic": "diagnostic_only",
}

AUDIO_FEATURES = (
    "band_20_200",
    "band_200_1000",
    "band_1k_4k",
    "band_4k_8k",
    "centroid_hz",
    "flatness",
    "rolloff_hz",
    "mod_hz",
    "mod_prominence",
    "low_band_crest",
    "low_band_flatness",
    "harmonic_hz",
    "mod_hz_2",
    "mod_peak_ratio",
    "mod_share_15_40",
    "mod_share_40_80",
    "band_flux",
    "spectral_flux",
    "waveform_crest",
)
# Drops rolloff, full-band flatness, the upper band shares, and mod_hz.
COMPACT_AUDIO_FEATURES = tuple(
    name
    for name in AUDIO_FEATURES
    if name
    not in {
        "band_200_1000",
        "band_1k_4k",
        "band_4k_8k",
        "flatness",
        "rolloff_hz",
        "mod_hz",
    }
)
# Printed audio score. Compact, and waveform crest is dropped as well.
HEADLINE_AUDIO_FEATURES = tuple(name for name in COMPACT_AUDIO_FEATURES if name != "waveform_crest")
_GRID_PERCENTILES = (90.0, 95.0, 99.0)
_GRID_CENTERS = (1, 2, 3, 4)
_RUNNER_UP_RATIO = 1.1
TELEMETRY_FEATURES = (
    "cpa_ground_km",
    "cpa_alt_ft",
    "cpa_gs_kt",
)
IDENTITY_FIELDS = (
    "icao24",
    "hex",
    "reg",
    "registration",
    "lookup_registration",
    "callsign",
    "sbs_callsign",
    "flight",
    "snap_flight",
    "icao_type",
    "lookup_icao_type",
    "snap_type",
    "manufacturer",
    "lookup_manufacturer",
    "model",
    "lookup_model",
    "submodel",
    "operator",
    "lookup_operator",
    "lookup_engine_code",
    "lookup_species",
    "engine_family",
    "category",
    "snap_category",
    "squawk",
    "snap_squawk",
    "snap_hex",
    "label_resolved",
    "lookup_error",
    "verdict",
    "note",
    "reviewed_at",
)
_PREDICTION_KEYS = (
    "take_id",
    "rung",
    "predicted",
    "distance",
    "model",
    "split",
    "candidate",
    "second_candidate",
    "second_distance",
    "margin",
    "cutoff",
    "radius_ratio",
    "evaluation_scope",
)
_RUNG = "engine_family"

if set(IDENTITY_FIELDS) & set(AUDIO_FEATURES) or set(IDENTITY_FIELDS) & set(TELEMETRY_FEATURES):
    raise RuntimeError("identity field leaked into model features")


def training_scale(matrix: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Mean and scale from training rows only.

    A feature with no training variance keeps scale 1 so a later point that
    differs in raw units is not collapsed onto the class center.
    """
    mean = matrix.mean(axis=0)
    std = matrix.std(axis=0)
    scale = std.copy()
    scale[std < _STD_FLOOR] = 1.0
    return mean, scale


def apply_scale(matrix: np.ndarray, mean: np.ndarray, scale: np.ndarray) -> np.ndarray:
    return (matrix - mean) / scale


def _as_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            return None
    else:
        return None
    if math.isnan(number):
        return None
    return number


def _hex(row: dict) -> str:
    return str(row.get("icao24") or "").strip().upper()


def normalize_acquisition_cutoff(cutoff: datetime) -> datetime:
    if cutoff.tzinfo is None or cutoff.tzinfo.utcoffset(cutoff) is None:
        raise ValueError("acquisition cutoff requires a timezone (Z or an explicit offset)")
    return cutoff.astimezone(timezone.utc)


def parse_acquisition_cutoff(value: str) -> datetime:
    """ISO-8601 cutoff with Z or an explicit offset. Timezone-less values are rejected."""
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("acquisition cutoff must be ISO-8601 with Z or an explicit offset") from exc
    return normalize_acquisition_cutoff(parsed)


def acquisition_cutoff_text(cutoff: datetime) -> str:
    return normalize_acquisition_cutoff(cutoff).isoformat(timespec="seconds")


def _started_utc(row: dict) -> datetime | None:
    """Pass started_at as UTC. Naive values stay UTC, matching parse_time."""
    value = row.get("started_at")
    if isinstance(value, datetime):
        parsed = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    if not isinstance(value, str):
        return None
    try:
        return parse_time(value)
    except ValueError:
        return None


def _acquisition_era(row: dict, cutoff: datetime) -> AcquisitionEra | None:
    started = _started_utc(row)
    if started is None:
        return None
    if started < cutoff:
        return "pre_cutoff"
    return "post_cutoff"


def _partition_by_acquisition_era(
    rows: list[dict], cutoff: datetime
) -> tuple[list[dict], list[dict], list[dict]]:
    pre: list[dict] = []
    post: list[dict] = []
    unassigned: list[dict] = []
    for row in rows:
        era = _acquisition_era(row, cutoff)
        if era == "pre_cutoff":
            pre.append(row)
        elif era == "post_cutoff":
            post.append(row)
        elif era is None:
            unassigned.append(row)
        else:
            unexpected: Never = era
            raise AssertionError(unexpected)
    return pre, post, unassigned


def _day(row: dict) -> str | None:
    parsed = _started_utc(row)
    if parsed is None:
        return None
    return parsed.date().isoformat()


def _cpa(row: dict) -> datetime | None:
    value = row.get("cpa_time")
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, str):
        return parse_time(value)
    return None


def _window(row: dict) -> tuple[datetime, datetime] | None:
    delay = _as_float(row.get("queue_delay_s"))
    duration = _as_float(row.get("audio_duration_s"))
    started = row.get("started_at")
    if not isinstance(started, str) or delay is None or duration is None:
        return None
    try:
        start = wav_start_utc(started, delay)
    except ValueError:
        return None
    if start is None:
        return None
    return start, start + timedelta(seconds=duration)


def fence_key(row: dict) -> tuple[float | None, float | None]:
    radius = _as_float(row.get("fence_radius_km"))
    altitude = _as_float(row.get("altitude_breach_ft"))
    if radius is not None:
        radius = round(radius, 4)
    if altitude is not None:
        altitude = round(altitude, 1)
    return radius, altitude


def format_fence(key: tuple[float | None, float | None]) -> str:
    radius, altitude = key
    radius_text = "?" if radius is None else f"{radius:g}"
    altitude_text = "?" if altitude is None else f"{altitude:g}"
    return f"{radius_text} km / {altitude_text} ft"


def altitude_band(altitude_ft: float | None) -> str:
    if altitude_ft is None:
        return "altitude missing"
    if altitude_ft < 5000.0:
        return "<5000ft"
    if altitude_ft < 8000.0:
        return "5000-8000ft"
    return ">=8000ft"


def _opened(row: dict) -> bool:
    return bool(row.get("wav_resolved"))


def screen_takes(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """Split passes into clean and dirty. Dirty rows gain a reasons list on a copy."""
    windows = {id(row): _window(row) for row in rows}
    approaches = {id(row): _cpa(row) for row in rows}
    clean: list[dict] = []
    dirty: list[dict] = []
    for row in rows:
        reasons: list[str] = []
        if not _opened(row):
            reasons.append("wav missing")
        if row.get("filename_clock_offset_s") is None:
            reasons.append("clock not aligned")
        delay = _as_float(row.get("queue_delay_s"))
        if delay is None:
            reasons.append("queue delay missing")
        elif delay > QUEUE_DELAY_MAX_S:
            reasons.append("queue delay above 5s")
        window = windows[id(row)]
        if window is None:
            reasons.append("wav window unknown")
        else:
            start, end = window
            approach = approaches[id(row)]
            if approach is None or approach < start or approach > end:
                reasons.append("closest approach outside wav window")
            for other in rows:
                if other is row:
                    continue
                other_approach = approaches[id(other)]
                if other_approach is not None and start <= other_approach <= end:
                    reasons.append("other closest approach in window")
                    break
        if _opened(row):
            clip = _as_float(row.get("clip_fraction"))
            if clip is None:
                reasons.append("clip fraction missing")
            elif clip > CLIP_FRACTION_MAX:
                reasons.append("clip fraction above 0.05")
        if reasons:
            marked = dict(row)
            marked["dirty_reasons"] = reasons
            dirty.append(marked)
        else:
            clean.append(row)
    return clean, dirty


def _resolved_family(row: dict) -> str | None:
    if not row.get("label_resolved"):
        return None
    family = row.get("engine_family")
    if not family:
        return None
    return str(family)


def family_counts(rows: list[dict]) -> dict[str, dict[str, int]]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        family = _resolved_family(row)
        if family is None:
            continue
        grouped[family].append(row)
    counts: dict[str, dict[str, int]] = {}
    for family, group in grouped.items():
        hexes = {_hex(row) for row in group if _hex(row)}
        dates = {day for row in group if (day := _day(row))}
        counts[family] = {
            "passes": len(group),
            "hexes": len(hexes),
            "dates": len(dates),
        }
    return counts


def qualifying_families(rows: list[dict]) -> list[str]:
    """Families with enough clean passes, hexes, and dates inside this fence group."""
    ready: list[str] = []
    for family, info in family_counts(rows).items():
        if info["passes"] >= TRAIN_HANDFUL and info["hexes"] >= MIN_HEXES and info["dates"] >= MIN_DATES:
            ready.append(family)
    return sorted(ready)


def _unit(count: int, singular: str, plural: str) -> str:
    return f"{count} {singular if count == 1 else plural}"


def _count_phrase(rows: list[dict]) -> str:
    counts = family_counts(rows)
    if not counts:
        return "none"
    parts = [
        (
            f"{family} {_unit(info['passes'], 'pass', 'passes')} / "
            f"{_unit(info['hexes'], 'hex', 'hexes')} / {_unit(info['dates'], 'date', 'dates')}"
        )
        for family, info in sorted(counts.items())
    ]
    return "; ".join(parts)


def _vector(row: dict, model: ModelName, features: tuple[str, ...] | None = None) -> list[float] | None:
    if features is not None:
        names = features
    elif model == "audio":
        names = HEADLINE_AUDIO_FEATURES
    elif model == "telemetry":
        names = TELEMETRY_FEATURES
    else:
        _unexpected: Never = model
        raise AssertionError(_unexpected)
    values: list[float] = []
    for name in names:
        number = _as_float(row.get(name))
        if number is None:
            return None
        values.append(number)
    return values


def _blind(row: dict) -> dict:
    return {key: value for key, value in row.items() if key not in IDENTITY_FIELDS and not str(key).startswith("lookup_")}


def _radius_ratio(distance: float, cutoff: float) -> float | None:
    if cutoff == 0.0:
        return None
    ratio = distance / cutoff
    if not math.isfinite(ratio):
        return None
    return ratio


def _prediction(
    row: dict,
    model: ModelName,
    split: str,
    predicted: str | None,
    distance: float | None,
    status: str | None = None,
    candidate: str | None = None,
    cutoff: float | None = None,
    radius_ratio: float | None = None,
    second_candidate: str | None = None,
    second_distance: float | None = None,
    margin: float | None = None,
) -> dict:
    if radius_ratio is not None and not math.isfinite(radius_ratio):
        radius_ratio = None
    if margin is not None and not math.isfinite(margin):
        margin = None
    record = {
        "take_id": int(row["take_id"]),
        "rung": _RUNG,
        "predicted": predicted,
        "distance": None if distance is None else float(distance),
        "model": model,
        "split": split,
        "candidate": candidate,
        "second_candidate": second_candidate,
        "second_distance": None if second_distance is None else float(second_distance),
        "margin": None if margin is None else float(margin),
        "cutoff": None if cutoff is None else float(cutoff),
        "radius_ratio": None if radius_ratio is None else float(radius_ratio),
    }
    if status is not None:
        record["status"] = status
    return record


def _kmeans(points: np.ndarray, k: int, rng: np.random.Generator) -> np.ndarray:
    """Fixed-seed k-means. One cluster is the mean. Empty clusters move to the farthest point."""
    count = int(points.shape[0])
    clusters = min(k, count)
    if clusters <= 1:
        return points.mean(axis=0, keepdims=True)
    centers = points[rng.choice(count, size=clusters, replace=False)].copy()
    for _ in range(32):
        distances = np.linalg.norm(points[:, None, :] - centers[None, :, :], axis=2)
        labels = np.argmin(distances, axis=1)
        updated = centers.copy()
        for index in range(clusters):
            members = points[labels == index]
            if members.shape[0] == 0:
                farthest = int(np.argmax(np.min(distances, axis=1)))
                updated[index] = points[farthest]
            else:
                updated[index] = members.mean(axis=0)
        if np.allclose(updated, centers):
            return updated
        centers = updated
    return centers


def _fit_family_centers(
    z_train: np.ndarray,
    labels: list[str],
    order: list[str],
    n_centers: int,
) -> dict[str, np.ndarray]:
    fitted: dict[str, np.ndarray] = {}
    for label in order:
        points = z_train[np.asarray([item == label for item in labels])]
        if n_centers <= 1:
            fitted[label] = points.mean(axis=0, keepdims=True)
        else:
            fitted[label] = _kmeans(points, n_centers, np.random.default_rng(0))
    return fitted


def _distances_to_centers(points: np.ndarray, centers: np.ndarray) -> np.ndarray:
    deltas = points[:, None, :] - centers[None, :, :]
    return np.linalg.norm(deltas, axis=2).min(axis=1)


def predict_split(
    train: list[dict],
    test: list[dict],
    model: ModelName,
    split: str,
    *,
    percentile: float = REJECT_PERCENTILE,
    n_centers: int = 1,
    features: tuple[str, ...] | None = None,
    reject_close_runner_up: bool = True,
) -> list[dict]:
    """Nearest class center in training z-score space, or unknown past that class's cutoff.

    Each family keeps its own training-distance percentile. A wide family does
    not lend its radius to a tighter one. The nearest center is the candidate,
    including when the call is unknown. The next center is stored beside it.
    Audio calls that land inside the radius still become unknown when the
    runner-up is within 10 percent of the nearest distance. Telemetry does not.
    """
    train_vectors: list[list[float]] = []
    train_labels: list[str] = []
    for row in train:
        family = _resolved_family(row)
        vector = _vector(row, model, features)
        if family is None or vector is None:
            continue
        train_vectors.append(vector)
        train_labels.append(family)
    blinded = [_blind(row) for row in test]
    if not train_vectors:
        return [_prediction(row, model, split, None, None, "missing features") for row in blinded]
    matrix = np.asarray(train_vectors, dtype=np.float64)
    mean, scale = training_scale(matrix)
    z_train = apply_scale(matrix, mean, scale)
    order = sorted(set(train_labels))
    centers = _fit_family_centers(z_train, train_labels, order, n_centers)
    cutoffs = {
        label: float(
            np.percentile(
                _distances_to_centers(z_train[np.asarray([item == label for item in train_labels])], centers[label]),
                percentile,
            )
        )
        for label in order
    }
    predictions: list[dict] = []
    usable_rows: list[dict] = []
    usable_vectors: list[list[float]] = []
    for row in blinded:
        vector = _vector(row, model, features)
        if vector is None or len(vector) != matrix.shape[1]:
            predictions.append(_prediction(row, model, split, None, None, "missing features"))
            continue
        usable_rows.append(row)
        usable_vectors.append(vector)
    if usable_vectors:
        z_test = apply_scale(np.asarray(usable_vectors, dtype=np.float64), mean, scale)
        family_distances = np.column_stack([_distances_to_centers(z_test, centers[label]) for label in order])
        for row, row_distances in zip(usable_rows, family_distances):
            ranking = np.argsort(row_distances, kind="stable")
            nearest = int(ranking[0])
            distance = float(row_distances[nearest])
            label = order[nearest]
            cutoff = float(cutoffs[label])
            predicted = "unknown" if distance > cutoff + _DISTANCE_EPSILON else label
            second_candidate = None
            second_distance = None
            margin = None
            if ranking.size > 1:
                second = int(ranking[1])
                second_candidate = order[second]
                second_distance = float(row_distances[second])
                margin = second_distance - distance
            if (
                model == "audio"
                and reject_close_runner_up
                and predicted != "unknown"
                and second_distance is not None
                and second_distance <= distance * _RUNNER_UP_RATIO + _DISTANCE_EPSILON
            ):
                predicted = "unknown"
            predictions.append(
                _prediction(
                    row,
                    model,
                    split,
                    predicted,
                    distance,
                    candidate=label,
                    cutoff=cutoff,
                    radius_ratio=_radius_ratio(distance, cutoff),
                    second_candidate=second_candidate,
                    second_distance=second_distance,
                    margin=margin,
                )
            )
    return predictions


def _group_hex(rows: list[dict]) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        grouped[_hex(row)].append(row)
    return grouped


def _eligible_hexes(rows: list[dict]) -> list[str]:
    hexes_by_family: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        family = _resolved_family(row)
        identity = _hex(row)
        if family and identity:
            hexes_by_family[family].add(identity)
    eligible: list[str] = []
    for identity, group in _group_hex(rows).items():
        families = {_resolved_family(row) for row in group}
        if any(family and len(hexes_by_family[family]) >= 2 for family in families):
            eligible.append(identity)
    return sorted(eligible)


def _split_batches(items: list[str], count: int) -> list[list[str]]:
    total = len(items)
    batches: list[list[str]] = []
    for index in range(count):
        start = index * total // count
        end = (index + 1) * total // count
        if start < end:
            batches.append(items[start:end])
    return batches


def _score_hex_batch(
    rows: list[dict],
    identities: list[str],
    model: ModelName,
    percentile: float,
    n_centers: int,
    features: tuple[str, ...] | None,
    reject_close_runner_up: bool,
) -> list[dict]:
    """Score one contiguous slice of eligible hexes. The training side is every other hex."""
    grouped = _group_hex(rows)
    predictions: list[dict] = []
    for identity in identities:
        train = [row for other, group in grouped.items() if other != identity for row in group]
        if not train:
            continue
        predictions.extend(
            predict_split(
                train,
                grouped[identity],
                model,
                "leave-one-hex-out",
                percentile=percentile,
                n_centers=n_centers,
                features=features,
                reject_close_runner_up=reject_close_runner_up,
            )
        )
    return predictions


def leave_one_hex_out(
    rows: list[dict],
    model: ModelName,
    *,
    percentile: float = REJECT_PERCENTILE,
    n_centers: int = 1,
    features: tuple[str, ...] | None = None,
    workers: int | None = None,
    reject_close_runner_up: bool = True,
) -> dict:
    eligible = _eligible_hexes(rows)
    if not eligible:
        return {
            "status": "not run",
            "reason": "no hex has a sibling in the same class",
            "predictions": [],
        }
    worker_count = wav_worker_count(len(eligible), workers)
    if worker_count == 1:
        predictions = _score_hex_batch(
            rows, eligible, model, percentile, n_centers, features, reject_close_runner_up
        )
    else:
        batches = _split_batches(eligible, worker_count)
        context = multiprocessing.get_context("spawn")
        executor = ProcessPoolExecutor(max_workers=worker_count, mp_context=context)
        failed = False
        try:
            futures = [
                executor.submit(
                    _score_hex_batch,
                    rows,
                    batch,
                    model,
                    percentile,
                    n_centers,
                    features,
                    reject_close_runner_up,
                )
                for batch in batches
            ]
            predictions = [item for future in futures for item in future.result()]
        except Exception:
            failed = True
            raise
        finally:
            shutdown_executor(executor, failed=failed)
    if not predictions:
        return {"status": "not run", "reason": "no fold had a training side", "predictions": []}
    return {"status": "run", "predictions": predictions}


def leave_one_day_out(rows: list[dict], model: ModelName) -> dict:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        day = _day(row)
        if day is None:
            continue
        grouped[day].append(row)
    if len(grouped) < 2:
        return {
            "status": "not run",
            "reason": "one calendar day, no training side",
            "predictions": [],
        }
    predictions: list[dict] = []
    for day in sorted(grouped):
        train = [row for other, group in grouped.items() if other != day for row in group]
        if not train:
            continue
        predictions.extend(predict_split(train, grouped[day], model, "leave-one-day-out"))
    if not predictions:
        return {"status": "not run", "reason": "no fold had a training side", "predictions": []}
    return {"status": "run", "predictions": predictions}


def _truth_map(rows: list[dict]) -> dict[int, str | None]:
    return {int(row["take_id"]): _resolved_family(row) for row in rows}


def score_closed(predictions: list[dict], truth: dict[int, str | None]) -> dict:
    """Closed-set counts. `unknown` is a rejected prediction, not an unresolved label.

    `n` stays the accepted-plus-rejected count and excludes missing features.
    All-recording accuracy uses right, wrong, unknown, and missing.
    """
    right = wrong = unknown = unresolved = missing = 0
    for prediction in predictions:
        if prediction.get("status") == "missing features" or prediction.get("predicted") is None:
            missing += 1
            continue
        label = truth.get(int(prediction["take_id"]))
        if not label:
            unresolved += 1
            continue
        if prediction["predicted"] == "unknown":
            unknown += 1
        elif prediction["predicted"] == label:
            right += 1
        else:
            wrong += 1
    accepted = right + wrong
    decided = accepted + unknown
    recordings = accepted + unknown + missing
    return {
        "right": right,
        "wrong": wrong,
        "unknown": unknown,
        "missing": missing,
        "accepted_accuracy": None if accepted == 0 else right / accepted,
        "all_recording_accuracy": None if recordings == 0 else right / recordings,
        "accepted": accepted,
        "recordings": recordings,
        "rejection_rate": None if decided == 0 else unknown / decided,
        "accepted_correct": right,
        "accepted_wrong": wrong,
        "rejected": unknown,
        "unresolved": unresolved,
        "n": decided,
    }


def score_closed_by_class(predictions: list[dict], truth: dict[int, str | None]) -> dict[str, dict]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for prediction in predictions:
        label = truth.get(int(prediction["take_id"]))
        if not label:
            continue
        grouped[label].append(prediction)
    return {label: score_closed(group, truth) for label, group in sorted(grouped.items())}


def score_open(predictions: list[dict], truth: dict[int, str | None]) -> dict:
    unknown = wrong = unresolved = missing = 0
    accepted_as: Counter[str] = Counter()
    for prediction in predictions:
        if prediction.get("status") == "missing features" or prediction.get("predicted") is None:
            missing += 1
            continue
        label = truth.get(int(prediction["take_id"]))
        if not label:
            unresolved += 1
            continue
        if prediction["predicted"] == "unknown":
            unknown += 1
            continue
        wrong += 1
        candidate = prediction.get("candidate") or prediction["predicted"]
        if candidate and candidate != "unknown":
            accepted_as[str(candidate)] += 1
    decided = unknown + wrong
    return {
        "n": decided,
        "unknown": unknown,
        "wrong": wrong,
        "unresolved": unresolved,
        "missing": missing,
        "unknown_rate": None if decided == 0 else unknown / decided,
        "accepted_as": dict(sorted(accepted_as.items())),
    }


def _pack_closed(split: dict, truth: dict[int, str | None]) -> str | dict:
    if split.get("status") != "run":
        return "not run"
    metrics = score_closed(split["predictions"], truth)
    if metrics["n"] == 0:
        return "not run"
    metrics["by_class"] = score_closed_by_class(split["predictions"], truth)
    return metrics


def _bands(predictions: list[dict], rows: list[dict], truth: dict[int, str | None]) -> dict[str, dict]:
    by_id = {int(row["take_id"]): row for row in rows}
    grouped: dict[str, list[dict]] = defaultdict(list)
    for prediction in predictions:
        row = by_id.get(int(prediction["take_id"]))
        if row is None:
            continue
        grouped[altitude_band(_as_float(row.get("cpa_alt_ft")))].append(prediction)
    bands: dict[str, dict] = {}
    for name, group in sorted(grouped.items()):
        metrics = score_closed(group, truth)
        if metrics["n"] == 0:
            continue
        bands[name] = metrics
    return bands


def _support_reason(group: list[dict], fence: str) -> str:
    qualified = qualifying_families(group)
    observed = _count_phrase(group)
    if len(qualified) >= MIN_FAMILIES:
        return ""
    return (
        f"{fence}: no score. Need at least {MIN_FAMILIES} families with at least "
        f"{TRAIN_HANDFUL} clean passes, {MIN_HEXES} hexes, and {MIN_DATES} dates "
        f"under this fence. Observed {observed}."
    )


def _has_telemetry(row: dict) -> bool:
    return all(_as_float(row.get(name)) is not None for name in TELEMETRY_FEATURES)


def telemetry_support_check(rows: list[dict]) -> dict:
    """Support rule on takes that have distance, altitude, and ground speed.

    This is an inventory check. It does not publish an accuracy.
    """
    usable = [row for row in rows if _has_telemetry(row)]
    by_fence: dict[tuple[float | None, float | None], list[dict]] = defaultdict(list)
    for row in usable:
        by_fence[fence_key(row)].append(row)
    fence_rows: list[dict] = []
    met: list[str] = []
    phrases: list[str] = []
    for key in sorted(by_fence, key=lambda item: (item[0] is None, item[0] or 0.0, item[1] or 0.0)):
        group = by_fence[key]
        qualified = qualifying_families(group)
        label = format_fence(key)
        phrase = _count_phrase(group)
        fence_rows.append(
            {
                "fence": label,
                "qualified": qualified,
                "counts": family_counts(group),
                "result": "met" if len(qualified) >= MIN_FAMILIES else "no score",
            }
        )
        phrases.append(f"{label}: {phrase}.")
        if len(qualified) >= MIN_FAMILIES:
            met.append(f"{label} ({', '.join(qualified)})")
    if not usable:
        text = (
            "Telemetry support check: no score. No takes have closest-approach distance, "
            "altitude, and ground speed. This check is not an accuracy."
        )
        result = "no score"
    elif not met:
        text = (
            "Telemetry support check: no score. Need at least two families with at least "
            f"{TRAIN_HANDFUL} passes, {MIN_HEXES} hexes, and {MIN_DATES} dates under one fence. "
            + " ".join(phrases)
            + " This check is not an accuracy."
        )
        result = "no score"
    else:
        text = (
            "Telemetry support check: support rule met for "
            + "; ".join(met)
            + ". "
            + " ".join(phrases)
            + " This check is not an accuracy."
        )
        result = "met"
    return {"result": result, "takes": len(usable), "fences": fence_rows, "text": text}


def _closed_models(
    rows: list[dict],
    models: tuple[ModelName, ...],
    splitter: Callable[[list[dict], ModelName], dict],
) -> dict[str, dict]:
    return {model: splitter(rows, model) for model in models}


def _no_clean_reason(rows: list[dict]) -> str:
    return (
        "no score. No clean takes. A take is clean only when the wav was opened, the filename "
        f"clock offset is applied, queue delay is at most {QUEUE_DELAY_MAX_S:g} s, closest "
        "approach is inside the corrected wav window, no other take's closest approach is in "
        f"that window, and clip fraction is at most {CLIP_FRACTION_MAX:g}. "
        f"Resolved labels: {_count_phrase(rows)}."
    )


def _scope_report(
    scope: EvaluationScope,
    result: str,
    reason: str,
    models: tuple[ModelName, ...],
    rows: list[dict] | None = None,
    splits: dict | None = None,
    open_set: object = "not run",
    by_altitude: object = "not run",
    fences: list[dict] | None = None,
) -> dict:
    return {
        "evaluation_scope": scope,
        "role": _SCOPE_ROLE[scope],
        "result": result,
        "reason": reason,
        "splits": splits if splits is not None else _not_run_splits(models),
        "open_set": open_set,
        "by_altitude": by_altitude,
        "fences": fences or [],
        "clean_take_ids": [int(row["take_id"]) for row in (rows or [])],
    }


def _tag_scope(predictions: list[dict], scope: EvaluationScope) -> None:
    for prediction in predictions:
        prediction["evaluation_scope"] = scope


def _rate(numerator: int, denominator: int) -> float | None:
    if denominator == 0:
        return None
    return numerator / denominator


def _decision_summary(predictions: list[dict], truth: dict[int, str | None]) -> dict:
    metrics = score_closed(predictions, truth)
    decided = metrics["right"] + metrics["wrong"] + metrics["unknown"]
    return {
        "coverage": _rate(metrics["accepted"], decided),
        "accepted_error": _rate(metrics["wrong"], metrics["accepted"]),
        "rejection": metrics["rejection_rate"],
        "all_recording_accuracy": metrics["all_recording_accuracy"],
    }


def _accepted_at(prediction: dict, multiplier: float) -> bool | None:
    distance = prediction.get("distance")
    cutoff = prediction.get("cutoff")
    if distance is None or cutoff is None:
        return None
    return float(distance) <= float(cutoff) * multiplier + _DISTANCE_EPSILON


def _curve_point(
    multiplier: float,
    known: list[dict],
    held: list[dict],
    truth: dict[int, str | None],
    candidate: str,
) -> dict:
    known_decided = known_accepted = known_correct = 0
    for prediction in known:
        accepted = _accepted_at(prediction, multiplier)
        if accepted is None:
            continue
        known_decided += 1
        if not accepted:
            continue
        known_accepted += 1
        if truth.get(int(prediction["take_id"])) == candidate:
            known_correct += 1
    held_decided = held_accepted = 0
    for prediction in held:
        accepted = _accepted_at(prediction, multiplier)
        if accepted is None:
            continue
        held_decided += 1
        if accepted:
            held_accepted += 1
    return {
        "multiplier": multiplier,
        "known_coverage": _rate(known_accepted, known_decided),
        "accepted_accuracy": _rate(known_correct, known_accepted),
        "held_out_false_accept_rate": _rate(held_accepted, held_decided),
        "held_out_unknown_rate": _rate(held_decided - held_accepted, held_decided),
    }


def _empty_radius_diagnostics() -> dict:
    return {
        "zero_radius_count": 0,
        "undefined_ratio_count": 0,
        "by_closed_split": {},
        "held_out_family": {
            "unknown": 0,
            "false_accepts": 0,
            "unknown_rate": None,
            "accepted_as": {},
        },
        "threshold_curve": {},
    }


def _scrub_nonfinite(value: object) -> object:
    if isinstance(value, dict):
        return {str(key): _scrub_nonfinite(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_nonfinite(item) for item in value]
    if isinstance(value, np.floating):
        value = float(value)
    elif isinstance(value, np.integer):
        return int(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _radius_diagnostics(predictions: list[dict], truth: dict[int, str | None]) -> dict:
    """Post-cutoff audio only. Ratios stay null when a class radius is zero."""
    audio = [prediction for prediction in predictions if prediction.get("model") == "audio"]
    zero_radius = 0
    undefined_ratio = 0
    for prediction in audio:
        if prediction.get("distance") is None:
            continue
        cutoff = prediction.get("cutoff")
        ratio = prediction.get("radius_ratio")
        if cutoff is None:
            undefined_ratio += 1
            continue
        if float(cutoff) == 0.0:
            zero_radius += 1
            continue
        if ratio is None or not isinstance(ratio, (int, float)) or not math.isfinite(float(ratio)):
            undefined_ratio += 1
    by_closed_split: dict[str, dict] = {}
    for split in _CLOSED_SPLITS:
        group = [prediction for prediction in audio if prediction.get("split") == split]
        summary = _decision_summary(group, truth)
        grouped: dict[str, list[dict]] = defaultdict(list)
        for prediction in group:
            candidate = prediction.get("candidate")
            if candidate:
                grouped[str(candidate)].append(prediction)
        summary["by_candidate"] = {
            candidate: _decision_summary(items, truth) for candidate, items in sorted(grouped.items())
        }
        by_closed_split[split] = summary
    held = [prediction for prediction in audio if str(prediction.get("split", "")).startswith("open-set-holdout")]
    held_score = score_open(held, truth)
    known = [prediction for prediction in audio if prediction.get("split") in _CLOSED_SPLITS]
    candidates = sorted({str(prediction["candidate"]) for prediction in audio if prediction.get("candidate")})
    threshold_curve = {
        candidate: [
            _curve_point(
                multiplier,
                [prediction for prediction in known if prediction.get("candidate") == candidate],
                [prediction for prediction in held if prediction.get("candidate") == candidate],
                truth,
                candidate,
            )
            for multiplier in _CURVE_MULTIPLIERS
        ]
        for candidate in candidates
    }
    return _scrub_nonfinite(
        {
            "zero_radius_count": zero_radius,
            "undefined_ratio_count": undefined_ratio,
            "by_closed_split": by_closed_split,
            "held_out_family": {
                "unknown": held_score["unknown"],
                "false_accepts": held_score["wrong"],
                "unknown_rate": held_score["unknown_rate"],
                "accepted_as": held_score["accepted_as"],
            },
            "threshold_curve": threshold_curve,
        }
    )


def _evaluate_scope(
    rows: list[dict],
    models: tuple[ModelName, ...],
    evaluation_scope: EvaluationScope,
    cutoff: datetime,
    workers: int | None = None,
) -> tuple[dict, list[dict]]:
    """Fit one acquisition scope. Empty and under-supported scopes still return no score."""
    if not rows:
        report = _scope_report(
            evaluation_scope,
            "no score",
            (
                "no score. No clean takes in "
                f"{evaluation_scope} relative to {acquisition_cutoff_text(cutoff)}."
            ),
            models,
        )
        if evaluation_scope == "post_cutoff":
            report["radius_diagnostics"] = _empty_radius_diagnostics()
        return report, []

    truth = _truth_map(rows)
    by_fence: dict[tuple[float | None, float | None], list[dict]] = defaultdict(list)
    for row in rows:
        by_fence[fence_key(row)].append(row)

    predictions: list[dict] = []
    fence_reports: list[dict] = []
    planned: list[dict] = []
    for key in sorted(by_fence, key=lambda item: (item[0] is None, item[0] or 0, item[1] or 0)):
        group = by_fence[key]
        label = format_fence(key)
        qualified = qualifying_families(group)
        if len(qualified) < MIN_FAMILIES:
            fence_reports.append(
                {
                    "fence": label,
                    "result": "no score",
                    "reason": _support_reason(group, label),
                    "splits": _not_run_splits(models),
                    "open_set": "not run",
                    "by_altitude": "not run",
                }
            )
            continue
        supported = [row for row in group if _resolved_family(row) in qualified]
        unsupported = [row for row in group if _resolved_family(row) not in qualified and _resolved_family(row)]
        loho = {model: leave_one_hex_out(supported, model, workers=workers) for model in models}
        lodo = _closed_models(supported, models, leave_one_day_out)
        open_parts: dict[str, list[dict]] = {model: [] for model in models}
        open_meta: list[dict] = []
        if unsupported:
            for model in models:
                fold = predict_split(supported, unsupported, model, "open-set-unsupported")
                open_parts[model].extend(fold)
                predictions.extend(fold)
            open_meta.append({"split": "open-set-unsupported", "kind": "unsupported"})
        for index, family in enumerate(qualified, start=1):
            train = [row for row in supported if _resolved_family(row) != family]
            held = [row for row in supported if _resolved_family(row) == family]
            split_name = f"open-set-holdout-{index}"
            for model in models:
                fold = predict_split(train, held, model, split_name)
                open_parts[model].extend(fold)
                predictions.extend(fold)
            open_meta.append({"split": split_name, "kind": "holdout", "held_out": family, "model_splits": True})
        for model in models:
            predictions.extend(loho[model]["predictions"])
            predictions.extend(lodo[model]["predictions"])
        planned.append(
            {
                "fence": label,
                "supported": supported,
                "loho": loho,
                "lodo": lodo,
                "open_parts": open_parts,
                "open_meta": open_meta,
                "models": models,
            }
        )

    _tag_scope(predictions, evaluation_scope)
    if not planned:
        reasons = [item["reason"] for item in fence_reports]
        report = _scope_report(
            evaluation_scope,
            "no score",
            " ".join(reasons) if reasons else "no score. Fewer than two families meet the support rule.",
            models,
            rows,
            fences=fence_reports,
        )
        if evaluation_scope == "post_cutoff":
            report["radius_diagnostics"] = _radius_diagnostics(predictions, truth)
        return report, predictions

    for plan in planned:
        fence_truth = _truth_map(plan["supported"])
        loho_scores = {model: _pack_closed(plan["loho"][model], fence_truth) for model in plan["models"]}
        lodo_scores = {model: _pack_closed(plan["lodo"][model], fence_truth) for model in plan["models"]}
        audio_loho = plan["loho"].get("audio", {})
        bands: object = "not run"
        if audio_loho.get("status") == "run":
            bands = _bands(audio_loho["predictions"], plan["supported"], fence_truth) or "not run"
        open_set = _score_open_plan(plan, truth)
        fence_reports.append(
            {
                "fence": plan["fence"],
                "result": "scored",
                "reason": "",
                "splits": {
                    "leave_one_hex_out": loho_scores,
                    "leave_one_day_out": lodo_scores,
                },
                "open_set": open_set,
                "by_altitude": bands,
            }
        )

    scored = [item for item in fence_reports if item["result"] == "scored"]
    primary = scored[0]
    report = _scope_report(
        evaluation_scope,
        "scored",
        _scored_reason(fence_reports),
        models,
        rows,
        splits=primary["splits"],
        open_set=primary["open_set"],
        by_altitude=primary["by_altitude"],
        fences=fence_reports,
    )
    if evaluation_scope == "post_cutoff":
        report["radius_diagnostics"] = _radius_diagnostics(predictions, truth)
        if planned:
            report["debug"] = _prediction_debug(rows, planned[0], primary["open_set"])
            report["diagnostic_grid"] = _diagnostic_grid(planned[0]["supported"], workers=workers)
    return report, predictions


def evaluate_rows(
    rows: list[dict],
    prediction_writer: Callable[[list[dict]], None] | None = None,
    models: tuple[ModelName, ...] = ("audio", "telemetry"),
    acquisition_cutoff: datetime = DEFAULT_ACQUISITION_CUTOFF,
    workers: int | None = None,
) -> dict:
    """Screen once, then score pre-cutoff, post-cutoff, and mixed diagnostic scopes separately.

    Top-level result, splits, open_set, by_altitude, and fences are the post-cutoff scope.
    """
    cutoff = normalize_acquisition_cutoff(acquisition_cutoff)
    clean, dirty = screen_takes(rows)
    pre_rows, post_rows, _clean_unassigned = _partition_by_acquisition_era(clean, cutoff)
    unassigned_rows = [row for row in rows if _started_utc(row) is None]
    dates = sorted({day for row in rows if (day := _day(row))})
    if not dates:
        date_range = "none"
    elif dates[0] == dates[-1]:
        date_range = dates[0]
    else:
        date_range = f"{dates[0]} to {dates[-1]}"
    fences = sorted({fence_key(row) for row in rows}, key=lambda item: (item[0] is None, item[0], item[1]))
    fence_text = ", ".join(format_fence(key) for key in fences) if fences else "none"
    reason_counts = Counter(reason for row in dirty for reason in row["dirty_reasons"])
    base = {
        "schema_version": SCHEMA_VERSION,
        "score_protocol": SCORE_PROTOCOL,
        "acquisition_cutoff_utc": acquisition_cutoff_text(cutoff),
        "headline_scope": "post_cutoff",
        "run_utc": datetime.now(timezone.utc).isoformat(),
        "takes": len(rows),
        "date_range": date_range,
        "fence": fence_text,
        "wavs_opened": sum(1 for row in rows if _opened(row)),
        "clean_count": len(clean),
        "dirty_count": len(dirty),
        "dirty_reasons": dict(reason_counts),
        "class_counts_by_hex": f"clean: {_count_phrase(clean)}. resolved: {_count_phrase(rows)}",
        "clean_take_ids": [int(row["take_id"]) for row in clean],
        "telemetry_support": telemetry_support_check(rows),
        "unassigned_acquisition_time": {
            "count": len(unassigned_rows),
            "take_ids": [int(row["take_id"]) for row in unassigned_rows],
        },
    }
    if not clean:
        reason = _no_clean_reason(rows)
        pre_report = _scope_report("pre_cutoff", "no score", reason, models)
        post_report = _scope_report("post_cutoff", "no score", reason, models)
        post_report["radius_diagnostics"] = _empty_radius_diagnostics()
        mixed_report = _scope_report("mixed_diagnostic", "no score", reason, models)
        scoped_predictions: list[dict] = []
    else:
        pre_report, pre_predictions = _evaluate_scope(pre_rows, models, "pre_cutoff", cutoff, workers)
        post_report, post_predictions = _evaluate_scope(post_rows, models, "post_cutoff", cutoff, workers)
        mixed_report, mixed_predictions = _evaluate_scope(clean, models, "mixed_diagnostic", cutoff, workers)
        scoped_predictions = post_predictions + pre_predictions + mixed_predictions

    if prediction_writer is not None and scoped_predictions:
        prediction_writer(scoped_predictions)

    return {
        **base,
        "result": post_report["result"],
        "reason": post_report["reason"],
        "splits": post_report["splits"],
        "open_set": post_report["open_set"],
        "by_altitude": post_report["by_altitude"],
        "fences": post_report["fences"],
        "by_acquisition_era": {
            "pre_cutoff": pre_report,
            "post_cutoff": post_report,
        },
        "diagnostic_mixed": mixed_report,
    }


def _score_open_plan(plan: dict, truth: dict[int, str | None]) -> dict:
    audio_predictions = plan["open_parts"].get("audio", [])
    by_split: dict[str, list[dict]] = defaultdict(list)
    for prediction in audio_predictions:
        by_split[str(prediction["split"])].append(prediction)
    unsupported = score_open(by_split.get("open-set-unsupported", []), truth)
    if not by_split.get("open-set-unsupported"):
        unsupported = {
            "status": "none",
            "n": 0,
            "unknown": 0,
            "wrong": 0,
            "unknown_rate": None,
            "accepted_as": {},
        }
    holdouts = []
    for meta in plan["open_meta"]:
        if meta["kind"] != "holdout":
            continue
        holdouts.append(
            {
                "held_out": meta["held_out"],
                **score_open(by_split.get(meta["split"], []), truth),
            }
        )
    return {"unsupported": unsupported, "leave_one_class": holdouts}


def _scored_reason(fence_reports: list[dict]) -> str:
    quiet = [item["reason"] for item in fence_reports if item["result"] == "no score" and item.get("reason")]
    if not quiet:
        return "Scored on fences with two supported families. Dirty takes stay out of the clean accuracy."
    return "Scored where the support rule passed. " + " ".join(quiet)


def _not_run_splits(models: tuple[ModelName, ...]) -> dict:
    blank = {model: "not run" for model in models}
    return {
        "leave_one_hex_out": dict(blank),
        "leave_one_day_out": dict(blank),
    }


def format_scores(value: object) -> str:
    if not isinstance(value, dict):
        return "not run"
    if value.get("n", 0) == 0:
        return "not run"
    accuracy = value.get("accepted_accuracy")
    rejection = value.get("rejection_rate")
    accuracy_text = "n/a" if accuracy is None else f"{float(accuracy):.3f}"
    rejection_text = "n/a" if rejection is None else f"{float(rejection):.3f}"
    return f"acc {accuracy_text} reject {rejection_text} (n={int(value['n'])})"


def format_open_set(value: object) -> str:
    if not isinstance(value, dict):
        return "not run"
    parts: list[str] = []
    unsupported = value.get("unsupported")
    if isinstance(unsupported, dict) and unsupported.get("status") != "none" and unsupported.get("n"):
        parts.append(
            f"unsupported unknown {unsupported['unknown']}/{unsupported['n']} wrong {unsupported['wrong']}"
        )
    for item in value.get("leave_one_class") or []:
        if not item.get("n"):
            continue
        parts.append(
            f"hold out {item['held_out']}: unknown {item['unknown']}/{item['n']} wrong {item['wrong']}"
        )
    return "; ".join(parts) if parts else "not run"


def _cell(splits: object, split_name: str, model: str) -> str:
    if not isinstance(splits, dict):
        return "not run"
    branch = splits.get(split_name)
    if not isinstance(branch, dict):
        return "not run"
    return format_scores(branch.get(model))


def _ids(record: dict) -> str:
    ids = record.get("clean_take_ids") or []
    if not ids:
        return "(none)"
    return ",".join(str(take_id) for take_id in ids)


def _protocol_key(record: dict) -> tuple[str, str] | None:
    if record.get("score_protocol") != SCORE_PROTOCOL:
        return None
    if record.get("headline_scope") != "post_cutoff":
        return None
    cutoff = record.get("acquisition_cutoff_utc")
    if not isinstance(cutoff, str) or not cutoff:
        return None
    return ("post_cutoff", cutoff)


def compare_runs(previous: dict | None, current: dict) -> str:
    if previous is None:
        return "No previous row."
    previous_key = _protocol_key(previous)
    current_key = _protocol_key(current)
    if previous_key is None or current_key is None:
        return "Not compared: legacy mixed diagnostic is not a current post-cutoff score."
    if previous_key != current_key:
        return "Not compared: acquisition cutoff or scope differs."
    notes: list[str] = []
    if previous.get("result") != current.get("result"):
        notes.append(f"result {previous.get('result')} -> {current.get('result')}")
    if previous.get("clean_count") != current.get("clean_count"):
        notes.append(f"clean {previous.get('clean_count')} -> {current.get('clean_count')}")
    previous_audio = _accuracy(previous, "audio")
    current_audio = _accuracy(current, "audio")
    previous_track = _accuracy(previous, "telemetry")
    current_track = _accuracy(current, "telemetry")
    if previous_audio is not None and current_audio is not None and previous_audio != current_audio:
        notes.append(f"leave-one-hex-out audio accuracy {previous_audio:.3f} -> {current_audio:.3f}")
    if previous_track is not None and current_track is not None and previous_track != current_track:
        notes.append(f"leave-one-hex-out telemetry accuracy {previous_track:.3f} -> {current_track:.3f}")
    if (
        previous_audio is not None
        and current_audio is not None
        and previous_track is not None
        and current_track is not None
        and (current_track - previous_track) > (current_audio - previous_audio)
        and (current_track - previous_track) > 0
    ):
        notes.append("The larger gain is in the telemetry column, so it is a track effect.")
    if not notes:
        return "No change in the logged scores."
    return " ".join(notes)


def _accuracy(record: dict, model: str) -> float | None:
    splits = record.get("splits")
    if not isinstance(splits, dict):
        return None
    branch = splits.get("leave_one_hex_out")
    if not isinstance(branch, dict):
        return None
    metrics = branch.get(model)
    if not isinstance(metrics, dict):
        return None
    value = metrics.get("accepted_accuracy")
    if value is None:
        return None
    return float(value)


def _format_rate(value: object) -> str:
    if value is None:
        return "n/a"
    return f"{float(value):.3f}"


def _format_closed_detail(metrics: object) -> str:
    if not isinstance(metrics, dict):
        return "not run"
    return (
        f"right {int(metrics.get('right', 0))} "
        f"wrong {int(metrics.get('wrong', 0))} "
        f"unknown {int(metrics.get('unknown', 0))} "
        f"missing {int(metrics.get('missing', 0))} "
        f"accepted accuracy {_format_rate(metrics.get('accepted_accuracy'))} "
        f"all-recording accuracy {_format_rate(metrics.get('all_recording_accuracy'))}"
    )


def _history_result(record: dict) -> str:
    result = str(record.get("result") or "")
    if _protocol_key(record) is None:
        return f"{result}; legacy mixed diagnostic" if result else "legacy mixed diagnostic"
    return result


def _confusion(predictions: list[dict], truth: dict[int, str | None]) -> dict[str, dict[str, int]]:
    matrix: dict[str, Counter[str]] = defaultdict(Counter)
    for prediction in predictions:
        if prediction.get("status") == "missing features" or prediction.get("predicted") is None:
            continue
        label = truth.get(int(prediction["take_id"]))
        candidate = prediction.get("candidate")
        if not label or not candidate:
            continue
        matrix[str(label)][str(candidate)] += 1
    return {label: dict(sorted(counts.items())) for label, counts in sorted(matrix.items())}


def _call_counts(predictions: list[dict], truth: dict[int, str | None]) -> dict:
    metrics = score_closed(predictions, truth)
    return {
        "right": metrics["right"],
        "wrong": metrics["wrong"],
        "unknown": metrics["unknown"],
        "confusion": _confusion(predictions, truth),
    }


def _open_set_accepted_as(open_set: object) -> dict:
    if not isinstance(open_set, dict):
        return {"unsupported": {}, "leave_one_class": []}
    unsupported = open_set.get("unsupported")
    unsupported_counts: dict = {}
    if isinstance(unsupported, dict):
        unsupported_counts = dict(unsupported.get("accepted_as") or {})
    holdouts = []
    for item in open_set.get("leave_one_class") or []:
        if not isinstance(item, dict):
            continue
        holdouts.append(
            {
                "held_out": item.get("held_out"),
                "accepted_as": dict(item.get("accepted_as") or {}),
            }
        )
    return {"unsupported": unsupported_counts, "leave_one_class": holdouts}


def _median_number(values: list[float]) -> float | None:
    if not values:
        return None
    return float(np.median(np.asarray(values, dtype=np.float64)))


def _margin_summary(predictions: list[dict], truth: dict[int, str | None]) -> dict:
    margins: list[float] = []
    ratios: list[float] = []
    near = 0
    accepted_wrong = 0
    for prediction in predictions:
        if prediction.get("status") == "missing features" or prediction.get("predicted") is None:
            continue
        label = truth.get(int(prediction["take_id"]))
        predicted = prediction.get("predicted")
        if not label or predicted in (None, "unknown") or predicted == label:
            continue
        accepted_wrong += 1
        distance = prediction.get("distance")
        second = prediction.get("second_distance")
        margin = _as_float(prediction.get("margin"))
        ratio = _as_float(prediction.get("radius_ratio"))
        if margin is not None:
            margins.append(margin)
        if ratio is not None:
            ratios.append(ratio)
        if (
            isinstance(distance, (int, float))
            and isinstance(second, (int, float))
            and float(second) <= float(distance) * _RUNNER_UP_RATIO + _DISTANCE_EPSILON
        ):
            near += 1
    return {
        "accepted_wrong": accepted_wrong,
        "within_10_percent": near,
        "median_margin": _median_number(margins),
        "median_radius_ratio": _median_number(ratios),
    }


def _audio_points(rows: list[dict]) -> list[tuple[dict, list[float]]]:
    points: list[tuple[dict, list[float]]] = []
    for row in rows:
        if _resolved_family(row) is None or not _hex(row):
            continue
        vector = _vector(row, "audio")
        if vector is not None:
            points.append((row, vector))
    return points


def _center_shift(rows: list[dict]) -> dict:
    """How far each family's diagnostic center moves when one hex is removed.

    The center is fit on every post-cutoff row in the scope. It is not the
    fold-local center used for the score.
    """
    points = _audio_points(rows)
    records: list[dict] = []
    if points:
        matrix = np.asarray([vector for _, vector in points], dtype=np.float64)
        mean, scale = training_scale(matrix)
        scaled = apply_scale(matrix, mean, scale)
        families = [str(_resolved_family(row)) for row, _ in points]
        identities = [_hex(row) for row, _ in points]
        for family in sorted(set(families)):
            chosen = np.asarray([item == family for item in families])
            family_scaled = scaled[chosen]
            family_hexes = [identities[index] for index, keep in enumerate(chosen) if keep]
            center = family_scaled.mean(axis=0)
            for identity in sorted(set(family_hexes)):
                remain = np.asarray([item != identity for item in family_hexes])
                if not np.any(remain):
                    continue
                moved = family_scaled[remain].mean(axis=0)
                records.append(
                    {
                        "hex": identity,
                        "family": family,
                        "shift": float(np.linalg.norm(center - moved)),
                        "passes": int(np.count_nonzero(~remain)),
                    }
                )
    records.sort(key=lambda item: (-float(item["shift"]), str(item["hex"]), str(item["family"])))
    return {
        "label": "diagnostic",
        "note": "not the fold-local center used for the score",
        "hexes": records,
    }


def _feature_columns(group: list[dict], reducer: Callable[[np.ndarray], float]) -> dict[str, float]:
    columns: dict[str, float] = {}
    for name in AUDIO_FEATURES:
        values: list[float] = []
        for row in group:
            number = _as_float(row.get(name))
            if number is not None:
                values.append(number)
        if values:
            columns[name] = float(reducer(np.asarray(values, dtype=np.float64)))
    return columns


def _feature_contrast(
    scope_rows: list[dict],
    predictions: list[dict],
    truth: dict[int, str | None],
) -> dict:
    by_id = {int(row["take_id"]): row for row in scope_rows}
    misses: dict[str, list[dict]] = defaultdict(list)
    for prediction in predictions:
        if prediction.get("status") == "missing features" or prediction.get("predicted") is None:
            continue
        label = truth.get(int(prediction["take_id"]))
        if not label or prediction.get("predicted") == label:
            continue
        row = by_id.get(int(prediction["take_id"]))
        if row is not None:
            misses[str(label)].append(row)
    grouped: dict[str, list[dict]] = defaultdict(list)
    for row, _vector_value in _audio_points(scope_rows):
        family = _resolved_family(row)
        if family:
            grouped[family].append(row)
    return {
        "miss_medians": {
            family: _feature_columns(group, np.median) for family, group in sorted(misses.items())
        },
        "diagnostic_raw_centers": {
            family: _feature_columns(group, np.mean) for family, group in sorted(grouped.items())
        },
    }


def _prediction_debug(scope_rows: list[dict], plan: dict, open_set: object) -> dict:
    supported = plan["supported"]
    truth = _truth_map(supported)
    audio = plan["loho"].get("audio", {}).get("predictions") or []
    telemetry = plan["loho"].get("telemetry", {}).get("predictions") or []
    return _scrub_nonfinite(
        {
            "calls": {
                "leave_one_hex_out": {
                    "audio": _call_counts(audio, truth),
                    "telemetry": _call_counts(telemetry, truth),
                },
                "open_set_accepted_as": _open_set_accepted_as(open_set),
            },
            "margins": _margin_summary(audio, truth),
            "center_shift": _center_shift(scope_rows),
            "feature_contrast": _feature_contrast(scope_rows, audio, _truth_map(scope_rows)),
        }
    )


def _grid_counts(predictions: list[dict], truth: dict[int, str | None]) -> dict:
    metrics = score_closed(predictions, truth)
    piston = score_closed_by_class(predictions, truth).get("piston")
    if piston is None:
        piston_counts: dict[str, object] = {
            "right": 0,
            "wrong": 0,
            "unknown": 0,
            "accepted_accuracy": None,
            "all_recording_accuracy": None,
        }
    else:
        piston_counts = {
            "right": piston["right"],
            "wrong": piston["wrong"],
            "unknown": piston["unknown"],
            "accepted_accuracy": piston["accepted_accuracy"],
            "all_recording_accuracy": piston["all_recording_accuracy"],
        }
    return {
        "right": metrics["right"],
        "wrong": metrics["wrong"],
        "unknown": metrics["unknown"],
        "accepted_accuracy": metrics["accepted_accuracy"],
        "all_recording_accuracy": metrics["all_recording_accuracy"],
        "piston": piston_counts,
    }


_GridKind = Literal["percentile", "centers", "compact", "full"]


def _run_grid_job(rows: list[dict], kind: _GridKind, value: float) -> list[dict]:
    """One diagnostic-grid row. Always in-process so it does not nest a hex pool."""
    if kind == "percentile":
        fold = leave_one_hex_out(rows, "audio", percentile=value, workers=1)
    elif kind == "centers":
        fold = leave_one_hex_out(rows, "audio", n_centers=int(value), workers=1)
    elif kind == "compact":
        fold = leave_one_hex_out(rows, "audio", features=COMPACT_AUDIO_FEATURES, workers=1)
    elif kind == "full":
        fold = leave_one_hex_out(
            rows,
            "audio",
            features=AUDIO_FEATURES,
            reject_close_runner_up=False,
            workers=1,
        )
    else:
        unexpected: Never = kind
        raise AssertionError(unexpected)
    return list(fold.get("predictions") or [])


def _diagnostic_grid(rows: list[dict], workers: int | None = None) -> dict:
    truth = _truth_map(rows)
    jobs: list[tuple[_GridKind, float]] = [("percentile", percentile) for percentile in _GRID_PERCENTILES]
    jobs.extend(("centers", float(count)) for count in _GRID_CENTERS)
    jobs.append(("compact", 0.0))
    jobs.append(("full", 0.0))
    worker_count = wav_worker_count(len(jobs), workers)
    if worker_count == 1:
        folded = [_run_grid_job(rows, kind, value) for kind, value in jobs]
    else:
        context = multiprocessing.get_context("spawn")
        executor = ProcessPoolExecutor(max_workers=worker_count, mp_context=context)
        failed = False
        try:
            futures = [executor.submit(_run_grid_job, rows, kind, value) for kind, value in jobs]
            folded = [future.result() for future in futures]
        except Exception:
            failed = True
            raise
        finally:
            shutdown_executor(executor, failed=failed)
    percentiles: dict[str, dict] = {}
    centers: dict[str, dict] = {}
    compact: dict | None = None
    full: dict | None = None
    for (kind, value), predictions in zip(jobs, folded):
        counts = _grid_counts(predictions, truth)
        if kind == "percentile":
            percentiles[str(int(value))] = counts
        elif kind == "centers":
            centers[str(int(value))] = counts
        elif kind == "compact":
            compact = counts
        elif kind == "full":
            full = counts
        else:
            unexpected: Never = kind
            raise AssertionError(unexpected)
    if compact is None:
        raise AssertionError("compact vector missing from diagnostic grid")
    if full is None:
        raise AssertionError("full vector missing from diagnostic grid")
    compact["label"] = "diagnostic"
    compact["features"] = list(COMPACT_AUDIO_FEATURES)
    full["label"] = "diagnostic"
    full["features"] = list(AUDIO_FEATURES)
    return _scrub_nonfinite(
        {
            "label": "diagnostic",
            "percentiles": percentiles,
            "centers": centers,
            "compact_vector": compact,
            "full_vector": full,
        }
    )


def _grid_line(label: str, counts: dict) -> str:
    piston = counts.get("piston") or {}
    return (
        f"{label}: right {int(counts.get('right') or 0)} "
        f"wrong {int(counts.get('wrong') or 0)} "
        f"unknown {int(counts.get('unknown') or 0)} "
        f"accepted accuracy {_format_rate(counts.get('accepted_accuracy'))} "
        f"all-recording accuracy {_format_rate(counts.get('all_recording_accuracy'))} "
        f"piston right {int(piston.get('right') or 0)} "
        f"wrong {int(piston.get('wrong') or 0)} "
        f"unknown {int(piston.get('unknown') or 0)}"
    )


def _append_prediction_debug(lines: list[str], scope: dict) -> None:
    debug = scope.get("debug")
    if not isinstance(debug, dict):
        return
    lines.append("#### Post-cutoff debug")
    lines.append("")
    calls = debug.get("calls") if isinstance(debug.get("calls"), dict) else {}
    loho = calls.get("leave_one_hex_out") if isinstance(calls.get("leave_one_hex_out"), dict) else {}
    lines.append("Calls, leave-one-hex-out truth to candidate:")
    for model in ("audio", "telemetry"):
        block = loho.get(model) if isinstance(loho.get(model), dict) else {}
        lines.append(
            f"- {model}: right {int(block.get('right') or 0)} "
            f"wrong {int(block.get('wrong') or 0)} "
            f"unknown {int(block.get('unknown') or 0)}"
        )
        confusion = block.get("confusion") if isinstance(block.get("confusion"), dict) else {}
        for truth_name, targets in confusion.items():
            if not isinstance(targets, dict):
                continue
            listed = ", ".join(f"{candidate} {count}" for candidate, count in targets.items())
            lines.append(f"- {model} {truth_name} -> {listed}")
    accepted = calls.get("open_set_accepted_as") if isinstance(calls.get("open_set_accepted_as"), dict) else {}
    lines.append("Open-set accepted_as:")
    unsupported = accepted.get("unsupported") if isinstance(accepted.get("unsupported"), dict) else {}
    if unsupported:
        listed = ", ".join(f"{name} {count}" for name, count in unsupported.items())
        lines.append(f"- unsupported: {listed}")
    else:
        lines.append("- unsupported: none")
    for item in accepted.get("leave_one_class") or []:
        if not isinstance(item, dict):
            continue
        counts = item.get("accepted_as") if isinstance(item.get("accepted_as"), dict) else {}
        listed = ", ".join(f"{name} {count}" for name, count in counts.items()) if counts else "none"
        lines.append(f"- hold out {item.get('held_out')}: {listed}")
    lines.append("")
    margins = debug.get("margins") if isinstance(debug.get("margins"), dict) else {}
    lines.append(
        "Margins, accepted wrong audio calls: "
        f"{int(margins.get('within_10_percent') or 0)} of {int(margins.get('accepted_wrong') or 0)} "
        "have a second center within 10% of the nearest distance, "
        f"median margin {_format_rate(margins.get('median_margin'))}, "
        f"median radius ratio {_format_rate(margins.get('median_radius_ratio'))}."
    )
    lines.append("")
    shift = debug.get("center_shift") if isinstance(debug.get("center_shift"), dict) else {}
    lines.append("Center shift, diagnostic, not the fold-local center:")
    hexes = shift.get("hexes") if isinstance(shift.get("hexes"), list) else []
    if not hexes:
        lines.append("- none")
    for item in hexes[:5]:
        if not isinstance(item, dict):
            continue
        lines.append(
            f"- {item.get('hex')} {item.get('family')} shift {float(item.get('shift') or 0):.3f} "
            f"passes {item.get('passes')}"
        )
    lines.append("")
    contrast = debug.get("feature_contrast") if isinstance(debug.get("feature_contrast"), dict) else {}
    medians = contrast.get("miss_medians") if isinstance(contrast.get("miss_medians"), dict) else {}
    centers = contrast.get("diagnostic_raw_centers") if isinstance(contrast.get("diagnostic_raw_centers"), dict) else {}
    lines.append("Feature contrast, hex-out audio miss medians beside diagnostic raw centers:")
    miss_families = [str(family) for family in medians]
    center_families = [str(family) for family in centers]
    header = [f"{family} miss median" for family in miss_families]
    header.extend(f"{family} center" for family in center_families)
    lines.append("| feature | " + " | ".join(header) + " |")
    lines.append("| --- | " + " | ".join("---" for _ in header) + " |")
    for name in AUDIO_FEATURES:
        cells: list[str] = []
        for family in miss_families:
            column = medians.get(family)
            value = column.get(name) if isinstance(column, dict) else None
            cells.append("" if value is None else f"{float(value):.3f}")
        for family in center_families:
            column = centers.get(family)
            value = column.get(name) if isinstance(column, dict) else None
            cells.append("" if value is None else f"{float(value):.3f}")
        lines.append("| " + name + " | " + " | ".join(cells) + " |")
    lines.append("")
    grid = scope.get("diagnostic_grid")
    if not isinstance(grid, dict):
        return
    lines.append("Diagnostic grid, not a headline:")
    lines.append("")
    percentile_rows = grid.get("percentiles") if isinstance(grid.get("percentiles"), dict) else {}
    for percentile in ("90", "95", "99"):
        counts = percentile_rows.get(percentile)
        if isinstance(counts, dict):
            lines.append(_grid_line(f"percentile {percentile}", counts))
    center_rows = grid.get("centers") if isinstance(grid.get("centers"), dict) else {}
    for count in ("1", "2", "3", "4"):
        counts = center_rows.get(count)
        if isinstance(counts, dict):
            lines.append(_grid_line(f"centers {count}", counts))
    compact = grid.get("compact_vector")
    if isinstance(compact, dict):
        lines.append(_grid_line("compact vector", compact))
    full = grid.get("full_vector")
    if isinstance(full, dict):
        lines.append(_grid_line("full vector", full))
    lines.append("")


def _append_scope_section(lines: list[str], heading: str, scope: object) -> None:
    lines.append(heading)
    lines.append("")
    if not isinstance(scope, dict):
        lines.append("no score")
        lines.append("")
        return
    lines.append(str(scope.get("reason") or scope.get("result") or "no score"))
    lines.append("")
    if scope.get("result") != "scored":
        lines.append("no score")
        lines.append("")
        return
    splits = scope.get("splits")
    for split_name, label in (
        ("leave_one_hex_out", "leave-one-hex-out"),
        ("leave_one_day_out", "leave-one-day-out"),
    ):
        branch = splits.get(split_name) if isinstance(splits, dict) else None
        for model in ("audio", "telemetry"):
            metrics = branch.get(model) if isinstance(branch, dict) else "not run"
            lines.append(f"{label} {model}: {_format_closed_detail(metrics)}")
            by_class = metrics.get("by_class") if isinstance(metrics, dict) else None
            if isinstance(by_class, dict):
                for family, class_metrics in by_class.items():
                    lines.append(f"{label} {model} {family}: {_format_closed_detail(class_metrics)}")
    lines.append("")
    if heading.startswith("### Current"):
        diagnostics = scope.get("radius_diagnostics")
        if isinstance(diagnostics, dict):
            lines.append(
                "Post-cutoff reject diagnostics "
                f"(zero-radius {int(diagnostics.get('zero_radius_count') or 0)}, "
                f"undefined-ratio {int(diagnostics.get('undefined_ratio_count') or 0)})."
            )
            curve = diagnostics.get("threshold_curve")
            if isinstance(curve, dict):
                for family, points in curve.items():
                    if not isinstance(points, list):
                        continue
                    current = next((point for point in points if point.get("multiplier") == 1.0), None)
                    if not isinstance(current, dict):
                        continue
                    lines.append(
                        f"- {family} radius multiplier 1.0: "
                        f"known coverage {_format_rate(current.get('known_coverage'))}, "
                        f"accepted accuracy {_format_rate(current.get('accepted_accuracy'))}, "
                        f"held-out false accept {_format_rate(current.get('held_out_false_accept_rate'))}, "
                        f"held-out unknown {_format_rate(current.get('held_out_unknown_rate'))}"
                    )
            lines.append("")
        bands = scope.get("by_altitude")
        if isinstance(bands, dict) and bands:
            lines.append("Leave-one-hex-out audio by altitude band:")
            lines.append("")
            for name, metrics in bands.items():
                lines.append(f"- {name}: {format_scores(metrics)}")
            lines.append("")
        _append_prediction_debug(lines, scope)


def render_run_markdown(records: list[dict]) -> str:
    lines = [
        "# Classifier runs",
        "",
        "Engine-family prototypes from scale-free motor features, with a telemetry baseline and a reject option. Identity fields are not inputs.",
        "",
        "| run_utc | takes | date_range | fence | wavs_opened | clean | class_counts_by_hex | leave_one_hex_out audio | leave_one_hex_out telemetry | leave_one_day_out audio | leave_one_day_out telemetry | open_set | telemetry_support | clean_take_ids | result |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for record in records:
        splits = record.get("splits")
        result = record.get("result")
        if result == "no score":
            audio_hex = audio_day = track_hex = track_day = open_set = "no score"
        else:
            audio_hex = _cell(splits, "leave_one_hex_out", "audio")
            track_hex = _cell(splits, "leave_one_hex_out", "telemetry")
            audio_day = _cell(splits, "leave_one_day_out", "audio")
            track_day = _cell(splits, "leave_one_day_out", "telemetry")
            open_set = format_open_set(record.get("open_set"))
        lines.append(
            "| {utc} | {takes} | {dates} | {fence} | {wavs} | {clean} | {counts} | {audio_hex} | {track_hex} | {audio_day} | {track_day} | {open_set} | {support} | {ids} | {result} |".format(
                utc=record.get("run_utc") or "",
                takes=record.get("takes", 0),
                dates=record.get("date_range") or "",
                fence=record.get("fence") or "",
                wavs=record.get("wavs_opened", 0),
                clean=record.get("clean_count", 0),
                counts=record.get("class_counts_by_hex") or "",
                audio_hex=audio_hex,
                track_hex=track_hex,
                audio_day=audio_day,
                track_day=track_day,
                open_set=open_set,
                support=(record.get("telemetry_support") or {}).get("result") or "no score",
                ids=_ids(record),
                result=_history_result(record),
            )
        )
    latest = records[-1] if records else {}
    lines.extend(["", f"## {latest.get('run_utc') or 'latest'}", ""])
    lines.append(str(latest.get("reason") or latest.get("result") or ""))
    lines.append("")
    if latest.get("data_note"):
        lines.append(str(latest["data_note"]))
        lines.append("")
    if _protocol_key(latest) is None:
        lines.append("Legacy mixed diagnostic. This run has no acquisition-era split.")
        lines.append("")
    else:
        lines.append(
            "Closed-set unknown is a rejected prediction. "
            "Accepted accuracy is right/(right+wrong). "
            "All-recording accuracy is right/(right+wrong+unknown+missing)."
        )
        lines.append("")
        lines.append(
            f"Acquisition cutoff {latest.get('acquisition_cutoff_utc')} "
            f"headline {latest.get('headline_scope')}."
        )
        lines.append("")
        eras = latest.get("by_acquisition_era") if isinstance(latest.get("by_acquisition_era"), dict) else {}
        _append_scope_section(lines, "### Current post-cutoff", eras.get("post_cutoff"))
        _append_scope_section(lines, "### Historical pre-cutoff", eras.get("pre_cutoff"))
        lines.append("### Diagnostic only")
        lines.append("")
        lines.append("Scope mixed_diagnostic is diagnostic only and is not the current score.")
        lines.append("")
        _append_scope_section(lines, "#### Mixed diagnostic", latest.get("diagnostic_mixed"))
    support = latest.get("telemetry_support") or {}
    lines.append(str(support.get("text") or "Telemetry support check: no score. This check is not an accuracy."))
    lines.append("")
    lines.append(f"Compared with the previous row: {latest.get('compared_with_previous') or 'No previous row.'}")
    lines.append("")
    dirty = latest.get("dirty_reasons") or {}
    if dirty:
        listed = ", ".join(f"{name} {count}" for name, count in sorted(dirty.items()))
        lines.append(f"Dirty takes: {latest.get('dirty_count', 0)} ({listed}). They are not in the clean accuracy.")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _jsonable(value: object) -> object:
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, np.floating):
        return float(value)
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, Path):
        return str(value)
    return value


def write_run_log(out_dir: Path, record: dict) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "classifier_run.json"
    history: list[dict] = []
    if json_path.is_file():
        try:
            previous = json.loads(json_path.read_text())
        except json.JSONDecodeError:
            previous = {}
        if isinstance(previous, dict):
            stored = previous.get("history")
            if isinstance(stored, list):
                history = [item for item in stored if isinstance(item, dict)]
    current = dict(record)
    current["schema_version"] = SCHEMA_VERSION
    prior = history[-1] if history else None
    current["compared_with_previous"] = compare_runs(prior, current)
    history.append(current)
    payload = {"schema_version": SCHEMA_VERSION, "latest": current, "history": history}
    json_path.write_text(json.dumps(_jsonable(payload), indent=2) + "\n")
    markdown_path = out_dir / "classifier_run.md"
    markdown_path.write_text(render_run_markdown(history))
    return markdown_path


def prediction_log_is_blind(predictions: list[dict]) -> bool:
    allowed = set(_PREDICTION_KEYS) | {"status"}
    return all(set(prediction) <= allowed for prediction in predictions)
