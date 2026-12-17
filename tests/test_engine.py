"""Offline engine and the actual exported CLI, including hostile archive names."""
import json
from pathlib import Path
import struct
import subprocess
import sys

import pytest

from strategist import engine


CORPUS = {
    "nested/quoted.csv": b'key,value\r\n"a,b","x\ny"\r\n0,0007\r\n',
    "binary.bin": bytes(range(256)) * 4 + b"\x00\xff",
    "empty": b"",
    "repeated.txt": b"same line\n" * 30,
    "unicode/\u65e5\u672c.txt": "hello \u4e16\u754c\n".encode(),
    "stop_times.txt": b"trip_id,stop_id,arrival_time,departure_time,stop_sequence\n"
                      b"T1,S1,08:00:00,08:00:30,1\nT1,S2,08:01:00,08:01:00,2\n"
                      b"fallback,row\r\nT2,S3,25:00:00,25:01:00,1\nlast line",
}
BUILTINS = [s for s in engine.STRATEGIES if "zstd" not in s]


@pytest.mark.parametrize("strategy", BUILTINS)
@pytest.mark.parametrize("files", [CORPUS, {}, {"empty": b""}])
def test_exact_roundtrip(strategy, files):
    result = engine.verify(files, strategy)
    assert result["verified"] and result["exact"]
    assert result["archive_bytes"] == len(engine._encode(dict(sorted(files.items())), strategy))
    assert result["encode_seconds"] >= 0 and result["decode_seconds"] >= 0
    assert engine._decode(engine._encode(dict(sorted(files.items())), strategy)) == files


def test_benchmark_winner_uses_complete_archive():
    report = engine.benchmark(CORPUS, ["store", "zlib", "solid-lzma"])
    expected = min(report["results"], key=lambda item: item["archive_bytes"])
    assert report["winner"] == expected["strategy"]
    assert report["original_bytes"] == sum(map(len, CORPUS.values()))
    assert all(item["verified"] for item in report["results"])
    assert all(item["artifact_bytes"] == item["archive_bytes"] + item["decoder_bytes"]
               for item in report["results"])
    assert engine.benchmark(CORPUS, [])["winner"] is None


def test_optional_zstd_unavailable_is_skipped(monkeypatch):
    def unavailable(*args, **kwargs):
        raise RuntimeError("zstd unavailable: test")
    monkeypatch.setattr(engine, "_zstd", unavailable)
    result = engine.benchmark(CORPUS, ["zstd", "zlib"])
    assert result["results"][0]["status"] == "skipped"
    assert result["winner"] == "zlib"


@pytest.mark.parametrize("name", ["../escape", "/absolute", "a/../../x", "a\\b", "a//b",
                                  "a/./b", "C:/file", "", "null\x00byte"])
def test_rejects_unsafe_paths(name):
    with pytest.raises(ValueError):
        engine.verify({name: b"content"}, "zlib")


def test_rejects_file_directory_conflict_and_unknown_strategy():
    with pytest.raises(ValueError):
        engine.verify({"a": b"", "a/b": b""}, "zlib")
    with pytest.raises(ValueError, match="unknown strategy"):
        engine.benchmark(CORPUS, ["execute-generated-code"])
    with pytest.raises(TypeError):
        engine.verify({"a": "not bytes"}, "store")


@pytest.mark.parametrize("data", [b"a,b\nc,d\n", b"a,b\nc,d", b"a,b\n\n", b"\n", b"",
                                  b'"a,b",c\n"x,y",z\n', b"1,2\r\n3,4\r\n", b"\n" * 5000])
def test_columns_are_byte_exact(data):
    assert engine._column_decode(engine._columns(data)) == data


def test_dedup_reuses_cross_file_blocks():
    block = bytes(range(256)) * 16
    parts = [block * 2, block + b"tail", b""]
    payload = engine._dedup(parts)
    assert engine._dedup(payload, True) == parts
    assert len(engine._unpack(engine._unpack(payload)[0])) == 2


def test_bundled_savant_source_fingerprint():
    import hashlib
    codec = Path(__file__).resolve().parents[1] / "strategist/savant_codec.py"
    assert hashlib.sha256(codec.read_bytes()).hexdigest() == "1fdfbe01f3bcfdc05a236f0a9cd80d8bf99c51f32e234e523b9c1f1b8ca2be31"


def test_export_rejects_source_changed_since_import(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "_ENGINE_FINGERPRINT", "outdated fingerprint")
    destination = tmp_path / "export"
    with pytest.raises(RuntimeError, match="restart"):
        engine.export_codec(CORPUS, "zlib", destination)
    assert not destination.exists()


@pytest.mark.parametrize("data", [b"\n" * 2000000, b"," * 2000000, b"1" * 100000])
def test_pathological_text_uses_bounded_fallback(data):
    assert engine._column_decode(engine._columns(data)) == data
    savant = engine._savant()
    transformed = engine._savant_encode(data, savant)
    assert transformed.startswith(b"R")
    assert engine._savant_decode(transformed, savant) == data


@pytest.mark.parametrize("strategy", ["solid-lzma", "csv-lzma", "savant-xz"])
def test_exported_cli_is_independent_and_reusable(tmp_path, strategy):
    export = tmp_path / "export"
    result = engine.export_codec(CORPUS, strategy, export)
    assert result["verification"]["verified"]
    cli = export / "codec.py"
    # Run from outside the repo with an empty PYTHONPATH; no installed package.
    import os
    env = dict(os.environ, PYTHONPATH="")
    output = tmp_path / "restored"
    subprocess.run([sys.executable, str(cli), "unpack", str(export / "sample.cstrat"), str(output)],
                   cwd=tmp_path, env=env, check=True, capture_output=True)
    assert engine._read_directory(output) == CORPUS
    future = tmp_path / "future"
    future.mkdir()
    (future / "new.bin").write_bytes(b"new arbitrary corpus\x00\xff" * 20)
    archive = tmp_path / "future.cstrat"
    subprocess.run([sys.executable, str(cli), "pack", str(future), str(archive)],
                   cwd=tmp_path, env=env, check=True, capture_output=True)
    assert engine._decode(archive.read_bytes()) == engine._read_directory(future)
    assert json.loads((export / "manifest.json").read_text())["strategy"] == strategy
    # No existing output may be replaced by either operation.
    before = archive.read_bytes()
    proc = subprocess.run([sys.executable, str(cli), "pack", str(future), str(archive)], capture_output=True)
    assert proc.returncode != 0 and archive.read_bytes() == before
    proc = subprocess.run([sys.executable, str(cli), "unpack", str(archive), str(output)], capture_output=True)
    assert proc.returncode != 0 and engine._read_directory(output) == CORPUS
    with pytest.raises(FileExistsError):
        engine.export_codec(CORPUS, strategy, export)


def test_structured_timetable_export(tmp_path):
    header = b"trip_id,stop_id,arrival_time,departure_time,stop_sequence\n"
    rows = (f"T{trip},S{stop},08:{stop:02d}:00,08:{stop:02d}:30,{stop}\n".encode()
            for trip in range(80) for stop in range(1, 30))
    data = header + b"".join(rows)
    destination = tmp_path / "codec"
    result = engine.export_codec({"stop_times.txt": data}, "savant-xz", destination)
    archive = (destination / "sample.cstrat").read_bytes()
    header_length = struct.unpack_from("<I", archive, len(engine.MAGIC))[0]
    parts = engine._unpack(archive[len(engine.MAGIC) + 4 + header_length:])
    assert parts[0].startswith(b"S")  # Structured path, not the raw XZ fallback.
    assert result["verification"]["archive_bytes"] < len(data)
    output = tmp_path / "restored"
    subprocess.run([sys.executable, str(destination / "codec.py"), "unpack",
                    str(destination / "sample.cstrat"), str(output)],
                   cwd=tmp_path, check=True, capture_output=True)
    assert (output / "stop_times.txt").read_bytes() == data


def test_archive_traversal_rejected_before_any_write(tmp_path):
    archive = engine._encode({"safe": b"value"}, "store")
    offset = len(engine.MAGIC) + 4
    size = struct.unpack_from("<I", archive, len(engine.MAGIC))[0]
    header = json.loads(archive[offset:offset + size])
    header["files"][0]["name"] = "../escaped"
    changed = engine._json(header)
    bad = engine.MAGIC + struct.pack("<I", len(changed)) + changed + archive[offset + size:]
    with pytest.raises(ValueError, match="unsafe"):
        engine._decode(bad)
    archive_path = tmp_path / "bad.cstrat"
    archive_path.write_bytes(bad)
    with pytest.raises(ValueError):
        engine.main(["unpack", str(archive_path), str(tmp_path / "out")])
    assert not (tmp_path / "out").exists()
    assert not (tmp_path / "escaped").exists()


def test_corruption_and_symlinks_rejected(tmp_path):
    archive = engine._encode({"safe": b"value"}, "store")
    with pytest.raises(ValueError, match="integrity"):
        engine._decode(archive[:-1] + b"!")
    real = tmp_path / "real"
    real.mkdir()
    (real / "file").write_bytes(b"secret")
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        engine.export_codec(CORPUS, "zlib", link / "export")
    (real / "symlink").symlink_to(real / "file")
    with pytest.raises(ValueError, match="symlink"):
        engine._read_directory(real)
