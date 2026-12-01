import io
import tarfile
import zipfile
from pathlib import Path

import pytest

from tuxbox_release.config import Config, Machine
from tuxbox_release.feed import (collect_feed, feed_config_problem,
                                 generation_url, image_feed_url,
                                 verify_image_feed)


def make_config(tmp_path: Path, **extra) -> Config:
    return Config(
        work_root=tmp_path / "work", tmp_root=tmp_path / "ssd",
        archive_root=tmp_path / "archive", image="tuxbox-build:ci",
        machines=(Machine("hd51", "mutant51"),),
        repo="tuxbox-neutrino/build-environment", channel="release",
        mail_to="ops@example.org", token="secret",
        feed_base_url="https://feed.example.org/ipk/", feed_dest="feed-host:",
        feed_line="4.0", pr_authority="a1", **extra)


def test_the_image_points_at_its_line_and_box(tmp_path):
    cfg = make_config(tmp_path)
    assert image_feed_url(cfg, "hd51") == "https://feed.example.org/ipk/4.0/hd51"
    assert generation_url(cfg, "hd51", "20270102T030000Z") == \
        "https://feed.example.org/ipk/4.0/.gen/hd51/20270102T030000Z"


@pytest.mark.parametrize("change, word", [
    ({"feed_base_url": "http://feed.example.org/ipk"}, "HTTPS"),
    ({"feed_line": ""}, "TUXBOX_FEED_LINE"),
    ({"feed_line": "2026.12"}, "TUXBOX_FEED_LINE"),
    ({"feed_line": "../x"}, "TUXBOX_FEED_LINE"),
    ({"pr_authority": ""}, "TUXBOX_PR_AUTHORITY"),
    ({"pr_authority": "a/b"}, "TUXBOX_PR_AUTHORITY"),
])
def test_a_real_run_needs_https_a_line_and_a_pr_authority(tmp_path, change, word):
    cfg = Config(**{**make_config(tmp_path).__dict__, **change})
    assert word in feed_config_problem(cfg)


def test_real_release_feed_config_rejects_missing_or_private_addresses(tmp_path):
    cfg = make_config(tmp_path)
    assert feed_config_problem(cfg) is None
    assert feed_config_problem(Config(**{**cfg.__dict__, "feed_dest": ""}))
    assert feed_config_problem(Config(**{**cfg.__dict__,
                                         "feed_base_url": "https://192.0.2.1:33333/ipk"}))
    assert feed_config_problem(Config(**{**cfg.__dict__,
                                         "feed_base_url": "https://feed-host/ipk"}))
    assert feed_config_problem(Config(**{**cfg.__dict__,
                                         "feed_base_url": "https://feed.example.org:bad/ipk"}))


@pytest.mark.parametrize("dest", ["feed-host:", "user@feed-host:",
                                  "feed-host:/srv/feed/", "/srv/feed/"])
def test_a_destination_with_an_empty_or_absolute_path_is_accepted(tmp_path,
                                                                  dest):
    cfg = Config(**{**make_config(tmp_path).__dict__, "feed_dest": dest})
    assert feed_config_problem(cfg) is None


@pytest.mark.parametrize("dest", ["feed-host:feed/", "feed/", "feed-host::m/",
                                  "user@feed-host:srv/feed/"])
def test_a_destination_with_a_relative_path_is_refused(tmp_path, dest):
    # --link-dest is anchored at the root of the destination; a relative
    # path part has no root it could be anchored at.
    cfg = Config(**{**make_config(tmp_path).__dict__, "feed_dest": dest})
    assert feed_config_problem(cfg) == (
        "TUXBOX_FEED_DEST: der Pfad muss leer oder absolut sein")


@pytest.mark.parametrize("dest", ["feed-host:/srv/feed", "/srv/feed"])
def test_a_destination_must_end_in_a_colon_or_a_slash(tmp_path, dest):
    cfg = Config(**{**make_config(tmp_path).__dict__, "feed_dest": dest})
    assert feed_config_problem(cfg) == (
        'TUXBOX_FEED_DEST muss auf ":" oder "/" enden')


def test_an_rsync_daemon_url_is_no_destination(tmp_path):
    cfg = Config(**{**make_config(tmp_path).__dict__,
                    "feed_dest": "rsync://feed-host/feed/"})
    assert "TUXBOX_FEED_DEST" in feed_config_problem(cfg)


def _flash_zip(path: Path, sources: str) -> Path:
    rootfs = io.BytesIO()
    with tarfile.open(fileobj=rootfs, mode="w:bz2") as tar:
        data = sources.encode()
        info = tarfile.TarInfo("./etc/opkg/base-feeds.conf")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("box/rootfs.tar.bz2", rootfs.getvalue())
    return path


def test_flash_archive_must_contain_the_exact_published_sources(tmp_path):
    expected = "https://feed.example.org/ipk/4.0/hd51"
    image = _flash_zip(tmp_path / "image_multi.zip",
                       f"src/gz all {expected}/all\n"
                       f"src/gz hd51 {expected}/hd51\n")
    verify_image_feed(image, expected, {"all", "hd51"})
    with pytest.raises(RuntimeError, match="stimmen nicht"):
        verify_image_feed(image, "https://feed.example.org/ipk/4.1/hd51",
                          {"all", "hd51"})
    with pytest.raises(RuntimeError, match="stimmen nicht"):
        verify_image_feed(image, expected, {"all", "hd51", "cortex"})


def _deploy_ipk(tmp_path: Path) -> Path:
    deploy = tmp_path / "deploy" / "ipk"
    for arch in ("all", "cortexa15hf-neon-vfpv4", "hd51"):
        (deploy / arch).mkdir(parents=True)
        (deploy / arch / f"pkg-{arch}_1.0_{arch}.ipk").write_bytes(b"ipk")
        (deploy / arch / "Packages").write_text("Package: x\n")
        (deploy / arch / "Packages.gz").write_bytes(b"gz")
        (deploy / arch / "Packages.stamps").write_text("stamp")
    (deploy / "Packages").write_text("")
    return deploy


def test_the_feed_is_copied_with_packages_and_indexes_only(tmp_path):
    dest = collect_feed(_deploy_ipk(tmp_path), tmp_path / "staging" / "hd51")
    names = sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file())
    assert names == [
        "all/Packages", "all/Packages.gz", "all/pkg-all_1.0_all.ipk",
        "cortexa15hf-neon-vfpv4/Packages", "cortexa15hf-neon-vfpv4/Packages.gz",
        "cortexa15hf-neon-vfpv4/pkg-cortexa15hf-neon-vfpv4_1.0_cortexa15hf-neon-vfpv4.ipk",
        "hd51/Packages", "hd51/Packages.gz", "hd51/pkg-hd51_1.0_hd51.ipk"]


def test_no_feed_means_nothing_to_copy(tmp_path):
    assert collect_feed(tmp_path / "nope", tmp_path / "staging" / "hd51") is None
