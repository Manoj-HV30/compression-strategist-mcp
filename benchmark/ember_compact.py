"""Ember's self-contained trip templates and column streams, Zstandard level 19.

Clarifications: the proposal redundantly lists both an absolute first arrival
and its delta; we store only the delta (first block relative to zero), matching
its decoder pseudocode. Dictionary bytes themselves use the same raw/zstd
section wrapper so their full compressed cost enters template selection.
Only LF files ending in LF are structured; all other inputs use raw fallback.
Numeric stop prefixes with leading zeroes are literal stops to retain spelling.
Trip/stop IDs are preserved as bytes, without imposing UTF-8 normalization.
"""

import re
from collections import Counter

import zstandard as zstd

MAGIC = b"STC1\x01"
LINE = re.compile(
    rb'([^,\s"\r\n]+),([^,\s"\r\n]+),([0-9]{2,}):([0-9]{2}):([0-9]{2}),([0-9]{2,}):([0-9]{2}):([0-9]{2}),(0|[1-9][0-9]*)'
)
STOP = re.compile(rb"(0|[1-9][0-9]*)([A-Za-z]*)")
SENTINEL = 65535


def put(n):
    if n < 0:
        raise ValueError("negative unsigned integer")
    out = bytearray()
    while n >= 128:
        out.append((n & 127) | 128)
        n >>= 7
    out.append(n)
    return bytes(out)


def zig(n):
    return put(2 * n if n >= 0 else -2 * n - 1)


def blob(b):
    return put(len(b)) + b


class Reader:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def take(self, n):
        if n < 0 or self.pos + n > len(self.data):
            raise ValueError("truncated archive")
        result = self.data[self.pos : self.pos + n]
        self.pos += n
        return result

    def num(self):
        n = shift = 0
        while True:
            b = self.take(1)[0]
            n |= (b & 127) << shift
            if b < 128:
                return n
            shift += 7
            if shift > 10000:
                raise ValueError("oversized integer")

    def signed(self):
        n = self.num()
        return -(n // 2) - 1 if n & 1 else n // 2

    def blob(self):
        return self.take(self.num())

    def done(self):
        if self.pos != len(self.data):
            raise ValueError("trailing stream bytes")


def pack(data):
    compressed = zstd.ZstdCompressor(level=19).compress(data)
    return bytes([int(len(compressed) < len(data))]) + blob(
        compressed if len(compressed) < len(data) else data
    )


def unpack(reader):
    codec = reader.take(1)[0]
    payload = reader.blob()
    if codec not in (0, 1):
        raise ValueError("unknown codec")
    return zstd.ZstdDecompressor().decompress(payload) if codec else payload


def fmt(t):
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02}:{m:02}:{s:02}".encode()


def parse(data):
    if not data.endswith(b"\n") or b"\r" in data:
        return None
    lines = data.split(b"\n")
    header = lines[0]
    blocks = []
    for line in lines[1:-1]:
        match = LINE.fullmatch(line)
        if not match:
            return None
        trip, stop, ah, am, ass, dh, dm, ds, seq = match.groups()
        nums = list(map(int, (ah, am, ass, dh, dm, ds)))
        if any(n >= 60 for n in (nums[1], nums[2], nums[4], nums[5])):
            return None
        arrival = nums[0] * 3600 + nums[1] * 60 + nums[2]
        departure = nums[3] * 3600 + nums[4] * 60 + nums[5]
        if fmt(arrival) != b":".join((ah, am, ass)) or fmt(departure) != b":".join(
            (dh, dm, ds)
        ):
            return None
        if not blocks or blocks[-1][0] != trip:
            blocks.append((trip, []))
        blocks[-1][1].append((stop, arrival, departure, int(seq)))
    return header, blocks


def encode(data: bytes) -> bytes:
    try:
        parsed = parse(data)
    except (ValueError, OverflowError):
        parsed = None
    if parsed is None:
        return MAGIC + b"\0" + blob(b"") + b"\0" + blob(b"") + b"\1" + pack(data)
    header, blocks = parsed
    trips = list(dict.fromkeys(trip for trip, _ in blocks))
    trip_ids = {trip: i for i, trip in enumerate(trips)}
    suffixes = []
    suffix_ids = {}

    def stop_code(stop):
        match = STOP.fullmatch(stop)
        if match:
            prefix, suffix = match.groups()
            if suffix not in suffix_ids:
                suffix_ids[suffix] = len(suffixes)
                suffixes.append(suffix)
            return int(prefix), suffix_ids[suffix], b""
        return 0, SENTINEL, stop

    patterns = [tuple(stop_code(row[0]) for row in rows) for _, rows in blocks]
    # The reserved suffix ID is never assigned to a real suffix.
    if len(suffixes) >= SENTINEL:
        return MAGIC + b"\0" + blob(b"") + b"\0" + blob(b"") + b"\1" + pack(data)
    counts = Counter(patterns)
    first = {pattern: i for i, pattern in reversed(list(enumerate(patterns)))}
    candidates = []
    for threshold in (2, 3, 5, 10, float("inf")):
        templates = sorted(
            (p for p, count in counts.items() if count >= threshold),
            key=lambda p: (-counts[p], first[p]),
        )
        ids = {p: i for i, p in enumerate(templates)}
        dictionary = bytearray(put(len(trips)))
        for trip in trips:
            dictionary += blob(trip)
        dictionary += put(len(suffixes))
        for suffix in suffixes:
            dictionary += blob(suffix)
        dictionary += put(len(templates))
        for template in templates:
            dictionary += put(len(template))
            for prefix, suffix, literal in template:
                dictionary += put(prefix) + put(suffix)
                if suffix == SENTINEL:
                    dictionary += blob(literal)
        streams = [bytearray() for _ in range(7)]
        b, stops, suffix, literals, arrivals, dwell, sequences = streams
        b += put(len(blocks))
        previous_first = 0
        for (trip, rows), pattern in zip(blocks, patterns):
            start = rows[0][1]
            b += (
                put(trip_ids[trip])
                + zig(start - previous_first)
                + put(rows[0][3])
                + put(len(rows))
            )
            previous_first = start
            if pattern in ids:
                b += b"\0" + put(ids[pattern])
            else:
                b += b"\1"
                previous_prefix = 0
                for prefix, suffix_id, literal in pattern:
                    stops += zig(prefix - previous_prefix)
                    previous_prefix = prefix
                    suffix += put(suffix_id)
                    if suffix_id == SENTINEL:
                        literals += blob(literal)
            for i, (_, arr, dep, seq) in enumerate(rows):
                dwell += zig(dep - arr)
                if i:
                    arrivals += zig(arr - rows[i - 1][1])
                    sequences += zig(seq - rows[i - 1][3])
        artifact = (
            MAGIC
            + b"\1"
            + blob(header)
            + b"\0"
            + blob(pack(bytes(dictionary)))
            + bytes([len(streams)])
        )
        artifact += b"".join(pack(bytes(stream)) for stream in streams)
        candidates.append((len(artifact), len(templates), artifact))
    return min(candidates)[2]


def decode(archive: bytes) -> bytes:
    r = Reader(archive)
    if r.take(len(MAGIC)) != MAGIC:
        raise ValueError("bad magic/version")
    mode = r.take(1)[0]
    header = r.blob()
    if r.take(1) != b"\0":
        raise ValueError("unknown line ending")
    dictionary = r.blob()
    count = r.take(1)[0]
    streams = [Reader(unpack(r)) for _ in range(count)]
    r.done()
    if mode == 0:
        if count != 1:
            raise ValueError("invalid raw stream count")
        return streams[0].data
    if mode != 1 or count != 7:
        raise ValueError("unknown mode/stream count")
    wrapper = Reader(dictionary)
    d = Reader(unpack(wrapper))
    wrapper.done()
    trips = [d.blob() for _ in range(d.num())]
    suffixes = [d.blob() for _ in range(d.num())]
    templates = []

    def stop_text(prefix, suffix, literal):
        return (
            literal if suffix == SENTINEL else str(prefix).encode() + suffixes[suffix]
        )

    for _ in range(d.num()):
        template = []
        for _ in range(d.num()):
            prefix, suffix = d.num(), d.num()
            template.append(
                stop_text(prefix, suffix, d.blob() if suffix == SENTINEL else b"")
            )
        templates.append(template)
    d.done()
    b, stops, suffix, literals, arrivals, dwell, sequences = streams
    out = bytearray(header + b"\n")
    previous_first = 0
    for _ in range(b.num()):
        trip = trips[b.num()]
        arrival = previous_first + b.signed()
        previous_first = arrival
        sequence, n = b.num(), b.num()
        mode = b.take(1)[0]
        if mode == 0:
            pattern = templates[b.num()]
            if len(pattern) != n:
                raise ValueError("template length mismatch")
        elif mode == 1:
            pattern, prefix = [], 0
            for _ in range(n):
                prefix += stops.signed()
                suffix_id = suffix.num()
                pattern.append(
                    stop_text(
                        prefix,
                        suffix_id,
                        literals.blob() if suffix_id == SENTINEL else b"",
                    )
                )
        else:
            raise ValueError("invalid block mode")
        for i, stop in enumerate(pattern):
            if i:
                arrival += arrivals.signed()
                sequence += sequences.signed()
            departure = arrival + dwell.signed()
            out += (
                b",".join(
                    (trip, stop, fmt(arrival), fmt(departure), str(sequence).encode())
                )
                + b"\n"
            )
    for stream in streams:
        stream.done()
    return bytes(out)
