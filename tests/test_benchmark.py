"""Small offline checks for the README replay. No MTA snapshot required."""
import shutil

import pytest

from benchmark import baselines, iter_codec
from benchmark.inputs import MANIFEST, check, select, sha
from benchmark.verify import FIXED, evaluate

HEADER = b"trip_id,stop_id,arrival_time,departure_time,stop_sequence\n"
FIRST = b"A,11,01:00:00,01:00:00,1\n"
SECOND = b"B,10,01:30:00,01:31:00,1\n"
DATA = HEADER + FIRST + SECOND


def test_selection_preserves_header_and_order():
    assert select(DATA, {b"A"}, include=True) == HEADER + FIRST
    assert select(DATA, {b"A"}, include=False) == HEADER + SECOND


def test_changed_input_rejected():
    spec = {"bytes": len(DATA), "sha256": sha(DATA)}
    assert check(DATA, spec, "test") == DATA
    with pytest.raises(ValueError, match="pinned snapshot"):
        check(DATA[::-1], spec, "test")


@pytest.mark.parametrize("name", FIXED)
def test_earlier_codecs_verify_and_flag_wrong_expectation(name):
    pytest.importorskip("brotli")
    if name == "savant-compact" and not shutil.which("brotli"):
        pytest.skip("Optional Brotli executable unavailable")
    result = evaluate(DATA, name, {"bytes": 0, "sha256": ""})
    assert result["restored_sha256"] == sha(DATA)
    assert not result["hash_match"] and not result["size_match"]


@pytest.mark.parametrize("strategy", MANIFEST["plans"])
def test_iterative_winners_round_trip(strategy):
    pytest.importorskip("brotli")
    rounds = MANIFEST["plans"][strategy]
    assert [len(r["candidates"]) for r in rounds] == [3, 3]
    winner = min((c for r in rounds for c in r["candidates"]), key=lambda c: c["bytes"])
    assert iter_codec.decode(iter_codec.encode(DATA, winner["plan"])) == DATA


@pytest.mark.parametrize("name", ["csv-columns+xz9", "xz9", "zstd19"])
def test_baseline_round_trip(name):
    if not shutil.which("zstd" if name == "zstd19" else "xz"):
        pytest.skip("Optional command line compressor unavailable")
    assert baselines.decode(baselines.encode(DATA, name), name) == DATA
