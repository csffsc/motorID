#!/usr/bin/env python3
"""Open-set engine-family prototypes from a motorID pass table.

Rebuilds the pass table, screens clean takes, and scores leave-one-hex-out
and leave-one-day-out prototypes. Does not call a hosted audio API.
Embeddings, ICAO-type heads, fine-tuning, and tail-number classes are human decisions.
"""

import argparse
import json
import sqlite3
from pathlib import Path

from motorid_features.build import build
from motorid_features.classify import evaluate_rows, write_run_log
from motorid_features.progress import Progress


def load_passes(path: Path) -> list[dict]:
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in connection.execute("SELECT * FROM passes ORDER BY take_id")]
    finally:
        connection.close()


def run(
    db: Path,
    wav_dir: Path,
    out: Path,
    reuse: bool = False,
    fetch=None,
) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    progress = Progress()
    passes_path = out / "passes.sqlite"
    if reuse and passes_path.is_file():
        progress.update("reading pass table", 0, 1, passes_path.name)
        rows = load_passes(passes_path)
        progress.update("reading pass table", 1, 1, f"{len(rows)} passes")
        rebuilt = False
    else:
        build(db, out, fetch=fetch, wav_dir=wav_dir if wav_dir.is_dir() else None, progress=progress)
        rows = load_passes(passes_path)
        rebuilt = True

    progress.update("scoring", 0, 1, "engine family")

    prediction_path = out / "predictions.jsonl"
    wrote_predictions = False

    def write_predictions(predictions: list[dict]) -> None:
        nonlocal wrote_predictions
        with prediction_path.open("w") as handle:
            for prediction in predictions:
                handle.write(json.dumps(prediction) + "\n")
        wrote_predictions = True

    record = evaluate_rows(rows, prediction_writer=write_predictions)
    progress.update("scoring", 1, 1, str(record.get("result") or ""))
    progress.close()
    record["predictions_path"] = str(prediction_path) if wrote_predictions else None
    record["database"] = str(db)
    record["wav_dir"] = str(wav_dir)
    record["pass_table"] = "reused" if not rebuilt else "rebuilt"
    if record["wavs_opened"] == 0:
        record["data_note"] = (
            "No wav files were opened. Motor features were not measured. The result is no score."
        )
    write_run_log(out, record)
    return record


def main() -> None:
    parser = argparse.ArgumentParser(description="Classify engine family from motor features")
    parser.add_argument("--db", type=Path, required=True, help="Source SQLite database")
    parser.add_argument("--wav-dir", type=Path, required=True, help="Directory of take wav files")
    parser.add_argument("--out", type=Path, default=Path("out"), help="Output directory")
    parser.add_argument(
        "--reuse",
        action="store_true",
        help="Score the existing out/passes.sqlite instead of rebuilding it",
    )
    args = parser.parse_args()
    if not args.db.is_file():
        raise SystemExit(f"database not found: {args.db}")
    record = run(args.db, args.wav_dir, args.out, reuse=args.reuse)
    print(record["result"])
    if record.get("reason"):
        print(record["reason"])
    support = record.get("telemetry_support") or {}
    if support.get("text"):
        print(support["text"])
    print(args.out / "classifier_run.md")


if __name__ == "__main__":
    main()
