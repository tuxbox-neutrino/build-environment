"""Run state and locking for the monthly image build."""
from __future__ import annotations

import fcntl
import json
import os
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

#: A build id as new_build_id writes it.
_BUILD_ID = re.compile(r"\d{8}T\d{6}Z")


def new_build_id() -> str:
    """UTC timestamp, sortable: 20260922T060000Z."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def is_build_id(value: str) -> bool:
    """True for what new_build_id writes, and nothing else."""
    return bool(_BUILD_ID.fullmatch(value))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


#: Kinds of run: "image" releases images and feeds, "packages" only feeds.
MODES = ("image", "packages")


class BuildState:
    """One JSON file per run, rewritten after every transition."""

    def __init__(self, state_dir: Path, build_id: str, mode: str = "image"):
        if mode not in MODES:
            raise ValueError(f"unknown run mode {mode!r}")
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.build_id = build_id
        self.path = self.state_dir / f"{build_id}.json"
        self._writes_last = True
        if not self.path.exists():
            self._write({
                "build_id": build_id,
                "created": _now(),
                "mode": mode,
                "phases": [],
                "machines": {},
            })

    def _read_raw(self) -> dict:
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _write(self, data: dict) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n",
                       encoding="utf-8")
        tmp.replace(self.path)
        if self._writes_last:
            (self.state_dir / "last.json").write_text(
                json.dumps(data, indent=2, sort_keys=True) + "\n",
                encoding="utf-8")

    def end(self) -> None:
        """Write only the run's own file from now on.

        For a run that has given back its lock: last.json, which follows
        the newest writer, is left alone, as update_run does.
        """
        self._writes_last = False

    def read(self) -> dict:
        return self._read_raw()

    def start(self, phase: str) -> None:
        data = self._read_raw()
        data["phases"].append({"phase": phase, "status": "running",
                               "started": _now(), "ended": None})
        self._write(data)

    def finish(self, phase: str, status: str, was: str = "running",
               **extra) -> None:
        """Close the newest entry of phase whose status is was with status.

        was is "running" by default, the open entry of the phase. Without
        such an entry, a closed entry is appended.
        """
        data = self._read_raw()
        for entry in reversed(data["phases"]):
            if entry["phase"] == phase and entry["status"] == was:
                entry.update(status=status, ended=_now(), **extra)
                break
        else:
            data["phases"].append({"phase": phase, "status": status,
                                   "started": _now(), "ended": _now(), **extra})
        self._write(data)

    def fail_running(self, error: str) -> None:
        """Close whatever phase was still open, as failed.

        A run that dies inside a phase otherwise leaves a state file
        claiming it is still running - which is what the dead man's
        switch and every later reader see.
        """
        data = self._read_raw()
        for entry in reversed(data["phases"]):
            if entry["status"] == "running":
                entry.update(status="failed", ended=_now(), error=error)
                self._write(data)
                return

    def machine_result(self, machine: str, status: str, **extra) -> None:
        data = self._read_raw()
        data["machines"][machine] = {"status": status, "recorded": _now(), **extra}
        self._write(data)

    def update_machine(self, machine: str, **extra) -> None:
        """Add fields to a machine's entry, keeping what it already holds."""
        data = self._read_raw()
        data["machines"].setdefault(machine, {}).update(extra)
        self._write(data)

    def set(self, key: str, value) -> None:
        """Keep value under key of the run."""
        data = self._read_raw()
        data[key] = value
        self._write(data)

    def append(self, key: str, text: str, machine: str = "") -> None:
        """Add text to the list key of the run, or of machine's entry."""
        data = self._read_raw()
        entry = data["machines"].setdefault(machine, {}) if machine else data
        entry.setdefault(key, []).append(text)
        self._write(data)


def update_run(state_dir: Path, build_id: str, machine: str,
               **extra) -> None:
    """Add fields to machine's entry in the state file of run build_id.

    For a run that has ended: its file is rewritten through a temporary
    file and a rename, and last.json, which follows the newest writer, is
    left alone. Nothing happens when the run has no state file.
    """
    path = Path(state_dir) / f"{build_id}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    data["machines"].setdefault(machine, {}).update(extra)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n",
                   encoding="utf-8")
    os.replace(tmp, path)


def run_mode(state: dict) -> str:
    """The kind of run a state describes; files without the key are image runs."""
    return state.get("mode", "image")


def left_release_alone(state: dict) -> bool:
    """Whether the run of state only ever left a published release alone.

    Each time it came to publish, the release of its tag was out and stayed
    as it was, so none of its files is in there. A run that began to upload
    and left the release alone afterwards does not count: its files are in
    there when somebody published the draft by hand.
    """
    phases = [entry for entry in state.get("phases", [])
              if entry.get("phase") == "publish"]
    return bool(phases) and all(entry.get("release_kept_for")
                                for entry in phases)


def release_gap(state: dict) -> str:
    """What the run of state left open of the image release it prepared.

    "release" when the release is not out, "withdrawn" when it is not and
    must not go out any more, since a rollback took back packages its
    images have, "archive" when only its copy in the archive is missing,
    else "". A run that prepared no release leaves none open, nor does one
    that left a published release as it is.
    """
    if "release" not in state:
        return ""
    phase = next((entry for entry in reversed(state.get("phases", []))
                  if entry.get("phase") == "publish"), {})
    if phase.get("status") == "ok":
        return "archive" if phase.get("archive_error") else ""
    if phase.get("release_kept_for"):
        return ""
    return ("withdrawn" if any(entry.get("rolled_back") for entry in
                               state.get("machines", {}).values())
            else "release")


#: What a message says of a release whose gap is "withdrawn".
WITHDRAWN = ("hat zurueckgenommene Pakete und geht nicht mehr hinaus; es "
             "braucht einen neuen Monatsbuild")


def finish_command(build_id: str) -> str:
    """The command that does what release_gap names for run build_id."""
    return f"tuxbox-release publish --run {build_id}"


def last_state(state_dir: Path, mode: str | None = None) -> dict | None:
    """Newest run, of the given mode when one is named; None if there is none."""
    for path in sorted(Path(state_dir).glob("2*.json"), reverse=True):
        state = json.loads(path.read_text(encoding="utf-8"))
        if mode is None or run_mode(state) == mode:
            return state
    return None


#: How often a lock file that vanished or was replaced while it was being
#: locked is opened and locked again.
LOCK_ATTEMPTS = 5


class LockHeld(RuntimeError):
    """Another run or command has the run lock."""


def _same_file(handle, path: Path) -> bool:
    """True while path still names the file handle has open."""
    try:
        on_disk = os.stat(path)
    except FileNotFoundError:
        return False
    opened = os.fstat(handle.fileno())
    return (on_disk.st_dev, on_disk.st_ino) == (opened.st_dev, opened.st_ino)


def _locked_handle(lock_path: Path):
    """Open and lock the file lock_path names, without changing it.

    A holder removes the file before it unlocks, so a file locked here may
    already be gone or replaced by the time the lock is granted; locking it
    would let two runs go on side by side. Such a file is dropped and the
    lock tried again.
    """
    for _ in range(LOCK_ATTEMPTS):
        # "a" creates a missing file and never truncates the holder's PID.
        handle = lock_path.open("a")
        try:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise LockHeld(
                    f"Ein Build läuft bereits (Sperre: {lock_path})") from exc
            if _same_file(handle, lock_path):
                return handle
        except BaseException:
            handle.close()
            raise
        handle.close()
    raise LockHeld(f"Sperre {lock_path} wurde beim Belegen "
                   f"{LOCK_ATTEMPTS}-mal ersetzt")


@contextmanager
def acquire_lock(state_dir: Path):
    """Refuse to start, with LockHeld, while another run holds the lock.

    Only the holder writes run.lock: it puts its PID in and removes the
    file while it still holds the lock. A refused attempt leaves the file
    as it is; a file nobody holds (a killed run) is taken over.
    """
    Path(state_dir).mkdir(parents=True, exist_ok=True)
    lock_path = Path(state_dir) / "run.lock"
    handle = _locked_handle(lock_path)
    try:
        handle.truncate(0)
        handle.write(f"{os.getpid()}\n")
        handle.flush()
        yield lock_path
    finally:
        try:
            lock_path.unlink(missing_ok=True)
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
            handle.close()
