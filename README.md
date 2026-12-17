# Compression Strategist MCP

Give your coding agent a batch of files. It can compare lossless compression strategies, verify the restored bytes and export a reusable command-line compressor. The server runs locally over MCP stdio. Optional planning with **SubQ Savant 1.4** lets the model inspect related files together in its 4M-token context window.

[Quick start](#quick-start) · [Connect an agent](#connect-an-agent) · [Enable Savant](#enable-savant) · [Benchmarks](#benchmarks) · [Reproduce](#reproduce-the-benchmarks)

## Quick start

Use Python 3.11 or newer on Linux or macOS. From the cloned repository, run the offline demo. No API key is required.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/python examples/demo.py --output .demo
```

The demo creates `weekday.csv` and `weekend.csv`, starts a real MCP session, compares strategies and exports the smallest verified package to `.demo/codec/`. It restores both files in a separate process and checks every byte. For another run, use a new output directory or omit `--output` for a temporary workspace.

## Connect an agent

Your client launches the server. Use the demo directory first, then point `--root` at a dedicated directory containing your own data. The server accepts 1–128 explicit relative file paths, up to 8 MiB per file and 16 MiB total. It rejects symlinks, globs and paths outside the root.

### Codex

Run these commands from the repository root after the quick start.

```sh
codex mcp add compression -- "$PWD/.venv/bin/compression-strategist" --root "$PWD/.demo"
codex mcp list
```

### Other MCP clients

For clients that accept an `mcpServers` configuration, replace both absolute paths below. In a client with a setup form, choose **stdio** and enter the same command and arguments.

```json
{
  "mcpServers": {
    "compression": {
      "command": "/absolute/path/to/repo/.venv/bin/compression-strategist",
      "args": ["--root", "/absolute/path/to/repo/.demo"]
    }
  }
}
```

Reload your client and try this prompt with the demo files.

> Use the compression MCP server offline. Inspect weekday.csv and weekend.csv together. Compare Zstandard, shared-stream compression and CSV column compression. Show archive size, decoder size and restore time. Verify the smallest archive byte for byte and export its codec to release-01.

### Reuse the exported codec

Use the demo's exported codec to compress another directory. The example uses the restored copies as a test batch. Keep the whole codec folder together and use fresh destination paths.

```sh
.venv/bin/python .demo/codec/codec.py pack .demo/restored .demo/next.cstrat
.venv/bin/python .demo/codec/codec.py unpack .demo/next.cstrat .demo/check
diff -r .demo/restored .demo/check
```

Packing and unpacking require no model calls. Zstandard recipes need the Python `zstandard` package or a local `zstd` executable. The archive preserves relative paths and file bytes. Keep backups of permissions, timestamps and empty directories separately.

## Enable Savant

Remote planning is optional. One remote design call sends all selected files, their relative names, your goal and feedback to SubQ. Review the files first. The request may incur charges. Keep credentials outside the data directory and source control.

Set `SUBQ_API_KEY` in the client environment using your secret manager. Set `COMPRESSION_STRATEGIST_ALLOW_REMOTE=1` there as well. For Codex, add the following inside the existing `[mcp_servers.compression]` table in `~/.codex/config.toml` and restart the client from that environment.

```toml
env_vars = ["SUBQ_API_KEY", "COMPRESSION_STRATEGIST_ALLOW_REMOTE"]
tool_timeout_sec = 900
```

Other clients can pass these two environment variables to the server process. Each remote request also requires `allow_remote=true` in the tool call.

> I authorize one remote design_strategy call with allow_remote=true for weekday.csv and weekend.csv. Ask Savant to suggest strategies based on shared patterns. Benchmark the suggested built-in strategies locally and verify the winner.

Each design call sends the entire selection in one prompt. The server rejects prompts estimated above 3.8M input tokens. To refine the plan, pass measured sizes and timings as `feedback` in another authorized call. The server executes only registered strategies. Novel proposals require implementation and review.

## MCP tools

| Tool | Purpose |
|---|---|
| `inspect_corpus` | Check file sizes, limits and available strategies |
| `discover_relationships` | Find exact duplicates and sampled shared content |
| `design_strategy` | Request local suggestions or opt into Savant planning |
| `benchmark_strategy` | Measure archive sizes, decoder overhead and timings |
| `verify_lossless` | Restore the files and compare bytes and SHA-256 hashes |
| `estimate_savings` | Compare storage and compute costs under your assumptions |
| `export_codec` | Save a verified codec, manifest and sample archive in a new directory |

## Benchmarks

**NYC subway timetable · 138,577,692 bytes → 91,247 bytes · 1,519× lossless compression**

These measurements come from a separate offline timetable experiment. The MCP server ships a smaller `savant-xz` recipe. The large-file experiment used a specialized codec outside the server’s file size limits.

Savant read seven development files in each of two 3.64M-token planning rounds. It proposed three configurations, received their measured sizes and proposed three more. The smallest verified development archive set the plan for both evaluations. Local software compressed the files and restored every byte.

### Conventional compressors on the full timetable

| Strategy | Archive bytes | Compression ratio |
|---|---:|---:|
| Savant 1.4 4M plan | 91,247 | 1,518.7× |
| CSV columns + XZ | 849,406 | 163.1× |
| XZ-9 | 3,921,988 | 35.3× |
| Zstd-19 | 7,388,735 | 18.8× |

### Savant and Ember timetable strategies

Both columns show archive bytes. The full timetable contains 2,347,246 stop records. The second column of results covers a 101,844,392-byte subset with 59,663 trip IDs absent from the base schedule.

| Planning strategy | Full timetable | New trip IDs |
|---|---:|---:|
| Savant 1.4 · 4M window | 91,247 | 79,859 |
| Savant 1.4 · 1M window, 808K input | 110,837 | 93,150 |
| Savant 1.4 · 1M window, 558K input | 86,767 | 76,020 |
| Savant 1.4 · earlier compact design | 237,726 | 191,625 |
| Ember 1.1 · compact design | 370,693 | 281,098 |
| Ember 1.1 · six chunks and synthesis | 138,876 | 115,571 |

The 4M plan produced a 17.7% smaller full archive than the 808K run and a 34.3% smaller one than Ember's chunked design. The 558K run produced the smallest archive in this table. The compact and chunked designs used earlier codec implementations.

## Reproduce the benchmarks

Run from the repository root on Linux or macOS with Python 3.11+. The replay uses the recorded plans and local encoders. It requires no MCP client, API key or live model requests.

**Inputs.** Use the companion file `nyc-benchmark-inputs.zip` (24.3 MiB). It contains the original MTA GTFS snapshots `subway.zip` and `supplemented.zip`. These are distributed separately from the source. The live MTA URLs rotate. The [manifest](benchmark/manifest.json) records the source URLs, SHA-256 hashes, development plans, prompt fingerprints and expected archive sizes. A different feed fails validation.

From a fresh checkout, put the companion ZIP in your downloads directory and run the 4M comparison.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[benchmark]'
.venv/bin/python -m zipfile -e ~/Downloads/nyc-benchmark-inputs.zip .benchmark
.venv/bin/python -m benchmark --output .benchmark/4m.json
```

If you already have both pinned feed ZIPs, use `--data /path/to/folder` instead of extracting the companion ZIP. The runner rebuilds the development table from routes 4, 5, 6 and 6X, measures all six saved Savant plans and selects the smallest verified archive. Expect **8,832 bytes** on development, **91,247 bytes** on the supplemented feed and **79,859 bytes** for trips absent from the base feed.

For **all rows in both tables**, install the `xz`, `zstd` and `brotli` command-line programs. On Debian or Ubuntu use `sudo apt install xz-utils zstd brotli`. On macOS use `brew install xz zstd brotli`.

```sh
.venv/bin/python -m benchmark --all --output .benchmark/all.json
```

The full run checks 18 development candidates and 15 evaluation archives. It can take tens of minutes. The default is one worker. Use `--jobs 2` to run two evaluations in parallel if memory permits, or `--strategy ember-chunked` to isolate one method. Run `.venv/bin/python -m benchmark --help` for all options.

Every archive is decoded and compared byte for byte with its input. The JSON report includes timings, compression ratios and hashes. A size or archive hash mismatch exits with a nonzero status even when the restored bytes match. Native compressor versions can affect the output. The reference environment used Python 3.14, Python zstandard 0.26.0, Brotli 1.2.1 (Python and CLI), XZ 5.8.4 and the Zstandard 1.6.0 CLI.

The earlier compact Savant recipe replays the structured mode selected on both snapshots. It uses the Brotli CLI to match the original bitstream and skips timing the discarded whole-file fallback. The benchmark measures the saved compression strategies. It does not regenerate model proposals or measure API latency.

## Development

```sh
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m pytest -q
```

The tests run offline with simulated provider responses.
# compression-strategist-mcp
