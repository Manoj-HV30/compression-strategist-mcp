# Compression Strategist MCP

Use the server for recurring batches of similar data. Choose a strategy on a representative batch, then measure a fresh batch before adopting it. The host agent calls tools over stdio. Only the optional design step sends data to Savant.

## How it works

1. Your MCP client launches the server as a local process and communicates over standard input and output. The server reads selected files under the configured root.
2. The agent inspects the files and looks for repeated blocks and shared structure. You can enable one Savant 1.4 request per design call to analyze the selected corpus together.
3. The server compresses and restores the files locally with registered strategies. It reports archive sizes, timings and verification results. A new algorithm proposed by Savant needs implementation and review before it can run.
4. The agent exports the chosen strategy to a new directory with a sample archive and a reusable Python command-line tool. Later compression and restoration run locally without model calls.

## Try it without credentials

From the checkout, create a virtual environment and run the demo.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/python examples/demo.py
```

The demo launches a real MCP client and server, creates related sample files, benchmarks local strategies, exports a codec and checks the restored files. To keep the results, use `--output` with a new directory.

## Connect a coding agent

Point the server at a dedicated workspace containing only data you want the agent to access. Keep credentials outside it. Use absolute paths for both the executable and the workspace. The client starts the process.

For Codex, add this table to your [MCP configuration](https://developers.openai.com/codex/mcp/). Adjust the paths for your machine.

```toml
[mcp_servers.compression]
command = "/absolute/path/to/file-comp/.venv/bin/compression-strategist"
args = ["--root", "/absolute/path/to/data"]
tool_timeout_sec = 900
```

For clients that use an `mcpServers` JSON object, use the same executable and arguments.

```json
{
  "mcpServers": {
    "compression": {
      "command": "/absolute/path/to/file-comp/.venv/bin/compression-strategist",
      "args": ["--root", "/absolute/path/to/data"]
    }
  }
}
```

Restart the client or reload its MCP configuration. Ask the agent to list the compression tools, then try this prompt with two files in the workspace.

> Stay offline. Inspect monday.csv and tuesday.csv and look for repeated content across them. Compare all applicable strategies. Report the smallest verified archive, the baseline size and the cost in restore time. Export the winner to release-01. Leave the source files untouched.

## Tool guide

Pass an explicit list of workspace-relative filenames as `paths`. Use the same list throughout a comparison. Keep the files unchanged during the run.

Select 1–128 regular files, up to 8 MiB per file and 16 MiB total. Directories, globs, symlinks and paths outside the root are excluded. The server blocks some sensitive filenames and common credential patterns. Review the files yourself before sharing them. Export to a new directory directly under the root.

| Tool | What to do with the result |
| --- | --- |
| `inspect_corpus` | Check the inputs, sizes and available strategies before doing expensive work. |
| `discover_relationships` | Find local evidence of redundancy across files. |
| `design_strategy` | Get local suggestions by default. With remote planning enabled, ask Savant for a shortlist and a new reversible design. |
| `benchmark_strategy` | Compare archive bytes and timings. Omit `strategies` to search the local catalog, or supply selected IDs. |
| `verify_lossless` | Check that the selected `strategy` reproduces the complete input. |
| `estimate_savings` | Compare a candidate with the baseline under your own cost assumptions. |
| `export_codec` | Write a verified codec and sample archive into a new workspace-relative `destination`. |

## Enable Savant planning

First inspect the files locally. Review the entire selection, including any private data inside otherwise ordinary files. A remote call can incur provider charges and discloses the selected data, goal and feedback to SubQ. Configure the server process with `COMPRESSION_STRATEGIST_ALLOW_REMOTE=1` and `SUBQ_API_KEY`. Keep the key in the environment. For Codex, set both in the launching environment and add this line inside the server table.

```toml
env_vars = ["COMPRESSION_STRATEGIST_ALLOW_REMOTE", "SUBQ_API_KEY"]
```

The agent must also pass `allow_remote=true` to `design_strategy`. Keep tool approvals enabled. Example prompt after reviewing the inputs:

> I authorize one Savant call for monday.csv and tuesday.csv only. Optimize for small daily archives. Show which relationships span both files and how the proposed decoder handles exceptions. Benchmark the recommended built-in strategies against the existing baseline locally. Stop before implementing any new code.

Savant receives the corpus in one request along with the executable catalog and ideas from the [strategy catalog](strategist/data/strategies.json). The planner uses UTF-8 for text and Base64 for other bytes. It rejects prompts estimated above 3.8M input tokens using a rough four-bytes-per-token estimate. The provider can still reject a request. No automatic sampling, splitting or retries occur. Check the returned usage for the actual token count when available.

Read `proposal.strategies` for the shortlist, `proposal.evidence` for byte ranges and hashes, and `proposal.novel_design` for the proposed format. The server checks that cited spans exist. Review whether those bytes support each claim. A 4M context window is a capacity limit. Whether a longer input improves a particular result needs a controlled comparison.

There are two paths after planning.

- **Registered strategies** can go straight to the benchmark. Include the existing baseline to see if switching would help.
- **Novel designs** are untrusted specifications. The coding agent can implement a candidate separately, review the inverse and fallback behavior, test malformed inputs and evaluate unseen files. Adding a new executable strategy requires a reviewed engine change. The server never evaluates model-generated code.

For another design iteration, summarize the measured archive sizes, restore times and failures in `feedback`. Each new planning request sends the corpus again and can incur another charge.

## Adoption checklist

- Compare the same files with all headers, dictionaries and indexes included. Budget separately for distributing and retaining the decoder.
- Check restore latency and memory at realistic batch sizes. Repeat timings on the deployment hardware. One successful round trip establishes exactness for that batch only.
- Keep a copy of the original data until independent restoration succeeds. Treat the archive as sensitive as the source. Compression provides no encryption.
- Recheck the strategy on new releases when formats or distributions change. Use a baseline if an apparent saving disappears after compute, storage and maintenance costs.

## Use the exported codec offline

From the workspace containing the new `release-01` directory, restore the sample and pack a later batch. Use fresh output paths. Keep the exported package outside the input directory.

```sh
python3 release-01/codec.py unpack release-01/sample.cstrat restored-sample
python3 release-01/codec.py pack next-batch next.cstrat
python3 release-01/codec.py unpack next.cstrat restored-next
diff -r next-batch restored-next
```

Keep the entire export, including its manifest and any codec-specific Python file. Zstandard recipes require the Python `zstandard` package or the local `zstd` command. Use trusted archives only. The format preserves file paths and bytes. It does not preserve empty directories, permissions or timestamps.

## Compare costs

For example, a team considering a switch from Zstandard to a shared XZ stream could call `estimate_savings` with the following illustrative inputs.

```json
{
  "paths": ["monday.csv", "tuesday.csv"],
  "baseline": "zstd",
  "strategy": "solid-lzma",
  "monthly_corpus_runs": 300,
  "retention_months": 6,
  "storage_usd_per_gb_month": 0.023,
  "compute_usd_per_hour": 0.1,
  "design_cost_usd": 5
}
```

The estimate uses decimal GB and steady-state retention. Each run incurs one encode and one decode. Break-even assumes that monthly net savings stay constant. Replace these sample prices with your own and include engineering costs in the upfront amount. A smaller archive can cost more to operate.

## Development

Use Python 3.11 or newer on Linux or macOS. The server uses POSIX file descriptors for scoped file access. The MCP resource `strategist://strategies` lists the executable catalog. The `compression_workflow` prompt walks the host through the workflow.

```sh
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m pytest tests
```

The tests run offline with simulated provider responses.
