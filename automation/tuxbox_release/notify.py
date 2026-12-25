"""Mail, GitHub issues and the dead man's switch."""
from __future__ import annotations

import hashlib
import os
import re
import socket
import subprocess
from collections import deque
from datetime import date
from pathlib import Path

from .config import Config
from .state import WITHDRAWN, finish_command, release_gap

#: Day of month after which a missing run counts as a failure.
GRACE_DAYS = 5
#: Seconds msmtp or gh may take to deliver a notice. One that hangs must
#: not hold up the builds and the release that come after it, nor the end
#: of a run that was told to stop.
NOTICE_TIMEOUT = 60
#: An excerpt line is cut to this many characters.
EXCERPT_WIDTH = 300
#: A key whose value is a credential, also as the end of a longer name
#: such as GH_TOKEN.
_KEY = (r"[a-z0-9_.-]*(?:token|secret|password|passwd|api[_-]?key|"
        r"service[_-]?key|credentials?)")
#: A value: quoted up to its closing quote, past escaped quotes (or to
#: the end of the line), else one word.
_VALUE = r"""(?:"(?:[^"\\]|\\.)*"?|'(?:[^'\\]|\\.)*'?|\S+)"""
#: "<key>=<value>" and "<key>: <value>".
_KEY_VALUE = re.compile(rf"(?i)(\b{_KEY}\s*[=:]\s*){_VALUE}")
#: "--<key> <value>" and "--<key>=<value>".
_OPTION_VALUE = re.compile(rf"(?i)(--{_KEY}(?:=|\s+)){_VALUE}")
#: The user part of a URL: "https://user:secret@host" or "https://token@host".
_URL_USER = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@]+@")


def _masked(line: str) -> str:
    """line with every credential replaced by ***."""
    line = _URL_USER.sub(r"\1***@", line)
    line = _OPTION_VALUE.sub(r"\1***", line)
    return _KEY_VALUE.sub(r"\1***", line)


def mask_credentials(text: str) -> str:
    """text with every credential replaced by ***, line by line.

    The same masking as for a build log excerpt, for any text that can
    reach an issue or a mail, such as an exception message or rsync's
    output.
    """
    return "\n".join(_masked(line) for line in text.split("\n"))


def mail_subject(what: str) -> str:
    """Prefix a subject with the host this runs on.

    Which host that is belongs to the installation, not to the source: a
    name baked in here would be wrong everywhere else - and would put a
    private machine name into a public repository.
    """
    return f"{socket.gethostname()}: {what}"


def _call(command: list[str], **options) -> subprocess.CompletedProcess:
    """command once it has ended; one that takes too long has failed."""
    try:
        return subprocess.run(command, capture_output=True, text=True,
                              check=False, timeout=NOTICE_TIMEOUT, **options)
    except subprocess.TimeoutExpired:
        # Its own text would quote the command, and with it the notice.
        return subprocess.CompletedProcess(
            command, 124, "", f"keine Antwort binnen {NOTICE_TIMEOUT} s")


def _delivered(result: subprocess.CompletedProcess, what: str) -> None:
    """Raise RuntimeError when the command that delivers a notice failed."""
    if result.returncode != 0:
        raise RuntimeError(f"{what} endete mit {result.returncode}: "
                           f"{(result.stderr or '').strip()[-300:]}")


def send_mail(cfg: Config, subject: str, body: str) -> None:
    """Plain mail through the host's msmtp setup.

    Raises RuntimeError when msmtp does not take the mail.
    """
    if not cfg.mail_to:
        return
    message = f"To: {cfg.mail_to}\nSubject: {subject}\n\n{body}\n"
    _delivered(_call(["msmtp", cfg.mail_to], input=message), "msmtp")


def issue_fingerprint(machine: str, reason: str) -> str:
    """Stable short hash so a recurring failure reuses its issue."""
    digest = hashlib.sha256(f"{machine}|{reason}".encode("utf-8")).hexdigest()
    return digest[:12]


def open_issue(cfg: Config, title: str, body: str, fingerprint: str) -> None:
    """Open an issue, or comment on the existing one for this fingerprint.

    A search that fails finds nothing and opens a new issue. Raises
    RuntimeError when gh does not take the issue or the comment.
    """
    env = dict(os.environ, GH_TOKEN=cfg.token)
    search = _call(
        ["gh", "issue", "list", "--repo", cfg.repo, "--state", "open",
         "--search", fingerprint, "--json", "number", "--jq", ".[0].number"],
        env=env)
    existing = search.stdout.strip() if search.returncode == 0 else ""
    full_body = f"{body}\n\n<!-- fingerprint: {fingerprint} -->"
    if existing:
        command = ["gh", "issue", "comment", existing, "--repo", cfg.repo,
                   "--body", full_body]
    else:
        command = ["gh", "issue", "create", "--repo", cfg.repo,
                   "--title", title, "--body", full_body]
    _delivered(_call(command, env=env), " ".join(command[:3]))


def log_excerpt(log_path: Path, limit: int = 20) -> str:
    """The last limit "ERROR:" lines of a build log, credentials masked.

    The excerpt goes into a public issue, so the value of a
    credential-like key or option (quoted ones as a whole) and the user
    part of a URL are replaced by *** and each line is cut short. "" when
    the log has no such line or cannot be read.
    """
    lines: deque[str] = deque(maxlen=limit)
    try:
        with Path(log_path).open(encoding="utf-8", errors="replace") as log:
            for line in log:
                if line.startswith("ERROR:"):
                    lines.append(line.rstrip("\n"))
    except OSError:
        return ""
    return "\n".join(_masked(line)[:EXCERPT_WIDTH] for line in lines)


def deadman_message(state: dict | None, today: date) -> str | None:
    """Alarm text when this month has no successful run yet.

    This covers the one failure mode nothing else can see: the host never
    woke up, so no build ran, no log exists and nothing reached GitHub.
    """
    if today.day <= GRACE_DAYS:
        return None
    month = f"{today.year}-{today.month:02d}"
    if state is None:
        return (f"Es liegt kein einziger Buildlauf vor. Erwartet war einer "
                f"im Monat {month}.")
    build_id = state.get("build_id", "")
    ran_this_month = build_id[:6] == f"{today.year}{today.month:02d}"
    succeeded = any(p.get("phase") == "finish" and p.get("status") == "ok"
                    for p in state.get("phases", []))
    if ran_this_month and succeeded:
        return None
    if not ran_this_month:
        return (f"Im Monat {month} hat kein Build stattgefunden. Letzter Lauf: "
                f"{build_id or 'unbekannt'}. Vermutlich ist der Host nicht "
                f"aufgewacht - Weckalarm und Timer pruefen.")
    text = (f"Der Buildlauf {build_id} im Monat {month} war nicht erfolgreich. "
            f"Log und Statusdatei pruefen.")
    gap = release_gap(state)
    if gap == "release":
        text += (f" Gebaut ist er; das Release laesst sich ohne neuen Bau "
                 f"fertigstellen: {finish_command(build_id)}")
    elif gap == "withdrawn":
        text += f" Sein Release {WITHDRAWN}."
    return text
