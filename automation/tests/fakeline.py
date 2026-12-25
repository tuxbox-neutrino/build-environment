"""The feed server for tests: uploaded generations and a pointer per machine.

Stands in for the functions of tuxbox_release.feedpublish that runner calls,
so a test can release, roll back and read what the line serves without rsync
or HTTP.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

from tuxbox_release import feedpublish
from tuxbox_release.feedindex import read_feed


class FakeLine:
    """The feed server: uploaded generations and one pointer per machine."""

    def __init__(self, root: Path):
        self.root = root
        self.pointer: dict[str, str] = {}
        self.uploads: list[tuple[str, str, str]] = []
        self.fail_upload: set[str] = set()
        self.fail_switch: set[str] = set()
        #: Machines whose switch takes effect but reports a failure.
        self.lost_switch_reply: set[str] = set()
        #: The records asked for, and whether they were asked for only once.
        self.reads: list[tuple[str, bool]] = []

    def install(self, monkeypatch) -> None:
        for name in ("upload_generation", "verify_generation_online",
                     "switch_pointer", "verify_pointer_online",
                     "verify_line_online", "published_feed",
                     "published_highwater", "published_line",
                     "require_new_generation"):
            monkeypatch.setattr(f"tuxbox_release.runner.{name}",
                                getattr(self, name))

    def require_new_generation(self, cfg, machine, build_id, architectures):
        # As the production probe: the records and every architecture's
        # index must be missing; package files alone do not count.
        generation = self.root / machine / build_id
        names = ["line.json", "highwater.json",
                 *(f"{arch}/Packages.gz" for arch in architectures)]
        if any((generation / name).exists() for name in names):
            raise feedpublish.GenerationExists(
                f"Generation {build_id} gibt es auf dem Server schon")

    def served(self, machine: str) -> Path | None:
        """The generation directory the pointer of machine names."""
        if machine not in self.pointer:
            return None
        return self.root / machine / self.pointer[machine]

    def upload_generation(self, cfg, machine, build_id, source, previous):
        self.uploads.append((machine, build_id, previous))
        if machine in self.fail_upload:
            raise RuntimeError(f"Feed-Upload {machine} fehlgeschlagen (23): "
                               f"{source} -> {cfg.feed_dest}4.0/.gen/"
                               f"{build_id}: Permission denied")
        # rsync --delete: the generation holds exactly source, whatever a
        # stopped upload left there.
        target = self.root / machine / build_id
        shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(source, target)

    def verify_generation_online(self, cfg, machine, build_id, source):
        # As the production check: every index byte for byte, every ipk by
        # its size, and both records where source has them.
        served = self.root / machine / build_id
        for arch_dir in sorted(p for p in source.iterdir() if p.is_dir()):
            arch = arch_dir.name
            for path in [arch_dir / "Packages.gz",
                         *sorted(arch_dir.glob("*.ipk"))]:
                there = served / arch / path.name
                if not there.is_file():
                    raise RuntimeError(f"Feed {machine}/{arch}/{path.name}: "
                                       f"fehlt auf dem Server (404)")
                if (there.read_bytes() != path.read_bytes()
                        if path.name == "Packages.gz"
                        else there.stat().st_size != path.stat().st_size):
                    raise RuntimeError(f"Feed {machine}/{arch}/{path.name}: "
                                       f"Inhalt weicht ab")
        for name in ("highwater.json", "line.json"):
            if not (source / name).is_file():
                continue
            if not (served / name).is_file():
                raise RuntimeError(f"Feed {machine}/{name}: fehlt auf dem "
                                   f"Server (404)")
            if (served / name).read_bytes() != (source / name).read_bytes():
                raise RuntimeError(f"Feed {machine}/{name}: Inhalt weicht ab")

    def switch_pointer(self, cfg, machine, build_id):
        if machine in self.fail_switch:
            raise RuntimeError(f"Feed {machine}: Umschalten fehlgeschlagen")
        self.pointer[machine] = build_id
        if machine in self.lost_switch_reply:
            raise RuntimeError(f"Feed {machine}: Umschalten fehlgeschlagen: "
                               f"Verbindung abgebrochen")

    def verify_pointer_online(self, cfg, machine, build_id, source):
        # As the production check: every architecture's index byte for
        # byte, the table where source has one, line.json naming build_id.
        served = self.served(machine)
        for arch_dir in sorted(p for p in source.iterdir() if p.is_dir()):
            where = f"{machine}/{arch_dir.name}/Packages.gz"
            there = (served / arch_dir.name / "Packages.gz"
                     if served is not None else None)
            if there is None or not there.is_file():
                raise RuntimeError(f"Feed {where}: fehlt auf dem Server (404)")
            if there.read_bytes() != (arch_dir / "Packages.gz").read_bytes():
                raise RuntimeError(f"Feed {where}: Inhalt weicht ab")
        table = source / "highwater.json"
        if table.is_file() and (served / table.name
                                ).read_bytes() != table.read_bytes():
            raise RuntimeError(f"Feed {machine}/highwater.json: Inhalt "
                               f"weicht ab")
        line = self._line(machine)
        if line is None or line["generation"] != build_id:
            raise RuntimeError(f"Feed {machine}: der Zeiger bedient nicht "
                               f"{build_id}")

    def verify_line_online(self, cfg, machine, feed):
        served = self.served(machine)
        for arch, packages in feed.items():
            for package in packages.values():
                path = served / arch / package.filename
                if not path.is_file() or path.stat().st_size != package.size:
                    raise RuntimeError(
                        f"Feed {machine}/{arch}/{package.filename}: fehlt "
                        f"auf dem Server (404); Reparatur: tuxbox-release "
                        f"feed-rollback --machine {machine}")

    def published_feed(self, cfg, machine, architectures):
        served = self.served(machine)
        if served is None:
            return None
        feed = read_feed(served)
        return {arch: feed[arch] for arch in architectures}

    def published_highwater(self, cfg, machine, once=False):
        self.reads.append(("highwater.json", once))
        served = self.served(machine)
        if served is None or not (served / "highwater.json").is_file():
            return None
        return feedpublish._checked_table(
            (served / "highwater.json").read_bytes(), f"{machine}/highwater.json")

    def published_line(self, cfg, machine, once=False):
        self.reads.append(("line.json", once))
        return self._line(machine)

    def _line(self, machine: str) -> dict[str, str] | None:
        served = self.served(machine)
        if served is None or not (served / "line.json").is_file():
            return None
        return feedpublish._checked_line((served / "line.json").read_bytes(),
                                         f"{machine}/line.json")
