"""Rebuild the NYC timetable benchmark from the recorded strategy choices."""

import argparse
import json
import platform
import shutil
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import brotli
import zstandard

from .inputs import MANIFEST, load
from .verify import evaluate, trial


def select(data, strategy, rounds, measurements):
    """Re-score every development trial. Ties keep the earliest candidate."""
    choices = []
    for number, batch in enumerate(rounds, 1):
        for candidate in batch["candidates"]:
            expected = {
                "bytes": candidate["bytes"],
                "sha256": candidate["archive_sha256"],
            }
            result = evaluate(data, strategy, expected, candidate["plan"])
            measurements.append(
                {
                    "split": "development",
                    "round": number,
                    "candidate": candidate["name"],
                    **result,
                }
            )
            choices.append((result["archive_bytes"], candidate))
    size, best = min(choices, key=lambda pair: pair[0])
    print(
        f"{strategy}: {best['name']} selected on development ({size:,} bytes)",
        flush=True,
    )
    return best["plan"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--data",
        type=Path,
        default=Path(".benchmark"),
        help="Directory containing the two feed ZIPs",
    )
    methods = parser.add_mutually_exclusive_group()
    methods.add_argument("--all", action="store_true", help="Run all README rows")
    methods.add_argument(
        "--strategy",
        choices=list(MANIFEST["expected"]["supplemented"]),
        default="savant-4m",
    )
    parser.add_argument(
        "--jobs", type=int, default=1, help="Parallel evaluation workers"
    )
    parser.add_argument("--output", type=Path, help="Optional JSON report")
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    strategies = (
        list(MANIFEST["expected"]["supplemented"]) if args.all else [args.strategy]
    )
    for tool, methods_using_tool in [
        ("xz", {"xz9", "csv-columns+xz9"}),
        ("zstd", {"zstd19"}),
        ("brotli", {"savant-compact"}),
    ]:
        if methods_using_tool.intersection(strategies) and not shutil.which(tool):
            parser.error(
                f"Install the {tool} executable for this replay"
            )
    report = {
        "python": platform.python_version(),
        "zstandard": zstandard.__version__,
        "brotli": brotli.__version__,
        "measurements": [],
    }
    rows = report["measurements"]
    plans = {}
    try:
        if set(strategies).intersection(MANIFEST["plans"]):
            dev = load(args.data, "development")
            for strategy in strategies:
                if strategy in MANIFEST["plans"]:
                    plans[strategy] = select(
                        dev, strategy, MANIFEST["plans"][strategy], rows
                    )
            del dev
        # Start the slowest codecs first when running the complete table.
        ordered = sorted(strategies, key=lambda name: name != "savant-compact")
        with ProcessPoolExecutor(max_workers=args.jobs) as pool:
            jobs = [
                pool.submit(trial, args.data, split, name, plans.get(name))
                for name in ordered
                for split, targets in MANIFEST["expected"].items()
                if name in targets
            ]
            for job in as_completed(jobs):
                row = job.result()
                rows.append(row)
                print(
                    f"{row['split']:14} {row['strategy']:17} {row['archive_bytes']:>10,} bytes  "
                    f"{row['ratio']:>9,.2f}x  restored exactly",
                    flush=True,
                )
    except (FileNotFoundError, ValueError) as exc:
        parser.error(str(exc))
    if args.output:
        args.output.write_text(json.dumps(report, indent=2) + "\n")
    mismatches = [r for r in rows if not r["size_match"] or not r["hash_match"]]
    for row in mismatches:
        print(
            f"Mismatch: {row['strategy']} {row.get('candidate', row['split'])}, "
            f"expected {row['expected_bytes']} bytes, got {row['archive_bytes']} bytes, "
            f"archive hash match={row['hash_match']}",
            file=sys.stderr,
        )
    if mismatches:
        return 1
    print(
        f"Verified all {len(rows)} measurements against the pinned archive sizes and SHA-256 hashes."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
