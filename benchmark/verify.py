"""Measure a frozen codec and verify the entire output after decoding."""

from time import perf_counter

from . import ember_chunked, ember_compact, iter_codec, savant_compact
from .inputs import MANIFEST, load, sha

FIXED = {
    "ember-chunked": ember_chunked,
    "ember-compact": ember_compact,
    "savant-compact": savant_compact,
}


def evaluate(data, name, expected, plan=None):
    start = perf_counter()
    if plan is not None:
        packed = iter_codec.encode(data, plan)
        decode = iter_codec.decode
    elif name in FIXED:
        codec = FIXED[name]
        packed = codec.encode(data)
        decode = codec.decode
    else:
        from .baselines import decode as restore
        from .baselines import encode

        packed = encode(data, name)

        def decode(archive):
            return restore(archive, name)

    mid = perf_counter()
    restored = decode(packed)
    end = perf_counter()
    if restored != data:
        raise ValueError(f"{name}: decoded bytes differ")
    digest = sha(packed)
    return dict(
        strategy=name,
        input_bytes=len(data),
        archive_bytes=len(packed),
        ratio=round(len(data) / len(packed), 2),
        archive_sha256=digest,
        restored_sha256=sha(restored),
        expected_bytes=expected["bytes"],
        size_match=len(packed) == expected["bytes"],
        hash_match=digest == expected["sha256"],
        encode_s=round(mid - start, 3),
        decode_s=round(end - mid, 3),
    )


def trial(root, split, name, plan=None):
    result = evaluate(load(root, split), name, MANIFEST["expected"][split][name], plan)
    return {"split": split, **result}
