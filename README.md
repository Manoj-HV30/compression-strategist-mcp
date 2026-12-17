# Compression Strategist MCP

I tried Zstd-19 on a 138.6 MB NYC subway timetable. It got the file down to **7.39 MB**. A compression strategy picked by SubQ Savant 1.4 got it down to **91 KB**. Both restored the exact same file.

The timetable has a useful kind of repetition. Two trains can follow the same route ten minutes apart. Every timestamp changes, but the travel time between stops might be identical. A general-purpose compressor can find repeated strings. A timetable codec can store the journey once, then record when each train leaves and where it breaks the pattern.

With **Compression Strategist MCP**, you can point your coding agent at the files you want to compress and ask in plain English.

> Find the smallest lossless archive you can make from `weekday.csv` and `weekend.csv`. Check that I can get both files back exactly, then save the compressor so I can use it again next week.

You don't have to pick a codec or tune compression levels. Your agent can ask [SubQ Savant](https://subq.ai/introducing-subq-savant) what to try. The server tests those strategies locally, restores each archive and picks the **smallest one that reproduces every byte**.

[Try the demo](#quick-start) · [Connect your agent](#connect-an-agent) · [Use Savant](#enable-savant) · [Reproduce the results](#reproduce-the-benchmarks)

## What fits in 4M tokens?

Savant can read an entire small codebase or a collection of rotated logs in **one request**, provided the files fit the context window and the server’s [file limits](#connect-an-agent). That means it can see a log message alongside the code that formats it, or a schema alongside every client generated from it. You can ask which parts repeat across files before deciding how to split them up.

The [MCP planner](strategist/planner.py) sends the selected files together. It asks Savant to point to byte ranges that support each idea, rank the available codecs and explain how to reverse any new transform it proposes. The server can test registered codecs immediately. New algorithms need review and implementation.

For the [MTA subway schedule](https://www.mta.info/developers), the trip IDs in one file connect stop times to routes and service calendars in others. I gave Savant **all seven development files together** in each of two requests. At **3.64 million input tokens per round**, a 1M window would have needed multiple reads or a smaller sample.

1. Savant picked three configurations for a [timetable codec](benchmark/iter_codec.py). The local encoder measured them on 90,924 stop records. The smallest archive was 9,363 bytes.
2. I sent those measurements back with the same files. Savant tried three more configurations. Its best choice grouped trips by stop pattern and trip ID prefix, storing an exact timing template when it appeared at least 12 times. That brought the archive down to **8,832 bytes**.
3. I froze that choice and ran it locally on **2,347,246 stop records**. The resulting archive was **91,247 bytes**. The 138.6 MB evaluation file never went through the model.

## What does it cost to reuse a plan?

Imagine a week of logs from five services. A quick manual review might miss that they all repeat the same long error messages. A local optimizer that tunes each file separately can miss it too. Savant can see the whole batch and suggest compressing the files together. The server measures whether sharing those repeated strings actually saves space.

If it works, run the [exported codec](#reuse-the-exported-codec) on next week's logs. You reuse the strategy and pay the planning cost once. **Packing and restoring files make zero model calls.**

The two Savant calls in the 4M experiment used 7,286,180 input tokens and 6,173 output tokens. At [SubQ's published rates](https://subq.ai/introducing-subq-savant), that works out to **about $0.73 in model costs**. Reuse that plan for 365 daily batches and the planning cost averages **0.2 cents per batch**.

Downloads are where the savings add up. The full timetable saved 7.30 MB per download over Zstd-19. At an illustrative $0.08 per GB, that's $5.84 saved over 10,000 downloads, before CPU, engineering and decoder distribution costs.

I'd try this on recurring transit feeds, telemetry exports or generated client libraries. Check the next few batches against your usual compressor. If the schema changes or the savings disappear, that's when I'd ask Savant to take another look.

## Benchmarks

These charts come from the offline NYC timetable experiment. The MCP server ships a simpler `savant-xz` recipe. The [benchmark runner](benchmark/) uses the specialized codec and checks every restored byte against the original.

![Full NYC schedule compression ratios. Savant 4M plan 1,519×, CSV columns with XZ 163.1×, XZ-9 35.3× and Zstd-19 18.8×.](media/01-compression.png)

### Full context vs. the original 808K sample

The 4M plan produced an archive **17.7% smaller** than the first 1M-budget Savant run and **34.3% smaller** than Ember's six-chunk design. A later run with a different sample did better on both files. The [full replay](#reproduce-the-benchmarks) includes that run.

![Savant and Ember on the full timetable. The 4M plan produced 91,247 bytes, the 808K sample 110,837 and chunked Ember 138,876.](media/02-supplemented.png)

### Does the plan work on new trips?

I filtered out every trip ID in the original base schedule. That left 59,663 IDs and 101.8 MB of records. The same 4M plan compressed them to **79,859 bytes** without another design call.

![Results on new trip IDs. The full Savant plan produced 79,859 bytes, the original 808K sample 93,150 and chunked Ember 115,571.](media/03-new-trips.png)

The compact and chunked designs used earlier codec implementations. The [benchmark manifest](benchmark/manifest.json) records the exact file hashes, candidate settings and archive sizes.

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

For **all three charts**, install the `xz`, `zstd` and `brotli` command-line programs. On Debian or Ubuntu use `sudo apt install xz-utils zstd brotli`. On macOS use `brew install xz zstd brotli`.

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
