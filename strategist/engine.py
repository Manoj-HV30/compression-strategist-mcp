"""Deterministic, offline compression experiments and portable codec exports.

Only this registry's trusted implementations run. Sizes include the complete
archive (names, hashes and decoding recipe); timings include framing and checks.
The module doubles as the standalone CLI written by :func:`export_codec`.
"""
from __future__ import annotations

import argparse
import functools
import hashlib
import importlib.util
import json
import lzma
from pathlib import Path, PurePosixPath
import shutil
import struct
import subprocess
import sys
import time
import zlib

_ENGINE_SOURCE = Path(__file__).read_bytes()
_ENGINE_FINGERPRINT = hashlib.sha256(_ENGINE_SOURCE).hexdigest()

MAGIC = b"CSTRAT1\n"
STRATEGIES = {
    "store": "Uncompressed exact bytes; complete-container control baseline",
    "zlib": "Independent files, zlib level 9",
    "lzma": "Independent files, Python LZMA/XZ preset 6",
    "solid-zlib": "Shared cross-file stream, zlib level 9",
    "solid-lzma": "Shared cross-file stream, LZMA/XZ preset 6",
    "dedup-lzma": "Cross-file 4096-byte block deduplication, then LZMA/XZ",
    "csv-lzma": "Reversible byte-column transpose with raw fallback, then LZMA/XZ",
    "savant-xz": "Trusted transit Savant trip template, four dictionary orders, XZ-only recipe",
    "zstd": "Independent files, zstd level 19 (optional local dependency)",
    "solid-zstd": "Shared cross-file stream, zstd level 19 (optional local dependency)",
}


def _json(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _name(name):
    if not isinstance(name, str) or not name or "\\" in name or "\x00" in name:
        raise ValueError("file names must be nonempty relative POSIX paths")
    path = PurePosixPath(name)
    if path.is_absolute() or any(p in ("", ".", "..") for p in name.split("/")) or ":" in name:
        raise ValueError(f"unsafe archive path: {name!r}")
    return name


def _validate(files):
    if not isinstance(files, dict):
        raise TypeError("files must be a dictionary of relative paths to bytes")
    for name, data in files.items():
        _name(name)
        if not isinstance(data, bytes):
            raise TypeError(f"{name}: content must be bytes")
    names = set(files)
    for name in names:
        if any(str(p) in names for p in PurePosixPath(name).parents if str(p) != "."):
            raise ValueError("a file path cannot also be a directory")
    return dict(sorted(files.items()))


def _pack(parts):
    return struct.pack("<I", len(parts)) + b"".join(struct.pack("<Q", len(p)) for p in parts) + b"".join(parts)


def _unpack(data):
    if len(data) < 4:
        raise ValueError("truncated parts")
    count = struct.unpack_from("<I", data)[0]
    if count > (len(data) - 4) // 8:
        raise ValueError("invalid part count")
    pos = 4 + count * 8
    lengths = struct.unpack_from("<" + "Q" * count, data, 4)
    if sum(lengths) != len(data) - pos:
        raise ValueError("invalid part lengths")
    parts = []
    for length in lengths:
        parts.append(data[pos:pos + length])
        pos += length
    return parts


def _zstd(data, reverse=False):
    try:
        from compression import zstd
    except ImportError:
        try:
            import zstandard
        except ImportError:
            command = shutil.which("zstd")
            if not command:
                raise RuntimeError("zstd unavailable: install zstandard or the zstd executable")
            proc = subprocess.run([command, "-q", "-d" if reverse else "-19", "-c"],
                                  input=data, capture_output=True, check=True)
            return proc.stdout
        return (zstandard.ZstdDecompressor().decompress(data) if reverse else
                zstandard.ZstdCompressor(level=19).compress(data))
    return zstd.decompress(data) if reverse else zstd.compress(data, level=19)


def _compress(data, codec, reverse=False):
    if codec == "store":
        return data
    if codec == "zlib":
        return zlib.decompress(data) if reverse else zlib.compress(data, 9)
    if codec == "lzma":
        return lzma.decompress(data) if reverse else lzma.compress(data, preset=6)
    if codec == "zstd":
        return _zstd(data, reverse)
    raise ValueError("unknown codec")


def _columns(data, reverse=False):
    # Splitting at literal delimiters is lossless even for quoted CSV fields.
    # This is a byte transform, not a semantic CSV parser.
    if reverse:
        if data[:1] == b"R":
            return data[1:]
        if data[:1] != b"C":
            raise ValueError("invalid column frame")
        columns = [_unpack(part) for part in _unpack(data[1:])]
        if not columns or len({len(column) for column in columns}) != 1:
            raise ValueError("invalid column lengths")
        return b"\n".join(b",".join(row) for row in zip(*columns))
    # Bound object amplification before splitting adversarial delimiter streams.
    # Raw fallback is still compressed and preserves every byte.
    if len(data) > 32 * 1024 * 1024 or data.count(b"\n") > 150000 or data.count(b",") > 750000:
        return b"R" + data
    trailing_newline = data.endswith(b"\n")
    body = data[:-1] if trailing_newline else data
    rows = [line.split(b",") for line in body.split(b"\n")]
    width = len(rows[0])
    if width < 2 or width > 256 or any(len(row) != width for row in rows):
        return b"R" + data
    transformed = b"C" + _pack([_pack(list(column)) for column in zip(*rows)])
    return b"N" + transformed if trailing_newline else transformed


def _column_decode(data):
    return _columns(data[1:], True) + b"\n" if data[:1] == b"N" else _columns(data, True)


def _dedup(parts, reverse=False):
    if reverse:
        sections = _unpack(parts)
        if not sections:
            raise ValueError("missing dedup dictionary")
        blocks = _unpack(sections[0])
        restored = []
        for refs in sections[1:]:
            if len(refs) % 4:
                raise ValueError("invalid block references")
            indexes = struct.unpack("<" + "I" * (len(refs) // 4), refs)
            if any(i >= len(blocks) for i in indexes):
                raise ValueError("invalid block index")
            restored.append(b"".join(blocks[i] for i in indexes))
        return restored
    dictionary, blocks, refs = {}, [], []
    for data in parts:
        indexes = []
        for pos in range(0, len(data), 4096):
            block = data[pos:pos + 4096]
            if block not in dictionary:
                dictionary[block] = len(blocks)
                blocks.append(block)
            indexes.append(dictionary[block])
        refs.append(struct.pack("<" + "I" * len(indexes), *indexes))
    return _pack([_pack(blocks)] + refs)


def _savant_path():
    standalone = Path(__file__).with_name("savant_codec.py")
    if not standalone.is_file():
        raise RuntimeError("trusted bundled Savant implementation is unavailable")
    return standalone


def _savant():
    # Load only our trusted bundled implementation, never corpus/model source.
    spec = importlib.util.spec_from_file_location("_strategist_savant", _savant_path())
    if spec is None or spec.loader is None:
        raise RuntimeError("trusted Savant implementation is unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # Keep Savant's four dictionary orderings and exact fallback. All its codec
    # trials use this same XZ recipe; cache avoids repeating identical trials.
    # The enclosing CSTRAT1 strategy identifies this recipe, not native STC1.
    @functools.lru_cache(maxsize=4)
    def compress(payload):
        return lzma.compress(payload, preset=6)
    module._compress = lambda payload, codec: compress(payload)
    module._decompress = lambda payload, codec: lzma.decompress(payload)
    return module


def _savant_encode(data, module):
    # Savant builds Python objects per line/field. Bound its applicability, then
    # use an explicitly framed raw-XZ fallback for large or very long-line files.
    if (len(data) > 8 * 1024 * 1024 or data.count(b"\n") > 150000 or
            any(len(line) > 4096 for line in data.split(b"\n"))):
        return b"R" + lzma.compress(data, preset=6)
    return b"S" + module.encode(data)


def _savant_decode(data, module):
    if data[:1] == b"R":
        return lzma.decompress(data[1:])
    if data[:1] != b"S":
        raise ValueError("invalid Savant recipe frame")
    return module.decode(data[1:])


def _decoder_bytes(strategy):
    size = len(_ENGINE_SOURCE)
    if strategy == "savant-xz":
        size += _savant_path().stat().st_size
    return size


def _encode(files, strategy):
    if strategy not in STRATEGIES:
        raise ValueError(f"unknown strategy: {strategy}")
    parts = list(files.values())
    if strategy.startswith("solid-"):
        payload = _compress(_pack(parts), strategy[6:])
    elif strategy == "dedup-lzma":
        payload = _compress(_dedup(parts), "lzma")
    elif strategy == "csv-lzma":
        payload = _compress(_pack([_columns(p) for p in parts]), "lzma")
    elif strategy == "savant-xz":
        savant = _savant()
        payload = _pack([_savant_encode(p, savant) for p in parts])
    else:
        payload = _pack([_compress(p, strategy) for p in parts])
    header = _json({"strategy": strategy, "files": [
        {"name": n, "size": len(p), "sha256": _digest(p)} for n, p in files.items()]})
    return MAGIC + struct.pack("<I", len(header)) + header + payload


def _decode(archive):
    if not archive.startswith(MAGIC) or len(archive) < len(MAGIC) + 4:
        raise ValueError("invalid archive magic")
    size = struct.unpack_from("<I", archive, len(MAGIC))[0]
    offset = len(MAGIC) + 4
    if size > len(archive) - offset or size > 64 * 1024 * 1024:
        raise ValueError("invalid header length")
    header = json.loads(archive[offset:offset + size])
    strategy, entries = header["strategy"], header["files"]
    if strategy not in STRATEGIES:
        raise ValueError("unknown archive strategy")
    names = [_name(entry["name"]) for entry in entries]
    if len(set(names)) != len(names):
        raise ValueError("duplicate file names")
    payload = archive[offset + size:]
    if strategy.startswith("solid-"):
        parts = _unpack(_compress(payload, strategy[6:], True))
    elif strategy == "dedup-lzma":
        parts = _dedup(_compress(payload, "lzma", True), True)
    elif strategy == "csv-lzma":
        parts = [_column_decode(p) for p in _unpack(_compress(payload, "lzma", True))]
    elif strategy == "savant-xz":
        savant = _savant()
        parts = [_savant_decode(p, savant) for p in _unpack(payload)]
    else:
        parts = [_compress(p, strategy, True) for p in _unpack(payload)]
    if len(parts) != len(entries):
        raise ValueError("file count mismatch")
    for entry, data in zip(entries, parts):
        if entry["size"] != len(data) or entry["sha256"] != _digest(data):
            raise ValueError("file integrity check failed")
    return _validate(dict(zip(names, parts)))


def _measure(files, strategy):
    start = time.perf_counter()
    archive = _encode(files, strategy)
    encoded = time.perf_counter() - start
    start = time.perf_counter()
    restored = _decode(archive)
    exact = restored == files
    decoded = time.perf_counter() - start
    if not exact:
        raise ValueError("exact-byte verification failed")
    original = sum(map(len, files.values()))
    decoder_size = _decoder_bytes(strategy)
    return {"strategy": strategy, "status": "ok", "archive_bytes": len(archive),
            "decoder_bytes": decoder_size, "artifact_bytes": len(archive) + decoder_size,
            "original_bytes": original, "ratio": len(archive) / original if original else None,
            "encode_seconds": encoded, "decode_seconds": decoded,
            "verified": True, "exact": True, "file_count": len(files)}, archive


def benchmark(files: dict[str, bytes], strategies: list[str] | None = None) -> dict:
    """Compare complete verified archives; optional dependencies are reported skips.

    Unknown strategy IDs and invalid corpora are input errors. Other per-strategy
    failures are recorded and cannot win. Ties follow the requested order.
    """
    files = _validate(files)
    selected = list(STRATEGIES) if strategies is None else list(dict.fromkeys(strategies))
    for strategy in selected:
        if strategy not in STRATEGIES:
            raise ValueError(f"unknown strategy: {strategy}")
    results = []
    for strategy in selected:
        try:
            result, _ = _measure(files, strategy)
        except Exception as exc:
            result = {"strategy": strategy, "status": "skipped" if "zstd unavailable" in str(exc) else "error",
                      "verified": False, "exact": False, "error": str(exc)}
        results.append(result)
    valid = [r for r in results if r["verified"]]
    return {"winner": min(valid, key=lambda r: r["archive_bytes"])["strategy"] if valid else None,
            "original_bytes": sum(map(len, files.values())), "file_count": len(files),
            "results": results, "size_basis": "complete archive including names, sizes, SHA-256 and recipe; decoder reported separately"}


def verify(files: dict[str, bytes], strategy: str) -> dict:
    """Encode, decode, and compare every file byte for byte; raise on failure."""
    return _measure(_validate(files), strategy)[0]


def _read_directory(directory):
    root = Path(directory)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("input must be a real directory")
    files = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"symlinks are not accepted: {path}")
        if path.is_file():
            files[path.relative_to(root).as_posix()] = path.read_bytes()
        elif not path.is_dir():
            raise ValueError(f"special files are not accepted: {path}")
    return _validate(files)


def _fresh_directory(destination):
    destination = Path(destination).absolute()
    if any(parent.is_symlink() for parent in [destination, *destination.parents]):
        raise ValueError("destination cannot contain symlinks")
    destination.mkdir(parents=True, exist_ok=False)
    return destination


def export_codec(files: dict[str, bytes], strategy: str, destination: Path) -> dict:
    """Write a new portable directory with trusted CLI source and sample archive.

    Existing destinations are never replaced. The exported codec accepts future
    arbitrary corpora, and stores file names and all decoder parameters itself.
    """
    source = Path(__file__).read_bytes()
    if hashlib.sha256(source).hexdigest() != _ENGINE_FINGERPRINT:
        raise RuntimeError("engine source changed since import; restart the server or Python process before exporting")
    files = _validate(files)
    result, archive = _measure(files, strategy)
    savant_source = _savant_path().read_bytes() if strategy == "savant-xz" else None
    destination = _fresh_directory(destination)
    try:
        (destination / "codec.py").write_bytes(source)
        if savant_source is not None:
            (destination / "savant_codec.py").write_bytes(savant_source)
        (destination / "sample.cstrat").write_bytes(archive)
        manifest = {"format": "CSTRAT1", "strategy": strategy, "verification": result,
                    "engine_sha256": _ENGINE_FINGERPRINT,
                    "files": [{"name": n, "size": len(p), "sha256": _digest(p)} for n, p in files.items()],
                    "requirements": "Python 3.10+" + (" and optional zstd support" if "zstd" in strategy else ""),
                    "recipe": STRATEGIES[strategy]}
        (destination / "manifest.json").write_bytes(_json(manifest) + b"\n")
        (destination / "README.txt").write_text(
            f"Compression Strategist: {strategy}\n{STRATEGIES[strategy]}\n\n"
            "Run with Python 3.10 or newer.\n"
            f"  python codec.py pack INPUT_DIRECTORY new.cstrat --strategy {strategy}\n"
            "  python codec.py unpack sample.cstrat NEW_OUTPUT_DIRECTORY\n"
            "The archive carries the recipe, paths, lengths and SHA-256 checksums.\n"
            "Pack/unpack destinations must not exist. Symlinks are rejected.\n"
            "Decode trusted archives only: decompression can consume substantial memory.\n"
            "artifact_bytes is archive plus decoder source; README/manifest are documentation overhead.\n"
            "For zstd install zstandard or a local zstd executable.\n", encoding="utf-8")
    except BaseException:
        shutil.rmtree(destination)
        raise
    return {"destination": str(destination), "strategy": strategy,
            "codec_path": str(destination / "codec.py"), "archive_path": str(destination / "sample.cstrat"),
            "manifest_path": str(destination / "manifest.json"), "verification": result}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    pack = commands.add_parser("pack", help="compress a directory into a new archive")
    pack.add_argument("source", type=Path)
    pack.add_argument("destination", type=Path)
    pack.add_argument("--strategy", choices=list(STRATEGIES), default=None)
    unpack = commands.add_parser("unpack", help="verify and extract into a new directory")
    unpack.add_argument("archive", type=Path)
    unpack.add_argument("destination", type=Path)
    args = parser.parse_args(argv)
    if args.command == "pack":
        strategy = args.strategy
        if strategy is None:
            manifest = Path(__file__).with_name("manifest.json")
            strategy = json.loads(manifest.read_text())["strategy"] if manifest.exists() else "solid-lzma"
        files = _read_directory(args.source)
        _, archive = _measure(files, strategy)
        if any(p.is_symlink() for p in [args.destination, *args.destination.absolute().parents]):
            raise ValueError("destination cannot contain symlinks")
        with args.destination.open("xb") as stream:
            stream.write(archive)
    else:
        files = _decode(args.archive.read_bytes())
        root = _fresh_directory(args.destination)
        try:
            for name, data in files.items():
                path = root.joinpath(*PurePosixPath(name).parts)
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as stream:
                    stream.write(data)
        except BaseException:
            shutil.rmtree(root)
            raise
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, RuntimeError, OSError) as error:
        sys.exit(str(error))
