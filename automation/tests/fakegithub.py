"""gh for tests: the releases of one repository, held in memory.

Stands in for the subprocess.run that tuxbox_release.publish calls, so a
test can publish for real and look at what the repository holds afterwards.
A call can fail before it did anything, after it did everything (the answer
got lost), or half way through an upload.
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from tuxbox_release import publish as publish_mod

#: What an upload that fails leaves on GitHub: the release as it was; the
#: replaced file deleted; that and an empty asset in state "starter"; or
#: everything done, with only the answer lost.
UNTOUCHED, DELETED, STARTER, DONE = "untouched", "deleted", "starter", "done"
#: fail(times=...) for a call that never succeeds.
ALWAYS = 1000

#: The filters publish gives gh, as gh answers them. A filter that is not
#: listed fails the test: try it with the real gh before it goes in here.
FILTERS = {
    ".assets[].name": lambda view: [a["name"] for a in view["assets"]],
    '.assets[] | select(.state == "uploaded") | '
    '.name + " " + (.size|tostring)': lambda view: [
        f"{a['name']} {a['size']}" for a in view["assets"]
        if a["state"] == "uploaded"],
}


@dataclass
class FakeRelease:
    tag: str
    draft: bool = True
    prerelease: bool = False
    notes: str = ""
    target: str = ""
    #: Content by asset name; None is an asset in state "starter".
    assets: dict[str, bytes | None] = field(default_factory=dict)


@dataclass
class _Failure:
    words: tuple[str, ...]
    stderr: str
    times: int
    leaves: str
    after: int


class FakeGitHub:
    """gh release and the release list of gh api, for one repository."""

    def __init__(self, repo: str):
        self.repo = repo
        self.releases: list[FakeRelease] = []
        #: Every gh command, and the keyword arguments it was run with.
        self.calls: list[list[str]] = []
        self.kwargs: list[dict] = []
        self._failures: list[_Failure] = []
        self._run = subprocess.run

    def install(self, monkeypatch) -> None:
        monkeypatch.setattr(publish_mod.subprocess, "run", self.run)

    def fail(self, *words: str, stderr: str = "HTTP 502: Bad Gateway",
             times: int = 1, leaves: str = UNTOUCHED, after: int = 0) -> None:
        """Let the next calls fail that carry every word in an argument.

        Without words that is every call; after of them go through first.
        """
        self._failures.append(_Failure(words, stderr, times, leaves, after))

    def only_release(self) -> FakeRelease:
        [release] = self.releases
        return release

    def uploads(self) -> list[str]:
        """The file names sent, in the order they were sent."""
        return [Path(arg).name for cmd in self.calls
                if cmd[1:3] == ["release", "upload"]
                for arg in cmd[4:] if not arg.startswith("--")
                and arg != self.repo]

    # --- gh ---------------------------------------------------------------

    def run(self, cmd, **kwargs):
        if cmd[0] != "gh":
            return self._run(cmd, **kwargs)
        self.calls.append(list(cmd))
        self.kwargs.append(kwargs)
        failure = next((f for f in self._failures if f.times > 0 and all(
            any(word in arg for arg in cmd) for word in f.words)), None)
        if failure is not None and failure.after:
            failure.after -= 1
            failure = None
        if failure is None:
            return self._answer(cmd, *self._do(cmd))
        failure.times -= 1
        if failure.leaves == DONE:
            self._do(cmd)
        elif failure.leaves != UNTOUCHED:
            self._break_off(cmd, failure.leaves)
        return self._answer(cmd, 1, "", failure.stderr)

    @staticmethod
    def _answer(cmd, returncode: int, stdout: str, stderr: str = ""):
        return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)

    def _do(self, cmd) -> tuple:
        if cmd[1] == "api":
            return self._list(cmd[2])
        assert self._option(cmd, "--repo") == self.repo, cmd
        return {"view": self._view, "create": self._create,
                "upload": self._upload, "edit": self._edit,
                "delete-asset": self._delete_asset}[cmd[2]](cmd)

    @staticmethod
    def _option(cmd, name: str) -> str:
        return cmd[cmd.index(name) + 1] if name in cmd else ""

    def _find(self, tag: str) -> FakeRelease | None:
        """The release gh works on: the published one, else a draft."""
        named = [r for r in self.releases if r.tag == tag]
        return next((r for r in named if not r.draft),
                    named[-1] if named else None)

    def _fields(self, release: FakeRelease) -> dict:
        return {"isDraft": release.draft, "assets": [
            {"name": name, "size": len(content or b""),
             "state": "starter" if content is None else "uploaded"}
            for name, content in release.assets.items()]}

    def _view(self, cmd) -> tuple:
        release = self._find(cmd[3])
        if release is None:
            return 1, "", "release not found\n"
        asked = self._option(cmd, "--json").split(",")
        view = {name: self._fields(release)[name] for name in asked}
        if "--jq" not in cmd:
            return 0, json.dumps(view)
        return 0, "\n".join(FILTERS[self._option(cmd, "--jq")](view)) + "\n"

    def _create(self, cmd) -> tuple:
        # GitHub refuses the tag of a published release only; it takes any
        # number of drafts for one tag.
        existing = self._find(cmd[3])
        if existing is not None and not existing.draft:
            return 1, "", "HTTP 422: Validation Failed"
        self.releases.append(FakeRelease(
            cmd[3], draft="--draft" in cmd,
            notes=Path(self._option(cmd, "--notes-file")).read_text(),
            target=self._option(cmd, "--target")))
        return 0, "https://github.com/draft\n"

    def _uploaded(self, cmd) -> list[Path]:
        return [Path(arg) for arg in cmd[4:cmd.index("--repo")]]

    def _upload(self, cmd) -> tuple:
        release = self._find(cmd[3])
        if release is None:
            return 1, "", "release not found\n"
        for path in self._uploaded(cmd):
            if path.name in release.assets and "--clobber" not in cmd:
                return 1, "", f"asset {path.name} already exists\n"
            # A new asset, at the end of the list, not the old one changed.
            release.assets.pop(path.name, None)
            release.assets[path.name] = path.read_bytes()
        return 0, ""

    def _break_off(self, cmd, leaves: str) -> None:
        release = self._find(cmd[3])
        for path in self._uploaded(cmd):
            release.assets.pop(path.name, None)
            if leaves == STARTER:
                release.assets[path.name] = None

    def _edit(self, cmd) -> tuple:
        release = self._find(cmd[3])
        if release is None:
            return 1, "", "release not found\n"
        if "--notes-file" in cmd:
            release.notes = Path(self._option(cmd, "--notes-file")).read_text()
        if "--draft=false" in cmd:
            release.draft = False
        if "--prerelease" in cmd:
            release.prerelease = True
        return 0, f"https://github.com/{self.repo}/releases/tag/{cmd[3]}\n"

    def _delete_asset(self, cmd) -> tuple:
        release = self._find(cmd[3])
        if release is None or cmd[4] not in release.assets:
            return 1, "", f"asset {cmd[4]} not found in release {cmd[3]}\n"
        del release.assets[cmd[4]]
        return 0, ""

    def _list(self, path: str) -> tuple:
        assert path.startswith(f"repos/{self.repo}/releases?"), path
        page = int(path.rsplit("page=", 1)[1])
        if page > 1:
            return 0, "[]"
        return 0, json.dumps([
            {"tag_name": r.tag, "draft": r.draft, "prerelease": r.prerelease,
             "published_at": None if r.draft else "2026-10-01T06:00:00Z",
             "html_url": f"https://github.com/{self.repo}/releases/tag/{r.tag}",
             "assets": self._fields(r)["assets"]}
            for r in reversed(self.releases)])
