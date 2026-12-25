"""Tests for limacharlie.json_compat.

It used orjson before, and scripts read what it writes. So most of these pin
what Python's json does differently by default and json_compat must not, or
what it does better than orjson and must keep doing.
"""

from __future__ import annotations

import dataclasses
import datetime
import enum
import json
import subprocess
import sys
import uuid

import pytest

from limacharlie.json_compat import dumps, dumps_pretty, loads

BOTH = pytest.mark.parametrize("encode", [dumps, dumps_pretty])


class Color(enum.Enum):
    RED = "red"


class Level(enum.IntEnum):
    HIGH = 3


@dataclasses.dataclass
class Point:
    x: int
    at: datetime.date
    _cache: int = 0


def _nested(depth):
    value = 1
    for _ in range(depth):
        value = [value]
    return value


def test_an_installed_orjson_is_not_used(tmp_path):
    """An environment from before the change still has orjson in it."""
    (tmp_path / "orjson.py").write_text("raise SystemExit('orjson was imported')\n")
    code = (
        "import sys; sys.path.insert(0, sys.argv[1])\n"
        "import limacharlie.cli, limacharlie.commands.search\n"
        "from limacharlie.json_compat import dumps, dumps_pretty, loads\n"
        "from limacharlie.output import format_output\n"
        "loads(dumps_pretty([1])), format_output([{'a': {'b': 1}}], 'table')\n"
        "assert 'orjson' not in sys.modules\n"
        "print(dumps({'a': [1]}))\n"
    )
    done = subprocess.run([sys.executable, "-c", code, str(tmp_path)], capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stdout.strip()) == (0, '{"a":[1]}'), done.stderr


class TestLayout:
    def test_compact(self):
        assert dumps({"a": [1, 2], "b": {"c": None}}) == '{"a":[1,2],"b":{"c":null}}'

    def test_pretty(self):
        assert dumps_pretty({"a": [1, {"b": True}], "c": [], "d": {}}) == (
            '{\n  "a": [\n    1,\n    {\n      "b": true\n    }\n  ],\n  "c": [],\n  "d": {}\n}'
        )


class TestText:
    @BOTH
    def test_is_not_escaped_to_ascii(self, encode):
        assert encode("é世😀 ") == '"é世😀 "'

    @BOTH
    def test_what_json_must_escape_is_escaped(self, encode):
        assert encode('"\\\n\x00\x1f') == r'"\"\\\n\u0000\u001f"'

    @BOTH
    def test_half_a_surrogate_pair_is_escaped(self, encode):
        """orjson refused the whole document, and raw it cannot be printed."""
        data = {"k\udfff": "é\ud800"}
        out = encode(data)
        out.encode("utf-8")
        assert r"é\ud800" in out
        assert json.loads(out) == data


class TestNumbers:
    @BOTH
    @pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
    def test_nan_and_infinity_are_null(self, encode, value):
        """json writes NaN and Infinity, which is not JSON: jq and other parsers refuse it."""
        data = {"a": [1.5, value], "b": {"c": (value,)}, "n": 2**70, "t": "é"}
        assert json.loads(encode(data)) == {"a": [1.5, None], "b": {"c": [None]}, "n": 2**70, "t": "é"}
        assert data["a"][1] is value

    @BOTH
    def test_integers_beyond_64_bits_are_exact(self, encode):
        """orjson refused to write them, and read them as a rounded float."""
        for n in (2**64 - 1, 2**64, -(2**63) - 1, 10**40):
            assert encode(n) == str(n)
            assert loads(str(n)) == n


class TestKeys:
    @BOTH
    def test_scalars(self, encode):
        data = {1: "i", 1.5: "f", True: "t", None: "n", Level.HIGH: "e"}
        assert json.loads(encode(data)) == {"1": "t", "1.5": "f", "null": "n", "3": "e"}

    @BOTH
    def test_dates_uuids_and_enums(self, encode):
        """YAML turns an unquoted date into one of these. json refuses such a key."""
        day = datetime.date(2026, 1, 2)
        data = {"x": [{day: 1, uuid.UUID(int=1): 2, Color.RED: {day: 3}, float("nan"): 4}]}
        assert json.loads(encode(data)) == {
            "x": [{"2026-01-02": 1, "00000000-0000-0000-0000-000000000001": 2, "red": {"2026-01-02": 3}, "null": 4}]
        }

    @BOTH
    @pytest.mark.parametrize("key", [(1, 2), b"a", Point(1, datetime.date(2026, 1, 2))])
    def test_others_are_refused(self, encode, key):
        with pytest.raises(TypeError):
            encode({key: 1})


class TestOtherTypes:
    @BOTH
    @pytest.mark.parametrize("value, expected", [
        (datetime.datetime(2026, 1, 2, 3, 4, 5), "2026-01-02T03:04:05"),
        (datetime.datetime(2026, 1, 2, 3, 4, 5, 6, datetime.timezone.utc), "2026-01-02T03:04:05.000006+00:00"),
        (datetime.date(2026, 1, 2), "2026-01-02"),
        (datetime.time(3, 4), "03:04:00"),
        (uuid.UUID(int=1), "00000000-0000-0000-0000-000000000001"),
        (Color.RED, "red"),
        (Level.HIGH, 3),
        (Point(1, datetime.date(2026, 1, 2)), {"x": 1, "at": "2026-01-02"}),
    ])
    def test_have_the_form_that_they_had(self, encode, value, expected):
        assert json.loads(encode([value])) == [expected]

    @BOTH
    @pytest.mark.parametrize("value", [{1}, b"a", object(), Point])
    def test_others_are_refused(self, encode, value):
        """Not written as the text that str() gives, which looks like data."""
        with pytest.raises(TypeError, match="not JSON serializable"):
            encode([value])

    @BOTH
    def test_a_value_that_contains_itself_is_refused(self, encode):
        loop: list = []
        loop.extend([loop, loop, {"a": loop}])
        with pytest.raises(TypeError):
            encode(loop)


class TestDepth:
    """A sender chooses how deep an event is nested."""

    def test_pretty_has_a_limit(self):
        """The output grows with the square of the depth. The limit is the one that orjson had."""
        assert json.loads(dumps_pretty(_nested(254))) == _nested(254)
        with pytest.raises(TypeError, match="254 levels"):
            dumps_pretty(_nested(255))
        with pytest.raises(TypeError, match="254 levels"):
            dumps_pretty({"a": ({"b": _nested(253)},)})

    def test_compact_does_not_fail_where_orjson_did(self):
        assert dumps(_nested(600)) == "[" * 600 + "1" + "]" * 600

    def test_far_too_deep_is_a_type_error(self):
        with pytest.raises(TypeError, match="nested too deeply"):
            dumps(_nested(200_000))

    @pytest.mark.parametrize("opening", ["[", '{"a":'])
    def test_parsing_far_too_deep_is_a_decode_error(self, opening):
        """Not a RecursionError: who reads lines skips the ones that are a ValueError."""
        with pytest.raises(json.JSONDecodeError):
            loads(opening * 200_000)


class TestLoads:
    @pytest.mark.parametrize("wrap", [bytes, bytearray, memoryview])
    def test_bytes(self, wrap):
        assert loads(wrap('{"é": [1]}'.encode())) == {"é": [1]}

    def test_the_last_of_two_equal_keys_counts(self):
        assert loads('{"a": 1, "a": 2}') == {"a": 2}

    @pytest.mark.parametrize("data", [
        "", " ", "{invalid", "[1,]", "1 2", "01", '"\x01"', "﻿{}",
        b"\xef\xbb\xbf{}", b'"\xff"', b'"\xed\xa0\x80"', '{"a":1}'.encode("utf-16"),
        pytest.param("1" * 5000, id="5000-digits"),
    ])
    def test_what_is_not_json_is_a_decode_error(self, data):
        with pytest.raises(json.JSONDecodeError):
            loads(data)

    def test_accepts_what_the_api_client_accepts(self):
        """orjson refused these, and a checkpoint table then left out the whole page they were in."""
        assert loads(r'"\ud800"') == "\ud800"
        assert loads("[1e400, NaN]")[0] == float("inf")
