"""Repeat a call to another host that fails."""
from __future__ import annotations

import sys
import time
from collections.abc import Callable
from typing import TypeVar

from .notify import mask_credentials

_Answer = TypeVar("_Answer")

#: Seconds before each further attempt, some twenty minutes in all: a line
#: that drops or a server that answers 502 for a while must not cost a
#: release that took hours to build.
PAUSES = (10, 30, 60, 120, 300, 600)


class CallFailed(RuntimeError):
    """A call to another host failed, or its answer says nothing."""


def retried(step: Callable[[bool], _Answer]) -> _Answer:
    """The answer of step, which is called again while it raises CallFailed.

    Whether a second attempt helps is not judged: a line that dropped, an
    answer that got lost and what a tool's own repetition ran into are
    reported with ever different words. A failed call may have done its
    work all the same, so step is told with True that it was called
    before. After the last attempt the CallFailed goes to the caller.
    Every other exception passes at once, so a signal also ends the
    waiting.
    """
    again = False
    for pause in PAUSES:
        try:
            return step(again)
        except CallFailed as exc:
            print(mask_credentials(f"{exc}; neuer Versuch in {pause} s"),
                  file=sys.stderr, flush=True)
        time.sleep(pause)
        again = True
    return step(again)
