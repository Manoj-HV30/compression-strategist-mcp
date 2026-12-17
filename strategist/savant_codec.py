"""Faithful STC1 trip-template proposal implementation.

All four independent first-appearance/lexicographic trip/stop dictionary orders
are compared across zstd19, brotli11 and xz9 using complete artifact lengths.
Ties use codec order zstd/brotli/xz, then dictionary order first/first,
first/lexicographic, lexicographic/first, lexicographic/lexicographic.
The proposal's bitmap text conflicts about unused bits: MSB-first is followed,
so unused LOW bits are zero. No other proposal deviations or added transforms.
"""
import re
import subprocess

MAGIC = b'STC1'
COMMANDS = (('zstd', '-q', '-19', '-T1', '-c'),
            ('brotli', '-q', '11', '-c'), ('xz', '-9', '-T1', '-c'))
TIME = re.compile(rb'[0-9]{2}:[0-9]{2}:[0-9]{2}\Z')
SEQ = re.compile(rb'(?:0|[1-9][0-9]*)\Z')


def _v(value):
    if value < 0:
        raise ValueError('negative unsigned integer')
    out = bytearray()
    while value >= 128:
        out.append((value & 127) | 128)
        value >>= 7
    out.append(value)
    return bytes(out)


def _signed(value):
    return _v(2 * value if value >= 0 else -2 * value - 1)


class _Reader:
    def __init__(self, data):
        self.data, self.position = data, 0

    def integer(self):
        value, shift = 0, 0
        while True:
            byte = self.take(1)[0]
            value |= (byte & 127) << shift
            if byte < 128:
                return value
            shift += 7

    def signed(self):
        value = self.integer()
        return -(value // 2) - 1 if value & 1 else value // 2

    def take(self, size):
        if size < 0 or size > len(self.data) - self.position:
            raise ValueError('truncated STC1 section')
        start = self.position
        self.position += size
        return self.data[start:self.position]

    def section(self):
        return self.take(self.integer())

    def end(self):
        if self.position != len(self.data):
            raise ValueError('unused STC1 section bytes')


def _decimal_value(data):
    # Chunking also supports valid sequences above Python's decimal digit limit.
    value = 0
    for start in range(0, len(data), 9):
        chunk = data[start:start + 9]
        value = value * 10 ** len(chunk) + int(chunk)
    return value


def _decimal_bytes(value):
    if value < 0:
        raise ValueError('negative sequence')
    chunks = []
    while value >= 1_000_000_000:
        value, remainder = divmod(value, 1_000_000_000)
        chunks.append(f'{remainder:09d}'.encode())
    return str(value).encode() + b''.join(reversed(chunks))


def _time_value(value):
    if not TIME.fullmatch(value):
        return None
    hour, minute, second = int(value[:2]), int(value[3:5]), int(value[6:])
    return hour * 3600 + minute * 60 + second if minute < 60 and second < 60 else None


def _time_bytes(value):
    if not 0 <= value <= 359999:
        raise ValueError('time outside canonical two-digit hour range')
    hour, rem = divmod(value, 3600)
    minute, second = divmod(rem, 60)
    return f'{hour:02d}:{minute:02d}:{second:02d}'.encode()


def _canonical(line):
    if not line.endswith(b'\n') or b'\r' in line or b'"' in line:
        return None
    fields = line[:-1].split(b',')
    if len(fields) != 5 or not SEQ.fullmatch(fields[4]):
        return None
    arrival, departure = _time_value(fields[2]), _time_value(fields[3])
    if arrival is None or departure is None:
        return None
    return fields[0], fields[1], arrival, departure, _decimal_value(fields[4])


def _dictionary(values, lexical):
    entries = list(dict.fromkeys(values))
    if lexical:
        entries.sort()
    index = {value: i for i, value in enumerate(entries)}
    frame = _v(len(entries)) + b''.join(_v(len(value)) + value for value in entries)
    return frame, index


def _read_dictionary(reader):
    count = reader.integer()
    if count > len(reader.data) - reader.position:
        raise ValueError('impossible dictionary count')
    return [reader.section() for _ in range(count)]


def _compress(payload, codec):
    proc = subprocess.run(COMMANDS[codec], input=payload, capture_output=True)
    if proc.returncode:
        raise RuntimeError(proc.stderr.decode(errors='replace'))
    return proc.stdout


def _decompress(payload, codec):
    proc = subprocess.run((COMMANDS[codec][0], '-d', '-c'), input=payload, capture_output=True)
    if proc.returncode:
        raise ValueError(proc.stderr.decode(errors='replace'))
    return proc.stdout


def encode(data: bytes) -> bytes:
    pieces = data.split(b'\n')
    lines = [part + b'\n' for part in pieces[:-1]] + ([pieces[-1]] if pieces[-1] else [])
    bitmap = bytearray((len(lines) + 7) // 8)
    rows, fallback = [], bytearray()
    for i, line in enumerate(lines):
        row = _canonical(line)
        if row is None:
            bitmap[i // 8] |= 1 << (7 - i % 8)
            fallback.extend(_v(len(line)))
            fallback.extend(line)
        else:
            rows.append(row)
    runs, times, sequences = [], bytearray(), bytearray()
    previous_trip = None
    for position, (trip, stop, arrival, departure, sequence) in enumerate(rows):
        if position == 0 or trip != previous_trip:
            runs.append([trip, 1])
            times.extend(_v(arrival))
            sequences.extend(_v(sequence))
        else:
            runs[-1][1] += 1
            times.extend(_signed(arrival - previous_arrival))
            sequences.extend(_signed(sequence - previous_sequence - 1))
        times.extend(_signed(departure - arrival))
        previous_trip, previous_arrival, previous_sequence = trip, arrival, sequence
    payloads = []
    for trip_lexical in (False, True):
        trip_dict, trip_ids = _dictionary((row[0] for row in rows), trip_lexical)
        trip_section = trip_dict + _v(len(runs)) + b''.join(_v(trip_ids[trip]) + _v(length) for trip, length in runs)
        for stop_lexical in (False, True):
            stop_dict, stop_ids = _dictionary((row[1] for row in rows), stop_lexical)
            stop_section = stop_dict + _v(len(rows)) + b''.join(_v(stop_ids[row[1]]) for row in rows)
            sections = (bitmap, trip_section, stop_section, times, sequences, fallback)
            payload = b'\0' + _v(len(lines)) + b''.join(_v(len(section)) + section for section in sections)
            payloads.append(payload)
    best = None
    # Codec loop outside order loop implements the proposal's fixed codec tie order.
    for codec in range(3):
        for payload in payloads:
            frame = MAGIC + bytes([codec]) + _v(len(payload)) + _compress(payload, codec)
            if best is None or len(frame) < len(best):
                best = frame
    return best


def decode(archive: bytes) -> bytes:
    reader = _Reader(archive)
    if reader.take(4) != MAGIC:
        raise ValueError('invalid STC1 magic')
    codec = reader.take(1)[0]
    if codec >= len(COMMANDS):
        raise ValueError('unknown STC1 codec')
    expected_size = reader.integer()
    payload = _decompress(reader.take(len(archive) - reader.position), codec)
    if len(payload) != expected_size:
        raise ValueError('STC1 payload length mismatch')
    reader = _Reader(payload)
    if reader.take(1) != b'\0':
        raise ValueError('unsupported STC1 flags')
    line_count = reader.integer()
    bitmap, trip_data, stop_data, time_data, seq_data, fallback_data = [reader.section() for _ in range(6)]
    reader.end()
    if len(bitmap) != (line_count + 7) // 8:
        raise ValueError('invalid bitmap length')
    if line_count % 8 and bitmap[-1] & ((1 << (8 - line_count % 8)) - 1):
        raise ValueError('nonzero unused bitmap bits')
    fallback_count = sum(byte.bit_count() for byte in bitmap)
    canonical_count = line_count - fallback_count
    trips = _Reader(trip_data)
    trip_dict = _read_dictionary(trips)
    run_count = trips.integer()
    if run_count > canonical_count:
        raise ValueError('invalid run count')
    runs, total = [], 0
    for _ in range(run_count):
        index, length = trips.integer(), trips.integer()
        if index >= len(trip_dict) or not length or length > canonical_count - total:
            raise ValueError('invalid trip run')
        runs.append((trip_dict[index], length))
        total += length
    trips.end()
    if total != canonical_count:
        raise ValueError('trip run length mismatch')
    stops = _Reader(stop_data)
    stop_dict = _read_dictionary(stops)
    if stops.integer() != canonical_count:
        raise ValueError('stop count mismatch')
    times, sequences = _Reader(time_data), _Reader(seq_data)
    canonical = []
    for trip, length in runs:
        for i in range(length):
            arrival = times.integer() if i == 0 else arrival + times.signed()
            departure = arrival + times.signed()
            sequence = sequences.integer() if i == 0 else sequence + 1 + sequences.signed()
            index = stops.integer()
            if index >= len(stop_dict):
                raise ValueError('invalid stop dictionary index')
            canonical.append(b','.join((trip, stop_dict[index], _time_bytes(arrival),
                                         _time_bytes(departure), _decimal_bytes(sequence))) + b'\n')
    for section in (stops, times, sequences):
        section.end()
    fallbacks = _Reader(fallback_data)
    output, position = [], 0
    for i in range(line_count):
        if bitmap[i // 8] & (1 << (7 - i % 8)):
            output.append(fallbacks.section())
        else:
            output.append(canonical[position])
            position += 1
    fallbacks.end()
    return b''.join(output)
