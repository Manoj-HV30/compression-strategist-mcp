#!/usr/bin/env python3
"""Run an offline, end-to-end demo through the real MCP stdio protocol.

    python examples/demo.py
    python examples/demo.py --output ./my-compression-demo

Install the project first (for example: pip install -e '.[dev]'). This demo
uses synthetic schedules, built-in Python codecs, and zero model/API calls.
"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def make_corpus(root: Path) -> dict[str, bytes]:
    """Two related schedule exports with shared stops, trips and vocabulary."""
    files = {}
    for day in ("weekday", "weekend"):
        rows = ["trip_id,route_id,stop_id,arrival_time,departure_time,service\n"]
        for trip in range(80):
            for stop in range(24):
                minute = 360 + trip * 7 + stop * 3 + (5 if day == "weekend" else 0)
                stamp = f"{minute // 60:02d}:{minute % 60:02d}:00"
                rows.append(f"trip_{trip:04d},route_{trip % 8:02d},stop_{stop:03d},{stamp},{stamp},{day}\n")
        files[day + ".csv"] = "".join(rows).encode("utf-8")
    for name, data in files.items():
        (root / name).write_bytes(data)
    return files


async def run_demo(root: Path) -> None:
    files = make_corpus(root)
    paths = list(files)
    total = sum(map(len, files.values()))
    print(f"Created two related schedule files: {total:,} original bytes.", flush=True)
    print("Starting Compression Strategist over MCP stdio; all steps run locally.", flush=True)
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "strategist.server", "--root", str(root)],
        env={"COMPRESSION_STRATEGIST_ALLOW_REMOTE": "0"},
    )
    with (root / "server.log").open("w", encoding="utf-8") as log:
        async with stdio_client(params, errlog=log) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()

                async def call(name: str, **args) -> dict:
                    result = await session.call_tool(name, args)
                    if result.isError:
                        raise RuntimeError(f"MCP tool {name} failed; see {root / 'server.log'}")
                    if result.structuredContent is not None:
                        return result.structuredContent
                    return json.loads(next(c.text for c in result.content if c.type == "text"))

                inspected = await call("inspect_corpus", paths=paths)
                print(f"1/5 inspect_corpus: profiled {len(inspected['files'])} files and loaded strategy catalog.", flush=True)
                related = await call("discover_relationships", paths=paths)
                print(f"2/5 discover_relationships: {len(related['related_pairs'])} related pair(s); "
                      "hypothesis: shared vocabulary should benefit from a shared compression stream.", flush=True)
                report = await call("benchmark_strategy", paths=paths,
                                    strategies=["store", "zlib", "solid-zlib", "lzma", "solid-lzma", "csv-lzma"])
                rows = [r for r in report["results"] if r.get("verified")]
                if not rows:
                    raise RuntimeError("No codec passed exact-byte verification")
                # Full portable artifact size includes the fixed decoder source.
                winner = min(rows, key=lambda r: r["artifact_bytes"])
                print("3/5 benchmark_strategy: every listed candidate passed exact-byte round trip.", flush=True)
                print(f"    {'strategy':<16} {'archive bytes':>14} {'with decoder':>14}", flush=True)
                for row in rows:
                    print(f"    {row['strategy']:<16} {row['archive_bytes']:>14,} {row['artifact_bytes']:>14,}", flush=True)
                strategy = winner["strategy"]
                verified = await call("verify_lossless", paths=paths, strategy=strategy)
                if not verified.get("verified"):
                    raise RuntimeError("Winning codec failed verification")
                print(f"4/5 verify_lossless: {strategy} reproduced both files byte for byte.", flush=True)
                exported = await call("export_codec", paths=paths, strategy=strategy, destination="codec")
                print("5/5 export_codec: wrote portable codec.py, archive and manifest.", flush=True)

    # A fresh process runs the exported decoder without importing strategist.
    restored = root / "restored"
    completed = subprocess.run(
        [sys.executable, exported["codec_path"], "unpack", exported["archive_path"], str(restored)],
        cwd=root, capture_output=True, text=True, check=False,
    )
    if completed.returncode:
        raise RuntimeError("Standalone exported decoder failed")
    actual = {p.relative_to(restored).as_posix(): p.read_bytes() for p in restored.rglob("*") if p.is_file()}
    if actual != files:
        raise RuntimeError("Standalone restored bytes differ from the original corpus")
    savings = total - winner["artifact_bytes"]
    percent = savings / total * 100
    print(f"Standalone unpack verified: {len(actual)} files, all bytes identical.", flush=True)
    print(f"Selected {strategy}: {winner['archive_bytes']:,} archive bytes + "
          f"{winner['decoder_bytes']:,} decoder bytes = {winner['artifact_bytes']:,} artifact bytes.", flush=True)
    print(f"Measured artifact savings: {savings:,} bytes ({percent:.1f}%). No model calls.", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output", type=Path, help="Keep inputs, codec and restored files in this NEW directory")
    args = parser.parse_args()
    if args.output is not None:
        root = args.output.absolute()
        root.mkdir(parents=True, exist_ok=False)
        asyncio.run(run_demo(root))
        print(f"Artifacts kept at {root}")
    else:
        with tempfile.TemporaryDirectory(prefix="compression-strategist-demo-") as directory:
            asyncio.run(run_demo(Path(directory)))
        print("Temporary artifacts removed; use --output NEW_DIRECTORY to keep them.")


if __name__ == "__main__":
    main()
