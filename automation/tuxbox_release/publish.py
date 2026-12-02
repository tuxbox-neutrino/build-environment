"""Publish one monthly release to GitHub."""
from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from .collect import EXTRA_SUFFIXES, IMAGE_SUFFIXES
from .config import Config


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


def lookup_release(cfg: Config, tag: str) -> Release:
    """Ask the release repository once what it holds for tag.

    A month can need a second run - hd60 and h7 failed on 2026-09-23 while
    hd51 was published - and gh release create refuses a tag it already
    knows. Only gh's explicit answer counts as no release: its error
    output, stripped and lower-cased, is exactly "release not found". Any
    other failure, or a listing that cannot be read, is unknown.
    """
    env = dict(os.environ, GH_TOKEN=cfg.token)
    try:
        result = subprocess.run(["gh", "release", "view", tag,
                                 "--repo", cfg.publish_repo,
                                 "--json", "isDraft,assets"],
                                capture_output=True, text=True, env=env,
                                check=False)
    except OSError as exc:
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
    if release.state != "found" or release.draft:
        return []
    machines = sorted((m.machine for m in cfg.machines), key=len,
                      reverse=True)
    released = set(released)
    foreign = set()
    for name in release.assets:
        if not name.endswith(IMAGE_SUFFIXES + EXTRA_SUFFIXES):
            continue
        owner = next((m for m in machines if f"-{m}-" in name), None)
        if owner is None:
            foreign.add(name)
        elif owner not in released:
            foreign.add(owner)
    return sorted(foreign)


def _run(cmd: list[str], cfg: Config) -> str:
    env = dict(os.environ, GH_TOKEN=cfg.token)
    result = subprocess.run(cmd, capture_output=True, text=True, env=env, check=False)
    if result.returncode != 0:
        # Never echo the full command; the environment carries the token.
        raise RuntimeError(
            f"gh {' '.join(cmd[1:3])} failed: {result.stderr.strip()}")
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


def verify_uploads(cfg: Config, tag: str, assets: list[Path]) -> None:
    """Compare every uploaded asset's size against the local file.

    A release whose assets are truncated is worse than no release: people
    download it and only notice when flashing fails.
    """
    listing = _run(["gh", "release", "view", tag, "--repo", cfg.publish_repo,
                    "--json", "assets", "--jq",
                    '.assets[] | .name + " " + (.size|tostring)'], cfg)
    remote = dict(line.rsplit(" ", 1) for line in listing.splitlines() if " " in line)
    for asset in assets:
        expected = str(asset.stat().st_size)
        actual = remote.get(asset.name)
        if actual != expected:
            raise RuntimeError(
                f"upload incomplete: {asset.name} is {actual} bytes on GitHub, "
                f"{expected} locally")


def publish(cfg: Config, tag: str, notes: str, assets: list[Path],
            commit: str, dry_run: bool = False,
            keep_draft: bool = False, release: Release | None = None) -> str:
    """Draft, upload, verify, then publish. In that order, deliberately.

    keep_draft stops after the verified upload. A draft is invisible to
    anyone without write access, so a rehearsal can use the production
    repository without anyone seeing a release that is not meant to exist.
    Unlike dry_run it exercises the upload, which is the part that breaks.
    release is the lookup the caller decided on; without it publish makes
    its own. An unknown release is never touched.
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
    if release.state == "found":
        # Rerun: keep the release. The new assets go up and are verified
        # first; only then the notes are refreshed (they now describe more
        # machines than the first attempt's did) and the earlier attempt's
        # assets removed, so the release is never without its images.
        # Equal names (SHA256SUMS) are replaced in place by the upload.
        _run(gh_upload_command(cfg.publish_repo, tag,
                               [str(a) for a in assets]), cfg)
        verify_uploads(cfg, tag, assets)
        _run(["gh", "release", "edit", tag, "--repo", cfg.publish_repo,
              "--notes-file", str(notes_file)], cfg)
        prune_assets(cfg, tag, {a.name for a in assets})
    else:
        # The built commit exists only in the build system's repository.
        target = commit if cfg.publish_repo == cfg.repo else None
        _run(gh_create_draft_command(cfg.publish_repo, tag, str(notes_file),
                                     target), cfg)
        _run(gh_upload_command(cfg.publish_repo, tag,
                               [str(a) for a in assets]), cfg)
        verify_uploads(cfg, tag, assets)
    if keep_draft:
        return f"(draft) {tag} with {len(assets)} verified assets, not published"
    _run(["gh", "release", "edit", tag, "--repo", cfg.publish_repo, "--draft=false"], cfg)
    return _run(["gh", "release", "view", tag, "--repo", cfg.publish_repo,
                 "--json", "url", "--jq", ".url"], cfg)
