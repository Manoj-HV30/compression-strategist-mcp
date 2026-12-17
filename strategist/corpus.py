"""Explicit, bounded corpus loading and content-free local evidence."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import stat

MAX_FILES = 128
MAX_TOTAL_BYTES = 16 * 1024 * 1024
MAX_FILE_BYTES = 8 * 1024 * 1024
SAMPLE_BYTES = 65536
SECRET_NAMES = {'.git', '.env', '.ssh', '.aws', '.gnupg', '.npmrc', '.netrc', 'credentials', 'credentials.json', 'secrets.json', 'secrets.yaml', 'secrets.yml', 'id_rsa', 'id_ed25519', 'id_ecdsa'}
SECRET_PATTERN = re.compile(
    rb"\bLLM_[A-Za-z0-9_-]{12,}|-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----|"
    rb"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\bgh[pousr]_[A-Za-z0-9]{20,}|"
    rb"\bsk-(?:proj-)?[A-Za-z0-9_-]{24,}|"
    # Literal assignment only: source identifiers such as decodeURIComponent
    # and __nccwpck_require__ are not credentials. Also handles JSON keys.
    rb"\b(?:api[_-]?key|access[_-]?token|client[_-]?secret|password)\b[\"']?\s*[=:]\s*[\"'][A-Za-z0-9_+/=-]{16,}[\"']|"
    rb"^(?:api[_-]?key|access[_-]?token|client[_-]?secret|password)\s*=\s*[A-Za-z0-9_+/=-]{24,}\s*$",
    re.I | re.M,
)


def relative_parts(value: str) -> tuple[str, ...]:
    if not value or '\\' in value or '\x00' in value:
        raise ValueError('Use a nonempty POSIX workspace-relative path.')
    path = PurePosixPath(value)
    if path.is_absolute() or any(p in {'', '.', '..'} for p in value.split('/')):
        raise ValueError('Absolute paths, traversal, and ambiguous path components are forbidden.')
    return path.parts


def check_names(parts: tuple[str, ...]) -> None:
    for part in parts:
        name = part.lower()
        if name in SECRET_NAMES or name.startswith('.env.') or name.endswith(('.pem', '.key', '.p12', '.pfx', '.keystore')):
            raise ValueError('Sensitive paths are excluded from corpus access.')


class Workspace:
    def __init__(self, root: str | Path):
        path = Path(root).absolute()
        if path.is_symlink():
            raise ValueError('Workspace root must not be a symbolic link.')
        self.root = path.resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError('Workspace root must be a directory.')

    def load(self, paths: list[str]) -> dict[str, bytes]:
        if not paths or len(paths) > MAX_FILES:
            raise ValueError(f'Select between 1 and {MAX_FILES} explicit files; directories/globs are not expanded.')
        files: dict[str, bytes] = {}
        total = 0
        for name in paths:
            parts = relative_parts(name)
            check_names(parts)
            canonical = '/'.join(parts)
            if canonical in files:
                raise ValueError('Duplicate corpus paths are forbidden.')
            # Walk anchored directory descriptors. O_NOFOLLOW blocks symlinks, including
            # a parent replaced during loading; O_NONBLOCK prevents FIFO hangs.
            fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                for part in parts[:-1]:
                    next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    os.close(fd)
                    fd = next_fd
                file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                with os.fdopen(file_fd, 'rb') as source:
                    info = os.fstat(source.fileno())
                    if not stat.S_ISREG(info.st_mode):
                        raise ValueError('Only regular files are allowed.')
                    if info.st_size > MAX_FILE_BYTES or total + info.st_size > MAX_TOTAL_BYTES:
                        raise ValueError('Corpus exceeds 8 MiB per file or 16 MiB total limit.')
                    data = source.read(min(MAX_FILE_BYTES, MAX_TOTAL_BYTES - total) + 1)
                    if len(data) > MAX_FILE_BYTES or total + len(data) > MAX_TOTAL_BYTES:
                        raise ValueError('Corpus grew beyond the configured limit while reading.')
            finally:
                os.close(fd)
            if SECRET_PATTERN.search(data):
                raise ValueError('Potential credential material detected; select a sanitized corpus.')
            files[canonical] = data
            total += len(data)
        return files

    def destination(self, value: str) -> Path:
        parts = relative_parts(value)
        check_names(parts)
        if len(parts) != 1:
            raise ValueError('Export destination must be a single new directory name directly under the workspace root.')
        destination = self.root / parts[0]
        if destination.exists() or destination.is_symlink():
            raise ValueError('Export destination must be a new directory.')
        return destination


def inspect(files: dict[str, bytes]) -> dict:
    rows = []
    for name, data in files.items():
        sample = data[:SAMPLE_BYTES]
        counts = Counter(sample)
        entropy = -sum((n / len(sample)) * math.log2(n / len(sample)) for n in counts.values()) if sample else 0.0
        try:
            text = sample.decode('utf-8')
            kind = 'utf8_text'
        except UnicodeDecodeError:
            text, kind = '', 'binary_or_partial_utf8'
        row = {'path': name, 'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest(), 'kind': kind,
               'sample_bytes': len(sample), 'sample_entropy_bits_per_byte': round(entropy, 3)}
        if text:
            row['sample_lines'] = len(text.splitlines())
            try:
                parsed = json.loads(data)
                row['json_shape'] = 'object' if isinstance(parsed, dict) else 'array' if isinstance(parsed, list) else 'scalar'
                row['json_field_count'] = len(parsed) if isinstance(parsed, dict) else None
            except (ValueError, UnicodeDecodeError, RecursionError):
                pass
        rows.append(row)
    return {'file_count': len(files), 'total_bytes': sum(map(len, files.values())), 'files': rows,
            'scope': list(files), 'limits': {'max_files': MAX_FILES, 'max_file_bytes': MAX_FILE_BYTES, 'max_total_bytes': MAX_TOTAL_BYTES},
            'sampling': 'First 65536 bytes per file; hashes and byte counts cover full files.'}


def relationships(files: dict[str, bytes]) -> dict:
    hashes: dict[str, list[str]] = {}
    line_sets = {}
    for name, data in files.items():
        hashes.setdefault(hashlib.sha256(data).hexdigest(), []).append(name)
        # Hash lines: observations never echo source text or attacker instructions.
        line_sets[name] = {hashlib.sha256(line).digest() for line in data[:SAMPLE_BYTES].splitlines() if len(line) >= 8}
    pairs = []
    names = list(files)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            left, right = files[a][:SAMPLE_BYTES], files[b][:SAMPLE_BYTES]
            prefix = 0
            for x, y in zip(left, right):
                if x != y:
                    break
                prefix += 1
            common = len(line_sets[a] & line_sets[b])
            union = len(line_sets[a] | line_sets[b])
            score = common / union if union else 0
            if common or prefix >= 16:
                pairs.append({'files': [a, b], 'shared_sample_lines': common, 'sample_line_jaccard': round(score, 4), 'shared_prefix_bytes': prefix})
    pairs.sort(key=lambda p: (p['sample_line_jaccard'], p['shared_prefix_bytes']), reverse=True)
    return {'scope': names, 'duplicate_groups': [v for v in hashes.values() if len(v) > 1], 'related_pairs': pairs[:50],
            'pair_count': len(pairs), 'sample_bytes_per_file': SAMPLE_BYTES,
            'interpretation': 'Shared structure suggests solid/dictionary compression; duplicates suggest deduplication. Validate all hypotheses with measured artifact sizes and round-trip verification.'}
