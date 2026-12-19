import json
import subprocess
import pytest
from pathlib import Path
from tuxbox_release.collect import (select_assets, write_sha256sums, IMAGE_SUFFIXES,
                                    EXTRA_SUFFIXES, _to_host_path,
                                    read_package_sections, archive_release,
                                    write_release_manifest, MachineArtifacts)
from tuxbox_release.build import cleanup_tmpdir, container_command, tmp_dir
from tuxbox_release.config import Config, Machine

MANIFEST = {
    "schema_version": 1,
    "machine": "hd51",
    "image_version": "4.0.35.501",
    "image_name": "tuxbox-image-hd51-4.0.35.501-20260922060545",
    "channel": "release",
    "git_hash": "277d6b8",
}


def make_config(tmp_path: Path) -> Config:
    return Config(
        work_root=tmp_path / "work", tmp_root=tmp_path / "ssd",
        archive_root=tmp_path / "archive", image="tuxbox-build:ci",
        machines=(Machine("hd51", "mutant51"),),
        repo="tuxbox-neutrino/build-environment", channel="release",
        mail_to="ops@example.org", token="secret",
    )


def make_deploy(tmp_path: Path) -> Path:
    deploy = tmp_path / "images" / "hd51"
    deploy.mkdir(parents=True)
    base = MANIFEST["image_name"]
    for name in (
        f"{base}_recovery_emmc.zip",
        f"{base}_multi.zip",
        f"{base}.tuxbox.tar.bz2",
        f"{base}.tuxbox.ext4",
        f"{base}.rootfs.ext4",
        f"{base}.tuxbox.manifest",
    ):
        (deploy / name).write_bytes(b"x")
    (deploy / "manifest.json").write_text(json.dumps(MANIFEST))
    return deploy


def test_selects_the_image_and_every_extra_that_exists(tmp_path):
    assets = select_assets(make_deploy(tmp_path), MANIFEST)
    assert [a.name.replace(MANIFEST["image_name"], "") for a in assets] == \
        ["_multi.zip", *EXTRA_SUFFIXES]


def test_a_box_without_a_recovery_package_is_still_published(tmp_path):
    # Not every box has a recovery package; only the image is indispensable.
    deploy = make_deploy(tmp_path)
    next(deploy.glob("*_recovery_emmc.zip")).unlink()
    assets = select_assets(deploy, MANIFEST)
    assert [a.name.replace(MANIFEST["image_name"], "") for a in assets] == ["_multi.zip"]


def test_the_bare_root_file_system_archive_is_not_published(tmp_path):
    # Without a kernel it cannot be flashed on its own, and nothing in the
    # project reads it: the flash tool wants kernel and root file system
    # together, as the images carry them.
    assets = select_assets(make_deploy(tmp_path), MANIFEST)
    assert not any(a.name.endswith(".tuxbox.tar.bz2") for a in assets)


def test_a_usb_image_stands_in_for_a_missing_multi_image(tmp_path):
    deploy = make_deploy(tmp_path)
    next(deploy.glob("*_multi.zip")).unlink()
    (deploy / f"{MANIFEST['image_name']}_usb.zip").write_bytes(b"x")
    names = [a.name for a in select_assets(deploy, MANIFEST)]
    assert names[0].endswith("_usb.zip")
    assert IMAGE_SUFFIXES == ("_multi.zip", "_usb.zip")


def test_raw_ext4_is_never_published(tmp_path):
    assets = select_assets(make_deploy(tmp_path), MANIFEST)
    assert not any(a.name.endswith(".ext4") for a in assets)


def test_missing_artefact_is_an_error(tmp_path):
    deploy = make_deploy(tmp_path)
    next(deploy.glob("*_multi.zip")).unlink()
    with pytest.raises(FileNotFoundError, match="_multi.zip"):
        select_assets(deploy, MANIFEST)


def test_assets_belong_to_the_image_in_the_manifest(tmp_path):
    deploy = make_deploy(tmp_path)
    (deploy / "tuxbox-image-hd51-4.0.35.400-20250101000000_multi.zip").write_bytes(b"old")
    assets = select_assets(deploy, MANIFEST)
    assert all(MANIFEST["image_name"] in a.name for a in assets)


def test_sha256sums_lists_every_file_by_bare_name(tmp_path):
    files = []
    for name in ("a.zip", "b.zip"):
        path = tmp_path / name
        path.write_bytes(name.encode())
        files.append(path)
    sums = write_sha256sums(files, tmp_path)
    lines = sums.read_text().strip().splitlines()
    assert len(lines) == 2
    assert all(len(line.split("  ")[0]) == 64 for line in lines)
    assert sorted(line.split("  ")[1] for line in lines) == ["a.zip", "b.zip"]


def test_container_tmpdir_path_maps_back_to_the_ssd(tmp_path):
    cfg = make_config(tmp_path)
    got = _to_host_path(cfg, Machine("hd51", "mutant51"),
                        "/work/builds/hd51/tmp/deploy/images/hd51")
    assert got == (tmp_dir(cfg, Machine("hd51", "mutant51")) /
                   "deploy/images/hd51")


def test_a_run_builds_collects_and_cleans_up_in_one_tmpdir(tmp_path,
                                                          monkeypatch):
    from tuxbox_release import collect as collect_mod
    cfg = make_config(tmp_path)
    machine = Machine("hd51", "mutant51")
    own = tmp_dir(cfg, machine)
    assert own.parent == cfg.tmp_root and own.name.startswith("tmp-hd51-")
    mount = f"{own}:/work/builds/hd51/tmp"
    assert mount in container_command(cfg, machine)
    seen = []

    def deploy_info(cmd, **kwargs):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({
            "status": "OK", "deploy_ipk": "/work/builds/hd51/tmp/deploy/ipk",
            "deploy_images": "/work/builds/hd51/tmp/deploy/images/hd51"}),
            "")
    monkeypatch.setattr(collect_mod.subprocess, "run", deploy_info)
    info = collect_mod.deploy_info(cfg, machine)
    assert mount in seen[0]
    # The feed is collected from what deploy-info names, on the host.
    assert info["deploy_ipk"] == str(own / "deploy" / "ipk")
    assert info["deploy_images"] == str(own / "deploy" / "images" / "hd51")
    (own / "deploy" / "ipk").mkdir(parents=True)
    cleanup_tmpdir(cfg, machine)
    assert not own.exists()


def test_container_work_path_maps_back_to_the_checkout(tmp_path):
    cfg = make_config(tmp_path)
    got = _to_host_path(cfg, Machine("hd51", "mutant51"), "/work/builds/hd51")
    assert got == cfg.checkout / "builds/hd51"


def test_host_path_is_left_alone(tmp_path):
    cfg = make_config(tmp_path)
    assert _to_host_path(cfg, Machine("hd51", "mutant51"), "/mnt/elsewhere") == Path("/mnt/elsewhere")


# --- the log scan has to look where the build actually logs ---------------

def test_the_log_scan_reads_the_cooker_log_on_the_ssd(tmp_path, monkeypatch):
    # TMPDIR is bind-mounted from the SSD. On the host, builds/<m>/tmp is
    # only the empty mount point, so a scan there reported "no log found"
    # for every build since the first one.
    from tuxbox_release import collect as collect_mod
    cfg = make_config(tmp_path)
    script = cfg.checkout / "scripts" / "scan-build-log.sh"
    script.parent.mkdir(parents=True)
    script.write_text("#!/bin/sh\n")
    log = (tmp_dir(cfg, Machine("hd51", "mutant51")) / "log" / "cooker" /
           "hd51" / "20261010.log")
    log.parent.mkdir(parents=True)
    log.write_text("NOTE: done\n")
    (cfg.checkout / "builds" / "hd51" / "tmp").mkdir(parents=True)

    seen = []
    monkeypatch.setattr(collect_mod.subprocess, "run",
                        lambda cmd, **kw: seen.append(cmd))
    collect_mod.scan_build_log(cfg, Machine("hd51", "mutant51"), tmp_path / "out")

    pattern = seen[0][seen[0].index("--glob") + 1]
    import glob
    assert glob.glob(pattern) == [str(log)], pattern


# --- the feed index knows each package's section --------------------------

PACKAGES_ARCH = """Package: neutrino
Version: 1:2026.10.48-r34
Section: libs
Architecture: cortexa15hf-neon-vfpv4
Filename: neutrino_2026.10.48-r34_cortexa15hf-neon-vfpv4.ipk

Package: busybox
Version: 1.35.0-r0
Section: base utils
Architecture: cortexa15hf-neon-vfpv4
"""

PACKAGES_ALL = """Package: tuxbox-feed-config
Version: 1.0-r4
Architecture: all
Section: base
"""


def test_sections_are_read_from_every_feed_index(tmp_path):
    for arch, text in (("cortexa15hf-neon-vfpv4", PACKAGES_ARCH), ("all", PACKAGES_ALL)):
        (tmp_path / arch).mkdir()
        (tmp_path / arch / "Packages").write_text(text)
    assert read_package_sections(tmp_path) == {
        "neutrino": "libs", "busybox": "base utils", "tuxbox-feed-config": "base"}


def test_no_feed_means_no_sections(tmp_path):
    assert read_package_sections(tmp_path / "nope") == {}


def test_the_archive_keeps_only_the_files_it_is_given(tmp_path):
    cfg = make_config(tmp_path)
    artefacts = tmp_path / "artefacts"
    artefacts.mkdir()
    for name in ("image-hd51.zip", "packages-hd51.txt", "image-hd60.zip",
                 "packages-hd60.txt", "SHA256SUMS"):
        (artefacts / name).write_text(name)
    stale = cfg.archive_root / "20261101T060000Z"
    stale.mkdir(parents=True)
    (stale / "leftover.txt").write_text("old")

    target = archive_release(cfg, "20261101T060000Z",
                             [artefacts / "image-hd60.zip",
                              artefacts / "packages-hd60.txt",
                              artefacts / "SHA256SUMS"])
    assert target == stale
    assert sorted(p.name for p in target.iterdir()) == [
        "SHA256SUMS", "image-hd60.zip", "packages-hd60.txt"]
    assert (target / "SHA256SUMS").read_text() == "SHA256SUMS"
    assert sorted(p.name for p in cfg.archive_root.iterdir()) == [
        "20261101T060000Z"]


def _interrupted_copy(monkeypatch, after: int) -> None:
    from tuxbox_release import collect as collect_mod
    real = collect_mod.shutil.copy2
    copied = []

    def flaky(src, dst, *args, **kwargs):
        if len(copied) == after:
            raise OSError(28, "No space left on device")
        copied.append(src)
        return real(src, dst, *args, **kwargs)
    monkeypatch.setattr(collect_mod.shutil, "copy2", flaky)


def _artefacts(tmp_path: Path) -> list[Path]:
    artefacts = tmp_path / "artefacts"
    artefacts.mkdir()
    for name in ("image-hd51.zip", "packages-hd51.txt", "SHA256SUMS"):
        (artefacts / name).write_text(name)
    return sorted(artefacts.iterdir())


def test_an_interrupted_archive_copy_leaves_nothing_under_the_final_name(
        tmp_path, monkeypatch):
    # A partial directory would be read as the archived run next month.
    cfg = make_config(tmp_path)
    _interrupted_copy(monkeypatch, after=1)
    with pytest.raises(OSError):
        archive_release(cfg, "20261101T060000Z", _artefacts(tmp_path))
    assert list(cfg.archive_root.iterdir()) == []


def test_an_archive_is_replaced_only_by_a_complete_one(tmp_path,
                                                       monkeypatch):
    cfg = make_config(tmp_path)
    earlier = cfg.archive_root / "20261101T060000Z"
    earlier.mkdir(parents=True)
    (earlier / "packages-hd51.txt").write_text("earlier")
    _interrupted_copy(monkeypatch, after=2)
    with pytest.raises(OSError):
        archive_release(cfg, "20261101T060000Z", _artefacts(tmp_path))
    assert sorted(p.name for p in cfg.archive_root.iterdir()) == [
        "20261101T060000Z"]
    assert (earlier / "packages-hd51.txt").read_text() == "earlier"


def test_a_failed_swap_puts_the_earlier_archive_back(tmp_path, monkeypatch):
    from tuxbox_release import collect as collect_mod
    cfg = make_config(tmp_path)
    earlier = cfg.archive_root / "20261101T060000Z"
    earlier.mkdir(parents=True)
    (earlier / "packages-hd51.txt").write_text("earlier")
    real = collect_mod.os.rename

    def rename(src, dst):
        if Path(dst) == earlier and Path(src).name.startswith(
                ".20261101T060000Z.") and "old" not in Path(src).name:
            raise OSError(5, "Input/output error")
        return real(src, dst)
    monkeypatch.setattr(collect_mod.os, "rename", rename)
    with pytest.raises(OSError):
        archive_release(cfg, "20261101T060000Z", _artefacts(tmp_path))
    assert (earlier / "packages-hd51.txt").read_text() == "earlier"
    assert sorted(p.name for p in cfg.archive_root.iterdir()
                  if not p.name.startswith(".")) == ["20261101T060000Z"]


# --- the manifest the boxes' online flash reads -----------------------------

def test_the_release_manifest_lists_the_released_files(tmp_path):
    import hashlib
    image = tmp_path / "tuxbox-image-hd51_multi.zip"
    image.write_bytes(b"image bytes")
    recovery = tmp_path / "tuxbox-image-hd51_recovery_emmc.zip"
    recovery.write_bytes(b"recovery")
    build = {**MANIFEST, "files": [{"name": "stale.zip", "size": 1,
                                    "sha256": "0" * 64}]}
    result = MachineArtifacts(machine="hd51", image_version="4.0.35.501",
                              assets=[image, recovery], manifest=build)
    dest = tmp_path / "out"
    dest.mkdir()
    path = write_release_manifest(result, dest)
    assert path == dest / "manifest-hd51.json"
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["files"] == [
        {"name": image.name, "size": 11,
         "sha256": hashlib.sha256(b"image bytes").hexdigest(),
         "md5": hashlib.md5(b"image bytes").hexdigest()},
        {"name": recovery.name, "size": 8,
         "sha256": hashlib.sha256(b"recovery").hexdigest(),
         "md5": hashlib.md5(b"recovery").hexdigest()}]
    assert {k: v for k, v in written.items() if k != "files"} == MANIFEST
    assert build["files"][0]["name"] == "stale.zip", "the build manifest changed"


def test_a_manifest_of_another_machine_is_refused(tmp_path):
    image = tmp_path / "tuxbox-image-hd60_multi.zip"
    image.write_bytes(b"image")
    result = MachineArtifacts(machine="hd60", image_version="4.0.35.501",
                              assets=[image], manifest=MANIFEST)
    with pytest.raises(RuntimeError, match="hd51"):
        write_release_manifest(result, tmp_path)
