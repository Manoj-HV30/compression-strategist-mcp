"""Parameterized, self-describing lossless timetable codec (ITC1).

Every dictionary, model, parameter, and permutation is charged to the archive.
No data outside the archive is consulted by the decoder.
"""

import collections
import functools
import json
import lzma
import math
import re
import subprocess
import zlib

import zstandard as zstd

try:
    import brotli
except ImportError:
    brotli = None

try:
    from . import ember_chunked as base
except ImportError:
    import ember_chunked as base

MAGIC = b"ITC1"
DEFAULT = dict(
    template="modal",
    threshold=2,
    scale="auto",
    residual="sparse",
    predictor="interval",
    start="template",
    order="input",
    id="structured",
    backend="best",
    level=19,
    joint=False,
    split="none",
)
CHOICES = dict(
    template=("modal", "exact", "previous", "hybrid"),
    residual=("dense", "sparse", "bitmap", "runs"),
    predictor=("offset", "interval"),
    start=("global", "template", "prefix"),
    order=("input", "template"),
    id=("structured", "front", "raw"),
    backend=("zstd", "brotli", "xz", "best"),
    split=("none", "suffix", "prefix"),
)
SCHEMA = """A plan is a JSON object with optional keys (unknown keys invalid):
 template: "modal" (coordinate modes), "exact" (unique vectors), "previous" (previous trip in group), or "hybrid" (frequent exact vectors, otherwise modes). Default "modal".
 threshold: integer 1..64, default 2. Exact/hybrid vectors occurring fewer times share a modal fallback.
 scale: "auto" or 1,5,10,15,30,60. Auto uses gcd of all arrival and dwell seconds up to 60. Explicit scales fall back to gcd when needed.
 residual: "dense" (all signed differences), "sparse" (nonzero index gaps and values), "bitmap" (bit mask and values), "runs" (zero run lengths and values). Default "sparse".
 predictor: "offset" or "interval"; arrival templates use offsets from trip start or adjacent travel intervals. Default "interval".
 start: "global", "template", or "prefix"; delta coding context for trip starts. Default "template".
 order: "input" or "template"; template ordering stores an exact original-order permutation. Default "input".
 id: "structured", "front", or "raw". Structured splits IDs at final two underscores and predicts numeric middle from first arrival (supports NYC hundredth-minute IDs). Default "structured".
 backend: "zstd", "brotli", "xz", or "best". Best tries all three independently per stream, plus raw. Default "best".
 level: integer 1..22, default 19; zstd level, Brotli min(level,11), xz min(level,9).
 joint: boolean, default false. Compress all framed streams jointly instead of separately.
 split: "none", "suffix", or "prefix", default "none"; refine stop-pattern template groups by structured trip-ID component.
 All parameters are embedded. Unsupported input falls back to exact general compression. Empty {} is valid."""
STREAMS = (
    "dictionaries",
    "templates",
    "trip_metadata",
    "starts",
    "arrival_residuals",
    "dwell_residuals",
    "sequences",
    "id_prefix",
    "id_suffix",
    "id_number",
    "id_literals",
    "permutation",
)


def validate(plan):
    if not isinstance(plan, dict):
        raise ValueError("plan must be an object")
    if set(plan) - set(DEFAULT):
        raise ValueError("unknown plan keys: " + str(sorted(set(plan) - set(DEFAULT))))
    for k, choices in CHOICES.items():
        if k in plan and plan[k] not in choices:
            raise ValueError("invalid " + k)
    for k, low, high in [("threshold", 1, 64), ("level", 1, 22)]:
        if k in plan and (type(plan[k]) is not int or not low <= plan[k] <= high):
            raise ValueError("invalid " + k)
    if "scale" in plan and not (
        plan["scale"] == "auto"
        or type(plan["scale"]) is int
        and plan["scale"] in (1, 5, 10, 15, 30, 60)
    ):
        raise ValueError("invalid scale")
    if "joint" in plan and type(plan["joint"]) is not bool:
        raise ValueError("invalid joint")


uv, zz, blob, Reader = base.uv, base.zz, base.blob, base.Reader


@functools.lru_cache(maxsize=256)
def pack(raw, backend, level):
    choices = [(0, raw)]
    if backend in ("zstd", "best"):
        choices.append((1, zstd.ZstdCompressor(level=level).compress(raw)))
    if backend in ("brotli", "best"):
        if brotli is not None:
            choices.append((2, brotli.compress(raw, quality=min(level, 11))))
        elif base.BROTLI_CLI:
            choices.append(
                (
                    2,
                    subprocess.run(
                        [base.BROTLI_CLI, "-q", str(min(level, 11)), "-c"],
                        input=raw,
                        capture_output=True,
                        check=True,
                    ).stdout,
                )
            )
        elif backend == "brotli":
            raise ValueError("brotli unavailable")
    if backend in ("xz", "best"):
        choices.append((3, lzma.compress(raw, preset=min(level, 9))))
    return min(choices, key=lambda x: (len(x[1]), x[0]))


def unpack(c, raw):
    return base.decompress(c, raw)


def putdict(values):
    out = bytearray(uv(len(values)))
    prev = b""
    for value in values:
        common = 0
        while common < min(len(prev), len(value)) and prev[common] == value[common]:
            common += 1
        out += uv(common) + blob(value[common:])
        prev = value
    return out


def getdict(r):
    out = []
    prev = b""
    for _ in range(r.u()):
        n = r.u()
        if n > len(prev):
            raise ValueError("dictionary prefix")
        prev = prev[:n] + r.blob()
        out.append(prev)
    return out


def idparts(tid):
    p = tid.rsplit(b"_", 2)
    if len(p) == 3 and re.fullmatch(rb"[0-9]{6}", p[1]):
        return p[0], p[2], int(p[1])
    return None


def vector(off, predictor):
    return (
        tuple(off[i] - off[i - 1] for i in range(1, len(off)))
        if predictor == "interval"
        else tuple(off[1:])
    )


def residual(values, kind):
    out = bytearray()
    if kind == "dense":
        for v in values:
            out += zz(v)
    elif kind == "bitmap":
        out += base.bitmap(values)
        for v in values:
            if v:
                out += zz(v)
    else:
        nz = [(i, v) for i, v in enumerate(values) if v]
        if kind == "sparse":
            out += uv(len(nz))
        prev = -1
        for i, v in nz:
            out += uv(i - prev - 1) + zz(v)
            prev = i
        if kind == "runs":
            out += uv(len(values) - prev - 1)
    return out


def readres(r, n, kind):
    if kind == "dense":
        return [r.z() for _ in range(n)]
    if kind == "bitmap":
        return [r.z() if v else 0 for v in base.bits(r, n)]
    out = [0] * n
    pos = -1
    if kind == "sparse":
        for _ in range(r.u()):
            pos += r.u() + 1
            if pos >= n:
                raise ValueError("residual position")
            out[pos] = r.z()
    else:
        while True:
            pos += r.u() + 1
            if pos == n:
                break
            if pos > n:
                raise ValueError("residual run")
            out[pos] = r.z()
    return out


def modevec(rows, at, n):
    return tuple(
        collections.Counter(r[at][i] for r in rows).most_common(1)[0][0]
        for i in range(n)
    )


def make_streams(data, p):
    header, trips, flags = base.parse(data)
    divisor = 60
    for _, rows in trips:
        for _, a, d, _ in rows:
            divisor = math.gcd(divisor, a, d)
    scale = divisor if p["scale"] == "auto" else math.gcd(divisor, p["scale"])
    stops = sorted({r[0] for _, rows in trips for r in rows})
    si = {s: i for i, s in enumerate(stops)}
    recs = []
    groups = collections.defaultdict(list)
    for index, (tid, rows) in enumerate(trips):
        key = tuple(si[r[0]] for r in rows)
        start = rows[0][1] // scale
        arr = vector([r[1] // scale - start for r in rows], p["predictor"])
        dw = tuple(r[2] // scale for r in rows)
        seq = tuple(r[3] for r in rows)
        parts = idparts(tid)
        extra = (
            (parts[0] if p["split"] == "prefix" else parts[1])
            if parts and p["split"] != "none"
            else b""
        )
        rec = [tid, key, start, arr, dw, seq, parts, index, None]
        groups[key, extra].append(rec)
        recs.append(rec)
    templates = []
    for (key, _), rows in groups.items():
        modal = (modevec(rows, 3, len(key) - 1), modevec(rows, 4, len(key)))
        variants = collections.Counter((r[3], r[4]) for r in rows)
        mapping = {}
        if p["template"] in ("exact", "hybrid"):
            for val, count in variants.items():
                if count >= p["threshold"]:
                    mapping[val] = len(templates)
                    templates.append((key, *val))
        fallback = None
        for r in rows:
            val = (r[3], r[4])
            t = mapping.get(val)
            if t is None:
                if fallback is None:
                    fallback = len(templates)
                    templates.append((key, *modal))
                t = fallback
            r[8] = t
    if p["order"] == "template":
        recs.sort(key=lambda r: (r[8], r[7]))
    prefixes = sorted({r[6][0] for r in recs if r[6]})
    suffixes = sorted({r[6][1] for r in recs if r[6]})
    pi = {v: i for i, v in enumerate(prefixes)}
    su = {v: i for i, v in enumerate(suffixes)}
    streams = [bytearray() for _ in STREAMS]
    streams[0] += putdict(stops) + putdict(prefixes) + putdict(suffixes)
    streams[1] += uv(len(templates))
    for key, arr, dw in templates:
        streams[1] += uv(len(key))
        for v in key:
            streams[1] += uv(v)
        for v in arr + dw:
            streams[1] += zz(v)
    previous = {}
    starts = {}
    prevtid = b""
    previ = 0
    prevprefix = prevsuffix = 0
    # NYC IDs usually count hundredths of a minute; learn one charged predictor.
    err_hundred = sum(abs(r[6][2] - r[2] * scale * 5 // 3) for r in recs if r[6])
    err_hhmmss = sum(
        abs(
            r[6][2]
            - (
                r[2] * scale // 3600 * 10000
                + r[2] * scale // 60 % 60 * 100
                + r[2] * scale % 60
            )
        )
        for r in recs
        if r[6]
    )
    numeric = 0 if err_hundred <= err_hhmmss else 1
    for tid, key, start, arr, dw, seq, parts, index, t in recs:
        n = len(key)
        normal = seq == tuple(range(1, n + 1))
        structured = parts is not None and p["id"] == "structured"
        streams[2] += uv(t) + bytes([int(not normal) | 2 * int(structured)])
        context = (
            t
            if p["start"] == "template"
            else (parts[0] if parts else b"")
            if p["start"] == "prefix"
            else 0
        )
        streams[3] += zz(start - starts.get(context, 0))
        starts[context] = start
        ta, td = (
            previous.get(t, templates[t][1:])
            if p["template"] == "previous"
            else templates[t][1:]
        )
        streams[4] += residual([a - b for a, b in zip(arr, ta)], p["residual"])
        streams[5] += residual([a - b for a, b in zip(dw, td)], p["residual"])
        previous[t] = (arr, dw)
        if not normal:
            prev = 0
            for v in seq:
                streams[6] += zz(v - prev - 1)
                prev = v
        if structured:
            pr, sf, num = parts
            a = pi[pr]
            b = su[sf]
            streams[7] += zz(a - prevprefix)
            streams[8] += zz(b - prevsuffix)
            prevprefix = a
            prevsuffix = b
            sec = start * scale
            predicted = (
                sec * 5 // 3
                if numeric == 0
                else sec // 3600 * 10000 + sec // 60 % 60 * 100 + sec % 60
            )
            streams[9] += zz(num - predicted)
        elif p["id"] == "raw":
            streams[10] += blob(tid)
        else:
            common = 0
            while (
                common < min(len(tid), len(prevtid)) and tid[common] == prevtid[common]
            ):
                common += 1
            streams[10] += uv(common) + blob(tid[common:])
            prevtid = tid
        if p["order"] == "template":
            streams[11] += zz(index - previ)
            previ = index
    stats = dict(
        rows=sum(len(rows) for _, rows in trips),
        trips=len(trips),
        templates=len(templates),
        stops=len(stops),
        scale=scale,
        numeric=numeric,
    )
    return header, flags, stats, [bytes(s) for s in streams]


def encode(data: bytes, plan: dict) -> bytes:
    validate(plan)
    p = DEFAULT | plan
    try:
        header, flags, stats, streams = make_streams(data, p)
    except (ValueError, OverflowError):
        header = b""
        flags = 0
        stats = {"fallback": True}
        streams = [data]
    metadata = dict(
        plan=p,
        header=header.hex(),
        flags=flags,
        stats=stats,
        length=len(data),
        crc=zlib.crc32(data),
    )
    if p["joint"]:
        streams = [b"".join(blob(s) for s in streams)]
    meta = json.dumps(metadata, separators=(",", ":")).encode()
    mc, mb = pack(meta, "zstd", 3)
    out = bytearray(MAGIC + bytes([mc]) + blob(mb) + uv(len(streams)))
    for s in streams:
        c, b = pack(s, p["backend"], p["level"])
        out += bytes([c]) + uv(len(s)) + blob(b)
    return bytes(out)


def extract(archive):
    r = Reader(archive)
    if r.take(4) != MAGIC:
        raise ValueError("magic")
    metadata = json.loads(unpack(r.take(1)[0], r.blob()))
    validate(metadata["plan"])
    streams = []
    sizes = []
    for _ in range(r.u()):
        c = r.take(1)[0]
        n = r.u()
        b = r.blob()
        s = unpack(c, b)
        if len(s) != n:
            raise ValueError("stream length")
        streams.append(s)
        sizes.append(
            dict(codec=("raw", "zstd", "brotli", "xz")[c], raw=n, packed=len(b))
        )
    r.end()
    return metadata, streams, sizes


def describe(archive: bytes) -> dict:
    m, streams, sizes = extract(archive)
    names = (
        ["joint"]
        if m["plan"]["joint"]
        else ["fallback"]
        if m["stats"].get("fallback")
        else STREAMS
    )
    return dict(
        archive_bytes=len(archive),
        raw_bytes=m["length"],
        plan=m["plan"],
        stats=m["stats"],
        streams={k: v for k, v in zip(names, sizes)},
        framing_bytes=len(archive) - sum(s["packed"] for s in sizes),
    )


def decode(archive: bytes) -> bytes:
    m, streams, _ = extract(archive)
    p = m["plan"]
    stats = m["stats"]
    if p["joint"]:
        r = Reader(streams[0])
        streams = []
        while r.p < len(r.b):
            streams.append(r.blob())
    if stats.get("fallback"):
        out = streams[0]
    else:
        if len(streams) != len(STREAMS):
            raise ValueError("stream count")
        s = [Reader(b) for b in streams]
        stops, prefixes, suffixes = getdict(s[0]), getdict(s[0]), getdict(s[0])
        templates = []
        for _ in range(s[1].u()):
            n = s[1].u()
            key = [s[1].u() for _ in range(n)]
            arr = tuple(s[1].z() for _ in range(n - 1))
            dw = tuple(s[1].z() for _ in range(n))
            templates.append((key, arr, dw))
        output = [None] * stats["trips"]
        starts = {}
        previous = {}
        prevtid = b""
        previ = 0
        prevprefix = prevsuffix = 0
        scale = stats["scale"]
        # Prefix context needs the current ID prefix before reading its start.
        for trip in range(stats["trips"]):
            t = s[2].u()
            flags = s[2].take(1)[0]
            key, ta, td = templates[t]
            n = len(key)
            if flags & ~3:
                raise ValueError("trip flags")
            if flags & 2:
                prevprefix += s[7].z()
                prevsuffix += s[8].z()
                pr = prefixes[prevprefix]
                sf = suffixes[prevsuffix]
            else:
                if p["id"] == "raw":
                    tid = s[10].blob()
                else:
                    common = s[10].u()
                    if common > len(prevtid):
                        raise ValueError("ID prefix")
                    tid = prevtid[:common] + s[10].blob()
                    prevtid = tid
                parts = idparts(tid)
                pr = parts[0] if parts else b""
            context = (
                t if p["start"] == "template" else pr if p["start"] == "prefix" else 0
            )
            start = starts.get(context, 0) + s[3].z()
            starts[context] = start
            if flags & 2:
                sec = start * scale
                predicted = (
                    sec * 5 // 3
                    if stats["numeric"] == 0
                    else sec // 3600 * 10000 + sec // 60 % 60 * 100 + sec % 60
                )
                num = predicted + s[9].z()
                if not 0 <= num <= 999999:
                    raise ValueError("ID number")
                tid = pr + b"_" + f"{num:06d}".encode() + b"_" + sf
            if p["template"] == "previous":
                ta, td = previous.get(t, (ta, td))
            arr = tuple(a + b for a, b in zip(ta, readres(s[4], n - 1, p["residual"])))
            dw = tuple(a + b for a, b in zip(td, readres(s[5], n, p["residual"])))
            previous[t] = (arr, dw)
            if flags & 1:
                seq = []
                prev = 0
                for _ in range(n):
                    prev += s[6].z() + 1
                    seq.append(prev)
            else:
                seq = range(1, n + 1)
            off = [0]
            for v in arr:
                off.append(off[-1] + v if p["predictor"] == "interval" else v)
            lines = []
            for k, a, d, q in zip(key, off, dw, seq):
                if q < 0:
                    raise ValueError("sequence")
                at = (start + a) * scale
                lines.append(
                    b",".join(
                        (
                            tid,
                            stops[k],
                            base.fmt(at),
                            base.fmt(at + d * scale),
                            str(q).encode(),
                        )
                    )
                )
            if p["order"] == "template":
                previ += s[11].z()
                index = previ
            else:
                index = trip
            if not 0 <= index < len(output) or output[index] is not None:
                raise ValueError("permutation")
            output[index] = lines
        for r in s:
            r.end()
        sep = b"\r\n" if m["flags"] & 4 else b"\n"
        out = sep.join(
            [bytes.fromhex(m["header"])] + [line for rows in output for line in rows]
        ) + (sep if m["flags"] & 2 else b"")
    if len(out) != m["length"] or zlib.crc32(out) != m["crc"]:
        raise ValueError("restored length/checksum")
    return out
