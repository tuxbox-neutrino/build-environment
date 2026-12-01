"""The feed server for tests: uploaded generations and a pointer per machine.

Stands in for the functions of tuxbox_release.feedpublish that runner calls,
so a test can release, roll back and read what the line serves without rsync
or HTTP.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

from tuxbox_release.feedindex import read_feed


class FakeLine:
    """The feed server: uploaded generations and one pointer per machine."""

    def __init__(self, root: Path):
        self.root = root
        self.pointer: dict[str, str] = {}
        self.uploads: list[tuple[str, str, str]] = []
        self.fail_upload: set[str] = set()
        self.fail_switch: set[str] = set()

    def install(self, monkeypatch) -> None:
        for name in ("upload_generation", "verify_generation_online",
                     "switch_pointer", "verify_pointer_online",
                     "published_feed", "published_highwater"):
            monkeypatch.setattr(f"tuxbox_release.runner.{name}",
                                getattr(self, name))

    def upload_generation(self, cfg, machine, build_id, source, previous):
        self.uploads.append((machine, build_id, previous))
        if machine in self.fail_upload:
            raise RuntimeError(f"Feed-Upload {machine} fehlgeschlagen (23): "
                               f"{source} -> {cfg.feed_dest}4.0/.gen/"
                               f"{build_id}: Permission denied")
        shutil.copytree(source, self.root / machine / build_id)

    def verify_generation_online(self, cfg, machine, build_id, source):
        served = self.root / machine / build_id
        assert ((served / "highwater.json").read_bytes() ==
                (source / "highwater.json").read_bytes())

    def switch_pointer(self, cfg, machine, build_id):
        if machine in self.fail_switch:
            raise RuntimeError(f"Feed {machine}: Umschalten fehlgeschlagen")
        self.pointer[machine] = build_id

    def verify_pointer_online(self, cfg, machine, source):
        assert self.pointer[machine]

    def published_feed(self, cfg, machine, architectures):
        if machine not in self.pointer:
            return None
        feed = read_feed(self.root / machine / self.pointer[machine])
        return {arch: feed[arch] for arch in architectures}

    def published_highwater(self, cfg, machine):
        if machine not in self.pointer:
            return None
        served = self.root / machine / self.pointer[machine]
        return json.loads((served / "highwater.json").read_text())
