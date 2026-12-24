"""How often a call is repeated, how long that takes, and who is told."""
import pytest

from tuxbox_release import feedpublish, publish, retry
from tuxbox_release.retry import CallFailed, retried

#: The pauses of a real run; while a test runs they are 0 (conftest).
PAUSES = retry.PAUSES


def test_the_pauses_grow_and_bridge_a_quarter_of_an_hour():
    assert 0 < PAUSES[0] <= 10, "a line that drops costs a run little"
    assert list(PAUSES) == sorted(PAUSES)
    assert 15 * 60 <= sum(PAUSES) <= 20 * 60


def test_a_step_is_told_whether_it_was_called_before():
    # Up to the last attempt: what a lost answer had done is there then too.
    told = []

    def step(again):
        told.append(again)
        raise CallFailed("HTTP 502")
    with pytest.raises(CallFailed):
        retried(step)
    assert told == [False] + [True] * len(PAUSES)


@pytest.mark.parametrize("module", [publish, feedpublish])
def test_an_upload_has_the_time_a_slow_line_needs(module):
    # An image of 300 MB at one Mbit/s.
    assert module.UPLOAD_TIMEOUT >= 300 * 8
