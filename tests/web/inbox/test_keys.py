"""Inbox deep-link keys (#18, #19): the one grammar the builders, the parser,
and the rejection rules share — a round-trip without HTTP."""

import pytest

from app.web.inbox import keys


def test_built_keys_round_trip_through_the_parser():
    assert keys.item_id(keys.suggestion_key(11)) == 11
    assert keys.item_id(keys.write_key(7)) == 7
    assert keys.item_id(keys.parse_key(3)) == 3
    assert keys.item_id(keys.unparsed_key(1088)) == 1088
    assert all(
        keys.valid(key)
        for key in (
            keys.suggestion_key(11),
            keys.write_key(7),
            keys.parse_key(3),
            keys.unparsed_key(1088),
        )
    )


def test_token_key_is_valid_and_carries_no_id():
    assert keys.valid(keys.TOKEN)
    assert keys.item_id(keys.TOKEN) is None


@pytest.mark.parametrize("bad", ["", "s", "w", "zzz9", "token1", "s12a", "w-1"])
def test_bad_keys_are_rejected(bad):
    assert not keys.valid(bad)