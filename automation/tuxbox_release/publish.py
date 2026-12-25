"""Publish one monthly release to GitHub."""
from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from .collect import EXTRA_SUFFIXES, IMAGE_SUFFIXES
from .config import Config
from .retry import CallFailed, retried

#: Seconds a call may take before it counts as failed.
CALL_TIMEOUT = 60
#: The same for the upload of one file, enough for an image on a slow line.
UPLOAD_TIMEOUT = 3600


class GhError(CallFailed):
    """A call of gh that failed, or whose answer says nothing."""


def release_tag(image_version: str, when: date) -> str:
    """v<TUXBOX_IMAGE_VERSION>-<YYYY.MM>, e.g. v4.0.35.501-2026.10.

    The version has to be the four-part image_version from manifest.json.
    The three-part DISTRO_VERSION is the Yocto base and never appears on
    the box, so tagging with it would mislead everyone reading the tag.
    """
    parts = image_version.split(".")
    if len(parts) < 4:
        raise ValueError(
            "image_version must be the four-part TUXBOX_IMAGE_VERSION "
            f"(got {image_version!r})")
    return f"v{image_version}-{when.year}.{when.month:02d}"


def gh_create_draft_command(repo: str, tag: str, notes_file: str,
                            commit: str | None) -> list[str]:
    # Without a commit the tag lands on the default branch - the only choice
    # in a release repository that does not contain the built commit.
    target = ["--target", commit] if commit else []
    return ["gh", "release", "create", tag,
            "--repo", repo, *target,
            "--title", f"Tuxbox-OS {tag}",
            "--notes-file", notes_file, "--draft"]


def gh_upload_command(repo: str, tag: str, assets: list[str]) -> list[str]:
    # --clobber so a retry after a failed run replaces a partial asset
    # instead of erroring out.
    return ["gh", "release", "upload", tag, *assets, "--repo", repo, "--clobber"]


@dataclass(frozen=True)
class Release:
    """What one lookup learned about the release of a tag.

    state is "missing" (the repository answered that there is no such
    release), "found" (with draft and the asset names) or "unknown" (the
    lookup failed, error says why; nothing may be concluded from it).
    """
    state: str
    draft: bool = False
    assets: tuple[str, ...] = ()
    error: str = ""

    @property
    def is_out(self) -> bool:
        """Whether everybody can download it, a prerelease included."""
        return self.state == "found" and not self.draft


def lookup_release(cfg: Config, tag: str) -> Release:
    """Ask the release repository what it holds for tag.

    A month can need a second run - hd60 and h7 failed on 2026-09-23 while
    hd51 was published - and gh release create refuses a tag it already
    knows. The question is repeated while its answer is unknown; an
    unknown release is what is left when GitHub never answered it.
    """
    try:
        return retried(lambda again: _known_release(cfg, tag))
    except GhError as exc:
        return Release("unknown", error=str(exc))


def _known_release(cfg: Config, tag: str) -> Release:
    """What _lookup_once learned; GhError when that is nothing."""
    release = _lookup_once(cfg, tag)
    if release.state == "unknown":
        raise GhError(f"gh release view: {release.error}")
    return release


def _lookup_once(cfg: Config, tag: str) -> Release:
    """One question for the release of tag.

    Only gh's explicit answer counts as no release: its error output,
    stripped and lower-cased, is exactly "release not found". Any other
    failure, or a listing that cannot be read, is unknown.
    """
    try:
        result = _gh(["gh", "release", "view", tag,
                      "--repo", cfg.publish_repo,
                      "--json", "isDraft,assets"], cfg)
    except GhError as exc:
        return Release("unknown", error=str(exc))
    if result.returncode != 0:
        detail = result.stderr.strip()
        if detail.lower() == "release not found":
            return Release("missing")
        return Release("unknown", error=detail[-300:] or
                       f"gh endete mit {result.returncode}")
    try:
        listing = json.loads(result.stdout)
        draft = listing["isDraft"]
        assets = listing["assets"]
        # Only a list of objects with a name is a listing; anything else,
        # an empty object or string included, says nothing.
        if (not isinstance(draft, bool) or not isinstance(assets, list) or
                not all(isinstance(asset, dict) and
                        isinstance(asset.get("name"), str)
                        for asset in assets)):
            raise TypeError("unexpected value")
        names = tuple(asset["name"] for asset in assets)
    except (ValueError, KeyError, TypeError) as exc:
        return Release("unknown", error=f"Liste der Assets unlesbar ({exc})")
    return Release("found", draft=draft, assets=names)


def foreign_machines(cfg: Config, release: Release,
                     released: Iterable[str]) -> list[str]:
    """What the published release holds that this run does not release.

    A rerun of a month that releases fewer machines than the release
    already carries must not shrink it. Each image asset belongs to the
    longest configured machine name it carries as "-<machine>-"; the
    machines among them that are not in released are returned, and an
    image asset of no configured machine under its own name. Empty when
    the release was not found or is still a draft.
    """
    if not release.is_out:
        return []
    machines = [m.machine for m in cfg.machines]
    released = set(released)
    foreign = set()
    for name in release.assets:
        if not name.endswith(IMAGE_SUFFIXES + EXTRA_SUFFIXES):
            continue
        owner = machine_of_asset(name, machines)
        if owner is None:
            foreign.add(name)
        elif owner not in released:
            foreign.add(owner)
    return sorted(foreign)


def machine_of_asset(name: str, machines: Iterable[str]) -> str | None:
    """The machine an asset belongs to, or None.

    That is the longest machine name the asset carries as "-<machine>-",
    so an image of hd51-se never counts as one of hd51.
    """
    for machine in sorted(machines, key=len, reverse=True):
        if f"-{machine}-" in name:
            return machine
    return None


@dataclass(frozen=True)
class PublishedRelease:
    """A release boxes get: neither a draft nor a prerelease.

    published is the UTC day it went out, as YYYY-MM-DD.
    """
    tag: str
    published: str
    url: str
    assets: tuple[str, ...]


#: Releases per page of the list, the most GitHub hands out at once.
RELEASES_PAGE = 100
#: Pages read at most; a longer list is not trusted to be complete.
RELEASES_MAX_PAGES = 10


def _text(value: object) -> bool:
    """A string that can go into the notes file, which is UTF-8."""
    if not isinstance(value, str):
        return False
    value.encode("utf-8")
    return True


def _published_from(listing: object) -> list[PublishedRelease] | None:
    """The published releases of a decoded release list, newest first."""
    try:
        if not isinstance(listing, list):
            raise TypeError("not a list")
        kept = []
        for entry in listing:
            if not (isinstance(entry, dict) and
                    isinstance(entry.get("draft"), bool) and
                    isinstance(entry.get("prerelease"), bool)):
                raise TypeError("not a release")
            if entry["draft"] or entry["prerelease"]:
                continue
            tag, url = entry.get("tag_name"), entry.get("html_url")
            assets = entry.get("assets")
            if (not _text(tag) or not _text(url) or
                    not isinstance(assets, list) or
                    not all(isinstance(asset, dict) and
                            _text(asset.get("name")) for asset in assets)):
                raise TypeError("unexpected value")
            when = datetime.strptime(entry.get("published_at"),
                                     "%Y-%m-%dT%H:%M:%SZ")
            kept.append((when, PublishedRelease(
                tag, when.date().isoformat(), url,
                tuple(asset["name"] for asset in assets))))
    except (ValueError, TypeError):
        return None
    kept.sort(key=lambda item: item[0], reverse=True)
    return [release for _, release in kept]


def parse_published_releases(raw: str) -> list[PublishedRelease] | None:
    """The published releases in an answer of GET repos/<repo>/releases.

    Newest first; None when the answer cannot be read. Drafts carry no
    publication date, so drafts and prereleases are dropped before their
    other fields are checked. The order comes from published_at:
    created_at is the date of the tagged commit and says nothing about
    when a release went out.
    """
    try:
        listing = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return _published_from(listing)


def published_releases(cfg: Config) -> tuple[list[PublishedRelease] | None,
                                             str]:
    """Ask the release repository which releases are out.

    Returns the releases and "", or None and the reason. Pages are read
    until one is not full, drafts included, at most RELEASES_MAX_PAGES;
    one that cannot be read is asked for again.
    The reason is a summary made here, with at most the HTTP status gh
    reported: gh's output and the command never go into the run state,
    and the environment holds the token.
    """
    listing: list = []
    for page in range(1, RELEASES_MAX_PAGES + 1):
        try:
            entries = retried(lambda again, page=page:
                              _release_page(cfg, page))
        except GhError as exc:
            return None, str(exc)
        listing += entries
        if len(entries) < RELEASES_PAGE:
            break
    else:
        return None, (f"nach {RELEASES_MAX_PAGES} vollen Seiten abgebrochen, "
                      "Liste womöglich unvollständig")
    releases = _published_from(listing)
    if releases is None:
        return None, "Liste der Releases unlesbar"
    return releases, ""


def _release_page(cfg: Config, page: int) -> list:
    """The entries of one page of the release list, drafts included."""
    result = _gh(["gh", "api", f"repos/{cfg.publish_repo}/releases"
                  f"?per_page={RELEASES_PAGE}&page={page}"], cfg)
    if result.returncode != 0:
        status = re.search(r"\bHTTP \d{3}\b", result.stderr or "")
        raise GhError(f"gh endete mit {result.returncode}" +
                      (f" ({status.group(0)})" if status else ""))
    try:
        entries = json.loads(result.stdout)
    except (ValueError, RecursionError):
        entries = None
    if not isinstance(entries, list):
        raise GhError("Liste der Releases unlesbar")
    return entries


def _gh(cmd: list[str], cfg: Config) -> subprocess.CompletedProcess:
    """Run gh with the token; GhError when it gives no readable answer.

    The reason never holds the command: subprocess puts the whole of it
    into the text of its exceptions, which is why none is chained.
    """
    timeout = (UPLOAD_TIMEOUT if cmd[1:3] == ["release", "upload"]
               else CALL_TIMEOUT)
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              env=dict(os.environ, GH_TOKEN=cfg.token),
                              check=False, timeout=timeout)
    except subprocess.TimeoutExpired:
        reason = f"keine Antwort binnen {timeout} s"
    except OSError as exc:
        reason = f"gh nicht ausführbar ({exc.strerror or 'OSError'})"
    except (ValueError, subprocess.SubprocessError):
        reason = "Antwort von gh unlesbar"
    raise GhError(reason)


def _run(cmd: list[str], cfg: Config) -> str:
    what = f"gh {' '.join(cmd[1:3])}"
    try:
        result = _gh(cmd, cfg)
    except GhError as exc:
        raise GhError(f"{what}: {exc}") from None
    if result.returncode != 0:
        # Never echo the full command; the environment carries the token.
        raise GhError(f"{what} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def prune_assets(cfg: Config, tag: str, keep: set[str]) -> list[str]:
    """Drop assets of an earlier attempt that this run does not replace.

    Asset names carry the build timestamp, so --clobber never matches a
    previous attempt's files and a rerun stacks a second set of images
    beside the first. Whoever downloads the release then has to guess which
    one is current, which is worse than either set on its own.
    """
    listing = _run(["gh", "release", "view", tag, "--repo", cfg.publish_repo,
                    "--json", "assets", "--jq", ".assets[].name"], cfg)
    stale = [name for name in listing.splitlines()
             if name.strip() and name not in keep]
    for name in stale:
        _run(["gh", "release", "delete-asset", tag, name,
              "--repo", cfg.publish_repo, "--yes"], cfg)
    return stale


def _uploaded_sizes(cfg: Config, tag: str) -> dict[str, str]:
    """The size of every file the release holds, by name.

    An upload that broke off can leave an asset of its name in the state
    "starter"; that is no file and does not appear.
    """
    listing = _run(["gh", "release", "view", tag, "--repo", cfg.publish_repo,
                    "--json", "assets", "--jq",
                    '.assets[] | select(.state == "uploaded") | '
                    '.name + " " + (.size|tostring)'], cfg)
    return dict(line.rsplit(" ", 1) for line in listing.splitlines()
                if " " in line)


def verify_uploads(cfg: Config, tag: str, assets: list[Path]) -> None:
    """Compare every uploaded asset's size against the local file.

    A release whose assets are truncated is worse than no release: people
    download it and only notice when flashing fails.
    """
    remote = _uploaded_sizes(cfg, tag)
    for asset in assets:
        expected = str(asset.stat().st_size)
        actual = remote.get(asset.name)
        if actual != expected:
            raise GhError(
                f"upload incomplete: {asset.name} is {actual} bytes on GitHub, "
                f"{expected} locally")


def goes_out_as_prerelease(cfg: Config, release: Release) -> bool:
    """Whether publish makes release a prerelease: with cfg.prerelease, a
    release that goes out now; one that is out already keeps what it is,
    a prerelease promoted by hand included."""
    return cfg.prerelease and (release.state == "missing" or release.draft)


def _upload_stage(asset: Path) -> int:
    """When asset is uploaded: 0 for the images, 1 for the online flash
    manifests that name them, 2 for SHA256SUMS, which lists both."""
    if asset.name == "SHA256SUMS":
        return 2
    if asset.name.startswith("manifest-") and asset.name.endswith(".json"):
        return 1
    return 0


def _create_draft(cfg: Config, tag: str, notes_file: Path,
                  commit: str | None) -> None:
    """Create the draft release of tag, once.

    GitHub takes any number of drafts for one tag, so after a failed call
    the draft it may have left is looked for before another is created.
    """
    def create(again: bool) -> None:
        if again and _known_release(cfg, tag).state == "found":
            return
        _run(gh_create_draft_command(cfg.publish_repo, tag, str(notes_file),
                                     commit), cfg)
    retried(create)


def _upload(cfg: Config, tag: str, asset: Path, release_is_new: bool) -> None:
    """Upload asset and compare its size on GitHub with the local file's.

    An image the release holds in full is not sent again: its name carries
    the build time, so it is this file. The name of a manifest and of
    SHA256SUMS is the same in every run, so those always go up.
    """
    def upload(again: bool) -> None:
        if ((again or not release_is_new) and _upload_stage(asset) == 0 and
                _uploaded_sizes(cfg, tag).get(asset.name) ==
                str(asset.stat().st_size)):
            return
        _run(gh_upload_command(cfg.publish_repo, tag, [str(asset)]), cfg)
        verify_uploads(cfg, tag, [asset])
    retried(upload)


def publish(cfg: Config, tag: str, notes: str, assets: list[Path],
            commit: str, dry_run: bool = False,
            keep_draft: bool = False, release: Release | None = None) -> str:
    """Draft, upload, verify, then publish. In that order, deliberately.

    keep_draft stops after the verified upload. A draft is invisible to
    anyone without write access, so a rehearsal can use the production
    repository without anyone seeing a release that is not meant to exist.
    Unlike dry_run it exercises the upload, which is the part that breaks.
    It takes nothing back: a release that is out stays out.
    release is the lookup the caller decided on; without it publish makes
    its own. An unknown release is never touched.

    Every step is repeated while GitHub fails it (see retried). When one
    fails for good, GhError is raised and a later call with the same
    files goes on where this one stopped.
    """
    notes_file = cfg.state_dir / f"notes-{tag}.md"
    notes_file.parent.mkdir(parents=True, exist_ok=True)
    notes_file.write_text(notes, encoding="utf-8")

    if dry_run:
        return f"(dry-run) would publish {tag} with {len(assets)} assets"

    release = release or lookup_release(cfg, tag)
    if release.state == "unknown":
        # Nothing is created, edited or pruned on a guess.
        raise RuntimeError(f"Release {tag}: Abfrage fehlgeschlagen, nichts "
                           f"geaendert ({release.error})")
    is_new = release.state == "missing"
    if is_new:
        # The built commit exists only in the build system's repository.
        _create_draft(cfg, tag, notes_file,
                      commit if cfg.publish_repo == cfg.repo else None)
    # One file per call: gh gives up all uploads of a call when one fails.
    # A file that names others goes up after them: the images, then the
    # online flash manifests, then SHA256SUMS. For an equal name --clobber
    # deletes the live file before the upload, so in a release that is out
    # a manifest whose upload fails is missing until the next attempt. If
    # all of them fail, a later successful run of the same tag that
    # includes that machine puts the file back.
    for asset in sorted(assets, key=_upload_stage):
        _upload(cfg, tag, asset, is_new)
    retried(lambda again: verify_uploads(cfg, tag, assets))
    if not is_new:
        # Only now that all of the new files are there the notes are
        # refreshed, which may describe more machines than an earlier
        # attempt's, and that attempt's files removed: a release that is
        # out is never without its images.
        retried(lambda again: _run(
            ["gh", "release", "edit", tag, "--repo", cfg.publish_repo,
             "--notes-file", str(notes_file)], cfg))
        retried(lambda again: prune_assets(cfg, tag,
                                           {a.name for a in assets}))
    if keep_draft and not release.is_out:
        return f"(draft) {tag} with {len(assets)} verified assets, not published"
    edit = ["gh", "release", "edit", tag, "--repo", cfg.publish_repo, "--draft=false"]
    if goes_out_as_prerelease(cfg, release):
        edit.append("--prerelease")
    retried(lambda again: _run(edit, cfg))
    # Not asked for: the release is out, and no answer may undo that.
    return f"https://github.com/{cfg.publish_repo}/releases/tag/{tag}"
