#!/usr/bin/env python3
"""Build the motorID pass table and quality report. Does not train a model."""

import argparse
from pathlib import Path

from motorid_features.build import build


def main() -> None:
    parser = argparse.ArgumentParser(description="Build pass features from motorid.sqlite")
    parser.add_argument("--db", type=Path, default=Path("motorid.sqlite"), help="Source SQLite database")
    parser.add_argument("--out", type=Path, default=Path("out"), help="Directory for passes.sqlite and the report")
    args = parser.parse_args()
    if not args.db.is_file():
        raise SystemExit(f"database not found: {args.db}")
    summary = build(args.db, args.out)
    print(
        f"takes={summary['takes']} frames={summary['frames']} columns={summary['columns']}"
    )
    print(summary["report_path"])
    if summary["training_block_reason"]:
        print(f"not trained: {summary['training_block_reason']}")


if __name__ == "__main__":
    main()
