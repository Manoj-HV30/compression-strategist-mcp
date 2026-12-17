"""STC1 modal-template codec; standalone, with all metadata charged.
Engineering choices: split variant partitions exact offset vectors (a deterministic
cluster rule); sequence spellings with leading zeroes use global fallback.
Brotli uses its Python binding or the brotli CLI. Raw fallback flags bit 3 identifies uncompressed
payload; otherwise fallback is Zstandard. Streams and candidates include all
framing bytes. Bitmap padding is per trip. Time ID offsets are always seconds.
"""

import collections
import lzma
import re
import shutil
import subprocess

import zstandard as zstd

try:
    import brotli
except ImportError:
    brotli = None
BROTLI_CLI = shutil.which("brotli") if brotli is None else None

MAGIC = b"STC1"
TIME = re.compile(rb"([0-9]{2,}):([0-5][0-9]):([0-5][0-9])\Z")
STOP = re.compile(rb"([A-Z0-9]+)([NS])\Z")


def uv(n):
    if n < 0:
        raise ValueError("negative unsigned integer")
    out = bytearray()
    while n >= 128:
        out.append((n & 127) | 128)
        n >>= 7
    out.append(n)
    return bytes(out)


def zz(n):
    return uv(n * 2 if n >= 0 else -n * 2 - 1)


def blob(b):
    return uv(len(b)) + b


class Reader:
    def __init__(self, b):
        self.b, self.p = b, 0

    def take(self, n):
        if n < 0 or self.p + n > len(self.b):
            raise ValueError("truncated")
        b = self.b[self.p : self.p + n]
        self.p += n
        return b

    def u(self):
        n = shift = 0
        while True:
            x = self.take(1)[0]
            n |= (x & 127) << shift
            if x < 128:
                return n
            shift += 7
            if shift > 128:
                raise ValueError("oversized integer")

    def z(self):
        n = self.u()
        return -(n // 2) - 1 if n & 1 else n // 2

    def blob(self):
        return self.take(self.u())

    def end(self):
        if self.p != len(self.b):
            raise ValueError("trailing stream data")


def fmt(t):
    if t < 0:
        raise ValueError("negative time")
    return f"{t // 3600:02d}:{t // 60 % 60:02d}:{t % 60:02d}".encode()


def parse_time(s):
    m = TIME.fullmatch(s)
    if not m:
        raise ValueError("time")
    a, b, c = map(int, m.groups())
    t = a * 3600 + b * 60 + c
    if fmt(t) != s:
        raise ValueError("time spelling")
    return t


def parse(data):
    if not data:
        raise ValueError("empty")
    crlf = b"\r\n" in data
    sep = b"\r\n" if crlf else b"\n"
    if b"\r" in data.replace(b"\r\n", b"") or (
        crlf and b"\n" in data.replace(b"\r\n", b"")
    ):
        raise ValueError("mixed endings")
    final = data.endswith(sep)
    lines = data.split(sep)
    if final:
        lines.pop()
    header = lines.pop(0)
    if len(header.split(b",")) != 5 or b'"' in header:
        raise ValueError("header")
    trips = []
    for line in lines:
        f = line.split(b",")
        if len(f) != 5 or any(not x for x in f) or b'"' in line:
            raise ValueError("fields")
        tid, stop, a, d, s = f
        if not re.fullmatch(rb"0|[1-9][0-9]*", s):
            raise ValueError("sequence")
        row = (stop, parse_time(a), parse_time(d) - parse_time(a), int(s))
        if not trips or trips[-1][0] != tid:
            trips.append((tid, []))
        trips[-1][1].append(row)
    if not trips:
        raise ValueError("no rows")
    return header, trips, int(final) * 2 + int(crlf) * 4


def compress(b):
    opts = [
        (0, b),
        (1, zstd.ZstdCompressor(level=19).compress(b)),
        (3, lzma.compress(b, preset=9)),
    ]
    if brotli is not None:
        opts.append((2, brotli.compress(b, quality=11)))
    elif BROTLI_CLI:
        opts.append(
            (
                2,
                subprocess.run(
                    [BROTLI_CLI, "-q", "11", "-c"],
                    input=b,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=True,
                ).stdout,
            )
        )
    return min(opts, key=lambda x: (len(x[1]), x[0]))


def decompress(c, b):
    if c == 0:
        return b
    if c == 1:
        return zstd.ZstdDecompressor().decompress(b)
    if c == 2 and brotli is not None:
        return brotli.decompress(b)
    if c == 2 and BROTLI_CLI:
        return subprocess.run(
            [BROTLI_CLI, "-d", "-c"],
            input=b,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        ).stdout
    if c == 3:
        return lzma.decompress(b)
    raise ValueError("unsupported codec")


def bitmap(values):
    out = bytearray((len(values) + 7) // 8)
    for i, v in enumerate(values):
        if v:
            out[i // 8] |= 128 >> (i % 8)
    return out


def bits(r, n):
    b = r.take((n + 7) // 8)
    return [(b[i // 8] >> (7 - i % 8)) & 1 for i in range(n)]


def mode(values):
    c = collections.Counter(values)
    return max(c, key=c.get)


def candidate(data, parsed, threshold, split, scale, cached):
    header, trips, flags = parsed
    stops = list(dict.fromkeys(row[0] for _, rows in trips for row in rows))
    si = {s: i for i, s in enumerate(stops)}
    streams = [bytearray() for _ in range(12)]
    prefixes = list(
        dict.fromkeys(STOP.fullmatch(s)[1] for s in stops if STOP.fullmatch(s))
    )
    pi = {p: i for i, p in enumerate(prefixes)}
    s = streams[0]
    s += uv(len(prefixes))
    for p in prefixes:
        s += blob(p)
    s += uv(len(stops))
    for stop in stops:
        m = STOP.fullmatch(stop)
        if m:
            s += uv((pi[m[1]] << 1) | (m[2] == b"S"))
        else:
            s += uv(len(prefixes) * 2) + blob(stop)
    records = []
    groups = collections.defaultdict(list)
    for tid, rows in trips:
        key = tuple(si[r[0]] for r in rows)
        start = rows[0][1] // scale
        off = tuple(r[1] // scale - start for r in rows)
        dwell = tuple(r[2] // scale for r in rows)
        record = (tid, key, start, off, dwell, tuple(r[3] for r in rows))
        records.append(record)
        groups[key].append(record)
    templates = []
    assignment = {}
    for key, recs in groups.items():
        if len(recs) < threshold:
            continue
        partitions = collections.defaultdict(list)
        for r in recs:
            partitions[r[3] if split else None].append(r)
        for part, recs2 in partitions.items():
            off = tuple(mode(r[3][i] for r in recs2) for i in range(len(key)))
            dw = tuple(mode(r[4][i] for r in recs2) for i in range(len(key)))
            assignment[(key, part)] = len(templates) + 1
            templates.append((key, off, dw))
    s = streams[1]
    s += uv(len(templates))
    for key, off, dw in templates:
        s += uv(len(key))
        for x in key:
            s += uv(x)
        prev = 0
        for x in off:
            s += zz(x - prev)
            prev = x
        for x in dw:
            s += zz(x)
    idparts = []
    ip = []
    isu = []
    for tid, *_ in records:
        p = tid.rsplit(b"_", 2)
        valid = False
        if len(p) == 3 and re.fullmatch(rb"[0-9]{6}", p[1]):
            try:
                t = parse_time(p[1][:2] + b":" + p[1][2:4] + b":" + p[1][4:])
                valid = True
            except ValueError:
                pass
        if valid:
            idparts.append((p[0], p[2], t))
            ip.append(p[0])
            isu.append(p[2])
        else:
            idparts.append(None)
    ip = list(dict.fromkeys(ip))
    isu = list(dict.fromkeys(isu))
    ipi = {p: i for i, p in enumerate(ip)}
    isi = {p: i for i, p in enumerate(isu)}
    s = streams[9]
    for dictionary in (ip, isu):
        s += uv(len(dictionary))
        for x in dictionary:
            s += blob(x)
    prevstart = {}
    prevlit = b""
    for rec, parts in zip(records, idparts):
        tid, key, start, off, dw, seq = rec
        n = len(key)
        t = assignment.get((key, off if split else None), 0)
        nonstd = seq != tuple(range(1, n + 1))
        streams[2] += uv(t) + bytes([int(nonstd) | (int(parts is not None) << 1)])
        if t:
            streams[3] += zz(start - prevstart.get(t, 0))
            prevstart[t] = start
            _, to, td = templates[t - 1]
            changes = [off[i] != to[i] for i in range(1, n)]
            streams[4] += bitmap(changes)
            for i, v in enumerate(changes, 1):
                if v:
                    streams[5] += zz(off[i] - to[i])
            changes = [dw[i] != td[i] for i in range(n)]
            streams[6] += bitmap(changes)
            for i, v in enumerate(changes):
                if v:
                    streams[7] += zz(dw[i] - td[i])
        else:
            s = streams[11]
            s += uv(n) + zz(start)
            prev = 0
            for stop, o, d in zip(key, off, dw):
                s += uv(stop) + zz(o - prev) + zz(d)
                prev = o
        if nonstd:
            full = b"".join(uv(x) for x in seq)
            delta = uv(seq[0]) + b"".join(zz(seq[i] - seq[i - 1]) for i in range(1, n))
            usefull = len(full) < len(delta)
            streams[8] += bytes([usefull]) + (full if usefull else delta)
        if parts:
            p, su, tim = parts
            streams[9] += uv(ipi[p]) + uv(isi[su]) + zz(tim - start * scale)
        else:
            common = 0
            while (
                common < min(len(tid), len(prevlit)) and tid[common] == prevlit[common]
            ):
                common += 1
            streams[10] += uv(common) + blob(tid[common:])
            prevlit = tid
    out = bytearray(
        MAGIC
        + bytes([0, flags | int(scale == 30)])
        + uv(len(data))
        + blob(header)
        + uv(sum(len(r) for _, r in trips))
        + uv(len(trips))
        + uv(12)
    )
    packed = []
    for i, s in enumerate(streams):
        b = bytes(s)
        if b not in cached:
            cached[b] = compress(b)
        c, b = cached[b]
        out += bytes([i, c]) + uv(len(b))
        packed.append(b)
    for b in packed:
        out += b
    return bytes(out)


def encode(data: bytes) -> bytes:
    raw = zstd.ZstdCompressor(level=19).compress(data)
    rawflag = 0
    if len(data) < len(raw):
        raw = data
        rawflag = 8
    best = MAGIC + bytes([1, rawflag]) + uv(len(data)) + raw
    try:
        parsed = parse(data)
    except (ValueError, OverflowError):
        return best
    scales = [1]
    if all(r[1] % 30 == 0 and r[2] % 30 == 0 for _, rows in parsed[1] for r in rows):
        scales.append(30)
    cache = {}
    for threshold in (1, 2, 4, 8):
        for split in (False, True):
            for scale in scales:
                out = candidate(data, parsed, threshold, split, scale, cache)
                if (len(out), out[4]) < (len(best), best[4]):
                    best = out
    return best


def decode(archive: bytes) -> bytes:
    r = Reader(archive)
    if r.take(4) != MAGIC:
        raise ValueError("magic")
    modeid, flags = r.take(2)
    orig = r.u()
    if modeid == 1:
        payload = r.take(len(r.b) - r.p)
        out = payload if flags & 8 else zstd.ZstdDecompressor().decompress(payload)
        if len(out) != orig:
            raise ValueError("length")
        return out
    if modeid != 0 or flags & ~7:
        raise ValueError("mode")
    header = r.blob()
    rowcount = r.u()
    count = r.u()
    ns = r.u()
    if ns != 12:
        raise ValueError("stream count")
    desc = []
    for _ in range(ns):
        i, c = r.take(2)
        desc.append((i, c, r.u()))
    streams = {}
    for i, c, n in desc:
        if i in streams or i >= 12:
            raise ValueError("stream id")
        streams[i] = Reader(decompress(c, r.take(n)))
    r.end()
    s = [streams[i] for i in range(12)]
    prefixes = [s[0].blob() for _ in range(s[0].u())]
    stops = []
    for _ in range(s[0].u()):
        tag = s[0].u()
        if tag == len(prefixes) * 2:
            stops.append(s[0].blob())
        elif tag < len(prefixes) * 2:
            stops.append(prefixes[tag // 2] + (b"S" if tag & 1 else b"N"))
        else:
            raise ValueError("stop tag")
    templates = []
    for _ in range(s[1].u()):
        n = s[1].u()
        key = [s[1].u() for _ in range(n)]
        off = []
        prev = 0
        for _ in range(n):
            prev += s[1].z()
            off.append(prev)
        dw = [s[1].z() for _ in range(n)]
        templates.append((key, off, dw))
    ip = [s[9].blob() for _ in range(s[9].u())]
    isu = [s[9].blob() for _ in range(s[9].u())]
    lines = [header]
    prevstart = {}
    prevlit = b""
    scale = 30 if flags & 1 else 1
    rows = 0
    for _ in range(count):
        t = s[2].u()
        f = s[2].take(1)[0]
        if f & ~3:
            raise ValueError("trip flags")
        if t:
            key, to, td = templates[t - 1]
            n = len(key)
            off = to.copy()
            dw = td.copy()
            start = prevstart.get(t, 0) + s[3].z()
            prevstart[t] = start
            for i, v in enumerate(bits(s[4], n - 1), 1):
                if v:
                    off[i] += s[5].z()
            for i, v in enumerate(bits(s[6], n)):
                if v:
                    dw[i] += s[7].z()
        else:
            n = s[11].u()
            start = s[11].z()
            key = []
            off = []
            dw = []
            prev = 0
            for _ in range(n):
                key.append(s[11].u())
                prev += s[11].z()
                off.append(prev)
                dw.append(s[11].z())
        if n == 0:
            raise ValueError("empty trip")
        if f & 1:
            full = s[8].take(1)[0]
            if full not in (0, 1):
                raise ValueError("sequence mode")
            if full:
                seq = [s[8].u() for _ in range(n)]
            else:
                seq = [s[8].u()]
                for _ in range(n - 1):
                    seq.append(seq[-1] + s[8].z())
        else:
            seq = range(1, n + 1)
        if f & 2:
            p = ip[s[9].u()]
            su = isu[s[9].u()]
            tim = s[9].z() + start * scale
            if tim < 0 or tim // 3600 > 99:
                raise ValueError("trip id time")
            tid = p + b"_" + fmt(tim).replace(b":", b"") + b"_" + su
        else:
            common = s[10].u()
            if common > len(prevlit):
                raise ValueError("front code")
            tid = prevlit[:common] + s[10].blob()
            prevlit = tid
        for stop, o, d, q in zip(key, off, dw, seq):
            if q < 0:
                raise ValueError("sequence")
            a = (start + o) * scale
            lines.append(
                b",".join(
                    (tid, stops[stop], fmt(a), fmt(a + d * scale), str(q).encode())
                )
            )
        rows += n
    for stream in s:
        stream.end()
    sep = b"\r\n" if flags & 4 else b"\n"
    out = sep.join(lines) + (sep if flags & 2 else b"")
    if rows != rowcount or len(out) != orig:
        raise ValueError("count or length")
    return out
