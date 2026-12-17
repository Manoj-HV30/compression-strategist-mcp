"""Read the frozen MTA GTFS snapshots and reconstruct the original splits."""

import csv
import hashlib
import io
import json
from pathlib import Path
from zipfile import ZipFile

MANIFEST = json.loads(Path(__file__).with_name("manifest.json").read_text())


def sha(data):
    return hashlib.sha256(data).hexdigest()


def check(data, spec, label):
    if len(data) != spec["bytes"] or sha(data) != spec["sha256"]:
        raise ValueError(
            f"{label} differs from the pinned snapshot. See README for the exact inputs."
        )
    return data


def read_feed(root, name):
    spec = MANIFEST["feeds"][name]
    path = root / ("subway.zip" if name == "base" else "supplemented.zip")
    if not path.is_file():
        raise FileNotFoundError(
            f"Missing {path}. Unzip the benchmark input package first."
        )
    return ZipFile(io.BytesIO(check(path.read_bytes(), spec, path)))


def select(data, ids, *, include):
    # Both pinned stop_times files are LF-separated, with unquoted IDs in column 1.
    rows = io.BytesIO(data)
    header = next(rows)
    return header + b"".join(
        r for r in rows if (r.partition(b",")[0] in ids) == include
    )


def load(root, split):
    if split == "development":
        with read_feed(root, "base") as feed:
            trips = csv.DictReader(
                io.StringIO(feed.read("trips.txt").decode("utf-8-sig"))
            )
            ids = {
                row["trip_id"].encode()
                for row in trips
                if row["route_id"] in MANIFEST["routes"]
            }
            data = select(feed.read("stop_times.txt"), ids, include=True)
        return check(data, MANIFEST["development"], split)
    with read_feed(root, "update") as feed:
        data = feed.read("stop_times.txt")
    if split == "new_ids":
        with read_feed(root, "base") as feed, feed.open("stop_times.txt") as lines:
            next(lines)
            ids = {row.partition(b",")[0] for row in lines}
        data = select(data, ids, include=False)
    return check(data, MANIFEST["inputs"][split], split)
