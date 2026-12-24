"""What holds for every test."""
import pytest

from tuxbox_release import retry


@pytest.fixture(autouse=True)
def no_pauses(monkeypatch):
    """A failed call is repeated as often as in a run, but at once."""
    monkeypatch.setattr(retry, "PAUSES", tuple(0 for _ in retry.PAUSES))
