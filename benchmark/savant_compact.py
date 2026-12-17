"""Frozen STC1 implementation of the earlier compact Savant plan.

The only algorithmic deviation is replacing repeated coordinate descent with
one exhaustive pass per section: all section contributions (including length
varints) are independent, so this gives exactly the same minimum and tie rule.
Uses the original Brotli CLI stdin framing for exact archive reproduction.
Fallback lines do not update modeled-row state, as runs describe modeled rows.
"""

import lzma
import re
import subprocess

MAGIC = b"STC1"
HEADER = b"trip_id,stop_id,arrival_time,departure_time,stop_sequence"
TIME = re.compile(rb"([0-9]{2,}):([0-5][0-9]):([0-5][0-9])\Z")
CODECS = (
    "raw",
    "zstd-1",
    "zstd-3",
    "zstd-9",
    "zstd-19",
    "brotli-5",
    "brotli-11",
    "xz-6",
    "xz-9",
)


def vint(n):
    if n < 0:
        raise ValueError("negative unsigned integer")
    out = bytearray()
    while n >= 128:
        out.append((n & 127) | 128)
        n >>= 7
    out.append(n)
    return bytes(out)


class Reader:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def take(self, n):
        if n < 0 or self.pos + n > len(self.data):
            raise ValueError("truncated stream")
        out = self.data[self.pos : self.pos + n]
        self.pos += n
        return out

    def uint(self):
        value, shift = 0, 0
        while True:
            byte = self.take(1)[0]
            value |= (byte & 127) << shift
            if byte < 128:
                return value
            shift += 7
            if shift > 4096:
                raise ValueError("integer too large")

    def done(self):
        if self.pos != len(self.data):
            raise ValueError("unused stream bytes")


def zig(n):
    return 2 * n if n >= 0 else -2 * n - 1


def unzig(n):
    return n // 2 if n % 2 == 0 else -(n // 2) - 1


def codec(data, index, reverse=False):
    name = CODECS[index]
    if name == "raw":
        return data
    family, level = name.split("-")
    if family == "zstd":
        import zstandard

        return (
            zstandard.ZstdDecompressor().decompress(data)
            if reverse
            else zstandard.ZstdCompressor(level=int(level), threads=0).compress(data)
        )
    if family == "xz":
        return (
            lzma.decompress(data) if reverse else lzma.compress(data, preset=int(level))
        )
    args = ["brotli", "-d", "-c"] if reverse else ["brotli", "-q", level, "-c"]
    return subprocess.run(args, input=data, capture_output=True, check=True).stdout


def dictionary(values):
    ordered = sorted(set(values))
    output, previous = bytearray(vint(len(ordered))), b""
    for value in ordered:
        prefix = 0
        while (
            prefix < min(len(previous), len(value))
            and previous[prefix] == value[prefix]
        ):
            prefix += 1
        suffix = value[prefix:]
        output += vint(prefix) + vint(len(suffix)) + suffix
        previous = value
    return bytes(output), {value: i for i, value in enumerate(ordered)}


def read_dictionary(data):
    reader, values, previous = Reader(data), [], b""
    for _ in range(reader.uint()):
        prefix, size = reader.uint(), reader.uint()
        if prefix > len(previous):
            raise ValueError("invalid dictionary prefix")
        previous = previous[:prefix] + reader.take(size)
        values.append(previous)
    reader.done()
    return values


def physical_lines(data):
    # split on LF only: CRLF is preserved and other bytes stay literal.
    pieces = data.split(b"\n")
    lines = [piece + b"\n" for piece in pieces[:-1]]
    if pieces[-1]:
        lines.append(pieces[-1])
    return lines


def parse_time(value):
    match = TIME.fullmatch(value)
    if match is None:
        return None
    h, m, s = map(int, match.groups())
    seconds = h * 3600 + m * 60 + s
    return seconds if format_time(seconds) == value else None


def format_time(seconds):
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return ("%02d:%02d:%02d" % (h, m, s)).encode("ascii")


def model(lines, terminator):
    modeled, falls, runs = [], bytearray(), []
    previous_fallback, previous_trip, previous_arrival = -1, None, None
    previous_sequence = 0
    arrivals, departures, sequences = bytearray(), bytearray(), bytearray()
    for index, raw in enumerate(lines):
        terminated = bool(terminator) and raw.endswith(terminator)
        body = raw[: -len(terminator)] if terminated else raw
        fields = body.split(b",")
        valid = (
            (terminated or index == len(lines) - 1)
            and b"\r" not in body
            and b"\n" not in body
            and len(fields) == 5
        )
        arr = dep = seq = None
        if valid:
            trip, stop, a, d, sequence = fields
            try:
                arr, dep = parse_time(a), parse_time(d)
                seq = int(sequence)
                valid = (
                    bool(trip)
                    and bool(stop)
                    and arr is not None
                    and dep is not None
                    and seq >= 0
                    and str(seq).encode() == sequence
                )
            except (ValueError, OverflowError):
                valid = False
            if valid and trip == previous_trip and arr < previous_arrival:
                valid = False
        if not valid:
            falls += vint(index - previous_fallback) + vint(len(raw)) + raw
            previous_fallback = index
            continue
        if trip != previous_trip:
            runs.append([trip, 0])
            previous_arrival, previous_sequence = None, 0
        runs[-1][1] += 1
        arrivals += vint(arr if previous_arrival is None else arr - previous_arrival)
        departures += vint(zig(dep - arr))
        expected = previous_sequence + 1
        sequences += vint(0 if seq == expected else 1 + zig(seq - expected))
        modeled.append((trip, stop))
        previous_trip, previous_arrival, previous_sequence = trip, arr, seq
    tripd, trips = dictionary(row[0] for row in modeled)
    stopd, stops = dictionary(row[1] for row in modeled)
    tripr = vint(len(runs)) + b"".join(vint(trips[trip]) + vint(n) for trip, n in runs)
    stopi = b"".join(vint(stops[stop]) for _, stop in modeled)
    return [
        bytes(falls),
        tripd,
        tripr,
        stopd,
        stopi,
        bytes(arrivals),
        bytes(departures),
        bytes(sequences),
    ]


def artifact(mode, final_newline, terminator, header, ndata, sections):
    entries, payloads = [], []
    for name, raw in sections:
        # These are the complete varying costs; other framing bytes are fixed.
        candidates = []
        for index in range(len(CODECS)):
            packed = codec(raw, index)
            cost = len(packed) + len(vint(len(packed)))
            candidates.append((cost, index, packed))
        _, index, packed = min(candidates)
        entries.append(bytes([name, index]) + vint(len(raw)) + vint(len(packed)))
        payloads.append(packed)
    return (
        MAGIC
        + bytes([1, mode, int(final_newline)])
        + vint(len(terminator))
        + terminator
        + vint(len(header))
        + header
        + vint(ndata)
        + vint(len(entries))
        + b"".join(entries)
        + b"".join(payloads)
    )


def encode(data: bytes) -> bytes:
    lines = physical_lines(data)
    header = lines[0] if lines else b""
    body = lines[1:]
    terminator = (
        b"\r\n"
        if header.endswith(b"\r\n")
        else b"\n"
        if header.endswith(b"\n")
        else b""
    )
    header_body = header[: -len(terminator)] if terminator else header
    final = bool(terminator and data.endswith(terminator))
    if header_body != HEADER:
        return artifact(1, final, terminator, header, len(body), [(8, b"".join(body))])
    # Replay the structured mode selected on both pinned feeds. This skips
    # the original losing whole-file fallback search, so timings differ.
    return artifact(
        0,
        final,
        terminator,
        header,
        len(body),
        list(enumerate(model(body, terminator))),
    )


def decode(archive: bytes) -> bytes:
    reader = Reader(archive)
    if reader.take(4) != MAGIC or reader.take(1) != b"\x01":
        raise ValueError("invalid STC1 magic/version")
    mode, final = reader.take(2)
    if mode not in (0, 1) or final not in (0, 1):
        raise ValueError("invalid mode/terminator flag")
    terminator = reader.take(reader.uint())
    header = reader.take(reader.uint())
    ndata, count = reader.uint(), reader.uint()
    entries = []
    for _ in range(count):
        name, index = reader.take(2)
        entries.append((name, index, reader.uint(), reader.uint()))
    sections = {}
    for name, index, rawlen, complen in entries:
        if index >= len(CODECS) or name in sections:
            raise ValueError("invalid section")
        payload = codec(reader.take(complen), index, True)
        if len(payload) != rawlen:
            raise ValueError("invalid section length")
        sections[name] = payload
    reader.done()
    if mode == 1:
        if set(sections) != {8}:
            raise ValueError("invalid raw sections")
        return header + sections[8]
    if set(sections) != set(range(8)):
        raise ValueError("invalid structured sections")
    trips, stops = read_dictionary(sections[1]), read_dictionary(sections[3])
    runreader, runs = Reader(sections[2]), []
    for _ in range(runreader.uint()):
        trip_index, size = runreader.uint(), runreader.uint()
        if trip_index >= len(trips) or not size:
            raise ValueError("invalid trip run")
        runs.append((trips[trip_index], size))
    runreader.done()
    fallreader, falls, position = Reader(sections[0]), {}, -1
    while fallreader.pos < len(fallreader.data):
        delta = fallreader.uint()
        position += delta
        if not delta or position >= ndata:
            raise ValueError("invalid fallback position")
        falls[position] = fallreader.take(fallreader.uint())
    if sum(n for _, n in runs) + len(falls) != ndata:
        raise ValueError("row count mismatch")
    stopr, arrr, depr, seqr = [Reader(sections[k]) for k in (4, 5, 6, 7)]
    output, run_index, remaining = bytearray(header), 0, 0
    for line in range(ndata):
        if line in falls:
            output += falls[line]
            continue
        if not remaining:
            trip, remaining = runs[run_index]
            run_index += 1
            previous_arrival, previous_sequence = None, 0
        stop_index = stopr.uint()
        if stop_index >= len(stops):
            raise ValueError("invalid stop index")
        value = arrr.uint()
        arrival = value if previous_arrival is None else previous_arrival + value
        departure = arrival + unzig(depr.uint())
        value = seqr.uint()
        sequence = previous_sequence + 1 + (unzig(value - 1) if value else 0)
        if min(arrival, departure, sequence) < 0:
            raise ValueError("invalid negative modeled value")
        output += b",".join(
            (
                trip,
                stops[stop_index],
                format_time(arrival),
                format_time(departure),
                str(sequence).encode(),
            )
        )
        if line < ndata - 1 or final:
            output += terminator
        remaining -= 1
        previous_arrival, previous_sequence = arrival, sequence
    for stream in (stopr, arrr, depr, seqr):
        stream.done()
    return bytes(output)
