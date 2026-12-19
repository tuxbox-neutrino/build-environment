"""Configuration for the monthly image build."""
from __future__ import annotations

import re
import stat
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Machine:
    """A build target: platform plus OEM variant, and how people call it."""
    machine: str
    machinebuild: str
    label: str = ""

    @property
    def display_name(self) -> str:
        """The name a downloader recognises, e.g. "Mut@nt HD51"."""
        return self.label or self.machine


@dataclass(frozen=True)
class Config:
    work_root: Path
    tmp_root: Path
    archive_root: Path
    image: str
    machines: tuple[Machine, ...]
    repo: str
    channel: str
    mail_to: str
    token: str
    mirrors: tuple[str, ...] = ()
    appimage_repo: str = ""
    release_repo: str = ""
    #: Public base of the package feed as the boxes reach it (https), and
    #: the rsync destination it is uploaded to. Both are mandatory for a real
    #: release run; never bake cli.py's local container address into a
    #: public image.
    feed_base_url: str = ""
    feed_dest: str = ""
    #: Directory under the feed base that holds one version line's feed.
    feed_line: str = ""
    #: Names the PR database a published feed was numbered with. A feed
    #: stays consistent only while the same database numbers its packages.
    pr_authority: str = ""
    #: Days a package file no index names any more is still carried into
    #: the generations that follow, and how many package changes one
    #: publication may carry.
    feed_keep_days: int = 60
    feed_change_limit: int = 300
    #: Publish the release as a prerelease: its files are public under its
    #: tag, but latest/download, which the images' online flash asks, keeps
    #: answering with the previous release until it is promoted by hand.
    prerelease: bool = False

    @property
    def publish_repo(self) -> str:
        """Where the release goes: the build system's own repo unless set apart.

        GitHub attaches "Source code" archives to every release tag. In the
        build system's repository those are the build system, which is not
        what anyone downloading an image is after. Issues and the link to
        the built commit stay with repo either way.
        """
        return self.release_repo or self.repo

    @property
    def image_update_url(self) -> str:
        """Where the images look for their online flash manifest.

        latest/download/<name> answers with the asset of the newest release
        that is neither a draft nor a prerelease.
        """
        return f"https://github.com/{self.publish_repo}/releases/latest/download"

    @property
    def checkout(self) -> Path:
        return self.work_root / "build-environment"

    @property
    def state_dir(self) -> Path:
        return self.work_root / "state"

    @property
    def persist_dir(self) -> Path:
        """The PR database the builds number their packages with."""
        return self.state_dir / "persist"

    @property
    def feed_state_dir(self) -> Path:
        """Bookkeeping of the published feed of the configured line."""
        return self.state_dir / "feed" / self.feed_line

    @property
    def runs_dir(self) -> Path:
        return self.work_root / "runs"

    @property
    def artifacts_dir(self) -> Path:
        return self.work_root / "artifacts"


#: The name an image asks its update address for, as BitBake writes it.
UPDATE_MANIFEST_TEMPLATE = "manifest-${MACHINE}.json"


def update_manifest_name(machine: str) -> str:
    """UPDATE_MANIFEST_TEMPLATE for one machine: the release asset's name."""
    return UPDATE_MANIFEST_TEMPLATE.replace("${MACHINE}", machine)


def _parse_switch(values: dict[str, str], key: str) -> bool:
    """An on/off value: 1 or 0, empty or missing is off."""
    raw = values.get(key, "").strip()
    if raw not in ("", "0", "1"):
        raise ValueError(f"{key} must be 0 or 1 (got {raw!r})")
    return raw == "1"


#: A machine names directories, a container and feed paths; a machine
#: build goes into the build command. Neither may leave its directory or
#: carry anything a shell would read.
_MACHINE = re.compile(r"[a-z0-9][a-z0-9-]*")
_MACHINEBUILD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _parse_machines(raw: str) -> tuple[Machine, ...]:
    """machine[:machinebuild[:label]] entries, comma separated.

    The label is what the release notes show; adding a box is a line in the
    environment file, not a code change. A machine must match
    [a-z0-9][a-z0-9-]*, a machine build [A-Za-z0-9][A-Za-z0-9._-]*, and no
    machine may be named twice.
    """
    machines = []
    for entry in (e.strip() for e in raw.split(",") if e.strip()):
        machine, _, rest = entry.partition(":")
        machinebuild, _, label = rest.partition(":")
        machinebuild = machinebuild or machine
        if not (_MACHINE.fullmatch(machine) and
                _MACHINEBUILD.fullmatch(machinebuild)):
            raise ValueError(f"TUXBOX_MACHINES: invalid entry {entry!r}")
        if any(known.machine == machine for known in machines):
            raise ValueError(f"TUXBOX_MACHINES: machine named twice in "
                             f"{entry!r}")
        machines.append(Machine(machine, machinebuild, label.strip()))
    if not machines:
        raise ValueError("TUXBOX_MACHINES is empty")
    return tuple(machines)


def _parse_mirrors(raw: str) -> tuple[str, ...]:
    """Absolute paths of caches served from elsewhere, comma separated.

    They live in the environment file because they name the host they come
    from and differ per installation. An installation without them simply
    builds without the extra cache.
    """
    return tuple(entry.strip() for entry in raw.split(",") if entry.strip())


def _parse_count(values: dict[str, str], key: str, default: int) -> int:
    """A non-negative integer setting; an unreadable one is an error, not a default."""
    if key not in values:
        return default
    raw = values[key]
    if not (raw.isascii() and raw.isdigit()):
        raise ValueError(f"{key} must be a non-negative integer, got {raw!r}")
    return int(raw)


def load_config(path: Path, require_secrets: bool = True) -> Config:
    """Read the environment file and refuse anything unsafe.

    require_secrets=False is for a dry run, which walks every phase without
    building or uploading and therefore needs no token - useful before the
    bot account exists.
    """
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & (stat.S_IROTH | stat.S_IWOTH):
        raise PermissionError(
            f"{path} is readable by others (mode {mode:04o}); "
            "it holds the GitHub token"
        )

    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()

    for key in ("TUXBOX_WORK_ROOT", "TUXBOX_MACHINES", "TUXBOX_REPO", "GH_TOKEN"):
        if not values.get(key):
            raise ValueError(f"{key} is missing from {path}")
    if require_secrets:
        for key in ("GH_TOKEN", "TUXBOX_MAIL_TO"):
            if values.get(key, "").startswith("CHANGEME"):
                raise ValueError(f"{key} still holds its placeholder value")

    return Config(
        work_root=Path(values["TUXBOX_WORK_ROOT"]),
        tmp_root=Path(values.get("TUXBOX_TMP_ROOT", "/mnt/build")),
        archive_root=Path(values.get("TUXBOX_ARCHIVE_ROOT", "/mnt/archiv/releases")),
        image=values.get("TUXBOX_IMAGE", "tuxbox-build:ci"),
        machines=_parse_machines(values["TUXBOX_MACHINES"]),
        repo=values["TUXBOX_REPO"],
        channel=values.get("TUXBOX_CHANNEL", "release"),
        mail_to=values.get("TUXBOX_MAIL_TO", ""),
        token=values["GH_TOKEN"],
        mirrors=_parse_mirrors(values.get("TUXBOX_MIRRORS", "")),
        appimage_repo=values.get("TUXBOX_APPIMAGE_REPO", ""),
        release_repo=values.get("TUXBOX_RELEASE_REPO", ""),
        feed_base_url=values.get("TUXBOX_FEED_BASE_URL", ""),
        feed_dest=values.get("TUXBOX_FEED_DEST", ""),
        feed_line=values.get("TUXBOX_FEED_LINE", ""),
        pr_authority=values.get("TUXBOX_PR_AUTHORITY", ""),
        feed_keep_days=_parse_count(values, "TUXBOX_FEED_KEEP_DAYS", 60),
        feed_change_limit=_parse_count(values, "TUXBOX_FEED_CHANGE_LIMIT", 300),
        prerelease=_parse_switch(values, "TUXBOX_RELEASE_PRERELEASE"),
    )
