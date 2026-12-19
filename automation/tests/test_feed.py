import io
import tarfile
import zipfile
from pathlib import Path

import pytest

from tuxbox_release.config import Config, Machine
from feedhelpers import make_ipk
from tuxbox_release.feed import (collect_feed, drop_unsafe_leftovers,
                                 feed_config_problem,
                                 generation_url, image_feed_url,
                                 local_service_key, verify_feed_secret,
                                 verify_feed_update, verify_image_feed,
                                 verify_image_update)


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


# --- the online flash of a released image ----------------------------------

UPDATE_URL = "https://github.com/tuxbox-neutrino/images/releases/latest/download"
UPDATE_LINES = (f"image_update_url={UPDATE_URL}\n"
                "image_manifest_file=manifest-hd51.json\n")
SECRET = b"s3cr3t-local-image-server-key"


def _rootfs_zip(path: Path, files: dict[str, bytes]) -> Path:
    rootfs = io.BytesIO()
    with tarfile.open(fileobj=rootfs, mode="w:bz2") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(f"./{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("box/rootfs.tar.bz2", rootfs.getvalue())
    return path


def _update_image(tmp_path: Path, version: str = "", conf: str = "",
                  neutrino: bytes = b"ELF neutrino") -> Path:
    files = {"etc/image-version": ("machine=hd51\n" + (version or UPDATE_LINES)).encode(),
             "etc/tuxbox/image-update.conf": ("# package file\n" + (conf or UPDATE_LINES)).encode(),
             "usr/bin/neutrino": neutrino}
    return _rootfs_zip(tmp_path / "image_multi.zip", files)


def test_an_image_that_asks_the_release_page_passes(tmp_path):
    image = _update_image(tmp_path)
    verify_image_update(image, UPDATE_URL, "manifest-hd51.json", SECRET)


def test_quoted_values_and_a_placeholder_key_pass(tmp_path):
    lines = (f'image_update_url = "{UPDATE_URL}"\n'
             'image_manifest_file=manifest-hd51.json # comment\n'
             "image_service_key=XXXXXXXXXXXXXXXX\n")
    image = _update_image(tmp_path, version=lines, conf=lines)
    verify_image_update(image, UPDATE_URL, "manifest-hd51.json", SECRET)


@pytest.mark.parametrize("where", ["version", "conf"])
def test_an_image_asking_a_local_server_is_refused(tmp_path, where):
    local = ("image_update_url=http://172.17.0.3:33334/feed/release/hd51\n"
             "image_manifest_file=manifest.json\n")
    image = _update_image(tmp_path, **{where: local})
    with pytest.raises(RuntimeError, match="Update-Adresse"):
        verify_image_update(image, UPDATE_URL, "manifest-hd51.json", SECRET)


def test_an_image_asking_another_manifest_is_refused(tmp_path):
    lines = f"image_update_url={UPDATE_URL}\nimage_manifest_file=manifest.json\n"
    image = _update_image(tmp_path, conf=lines)
    with pytest.raises(RuntimeError, match="Manifest"):
        verify_image_update(image, UPDATE_URL, "manifest-hd51.json", SECRET)


def test_an_image_carrying_a_service_key_is_refused(tmp_path):
    image = _update_image(tmp_path, version=UPDATE_LINES +
                          "image_service_key=0123456789abcdef\n")
    with pytest.raises(RuntimeError, match="Service-Key"):
        verify_image_update(image, UPDATE_URL, "manifest-hd51.json", None)


def test_a_missing_update_file_is_refused(tmp_path):
    image = _rootfs_zip(tmp_path / "image_multi.zip",
                        {"etc/image-version": UPDATE_LINES.encode()})
    with pytest.raises(RuntimeError, match="image-update.conf fehlt"):
        verify_image_update(image, UPDATE_URL, "manifest-hd51.json", None)


def test_the_local_key_anywhere_in_the_image_is_refused_without_quoting_it(
        tmp_path):
    image = _update_image(tmp_path, neutrino=b"\0" * (3 << 20) + SECRET + b"\0")
    with pytest.raises(RuntimeError, match="usr/bin/neutrino") as raised:
        verify_image_update(image, UPDATE_URL, "manifest-hd51.json", SECRET)
    assert SECRET.decode() not in str(raised.value)


def test_without_a_local_key_the_files_are_not_searched(tmp_path):
    image = _update_image(tmp_path, neutrino=SECRET)
    verify_image_update(image, UPDATE_URL, "manifest-hd51.json", None)


def test_the_local_key_is_read_from_the_checkout(tmp_path):
    cfg = make_config(tmp_path)
    assert local_service_key(cfg) is None
    key = cfg.checkout / "image-server" / "service-key"
    key.parent.mkdir(parents=True)
    key.write_text("XXXXXXXXXXXXXXXX\n")
    assert local_service_key(cfg) is None
    key.write_text(SECRET.decode() + "\n")
    assert local_service_key(cfg) == SECRET


def test_a_keyed_package_holding_the_local_key_is_refused(tmp_path):
    feed = tmp_path / "feed"
    make_ipk(feed / "cortexa15hf-neon-vfpv4", "neutrino", "1:2026.12.700-r1",
             "cortexa15hf-neon-vfpv4", files={"./usr/bin/neutrino": b"x" + SECRET})
    with pytest.raises(RuntimeError, match="neutrino_2026.12.700") as raised:
        verify_feed_secret(feed, SECRET)
    assert SECRET.decode() not in str(raised.value)


def test_other_packages_and_a_missing_key_are_not_searched(tmp_path):
    feed = tmp_path / "feed"
    make_ipk(feed / "all", "other", "1.0", "all",
             files={"./etc/other": SECRET})
    make_ipk(feed / "hd51", "tuxbox-feed-config", "1.0-r6", "hd51",
             files={"./etc/tuxbox/image-update.conf": UPDATE_LINES.encode()})
    verify_feed_secret(feed, SECRET)
    make_ipk(feed / "hd51", "neutrino", "1.0", "hd51",
             files={"./usr/bin/neutrino": SECRET})
    verify_feed_secret(feed, None)


def test_an_unreadable_local_key_stops_instead_of_skipping_the_search(tmp_path):
    cfg = make_config(tmp_path)
    key = cfg.checkout / "image-server" / "service-key"
    key.parent.mkdir(parents=True)
    key.write_bytes(b"\xffnot ascii")
    with pytest.raises(RuntimeError, match="nicht lesbar"):
        local_service_key(cfg)
    key.unlink()
    key.mkdir()
    with pytest.raises(RuntimeError, match="nicht lesbar"):
        local_service_key(cfg)


def _feed_config(feed: Path, content: bytes | None, version: str = "1.0-r6",
                 links: dict[str, str] | None = None) -> Path:
    files = {} if content is None else {"./etc/tuxbox/image-update.conf": content}
    files["./etc/opkg/base-feeds.conf"] = b"src/gz all x\n"
    return make_ipk(feed / "hd51", "tuxbox-feed-config", version, "hd51",
                    files=files, links=links)


def test_the_feed_package_must_ask_the_release_page(tmp_path):
    feed = tmp_path / "feed"
    _feed_config(feed, UPDATE_LINES.encode())
    verify_feed_update(feed, UPDATE_URL, "manifest-hd51.json")
    with pytest.raises(RuntimeError, match="Manifest"):
        verify_feed_update(feed, UPDATE_URL, "manifest-hd60.json")


@pytest.mark.parametrize("content, word", [
    (b"image_update_url=http://172.17.0.3:33334/feed/release/hd51\n"
     b"image_manifest_file=manifest.json\n", "Update-Adresse"),
    (UPDATE_LINES.encode() + b"image_service_key=0123456789abcdef\n",
     "Service-Key"),
])
def test_a_feed_package_with_the_old_address_or_a_key_is_refused(tmp_path,
                                                                content, word):
    feed = tmp_path / "feed"
    _feed_config(feed, content)
    with pytest.raises(RuntimeError, match=word):
        verify_feed_update(feed, UPDATE_URL, "manifest-hd51.json")


@pytest.mark.parametrize("version", ["1.0-r5", "1.0-r5.12", "1.0-r0"])
def test_an_older_feed_package_without_the_update_file_is_left_alone(
        tmp_path, version):
    feed = tmp_path / "feed"
    _feed_config(feed, None, version)
    verify_feed_update(feed, UPDATE_URL, "manifest-hd51.json")


@pytest.mark.parametrize("version", ["1.0-r6", "1.0-r6.0", "1.0-r7", "1:1.0-r1"])
def test_a_current_feed_package_needs_the_update_file(tmp_path, version):
    feed = tmp_path / "feed"
    _feed_config(feed, None, version)
    with pytest.raises(RuntimeError, match="fehlt"):
        verify_feed_update(feed, UPDATE_URL, "manifest-hd51.json")


def test_a_link_in_place_of_the_update_file_is_refused(tmp_path):
    feed = tmp_path / "feed"
    _feed_config(feed, None, "1.0-r5",
                 links={"./etc/tuxbox/image-update.conf": "/tmp/elsewhere"})
    with pytest.raises(RuntimeError, match="keine Datei"):
        verify_feed_update(feed, UPDATE_URL, "manifest-hd51.json")


def test_superseded_packages_with_the_key_are_dropped(tmp_path):
    feed = tmp_path / "feed"
    secret = b"LocalKey0123456789"
    keyed = make_ipk(feed / "hd51", "neutrino", "1.0-r0", "hd51",
                     files={"./usr/bin/neutrino": b"x" + secret})
    clean = make_ipk(feed / "hd51", "neutrino", "0.9-r0", "hd51",
                     files={"./usr/bin/neutrino": b"x"})
    other = make_ipk(feed / "hd51", "zlib", "1.0-r0", "hd51",
                     files={"./usr/lib/libz.so": b"x" + secret})
    kept = [f"hd51/{p.name}" for p in (keyed, clean, other)]
    args = (UPDATE_URL, "manifest-hd51.json")
    assert drop_unsafe_leftovers(feed, kept, None, *args) == []
    assert drop_unsafe_leftovers(feed, kept, secret, *args) == [
        f"hd51/{keyed.name}"]
    assert not keyed.exists() and clean.exists() and other.exists()


def test_superseded_feed_packages_with_a_wrong_update_file_are_dropped(
        tmp_path):
    feed = tmp_path / "feed"
    stale = _feed_config(feed, b"image_update_url=http://172.17.0.3:33334/feed\n"
                               b"image_manifest_file=manifest.json\n", "1.0-r6")
    missing = _feed_config(feed, None, "1.0-r7")
    legacy = _feed_config(feed, None, "1.0-r5")
    right = _feed_config(feed, UPDATE_LINES.encode(), "1.0-r8")
    kept = [f"hd51/{p.name}" for p in (stale, missing, legacy, right)]
    dropped = drop_unsafe_leftovers(feed, kept, None, UPDATE_URL,
                                    "manifest-hd51.json")
    assert dropped == [f"hd51/{stale.name}", f"hd51/{missing.name}"]
    assert legacy.exists() and right.exists()


def test_a_directory_in_place_of_the_update_file_is_refused(tmp_path):
    feed = tmp_path / "feed"
    make_ipk(feed / "hd51", "tuxbox-feed-config", "1.0-r5", "hd51",
             files={"./etc/opkg/base-feeds.conf": b"src/gz all x\n"},
             dirs=["etc/tuxbox/image-update.conf"])
    with pytest.raises(RuntimeError, match="keine Datei"):
        verify_feed_update(feed, UPDATE_URL, "manifest-hd51.json")
