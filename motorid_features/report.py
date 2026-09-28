"""Quality report for one pass build. No classifier scores."""

from collections import Counter
from datetime import datetime, timezone

from geofence import ALTITUDE_BREACH_FT, FENCE_RADIUS_KM

from motorid_features.train_gate import training_block_reason


def _fmt(value: object, digits: int = 2) -> str:
    if value is None:
        return ""
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def _counts(rows: list[dict], key: str) -> str:
    counter = Counter(row.get(key) if row.get(key) not in (None, "") else "(empty)" for row in rows)
    parts = [f"{name} {count}" for name, count in counter.most_common()]
    return ", ".join(parts) if parts else "none"


def render(
    rows: list[dict],
    profile: dict[str, int],
    db_path: str,
    built_at: datetime | None = None,
) -> str:
    stamp = (built_at or datetime.now(timezone.utc)).isoformat()
    wavs = sum(1 for row in rows if row.get("wav_resolved"))
    named = sum(1 for row in rows if row.get("wav_path"))
    full_scale = sum(1 for row in rows if row.get("audio_range") is not None and float(row["audio_range"]) >= 1.99)
    resolved = sum(1 for row in rows if row.get("label_resolved"))
    offsets = [row["filename_clock_offset_s"] for row in rows if row.get("filename_clock_offset_s") is not None]
    delays = [float(row["queue_delay_s"]) for row in rows if row.get("queue_delay_s") is not None]
    fences = sorted({(row.get("fence_radius_km"), row.get("altitude_breach_ft")) for row in rows})
    reason = training_block_reason(rows)
    lines = [
        "# MotorID pass quality",
        "",
        f"Built {stamp} from `{db_path}`.",
        "",
        "## Database",
        "",
    ]
    for name, count in profile.items():
        lines.append(f"- `{name}`: {count} rows")
    lines.extend(
        [
            "",
            "## Takes",
            "",
            f"- {len(rows)} takes, {len({row.get('icao24') for row in rows})} distinct ICAO.",
            f"- Emitter category: {_counts(rows, 'category')}.",
            f"- Engine family after lookup: {_counts(rows, 'engine_family')}.",
            f"- Labels resolved: {resolved} of {len(rows)}."
            + (" Unresolved rows stay in the pass table." if resolved < len(rows) else ""),
            f"- Wav path present: {named}. File opened: {wavs}.",
            f"- `audio_range` at full scale (>= 1.99): {full_scale}.",
            "",
            "## Clock and queue",
            "",
        ]
    )
    if offsets:
        lines.append(f"- Filename clock offset versus `started_at`: {_fmt(offsets[0], 0)} s on every named take.")
    else:
        lines.append("- No filename timestamps to compare with `started_at`.")
    if delays:
        late = sum(1 for delay in delays if delay > 5)
        lines.append(
            f"- Queue delay after removing that offset: min {_fmt(min(delays), 1)} s, "
            f"median {_fmt(sorted(delays)[len(delays) // 2], 1)} s, max {_fmt(max(delays), 1)} s. "
            f"{late} takes start more than 5 s after the breach."
        )
    lines.extend(["", "## Geometry", ""])
    grounds = [float(row["cpa_ground_km"]) for row in rows if row.get("cpa_ground_km") is not None]
    if grounds:
        lines.append(
            f"- Closest-approach ground distance: min {_fmt(min(grounds))} km, max {_fmt(max(grounds))} km."
        )
    corrs = [float(row["level_vs_range_corr"]) for row in rows if row.get("level_vs_range_corr") is not None]
    if corrs:
        lines.append(
            f"- Level versus slant range correlation on {len(corrs)} takes "
            f"(negative means louder when closer): "
            + ", ".join(_fmt(value) for value in corrs)
            + "."
        )
    else:
        lines.append("- Level versus slant range was not computed. Wav files were not opened.")
    lines.extend(
        [
            "",
            "## Fence drift",
            "",
            f"- Live `geofence.py` is {FENCE_RADIUS_KM} km / {ALTITUDE_BREACH_FT} ft.",
            f"- Takes in this database store: {', '.join(f'{radius} km / {alt} ft' for radius, alt in fences)}.",
            "",
            "## Passes",
            "",
            "| take | icao | callsign | category | engine | cpa km | alt ft | gs kt | queue s | wav |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for row in rows:
        lines.append(
            "| {take} | {icao} | {callsign} | {category} | {engine} | {cpa} | {alt} | {gs} | {queue} | {wav} |".format(
                take=row.get("take_id"),
                icao=row.get("icao24") or "",
                callsign=(row.get("callsign") or row.get("lookup_registration") or "").strip(),
                category=row.get("category") or "",
                engine=row.get("engine_family") or "",
                cpa=_fmt(row.get("cpa_ground_km")),
                alt=_fmt(row.get("cpa_alt_ft"), 0),
                gs=_fmt(row.get("cpa_gs_kt"), 0),
                queue=_fmt(row.get("queue_delay_s"), 1),
                wav="open" if row.get("wav_resolved") else ("missing" if row.get("wav_path") else "none"),
            )
        )
    unresolved = [row for row in rows if not row.get("label_resolved")]
    lines.extend(["", "## Labels", ""])
    if unresolved:
        listed = ", ".join(
            f"{row.get('icao24')} ({row.get('lookup_error') or 'unresolved'})" for row in unresolved
        )
        lines.append(f"- Unresolved: {listed}.")
    else:
        lines.append("- Every take resolved to an engine family.")
    lines.extend(
        [
            "- Emitter category is kept as its own column. It is not used as the engine label.",
            "- `derived.lookup_hit` on the source rows is unchanged. Lookup results are `lookup_*` columns.",
            "",
            "## Training",
            "",
        ]
    )
    if reason is None:
        lines.append("- The training gate is open. This build still does not fit a model.")
    else:
        lines.append(f"- Not trained. {reason}")
    lines.append("")
    return "\n".join(lines)
