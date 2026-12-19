import dataclasses
import json
import subprocess
from datetime import date
from pathlib import Path

import pytest

from tuxbox_release import publish as publish_mod
from tuxbox_release.config import Config, Machine
from tuxbox_release.publish import (PublishedRelease, Release, release_tag,
                                    gh_create_draft_command, gh_upload_command,
                                    foreign_machines, lookup_release,
                                    machine_of_asset, parse_published_releases,
                                    publish, published_releases)

#: What one release lookup can find.
MISSING = Release("missing")
FOUND = Release("found", assets=("image-20260923.zip",))


def test_tag_combines_image_version_and_month():
    assert release_tag("4.0.35.501", date(2026, 10, 1)) == "v4.0.35.501-2026.10"


def test_tag_pads_single_digit_months():
    assert release_tag("4.0.35.501", date(2026, 3, 1)) == "v4.0.35.501-2026.03"


def test_tag_rejects_a_missing_version():
    with pytest.raises(ValueError, match="image_version"):
        release_tag("", date(2026, 10, 1))


def test_tag_rejects_the_distro_version_by_mistake():
    # DISTRO_VERSION has three parts, TUXBOX_IMAGE_VERSION has four.
    with pytest.raises(ValueError, match="image_version"):
        release_tag("4.0.32", date(2026, 10, 1))


def test_draft_is_created_as_draft_and_pinned_to_a_commit():
    cmd = gh_create_draft_command("tuxbox-neutrino/build-environment",
                                  "v4.0.35.501-2026.10", "notes.md", "277d6b8")
    assert "--draft" in cmd
    assert "--target" in cmd and "277d6b8" in cmd
    assert "--notes-file" in cmd


def test_upload_uses_clobber_so_a_retry_is_safe():
    cmd = gh_upload_command("tuxbox-neutrino/build-environment",
                            "v4.0.35.501-2026.10", ["/tmp/a.zip"])
    assert "--clobber" in cmd


def make_config(tmp_path: Path) -> Config:
    return Config(
        work_root=tmp_path / "work", tmp_root=tmp_path / "ssd",
        archive_root=tmp_path / "archive", image="tuxbox-build:ci",
        machines=(Machine("hd51", "mutant51"),),
        repo="tuxbox-neutrino/build-environment", channel="release",
        mail_to="ops@example.org", token="secret",
    )


def _recording_run(calls: list, asset: Path):
    """Stand-in for _run that answers the asset listing plausibly."""
    def fake_run(cmd, cfg):
        calls.append(cmd)
        if "view" in cmd and "assets" in " ".join(cmd):
            return f"{asset.name} {asset.stat().st_size}"
        return "https://github.invalid/releases/tag/v4.0.35.501-2026.10"
    return fake_run


def test_keep_draft_stops_before_publishing(tmp_path, monkeypatch):
    # A draft is invisible to anyone without write access. That is what makes
    # it safe to rehearse the whole chain against the production repository.
    asset = tmp_path / "image.zip"
    asset.write_bytes(b"payload")
    calls: list = []
    monkeypatch.setattr(publish_mod, "_run", _recording_run(calls, asset))
    monkeypatch.setattr(publish_mod, "lookup_release", lambda cfg, tag: MISSING)

    publish(make_config(tmp_path), "v4.0.35.501-2026.10", "notes",
            [asset], "277d6b8", keep_draft=True)

    assert not any("--draft=false" in cmd for cmd in calls), \
        f"draft was published despite keep_draft: {calls}"


def test_keep_draft_still_uploads_and_verifies(tmp_path, monkeypatch):
    # Otherwise keep_draft would just be a second dry run and would prove
    # nothing about the upload, which is the part that actually breaks.
    asset = tmp_path / "image.zip"
    asset.write_bytes(b"payload")
    calls: list = []
    monkeypatch.setattr(publish_mod, "_run", _recording_run(calls, asset))
    monkeypatch.setattr(publish_mod, "lookup_release", lambda cfg, tag: MISSING)

    publish(make_config(tmp_path), "v4.0.35.501-2026.10", "notes",
            [asset], "277d6b8", keep_draft=True)

    assert any(cmd[:3] == ["gh", "release", "upload"] for cmd in calls), \
        f"nothing was uploaded: {calls}"
    assert any("--json" in cmd and "assets" in cmd for cmd in calls), \
        f"upload was not verified: {calls}"


def test_a_normal_run_still_publishes(tmp_path, monkeypatch):
    asset = tmp_path / "image.zip"
    asset.write_bytes(b"payload")
    calls: list = []
    monkeypatch.setattr(publish_mod, "_run", _recording_run(calls, asset))
    monkeypatch.setattr(publish_mod, "lookup_release", lambda cfg, tag: MISSING)

    publish(make_config(tmp_path), "v4.0.35.501-2026.10", "notes",
            [asset], "277d6b8")

    assert any("--draft=false" in cmd for cmd in calls), \
        f"the release was never published: {calls}"



def test_a_rerun_does_not_trip_over_its_own_release(tmp_path, monkeypatch):
    # After a partial failure (hd60 and h7 died on 2026-09-23, hd51 went
    # through and was published) the obvious next step is to build the rest
    # and upload into the same release. gh release create refuses a tag that
    # already exists, so the rerun would fail in publish for no good reason.
    asset = tmp_path / "image.zip"
    asset.write_bytes(b"payload")
    calls: list = []
    monkeypatch.setattr(publish_mod, "_run", _recording_run(calls, asset))
    monkeypatch.setattr(publish_mod, "lookup_release", lambda cfg, tag: FOUND)

    publish(make_config(tmp_path), "v4.0.35.501-2026.10", "notes",
            [asset], "277d6b8", keep_draft=True)

    assert not any(cmd[:3] == ["gh", "release", "create"] for cmd in calls), \
        f"the existing release was created a second time: {calls}"
    assert any(cmd[:3] == ["gh", "release", "upload"] for cmd in calls), \
        f"the rerun uploaded nothing: {calls}"


def test_a_rerun_refreshes_the_notes(tmp_path, monkeypatch):
    # The rerun's notes list more machines than the first attempt's did.
    # Leaving the old ones would describe a release that no longer matches
    # its own assets.
    asset = tmp_path / "image.zip"
    asset.write_bytes(b"payload")
    calls: list = []
    monkeypatch.setattr(publish_mod, "_run", _recording_run(calls, asset))
    monkeypatch.setattr(publish_mod, "lookup_release", lambda cfg, tag: FOUND)

    publish(make_config(tmp_path), "v4.0.35.501-2026.10", "notes",
            [asset], "277d6b8", keep_draft=True)

    assert any(cmd[:3] == ["gh", "release", "edit"] and "--notes-file" in cmd
               for cmd in calls), f"the notes were never refreshed: {calls}"


def test_a_first_run_still_creates_the_release(tmp_path, monkeypatch):
    asset = tmp_path / "image.zip"
    asset.write_bytes(b"payload")
    calls: list = []
    monkeypatch.setattr(publish_mod, "_run", _recording_run(calls, asset))
    monkeypatch.setattr(publish_mod, "lookup_release", lambda cfg, tag: MISSING)

    publish(make_config(tmp_path), "v4.0.35.501-2026.10", "notes",
            [asset], "277d6b8", keep_draft=True)

    assert any(cmd[:3] == ["gh", "release", "create"] for cmd in calls), \
        f"no release was created: {calls}"



def _rerun_run(calls: list, remote: list, asset: Path):
    """Stand-in for _run that answers both asset queries plausibly."""
    def fake_run(cmd, cfg):
        calls.append(cmd)
        joined = " ".join(cmd)
        if "view" in cmd and ".assets[].name" in joined:
            return "\n".join(remote)
        if "view" in cmd and "assets" in joined:
            return f"{asset.name} {asset.stat().st_size}"
        return "https://github.invalid/releases/tag/v4.0.35.501-2026.10"
    return fake_run


def test_a_rerun_removes_the_previous_attempts_assets(tmp_path, monkeypatch):
    # Asset names carry the build timestamp, so --clobber never matches an
    # earlier attempt's files. After the 2026-09-24 rerun the release held
    # hd51 ten times over, and nobody downloading could tell which was
    # current.
    asset = tmp_path / "image-20260924.zip"
    asset.write_bytes(b"payload")
    calls: list = []
    monkeypatch.setattr(publish_mod, "_run",
                        _rerun_run(calls, ["image-20260923.zip", asset.name], asset))
    monkeypatch.setattr(publish_mod, "lookup_release", lambda cfg, tag: FOUND)

    publish(make_config(tmp_path), "v4.0.35.501-2026.10", "notes",
            [asset], "277d6b8", keep_draft=True)

    deleted = [cmd for cmd in calls if "delete-asset" in cmd]
    assert any("image-20260923.zip" in cmd for cmd in deleted), \
        f"the stale asset survived: {calls}"


def test_a_rerun_keeps_what_it_uploads_itself(tmp_path, monkeypatch):
    asset = tmp_path / "image-20260924.zip"
    asset.write_bytes(b"payload")
    calls: list = []
    monkeypatch.setattr(publish_mod, "_run",
                        _rerun_run(calls, ["image-20260923.zip", asset.name], asset))
    monkeypatch.setattr(publish_mod, "lookup_release", lambda cfg, tag: FOUND)

    publish(make_config(tmp_path), "v4.0.35.501-2026.10", "notes",
            [asset], "277d6b8", keep_draft=True)

    deleted = [cmd for cmd in calls if "delete-asset" in cmd]
    assert not any(asset.name in cmd for cmd in deleted), \
        f"this run deleted its own asset: {deleted}"


def _kind(cmd: list[str]) -> str:
    joined = " ".join(cmd)
    if cmd[:3] == ["gh", "release", "upload"]:
        return "upload"
    if "delete-asset" in cmd:
        return "delete"
    if "--notes-file" in cmd:
        return "notes"
    if "view" in cmd and ".size" in joined:
        return "verify"
    return " ".join(cmd[1:3])


def test_a_rerun_removes_old_assets_only_after_the_new_ones_are_verified(
        tmp_path, monkeypatch):
    # A published release must never be without its images: the earlier
    # attempt's assets go only once the new ones are up and complete.
    asset = tmp_path / "image-20260924.zip"
    asset.write_bytes(b"payload")
    calls: list = []
    monkeypatch.setattr(publish_mod, "_run",
                        _rerun_run(calls, ["image-20260923.zip", asset.name],
                                   asset))
    monkeypatch.setattr(publish_mod, "lookup_release", lambda cfg, tag: FOUND)

    publish(make_config(tmp_path), "v4.0.35.501-2026.10", "notes",
            [asset], "277d6b8")

    kinds = [_kind(cmd) for cmd in calls]
    assert kinds.index("upload") < kinds.index("verify") < kinds.index("notes")
    assert kinds.index("verify") < kinds.index("delete")


def test_a_failed_upload_into_a_rerun_removes_nothing(tmp_path, monkeypatch):
    asset = tmp_path / "image-20260924.zip"
    asset.write_bytes(b"payload")
    calls: list = []
    rerun = _rerun_run(calls, ["image-20260923.zip"], asset)

    def failing(cmd, cfg):
        if cmd[:3] == ["gh", "release", "upload"]:
            calls.append(cmd)
            raise RuntimeError("gh release upload failed: timeout")
        return rerun(cmd, cfg)
    monkeypatch.setattr(publish_mod, "_run", failing)
    monkeypatch.setattr(publish_mod, "lookup_release", lambda cfg, tag: FOUND)
    with pytest.raises(RuntimeError, match="upload"):
        publish(make_config(tmp_path), "v4.0.35.501-2026.10", "notes",
                [asset], "277d6b8")
    assert [_kind(cmd) for cmd in calls] == ["upload"]


# --- a published release is never shrunk ----------------------------------------

TAG = "v4.0.35.501-2026.10"


def _machines_config(tmp_path: Path, *machines: str) -> Config:
    return Config(**{**make_config(tmp_path).__dict__,
                     "machines": tuple(Machine(m, m) for m in machines)})


def _release_view(monkeypatch, answer, returncode: int = 0,
                  stderr: str = "") -> list:
    seen = []

    def fake_run(cmd, **kw):
        seen.append(cmd)
        out = answer if isinstance(answer, str) else json.dumps(answer)
        return subprocess.CompletedProcess(cmd, returncode, out, stderr)
    monkeypatch.setattr(publish_mod.subprocess, "run", fake_run)
    return seen


def _found(*names: str, draft: bool = False) -> Release:
    return Release("found", draft=draft, assets=names)


def test_a_lookup_finds_the_release_with_its_assets(tmp_path, monkeypatch):
    cfg = _machines_config(tmp_path, "hd51")
    seen = _release_view(monkeypatch, {"isDraft": False, "assets": [
        {"name": "a_multi.zip"}, {"name": "SHA256SUMS"}]})
    assert lookup_release(cfg, TAG) == _found("a_multi.zip", "SHA256SUMS")
    assert seen[0][:4] == ["gh", "release", "view", TAG]
    assert seen[0][seen[0].index("--repo") + 1] == cfg.publish_repo


@pytest.mark.parametrize("stderr", ["release not found\n",
                                    "  Release Not Found  \n"])
def test_only_an_explicit_not_found_means_no_release(tmp_path, monkeypatch,
                                                     stderr):
    cfg = _machines_config(tmp_path, "hd51")
    _release_view(monkeypatch, "", 1, stderr)
    assert lookup_release(cfg, TAG) == MISSING


@pytest.mark.parametrize("answer, returncode, stderr", [
    ("", 1, "HTTP 502: Bad Gateway"),
    ("", 4, "authentication required"),
    # The words alone are not gh's answer that there is no such release.
    ("", 1, "proxy error: upstream said release not found in cache"),
    ("", 1, "release not found; retrying failed: HTTP 502"),
    ("not json", 0, ""), ("[]", 0, ""), ('{"isDraft": false}', 0, ""),
    ('{"isDraft": false, "assets": [1]}', 0, ""),
    ('{"isDraft": "no", "assets": []}', 0, ""),
    # Anything but a list of objects with a name is not an empty release.
    ('{"isDraft": false, "assets": {}}', 0, ""),
    ('{"isDraft": false, "assets": ""}', 0, ""),
    ('{"isDraft": false, "assets": "SHA256SUMS"}', 0, ""),
    ('{"isDraft": false, "assets": null}', 0, ""),
    ('{"isDraft": false, "assets": [{}]}', 0, ""),
    ('{"isDraft": false, "assets": [{"name": 1}]}', 0, ""),
    ('{"isDraft": false, "assets": ["SHA256SUMS"]}', 0, ""),
    ('"assets"', 0, "")])
def test_a_lookup_that_fails_says_nothing_about_the_release(
        tmp_path, monkeypatch, answer, returncode, stderr):
    cfg = _machines_config(tmp_path, "hd51")
    _release_view(monkeypatch, answer, returncode, stderr)
    release = lookup_release(cfg, TAG)
    assert release.state == "unknown" and release.error


def test_a_lookup_without_gh_says_nothing_about_the_release(tmp_path,
                                                            monkeypatch):
    def missing(cmd, **kw):
        raise FileNotFoundError(2, "No such file or directory", "gh")
    monkeypatch.setattr(publish_mod.subprocess, "run", missing)
    assert lookup_release(_machines_config(tmp_path, "hd51"),
                          TAG).state == "unknown"


def test_images_of_a_machine_this_run_does_not_release_are_found(tmp_path):
    cfg = _machines_config(tmp_path, "hd51", "hd60", "h7")
    release = _found("tuxbox-image-hd51-4.0.35.501-20261001_multi.zip",
                     "tuxbox-image-hd60-4.0.35.501-20261001_multi.zip",
                     "tuxbox-image-hd60-4.0.35.501-20261001_recovery_emmc.zip",
                     "SHA256SUMS")
    assert foreign_machines(cfg, release, ["hd51"]) == ["hd60"]
    assert foreign_machines(cfg, release, ["hd51", "hd60"]) == []


def test_an_image_of_no_configured_machine_counts_as_foreign(tmp_path):
    cfg = _machines_config(tmp_path, "hd51")
    release = _found("tuxbox-image-hd51-4.0.35.501-20261001_multi.zip",
                     "tuxbox-image-vuduo4k-4.0.35.501-20261001_usb.zip")
    assert foreign_machines(cfg, release, ["hd51"]) == [
        "tuxbox-image-vuduo4k-4.0.35.501-20261001_usb.zip"]


def test_the_longest_machine_name_owns_an_image(tmp_path):
    cfg = _machines_config(tmp_path, "hd51", "hd51-se")
    release = _found("tuxbox-image-hd51-se-4.0.35.501-20261001_multi.zip")
    assert foreign_machines(cfg, release, ["hd51"]) == ["hd51-se"]
    assert foreign_machines(cfg, release, ["hd51-se"]) == []


@pytest.mark.parametrize("release", [
    _found("tuxbox-image-hd60-4.0_multi.zip", draft=True), MISSING])
def test_a_draft_or_missing_release_holds_nothing_to_keep(tmp_path, release):
    cfg = _machines_config(tmp_path, "hd51", "hd60")
    assert foreign_machines(cfg, release, ["hd51"]) == []


def test_a_failed_lookup_never_touches_the_release(tmp_path, monkeypatch):
    asset = tmp_path / "image.zip"
    asset.write_bytes(b"payload")
    calls: list = []
    monkeypatch.setattr(publish_mod, "_run", _recording_run(calls, asset))
    with pytest.raises(RuntimeError, match=f"^Release {TAG}: "):
        publish(make_config(tmp_path), TAG, "notes", [asset], "277d6b8",
                release=Release("unknown", error="HTTP 502: Bad Gateway"))
    assert calls == []
    monkeypatch.setattr(publish_mod, "lookup_release",
                        lambda cfg, tag: Release("unknown", error="timeout"))
    with pytest.raises(RuntimeError, match="timeout"):
        publish(make_config(tmp_path), TAG, "notes", [asset], "277d6b8")
    assert calls == []


def test_a_release_that_was_not_found_is_created(tmp_path, monkeypatch):
    asset = tmp_path / "image.zip"
    asset.write_bytes(b"payload")
    calls: list = []
    monkeypatch.setattr(publish_mod, "_run", _recording_run(calls, asset))
    publish(make_config(tmp_path), TAG, "notes", [asset], "277d6b8",
            release=MISSING)
    assert [cmd[:3] for cmd in calls][:2] == [["gh", "release", "create"],
                                              ["gh", "release", "upload"]]


def test_a_first_run_deletes_nothing(tmp_path, monkeypatch):
    asset = tmp_path / "image-20260924.zip"
    asset.write_bytes(b"payload")
    calls: list = []
    monkeypatch.setattr(publish_mod, "_run", _rerun_run(calls, [], asset))
    monkeypatch.setattr(publish_mod, "lookup_release", lambda cfg, tag: MISSING)

    publish(make_config(tmp_path), "v4.0.35.501-2026.10", "notes",
            [asset], "277d6b8", keep_draft=True)

    assert not any("delete-asset" in cmd for cmd in calls), \
        f"a fresh release had assets deleted: {calls}"


# --- a separate release repository ------------------------------------------

def test_a_draft_without_a_commit_has_no_target():
    cmd = gh_create_draft_command("tuxbox-neutrino/tuxbox-os-images",
                                  "v4.0.35.501-2026.10", "notes.md", None)
    assert "--target" not in cmd


def _split_config(tmp_path: Path) -> Config:
    cfg = make_config(tmp_path)
    return Config(**{**cfg.__dict__,
                     "release_repo": "tuxbox-neutrino/tuxbox-os-images"})


def test_a_separate_release_repo_receives_every_release_call(tmp_path, monkeypatch):
    asset = tmp_path / "image.zip"
    asset.write_bytes(b"payload")
    calls: list = []
    monkeypatch.setattr(publish_mod, "_run", _recording_run(calls, asset))
    monkeypatch.setattr(publish_mod, "lookup_release", lambda cfg, tag: MISSING)

    publish(_split_config(tmp_path), "v4.0.35.501-2026.10", "notes",
            [asset], "277d6b8")

    repos = {cmd[cmd.index("--repo") + 1] for cmd in calls if "--repo" in cmd}
    assert repos == {"tuxbox-neutrino/tuxbox-os-images"}, calls


def test_a_separate_release_repo_is_not_pinned_to_a_foreign_commit(tmp_path, monkeypatch):
    # The built commit exists only in the build system's repository;
    # gh release create --target would answer "No commit found for SHA".
    asset = tmp_path / "image.zip"
    asset.write_bytes(b"payload")
    calls: list = []
    monkeypatch.setattr(publish_mod, "_run", _recording_run(calls, asset))
    monkeypatch.setattr(publish_mod, "lookup_release", lambda cfg, tag: MISSING)

    publish(_split_config(tmp_path), "v4.0.35.501-2026.10", "notes",
            [asset], "277d6b8")

    create = next(cmd for cmd in calls if cmd[:3] == ["gh", "release", "create"])
    assert "--target" not in create and "277d6b8" not in create


def test_the_build_system_repo_still_pins_the_built_commit(tmp_path, monkeypatch):
    asset = tmp_path / "image.zip"
    asset.write_bytes(b"payload")
    calls: list = []
    monkeypatch.setattr(publish_mod, "_run", _recording_run(calls, asset))
    monkeypatch.setattr(publish_mod, "lookup_release", lambda cfg, tag: MISSING)

    publish(make_config(tmp_path), "v4.0.35.501-2026.10", "notes",
            [asset], "277d6b8")

    create = next(cmd for cmd in calls if cmd[:3] == ["gh", "release", "create"])
    assert create[create.index("--target") + 1] == "277d6b8"


def test_a_rerun_stays_in_the_separate_release_repo(tmp_path, monkeypatch):
    # The second attempt of a month asks, edits and prunes - all of it has
    # to happen where the first attempt published, not in the source repo.
    asset = tmp_path / "image.zip"
    asset.write_bytes(b"payload")
    calls: list = []
    asked: list = []
    monkeypatch.setattr(publish_mod, "_run",
                        _rerun_run(calls, ["old.zip", asset.name], asset))

    def lookup(cfg, tag):
        asked.append(cfg.publish_repo)
        return FOUND
    monkeypatch.setattr(publish_mod, "lookup_release", lookup)

    publish(_split_config(tmp_path), "v4.0.35.501-2026.10", "notes",
            [asset], "277d6b8")

    repos = {cmd[cmd.index("--repo") + 1] for cmd in calls if "--repo" in cmd}
    assert repos == {"tuxbox-neutrino/tuxbox-os-images"}, calls
    assert asked == ["tuxbox-neutrino/tuxbox-os-images"]
    assert any(cmd[:3] == ["gh", "release", "delete-asset"] and "old.zip" in cmd
               for cmd in calls), calls


def test_the_lookup_asks_the_release_repo(tmp_path, monkeypatch):
    seen = _release_view(monkeypatch, "", 1, "release not found")
    lookup_release(_split_config(tmp_path), "v4.0.35.501-2026.10")
    assert seen[0][seen[0].index("--repo") + 1] == "tuxbox-neutrino/tuxbox-os-images"


# --- the published releases the notes compare with -------------------------

def _rel(tag: str, published: str | None, *assets: str, draft: bool = False,
         prerelease: bool = False, url: bool = True) -> dict:
    """One entry of GET repos/<repo>/releases; drafts come without a date."""
    entry = {"tag_name": tag, "draft": draft, "prerelease": prerelease,
             "published_at": published,
             "assets": [{"name": name} for name in assets]}
    if url:
        entry["html_url"] = f"https://github.invalid/releases/tag/{tag}"
    return entry


PUBLISHED = _rel("v4.0.35.514-2026.12", "2026-12-01T16:27:38Z",
                 "tuxbox-image-hd51-4.0.35.514-20261201153825_multi.zip")


def test_published_releases_skip_drafts_and_prereleases():
    raw = json.dumps([
        _rel("v4.0.35.525-2026.12", None, "x-hd51-y_multi.zip", draft=True,
             url=False),
        _rel("v4.0.35.524-2026.12", None, draft=True, url=False),
        _rel("v4.0.35.521-2026.12", None, draft=True, url=False),
        PUBLISHED,
        _rel("v4.0.35.514-2026.11", "2026-11-15T21:13:52Z",
             "x-hd51-y_multi.zip", prerelease=True)])
    assert parse_published_releases(raw) == [PublishedRelease(
        "v4.0.35.514-2026.12", "2026-12-01",
        "https://github.invalid/releases/tag/v4.0.35.514-2026.12",
        ("tuxbox-image-hd51-4.0.35.514-20261201153825_multi.zip",))]


def test_published_releases_newest_first():
    raw = json.dumps([_rel("a", "2026-10-22T10:27:37Z"),
                      _rel("b", "2026-12-01T09:00:00Z"),
                      _rel("c", "2026-12-01T16:27:38Z"),
                      _rel("d", "2026-11-15T21:13:52Z")])
    assert [r.tag for r in parse_published_releases(raw)] == ["c", "b", "d", "a"]


def test_an_empty_release_list_holds_no_release():
    assert parse_published_releases("[]") == []


@pytest.mark.parametrize("raw", [
    "garbage", "{}", "null", '"releases"', json.dumps([1]),
    json.dumps([{k: v for k, v in PUBLISHED.items() if k != "draft"}]),
    json.dumps([{**PUBLISHED, "prerelease": "no"}]),
    json.dumps([{k: v for k, v in PUBLISHED.items() if k != "assets"}]),
    json.dumps([{**PUBLISHED, "assets": [{"name": 1}]}]),
    json.dumps([{**PUBLISHED, "assets": ["SHA256SUMS"]}]),
    json.dumps([{**PUBLISHED, "published_at": None}]),
    json.dumps([{**PUBLISHED, "published_at": "01.12.2026"}]),
    json.dumps([{**PUBLISHED, "tag_name": 514}]),
    json.dumps([{k: v for k, v in PUBLISHED.items() if k != "html_url"}]),
    "[" * 100000 + "]" * 100000,
    json.dumps([{**PUBLISHED, "tag_name": "v4\udcff"}]),
    json.dumps([{**PUBLISHED, "assets": [{"name": "x-hd51-\ud800_multi.zip"}]}])])
def test_unreadable_release_list_is_none(raw):
    assert parse_published_releases(raw) is None


def _release_list(monkeypatch, answer: str, returncode: int = 0,
                  stderr: str = "") -> list:
    seen = []

    def fake_run(cmd, **kw):
        seen.append((cmd, kw))
        return subprocess.CompletedProcess(cmd, returncode, answer, stderr)
    monkeypatch.setattr(publish_mod.subprocess, "run", fake_run)
    return seen


def test_failed_release_lookup_gives_a_reason(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    _release_list(monkeypatch, "", 1, "x" * 500 + " HTTP 502: Bad Gateway")
    releases, reason = published_releases(cfg)
    assert releases is None
    assert len(reason) <= 300 and "HTTP 502" in reason
    assert "gh api" not in reason and "secret" not in reason

    _release_list(monkeypatch, "garbage")
    releases, reason = published_releases(cfg)
    assert releases is None and reason

    def missing(cmd, **kw):
        raise FileNotFoundError(2, "No such file or directory", "gh")
    monkeypatch.setattr(publish_mod.subprocess, "run", missing)
    releases, reason = published_releases(cfg)
    assert releases is None and reason and "gh api" not in reason


def test_the_release_list_asks_the_release_repo(tmp_path, monkeypatch):
    seen = _release_list(monkeypatch, "[]")
    cfg = _split_config(tmp_path)
    assert published_releases(cfg) == ([], "")
    cmd, kw = seen[0]
    assert cmd == ["gh", "api", "repos/tuxbox-neutrino/tuxbox-os-images/"
                   "releases?per_page=100&page=1"]
    assert kw["env"]["GH_TOKEN"] == cfg.token
    assert kw["timeout"] > 0


def test_a_hanging_or_undecodable_lookup_gives_a_reason(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    for error in (lambda cmd: subprocess.TimeoutExpired(cmd, 60),
                  lambda cmd: UnicodeDecodeError("utf-8", b"\xff", 0, 1,
                                                 "invalid start byte")):
        def fails(cmd, error=error, **kw):
            raise error(cmd)
        monkeypatch.setattr(publish_mod.subprocess, "run", fails)
        releases, reason = published_releases(cfg)
        assert releases is None and reason and "repos/" not in reason


@pytest.mark.parametrize("stderr", [
    "HTTP 401: token=abc123secret rejected",
    "HTTP 401: Authorization: Bearer abc123secret",
    "HTTP 401: bad credentials abc123secret"])
def test_the_reason_of_a_failed_lookup_hides_credentials(tmp_path, monkeypatch,
                                                         stderr):
    # Only a summary made here goes into the run state, never gh's output.
    _release_list(monkeypatch, "", 1, stderr)
    releases, reason = published_releases(make_config(tmp_path))
    assert releases is None
    assert "abc123secret" not in reason and "HTTP 401" in reason


def test_a_full_page_of_drafts_does_not_hide_an_older_release(tmp_path,
                                                             monkeypatch):
    pages = {1: [_rel(f"d{i}", None, draft=True, url=False)
                 for i in range(100)],
             2: [PUBLISHED]}
    seen = []

    def fake_run(cmd, **kw):
        seen.append(cmd[-1])
        page = int(cmd[-1].rsplit("page=", 1)[1])
        return subprocess.CompletedProcess(cmd, 0, json.dumps(pages.get(page, [])), "")
    monkeypatch.setattr(publish_mod.subprocess, "run", fake_run)
    releases, reason = published_releases(make_config(tmp_path))
    assert [r.tag for r in releases] == ["v4.0.35.514-2026.12"] and reason == ""
    assert [url.rsplit("page=", 1)[1] for url in seen] == ["1", "2"]


def test_an_endless_release_list_is_not_read_to_the_end(tmp_path, monkeypatch):
    full = json.dumps([_rel(f"d{i}", None, draft=True, url=False)
                       for i in range(100)])
    seen = _release_list(monkeypatch, full)
    releases, reason = published_releases(make_config(tmp_path))
    assert releases is None and "unvollständig" in reason
    assert "1000 Releases" not in reason
    assert len(seen) == 10


@pytest.mark.parametrize("name, owner", [
    ("tuxbox-image-hd51-se-4.0.35.501-20261001_multi.zip", "hd51-se"),
    ("tuxbox-image-hd51-4.0.35.501-20261001_multi.zip", "hd51"),
    ("tuxbox-image-vuduo4k-4.0.35.501-20261001_usb.zip", None)])
def test_asset_belongs_to_the_longest_machine_name(name, owner):
    assert machine_of_asset(name, ["hd51", "hd51-se"]) == owner


# --- a prerelease --------------------------------------------------------------

def _final_edit(calls: list) -> list:
    [edit] = [cmd for cmd in calls if "--draft=false" in cmd]
    return edit


@pytest.mark.parametrize("found, flagged", [
    (MISSING, True),
    (Release("found", draft=True, assets=("image.zip",)), True),
    (Release("found", draft=False, assets=("image.zip",)), False),
])
def test_a_prerelease_run_flags_only_what_it_puts_out(tmp_path, monkeypatch,
                                                      found, flagged):
    asset = tmp_path / "image.zip"
    asset.write_bytes(b"payload")
    calls: list = []
    monkeypatch.setattr(publish_mod, "_run", _recording_run(calls, asset))
    monkeypatch.setattr(publish_mod, "prune_assets", lambda *a: None)
    cfg = dataclasses.replace(make_config(tmp_path), prerelease=True)
    publish(cfg, "v4.0.35.501-2026.10", "notes", [asset], "277d6b8",
            release=found)
    assert ("--prerelease" in _final_edit(calls)) is flagged


def test_a_normal_run_is_no_prerelease(tmp_path, monkeypatch):
    asset = tmp_path / "image.zip"
    asset.write_bytes(b"payload")
    calls: list = []
    monkeypatch.setattr(publish_mod, "_run", _recording_run(calls, asset))
    publish(make_config(tmp_path), "v4.0.35.501-2026.10", "notes", [asset],
            "277d6b8", release=MISSING)
    assert "--prerelease" not in _final_edit(calls)


def test_a_rerun_replaces_manifests_and_sums_after_the_images(tmp_path,
                                                             monkeypatch):
    # A published release serves its manifests to the boxes at once; one
    # replaced before its image is up would name a missing file.
    image = tmp_path / "tuxbox-image-hd51-1_multi.zip"
    image.write_bytes(b"image")
    manifest = tmp_path / "manifest-hd51.json"
    manifest.write_text("{}")
    sums = tmp_path / "SHA256SUMS"
    sums.write_text("x")
    calls: list = []

    def fake_run(cmd, cfg):
        calls.append(cmd)
        if "view" in cmd and "assets" in " ".join(cmd):
            return "\n".join(f"{a.name} {a.stat().st_size}"
                             for a in (image, manifest, sums))
        return "https://github.invalid/releases/tag/v1"
    monkeypatch.setattr(publish_mod, "_run", fake_run)
    monkeypatch.setattr(publish_mod, "prune_assets", lambda *a: None)
    publish(make_config(tmp_path), "v4.0.35.501-2026.10", "notes",
            [image, manifest, sums], "277d6b8",
            release=Release("found", assets=("old.zip",)))
    uploads = [cmd for cmd in calls if cmd[:3] == ["gh", "release", "upload"]]
    assert len(uploads) == 3
    assert str(image) in uploads[0] and str(manifest) not in uploads[0]
    assert str(manifest) in uploads[1]
    assert str(image) not in uploads[1] and str(sums) not in uploads[1]
    assert str(sums) in uploads[2] and str(manifest) not in uploads[2]
    checks = [i for i, cmd in enumerate(calls) if "--json" in cmd]
    assert calls.index(uploads[1]) > checks[0], "manifests before the check"
    assert calls.index(uploads[2]) > checks[1], "sums before the manifests"


def test_a_failed_manifest_upload_is_tried_again(tmp_path, monkeypatch):
    # --clobber deletes the live manifest before the upload; one failure
    # must not leave online flash without it.
    image = tmp_path / "tuxbox-image-hd51-1_multi.zip"
    image.write_bytes(b"image")
    manifest = tmp_path / "manifest-hd51.json"
    manifest.write_text("{}")
    calls: list = []
    failures = [1]

    def fake_run(cmd, cfg):
        calls.append(cmd)
        if cmd[:3] == ["gh", "release", "upload"] and str(manifest) in cmd \
                and failures:
            failures.pop()
            raise RuntimeError("gh release upload failed: 502")
        if "view" in cmd and "assets" in " ".join(cmd):
            return "\n".join(f"{a.name} {a.stat().st_size}"
                             for a in (image, manifest))
        return "https://github.invalid/releases/tag/v1"
    monkeypatch.setattr(publish_mod, "_run", fake_run)
    monkeypatch.setattr(publish_mod, "prune_assets", lambda *a: None)
    publish(make_config(tmp_path), "v4.0.35.501-2026.10", "notes",
            [image, manifest], "277d6b8",
            release=Release("found", assets=("old.zip",)))
    uploads = [cmd for cmd in calls if cmd[:3] == ["gh", "release", "upload"]]
    assert sum(str(manifest) in cmd for cmd in uploads) == 2


def test_a_manifest_upload_that_keeps_failing_fails_the_run(tmp_path,
                                                            monkeypatch):
    image = tmp_path / "tuxbox-image-hd51-1_multi.zip"
    image.write_bytes(b"image")
    manifest = tmp_path / "manifest-hd51.json"
    manifest.write_text("{}")
    calls: list = []

    def fake_run(cmd, cfg):
        calls.append(cmd)
        if cmd[:3] == ["gh", "release", "upload"] and str(manifest) in cmd:
            raise RuntimeError("gh release upload failed: 502")
        if "view" in cmd and "assets" in " ".join(cmd):
            return f"{image.name} {image.stat().st_size}"
        return "https://github.invalid/releases/tag/v1"
    monkeypatch.setattr(publish_mod, "_run", fake_run)
    pruned: list = []
    monkeypatch.setattr(publish_mod, "prune_assets",
                        lambda *a: pruned.append(a))
    with pytest.raises(RuntimeError):
        publish(make_config(tmp_path), "v4.0.35.501-2026.10", "notes",
                [image, manifest], "277d6b8",
                release=Release("found", assets=("old.zip",)))
    uploads = [cmd for cmd in calls if cmd[:3] == ["gh", "release", "upload"]]
    assert sum(str(manifest) in cmd for cmd in uploads) == 3
    assert pruned == [] and not any("--draft=false" in cmd for cmd in calls)
