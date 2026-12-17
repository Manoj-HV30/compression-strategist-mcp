"""The three conventional compressors used in the README."""

import json
import struct
import subprocess

from .inputs import sha


def compact(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def pack(parts):
    sizes = (len(p) for p in parts)
    return (
        struct.pack("<I", len(parts))
        + b"".join(struct.pack("<Q", n) for n in sizes)
        + b"".join(parts)
    )


def unpack(data):
    (count,) = struct.unpack_from("<I", data)
    pos = 4 + 8 * count
    lengths = struct.unpack_from(f"<{count}Q", data, 4)
    if sum(lengths) != len(data) - pos:
        raise ValueError("Invalid column lengths")
    parts = []
    for length in lengths:
        parts.append(data[pos : pos + length])
        pos += length
    return parts


def columns(data):
    if b'"' in data or b"\r" in data or not data.endswith(b"\n"):
        raise ValueError("Expected unquoted LF-terminated timetable rows")
    rows = [r.split(b",") for r in data.splitlines()]
    if any(len(r) != 5 for r in rows):
        raise ValueError("Expected five columns")
    parts = [compact({"rows": len(rows)}), b"\x01" * len(rows)]
    parts.extend(pack(col) for col in zip(*rows))
    return pack(parts)


def run(command, data):
    return subprocess.run(
        command, input=data, stdout=subprocess.PIPE, check=True
    ).stdout


def encode(data, name):
    if name == "zstd19":
        return run(["zstd", "-q", "-19", "-T1", "-c"], data)
    xz = ["xz", "-9", "-T1", "-c"]
    if name == "xz9":
        return run(xz, data)
    if name != "csv-columns+xz9":
        raise ValueError(name)
    header = compact(
        {
            "codec": "xz9",
            "transform": "csv-columns",
            "size": len(data),
            "sha256": sha(data),
        }
    )
    return b"GBL1" + struct.pack("<I", len(header)) + header + run(xz, columns(data))


def decode(data, name):
    if name == "zstd19":
        return run(["zstd", "-d", "-c", "--long=31", "-q"], data)
    if name == "xz9":
        return run(["xz", "-d", "-c"], data)
    if name != "csv-columns+xz9" or data[:4] != b"GBL1":
        raise ValueError("Invalid archive")
    end = 8 + struct.unpack_from("<I", data, 4)[0]
    header = json.loads(data[8:end])
    meta, endings, *parts = unpack(run(["xz", "-d", "-c"], data[end:]))
    cols = [unpack(p) for p in parts]
    if len(endings) != json.loads(meta)["rows"] or any(
        len(c) != len(endings) for c in cols
    ):
        raise ValueError("Invalid row count")
    result = b"".join(
        b",".join(row) + (b"", b"\n", b"\r\n")[e] for row, e in zip(zip(*cols), endings)
    )
    if sha(result) != header["sha256"] or len(result) != header["size"]:
        raise ValueError("CSV integrity check failed")
    return result
