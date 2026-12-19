import dataclasses
import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from tuxbox_release.build import (container_command, container_name,
                                  cleanup_tmpdir, build_machine,
                                  clean_recipes, mirror_is_usable,
                                  mounted_types, mounted_type,
                                  keep_mirrored_objects, remove_container,
                                  tmp_dir)
from tuxbox_release.config import Config, Machine


def make_config() -> Config:
    return Config(
        work_root=Path("/mnt/C/tuxbox-build"),
        tmp_root=Path("/mnt/build"),
        archive_root=Path("/mnt/archiv/releases"),
        image="tuxbox-build:ci",
        machines=(Machine("hd51", "mutant51"),),
        repo="tuxbox-neutrino/build-environment",
        channel="release",
        mail_to="ops@example.org",
        token="secret",
        mirrors=("/mnt/sstate-mirror", "/mnt/downloads-mirror"),
    )


def test_command_is_a_throwaway_container():
    cmd = container_command(make_config(), Machine("hd51", "mutant51"))
    assert cmd[:3] == ["docker", "run", "--rm"]


def test_machine_tmpdir_is_mounted_from_the_ssd():
    cfg = make_config()
    cmd = container_command(cfg, Machine("hd51", "mutant51"))
    own = tmp_dir(cfg, Machine("hd51", "mutant51"))
    assert own.parent == Path("/mnt/build")
    assert cmd[cmd.index(f"{own}:/work/builds/hd51/tmp") - 1] == "-v"


def test_caches_are_shared_across_machines():
    joined = " ".join(container_command(make_config(), Machine("hd60", "ax60")))
    assert "/mnt/C/tuxbox-build/sstate-cache:/work/sstate-cache" in joined
    assert "/mnt/C/tuxbox-build/downloads:/work/downloads" in joined


def test_build_call_carries_machine_and_machinebuild():
    cmd = container_command(make_config(), Machine("h7", "zgemmah7"))
    inner = cmd[-1]
    assert "--machine h7" in inner
    assert "--machinebuild zgemmah7" in inner
    assert "--distro-type release" in inner


def test_no_token_is_passed_into_the_container():
    assert "secret" not in " ".join(
        container_command(make_config(), Machine("hd51", "mutant51")))


def test_mirrors_are_mounted_at_the_same_path_as_outside(monkeypatch):
    # local.conf.user.inc names them by absolute path; a different path
    # inside the container would turn every mirror hit into a silent miss.
    monkeypatch.setattr("tuxbox_release.build.mirror_is_usable",
                        lambda path: True)
    joined = " ".join(container_command(make_config(), Machine("hd51", "mutant51")))
    assert "/mnt/sstate-mirror:/mnt/sstate-mirror:ro" in joined
    assert "/mnt/downloads-mirror:/mnt/downloads-mirror:ro" in joined


def test_absent_mirrors_are_simply_left_out(monkeypatch):
    # h7 died on 2026-09-23 with "error mounting /mnt/downloads-mirror ... no
    # such device", because the mirror host was off and its automount
    # trigger was all that was left. A missing mirror must cost cache hits,
    # not the build.
    monkeypatch.setattr("tuxbox_release.build.mirror_is_usable",
                        lambda path: False)
    joined = " ".join(container_command(make_config(), Machine("hd51", "mutant51")))
    assert "sstate-mirror" not in joined


def test_cleanup_removes_only_this_machines_tmpdir(tmp_path):
    cfg = make_config()
    object.__setattr__(cfg, "tmp_root", tmp_path)
    hd51, hd60 = Machine("hd51", "mutant51"), Machine("hd60", "ax60")
    (tmp_dir(cfg, hd51) / "work").mkdir(parents=True)
    (tmp_dir(cfg, hd60) / "work").mkdir(parents=True)
    cleanup_tmpdir(cfg, hd51)
    assert not tmp_dir(cfg, hd51).exists()
    assert tmp_dir(cfg, hd60).exists()


def test_two_work_roots_on_one_ssd_get_a_tmpdir_each():
    # With their own container names two installations build at the same
    # time; one directory would mix their builds, and the first to finish
    # would delete the other's live TMPDIR.
    cfg = make_config()
    other = dataclasses.replace(cfg, work_root=Path("/srv/rehearsal"))
    machine = Machine("hd51", "mutant51")
    assert tmp_dir(cfg, machine) == Path(
        f"/mnt/build/tmp-hd51-{_root_id(Path('/mnt/C/tuxbox-build'))}")
    assert tmp_dir(other, machine) == Path(
        f"/mnt/build/tmp-hd51-{_root_id(Path('/srv/rehearsal'))}")
    assert tmp_dir(cfg, machine) != tmp_dir(other, machine)
    assert tmp_dir(cfg, machine) == tmp_dir(cfg, machine)


def test_cleanup_of_one_work_root_leaves_the_other_s_tmpdir(tmp_path):
    cfg = _local_config(tmp_path)
    other = dataclasses.replace(cfg, work_root=tmp_path / "rehearsal")
    machine = Machine("hd51", "mutant51")
    for config in (cfg, other):
        (tmp_dir(config, machine) / "work").mkdir(parents=True)
    assert tmp_dir(cfg, machine).parent == tmp_dir(other, machine).parent
    cleanup_tmpdir(cfg, machine)
    assert not tmp_dir(cfg, machine).exists()
    assert (tmp_dir(other, machine) / "work").is_dir()


def test_cleanup_is_harmless_when_nothing_is_there(tmp_path):
    cfg = make_config()
    object.__setattr__(cfg, "tmp_root", tmp_path)
    cleanup_tmpdir(cfg, Machine("hd51", "mutant51"))



def _local_config(tmp_path: Path) -> Config:
    """Same shape as make_config, but rooted in tmp_path so it may be written."""
    return Config(
        work_root=tmp_path / "work", tmp_root=tmp_path / "ssd",
        archive_root=tmp_path / "archive", image="tuxbox-build:ci",
        machines=(Machine("hd51", "mutant51"),),
        repo="tuxbox-neutrino/build-environment", channel="release",
        mail_to="ops@example.org", token="secret",
    )


def test_the_mount_parent_exists_before_the_container_starts(tmp_path, monkeypatch):
    # Docker creates a missing bind-mount target itself, and the daemon runs
    # as root - so builds/<machine> ends up root-owned and cli.py cannot
    # create builds/<machine>/conf inside it. That is how hd60 and h7 died on
    # 2026-09-23 with EACCES, while hd51 went through: its directory already
    # existed from an earlier build.
    cfg = _local_config(tmp_path)
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["exists"] = (cfg.checkout / "builds" / "hd60").is_dir()
        seen["tmpdir"] = tmp_dir(cfg, Machine("hd60", "ax60")).is_dir()
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr("tuxbox_release.build.subprocess.run", fake_run)
    build_machine(cfg, Machine("hd60", "ax60"), tmp_path / "runs" / "hd60.log")

    assert seen["exists"], \
        "builds/hd60 did not exist, so docker would create it as root"
    assert seen["tmpdir"], "the TMPDIR mount source did not exist"



def test_a_directory_that_is_not_mounted_is_not_usable(tmp_path):
    # The mirrors arrive over NFS with x-systemd.automount, so the directory
    # exists even while nothing is mounted on it. Path.is_dir() cannot tell
    # the difference; os.path.ismount can.
    plain = tmp_path / "looks-like-a-mirror"
    plain.mkdir()
    assert mirror_is_usable(plain) is False


def test_a_missing_directory_is_not_usable(tmp_path):
    assert mirror_is_usable(tmp_path / "gone") is False


PROC_MOUNTS = """\
/dev/sda1 /mnt/C ext4 rw,noatime 0 0
systemd-1 /mnt/downloads-mirror autofs rw,relatime,fd=54 0 0
mirror-host:/srv/export/sstate-cache /mnt/sstate-mirror nfs4 ro,relatime 0 0
"""


def test_an_idle_automount_trigger_does_not_count_as_mounted():
    # While the server is down, /proc/mounts still lists the trigger - with
    # fstype autofs. Docker cannot bind-mount that: "no such device".
    assert mounted_types(PROC_MOUNTS).get("/mnt/downloads-mirror") == "autofs"


def test_a_real_nfs_mount_is_reported_with_its_type():
    assert mounted_types(PROC_MOUNTS).get("/mnt/sstate-mirror") == "nfs4"


def test_an_unlisted_path_is_absent():
    assert mounted_types(PROC_MOUNTS).get("/mnt/nowhere") is None


# What /proc/mounts really looks like once the automount has fired: the
# trigger stays listed and the actual mount is stacked on top of it.
PROC_MOUNTS_MOUNTED = """\
systemd-1 /mnt/sstate-mirror autofs rw,relatime,fd=57,timeout=600 0 0
mirror-host:/srv/export/sstate-cache /mnt/sstate-mirror nfs4 ro,relatime,vers=4.2 0 0
"""


def test_a_mount_stacked_on_its_trigger_counts_as_mounted():
    # Both lines name the same mount point. The later one is the one that
    # is actually visible, so it has to win - otherwise a perfectly good
    # mirror would be dropped as "still just a trigger".
    assert mounted_types(PROC_MOUNTS_MOUNTED).get("/mnt/sstate-mirror") == "nfs4"


def test_the_container_gets_a_predictable_name():
    # Without a name docker invents one, and an abandoned container can
    # only be found by guessing. The name is what makes cleanup possible.
    cfg = make_config()
    cmd = container_command(cfg, Machine("hd51", "mutant51"))
    assert cmd[cmd.index("--name") + 1] == container_name(
        cfg, Machine("hd51", "mutant51"))


def _root_id(path: Path) -> str:
    return hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()[:8]


def test_the_container_name_carries_the_work_root():
    # Two installations on one host each remove their machines' leftover
    # containers before a run; one name per work root keeps them apart.
    cfg = make_config()
    other = dataclasses.replace(cfg, work_root=Path("/srv/rehearsal"))
    machine = Machine("hd51", "mutant51")
    assert container_name(cfg, machine) == (
        f"tuxbox-build-hd51-{_root_id(Path('/mnt/C/tuxbox-build'))}")
    assert container_name(other, machine) == (
        f"tuxbox-build-hd51-{_root_id(Path('/srv/rehearsal'))}")
    assert container_name(cfg, machine) != container_name(other, machine)


def test_the_same_work_root_gives_the_same_name_every_time(tmp_path):
    (tmp_path / "work").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "work")
    cfg = _local_config(tmp_path)
    machine = Machine("hd51", "mutant51")
    first = container_name(cfg, machine)
    assert container_name(cfg, machine) == first
    assert container_name(dataclasses.replace(cfg, tmp_root=tmp_path / "x"),
                          machine) == first
    # The resolved path counts, not its spelling.
    assert container_name(dataclasses.replace(
        cfg, work_root=tmp_path / "link"), machine) == first
    assert container_name(cfg, Machine("hd60", "ax60")) != first


def test_an_aborted_build_takes_its_container_with_it(tmp_path, monkeypatch):
    # The container belongs to the docker daemon, not to us: when the run
    # was stopped on 2026-09-24 the runner exited and the Yocto build kept
    # going, unattended. Stopping a run has to stop the build.
    cfg = _local_config(tmp_path)
    calls: list = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:2] == ["docker", "run"]:
            raise RuntimeError("SIGTERM erhalten, Lauf abgebrochen")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr("tuxbox_release.build.subprocess.run", fake_run)
    try:
        build_machine(cfg, Machine("hd51", "mutant51"), tmp_path / "hd51.log")
    except RuntimeError:
        pass

    removed = [c for c in calls if c[:3] == ["docker", "rm", "-f"]]
    name = container_name(cfg, Machine("hd51", "mutant51"))
    assert any(name in c for c in removed), \
        f"the container was left running: {calls}"


def _docker(monkeypatch, left: str, ps_rc: int = 0) -> list:
    """docker as remove_container sees it; left is what ps still lists."""
    calls: list = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        out = left if cmd[:2] == ["docker", "ps"] else ""
        rc = ps_rc if cmd[:2] == ["docker", "ps"] else 0
        return subprocess.CompletedProcess(cmd, rc, out, "")
    monkeypatch.setattr("tuxbox_release.build.subprocess.run", fake_run)
    return calls


def test_a_container_that_is_gone_after_removal_counts_as_removed(
        monkeypatch):
    calls = _docker(monkeypatch, left="")
    cfg = make_config()
    assert remove_container(cfg, Machine("hd51", "mutant51")) is True
    name = container_name(cfg, Machine("hd51", "mutant51"))
    assert calls == [["docker", "rm", "-f", name],
                     ["docker", "ps", "-aq", "--filter", f"name=^/{name}$"]]


@pytest.mark.parametrize("left, ps_rc", [("3f2a1b\n", 0), ("", 1)])
def test_a_container_still_there_or_unknown_is_not_removed(monkeypatch, left,
                                                           ps_rc):
    _docker(monkeypatch, left=left, ps_rc=ps_rc)
    assert remove_container(make_config(),
                            Machine("hd51", "mutant51")) is False


def test_a_missing_docker_cannot_say_and_is_not_removed(monkeypatch):
    def no_docker(cmd, **kwargs):
        raise FileNotFoundError(2, "No such file or directory", "docker")
    monkeypatch.setattr("tuxbox_release.build.subprocess.run", no_docker)
    assert remove_container(make_config(),
                            Machine("hd51", "mutant51")) is False


def test_a_build_starts_its_container_without_removing_first(tmp_path,
                                                            monkeypatch):
    # The runner removes a leftover before the machine's space check.
    calls = _docker(monkeypatch, left="")
    build_machine(_local_config(tmp_path), Machine("hd51", "mutant51"),
                  tmp_path / "hd51.log")
    assert [cmd[:2] for cmd in calls] == [["docker", "run"]]


def test_an_idle_trigger_is_woken_before_giving_up(tmp_path, monkeypatch):
    # After a reboot the automount is always just a trigger until someone
    # touches it. Refusing the mirror at that point would drop it for the
    # whole run - hours of rebuilding instead of minutes - even though the
    # server is up.
    touched = []
    seen = iter(["autofs", "nfs4"])   # trigger first, mounted after the poke

    monkeypatch.setattr("tuxbox_release.build.mounted_type",
                        lambda path: next(seen))
    monkeypatch.setattr("tuxbox_release.build.subprocess.run",
                        lambda *a, **k: touched.append(a))

    assert mirror_is_usable(Path("/mnt/mirror")) is True
    assert touched, "the trigger was never poked"


def test_a_dead_trigger_is_given_up_on(tmp_path, monkeypatch):
    monkeypatch.setattr("tuxbox_release.build.mounted_type",
                        lambda path: "autofs")
    monkeypatch.setattr("tuxbox_release.build.subprocess.run",
                        lambda *a, **k: None)
    assert mirror_is_usable(Path("/mnt/mirror")) is False


def test_a_mounted_mirror_is_not_poked(tmp_path, monkeypatch):
    # No point waking what is already awake, and no reason to pay the
    # syscall on every machine of a run.
    touched = []
    monkeypatch.setattr("tuxbox_release.build.mounted_type",
                        lambda path: "nfs4")
    monkeypatch.setattr("tuxbox_release.build.subprocess.run",
                        lambda *a, **k: touched.append(a))
    assert mirror_is_usable(Path("/mnt/mirror")) is True
    assert touched == [], "an already mounted mirror was poked anyway"


def test_the_poke_cannot_hang_forever(monkeypatch):
    # A dead NFS server is exactly the case this must survive: the stat on
    # its trigger blocks for as long as the mount attempt runs, which was
    # minutes rather than the configured ten seconds.
    calls = []
    monkeypatch.setattr("tuxbox_release.build.mounted_type",
                        lambda path: "autofs")
    monkeypatch.setattr("tuxbox_release.build.subprocess.run",
                        lambda *a, **k: calls.append((a, k)))
    mirror_is_usable(Path("/mnt/mirror"))
    args, kwargs = calls[0]
    assert "timeout" in args[0][0] or kwargs.get("timeout"), \
        f"the poke has no deadline: {calls[0]}"


# --- the local cache must not depend on the mirror host --------------------
# Bitbake links objects it takes from a file:// mirror instead of copying
# them. On 2026-10-22 half of the build host's sstate cache (7620 entries)
# pointed into the mirror; with the mirror host off those were gone.

def _cache_config(tmp_path: Path) -> Config:
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    return Config(
        work_root=tmp_path / "work", tmp_root=tmp_path / "ssd",
        archive_root=tmp_path / "archive", image="tuxbox-build:ci",
        machines=(Machine("hd51", "mutant51"),),
        repo="tuxbox-neutrino/build-environment", channel="release",
        mail_to="ops@example.org", token="secret", mirrors=(str(mirror),))


def test_objects_linked_from_the_mirror_become_local_copies(tmp_path):
    cfg = _cache_config(tmp_path)
    obj = Path(cfg.mirrors[0]) / "e2" / "ed" / "sstate:x.tar.zst"
    obj.parent.mkdir(parents=True)
    obj.write_bytes(b"payload")
    link = cfg.work_root / "sstate-cache" / "e2" / "ed" / "sstate:x.tar.zst"
    link.parent.mkdir(parents=True)
    link.symlink_to(obj)

    assert keep_mirrored_objects(cfg, usable=lambda path: True) == (1, 0)
    assert not link.is_symlink() and link.read_bytes() == b"payload"
    assert obj.read_bytes() == b"payload", "the mirror itself must stay as it was"


def test_downloads_linked_from_the_mirror_are_copied_too(tmp_path):
    cfg = _cache_config(tmp_path)
    src = Path(cfg.mirrors[0]) / "foo-1.0.tar.gz"
    src.write_bytes(b"tarball")
    link = cfg.work_root / "downloads" / "foo-1.0.tar.gz"
    link.parent.mkdir(parents=True)
    link.symlink_to(src)
    assert keep_mirrored_objects(cfg, usable=lambda path: True) == (1, 0)
    assert not link.is_symlink()


def test_links_elsewhere_and_plain_files_are_left_alone(tmp_path):
    cfg = _cache_config(tmp_path)
    cache = cfg.work_root / "sstate-cache"
    cache.mkdir(parents=True)
    (cache / "plain").write_bytes(b"x")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_bytes(b"y")
    (cache / "foreign").symlink_to(elsewhere)
    assert keep_mirrored_objects(cfg, usable=lambda path: True) == (0, 0)
    assert (cache / "foreign").is_symlink()


def test_a_link_into_a_switched_off_mirror_is_skipped(tmp_path):
    cfg = _cache_config(tmp_path)
    cache = cfg.work_root / "sstate-cache"
    cache.mkdir(parents=True)
    (cache / "gone").symlink_to(Path(cfg.mirrors[0]) / "gone")
    assert keep_mirrored_objects(cfg, usable=lambda path: True) == (0, 1)
    assert (cache / "gone").is_symlink()
    assert not list(cache.glob("*.keep.*")), "a half-written copy was left behind"


def test_no_mirrors_means_nothing_to_do(tmp_path):
    cfg = Config(**{**_cache_config(tmp_path).__dict__, "mirrors": ()})
    assert keep_mirrored_objects(cfg, usable=lambda path: True) == (0, 0)


def test_a_mirror_that_is_not_mounted_is_not_touched(tmp_path):
    # A switched-off NFS mirror can block every stat; only links into
    # mirrors checked under a deadline are followed.
    cfg = _cache_config(tmp_path)
    cache = cfg.work_root / "sstate-cache"
    cache.mkdir(parents=True)
    obj = Path(cfg.mirrors[0]) / "obj"
    obj.write_bytes(b"x")
    (cache / "obj").symlink_to(obj)
    assert keep_mirrored_objects(cfg, usable=lambda path: False) == (0, 1)
    assert (cache / "obj").is_symlink()


# --- the image learns where its packages will be ---------------------------
# Without a value cli.py bakes its own address into the image; on the build
# host that was the container's (http://172.17.0.3:33333/...).

def test_the_feed_address_is_handed_to_the_build():
    cmd = container_command(make_config(), Machine("hd51", "mutant51"),
                            feed_url="http://feed.example.org/ipk/2026.11/hd51")
    assert cmd[cmd.index("-e") + 1] == \
        "LOCAL_FEED_BASE_URL=http://feed.example.org/ipk/2026.11/hd51"
    assert cmd.index("-e") < cmd.index(make_config().image)


def test_without_a_feed_no_address_is_set():
    cmd = container_command(make_config(), Machine("hd51", "mutant51"))
    assert not any(arg.startswith("LOCAL_FEED_BASE_URL=") for arg in cmd)


def test_the_image_asks_the_release_page_not_the_build_host():
    cfg = make_config()
    cmd = container_command(cfg, Machine("hd51", "mutant51"))
    env = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "-e"]
    assert "LOCAL_IMAGE_SERVER=0" in env
    assert f"TUXBOX_IMAGE_UPDATE_URL={cfg.image_update_url}" in env
    assert "TUXBOX_IMAGE_UPDATE_MANIFEST_FILE=manifest-${MACHINE}.json" in env
    assert max(i for i, arg in enumerate(cmd) if arg == "-e") < cmd.index(cfg.image)


def test_pr_service_is_handed_into_the_container_when_configured():
    cfg = dataclasses.replace(make_config(), pr_authority="a1")
    cmd = container_command(cfg, Machine("hd51", "mutant51"))
    joined = " ".join(cmd)
    assert f"-v {cfg.persist_dir}:/work/persist" in joined
    assert "-e TUXBOX_PR_AUTHORITY=a1" in joined
    assert "-e TUXBOX_PERSIST_DIR=/work/persist" in joined


def test_pr_service_stays_out_of_the_container_without_authority():
    joined = " ".join(container_command(make_config(), Machine("hd51", "mutant51")))
    assert "/work/persist" not in joined
    assert "TUXBOX_PR_AUTHORITY" not in joined
    assert "TUXBOX_PERSIST_DIR" not in joined


def test_persist_dir_exists_before_docker_starts(tmp_path, monkeypatch):
    cfg = dataclasses.replace(
        make_config(), work_root=tmp_path / "work", tmp_root=tmp_path / "tmp",
        pr_authority="a1", mirrors=())
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["persist_existed"] = cfg.persist_dir.is_dir()
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    build_machine(cfg, Machine("hd51", "mutant51"), tmp_path / "hd51.log")
    assert seen["persist_existed"]


# --- dropping the cached objects of recipes --------------------------------

FEED_URL = "https://feed.example.org/ipk/4.0/hd51"
CLEAN_LINE = ("cd /work && test -r builds/hd51/conf/local.conf && "
              "test -r builds/hd51/conf/bblayers.conf && "
              "source poky/oe-init-build-env /work/builds/hd51 > /dev/null "
              "&& bitbake -c cleansstate alpha zeta")


def _cleaning_config(tmp_path: Path) -> Config:
    """A configuration whose hd51 has a build configuration on the host."""
    cfg = dataclasses.replace(_local_config(tmp_path),
                              feed_base_url="https://feed.example.org/ipk",
                              feed_line="4.0", pr_authority="a1")
    conf = cfg.checkout / "builds" / "hd51" / "conf"
    conf.mkdir(parents=True)
    for name in ("local.conf", "bblayers.conf"):
        (conf / name).write_text("")
    return cfg


def test_cleaning_runs_in_the_container_of_a_build(tmp_path, monkeypatch):
    cfg = _cleaning_config(tmp_path)
    machine = Machine("hd51", "mutant51")
    calls = _docker(monkeypatch, left="")
    assert clean_recipes(cfg, machine, ("alpha", "zeta"),
                         tmp_path / "runs" / "renumber-hd51.log") == 0
    # A leftover container goes first, as before a build.
    assert [cmd[:2] for cmd in calls] == [["docker", "rm"], ["docker", "ps"],
                                          ["docker", "run"]]
    build = container_command(cfg, machine, feed_url=FEED_URL)
    assert calls[-1][:-1] == build[:-1]
    assert calls[-1][-1] == CLEAN_LINE
    assert (tmp_path / "runs" / "renumber-hd51.log").is_file()
    assert not tmp_dir(cfg, machine).exists()


def test_a_failed_cleaning_returns_its_status_and_drops_the_tmpdir(
        tmp_path, monkeypatch):
    cfg = _cleaning_config(tmp_path)

    def fake_run(cmd, **kwargs):
        rc = 3 if cmd[:2] == ["docker", "run"] else 0
        return subprocess.CompletedProcess(cmd, rc, "", "")
    monkeypatch.setattr("tuxbox_release.build.subprocess.run", fake_run)
    assert clean_recipes(cfg, Machine("hd51", "mutant51"), ("alpha",),
                         tmp_path / "clean.log") == 3
    assert not tmp_dir(cfg, Machine("hd51", "mutant51")).exists()


def test_an_interrupted_cleaning_takes_its_container_with_it(tmp_path,
                                                             monkeypatch):
    cfg = _cleaning_config(tmp_path)
    calls: list = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:2] == ["docker", "run"]:
            assert tmp_dir(cfg, Machine("hd51", "mutant51")).is_dir()
            raise RuntimeError("SIGTERM erhalten, Lauf abgebrochen")
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr("tuxbox_release.build.subprocess.run", fake_run)
    with pytest.raises(RuntimeError, match="SIGTERM"):
        clean_recipes(cfg, Machine("hd51", "mutant51"), ("alpha",),
                      tmp_path / "clean.log")
    assert [cmd[:2] for cmd in calls] == [["docker", "rm"], ["docker", "ps"],
                                          ["docker", "run"], ["docker", "rm"],
                                          ["docker", "ps"]]
    assert not tmp_dir(cfg, Machine("hd51", "mutant51")).exists()


def test_an_interrupted_cleaning_keeps_the_tmpdir_of_a_container_that_stays(
        tmp_path, monkeypatch):
    # As in a run: a container that could not be removed may still be
    # building in the machine's TMPDIR.
    cfg = _cleaning_config(tmp_path)
    machine = Machine("hd51", "mutant51")
    started = []

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["docker", "run"]:
            started.append(cmd)
            (tmp_dir(cfg, machine) / "work").mkdir()
            raise RuntimeError("SIGTERM erhalten, Lauf abgebrochen")
        left = "3f2a1b\n" if started and cmd[:2] == ["docker", "ps"] else ""
        return subprocess.CompletedProcess(cmd, 0, left, "")
    monkeypatch.setattr("tuxbox_release.build.subprocess.run", fake_run)
    with pytest.raises(RuntimeError, match="SIGTERM"):
        clean_recipes(cfg, machine, ("alpha",), tmp_path / "clean.log")
    assert started
    assert (tmp_dir(cfg, machine) / "work").is_dir()


def test_a_failed_cleaning_keeps_the_tmpdir_of_a_container_that_stays(
        tmp_path, monkeypatch):
    cfg = _cleaning_config(tmp_path)
    machine = Machine("hd51", "mutant51")
    started = []

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["docker", "run"]:
            started.append(cmd)
            (tmp_dir(cfg, machine) / "work").mkdir()
            return subprocess.CompletedProcess(cmd, 125)
        left = "3f2a1b\n" if started and cmd[:2] == ["docker", "ps"] else ""
        return subprocess.CompletedProcess(cmd, 0, left, "")
    monkeypatch.setattr("tuxbox_release.build.subprocess.run", fake_run)
    assert clean_recipes(cfg, machine, ("alpha",), tmp_path / "clean.log") == 125
    assert started
    assert (tmp_dir(cfg, machine) / "work").is_dir()


@pytest.mark.parametrize("existed", [False, True])
def test_a_cleaning_whose_preparation_fails_drops_only_a_tmpdir_it_made(
        tmp_path, monkeypatch, existed):
    cfg = _cleaning_config(tmp_path)
    machine = Machine("hd51", "mutant51")
    calls = _docker(monkeypatch, left="")
    if existed:
        (tmp_dir(cfg, machine) / "work").mkdir(parents=True)
    runs = tmp_path / "runs"
    runs.write_text("")  # a file where the log's directory belongs
    with pytest.raises(OSError):
        clean_recipes(cfg, machine, ("alpha",), runs / "renumber-hd51.log")
    assert not [cmd for cmd in calls if cmd[:2] == ["docker", "run"]]
    assert tmp_dir(cfg, machine).is_dir() is existed
    if existed:
        assert (tmp_dir(cfg, machine) / "work").is_dir()


@pytest.mark.parametrize("unreadable", [False, True])
@pytest.mark.parametrize("missing", ["local.conf", "bblayers.conf"])
def test_cleaning_needs_both_files_of_the_build_configuration(
        tmp_path, monkeypatch, missing, unreadable):
    # The script that sets up the build environment writes a missing one
    # anew, and the next run would then build with another configuration.
    # One the calling user cannot read is of no use to the build either.
    cfg = _cleaning_config(tmp_path)
    path = cfg.checkout / "builds" / "hd51" / "conf" / missing
    if unreadable:
        if os.geteuid() == 0:
            pytest.skip("root reads every file")
        path.chmod(0)
    else:
        path.unlink()
    calls = _docker(monkeypatch, left="")
    with pytest.raises(RuntimeError, match=(
            "^Feed hd51: fuer diese Maschine gibt es noch keine "
            "Baukonfiguration$")):
        clean_recipes(cfg, Machine("hd51", "mutant51"), ("alpha",),
                      tmp_path / "clean.log")
    assert calls == []


@pytest.mark.parametrize("recipes, says", [
    ((), "keine Rezepte"),
    (("alpha", "be ta"), "'be ta'"),
    (("alpha;reboot",), "'alpha;reboot'"),
    (("Alpha",), "'Alpha'"),
    (("-alpha",), "'-alpha'"),
    (("",), "''"),
    # bitbake's names for every recipe it knows.
    (("world",), "Rezeptname 'world' ist ungueltig"),
    (("alpha", "universe"), "Rezeptname 'universe' ist ungueltig")])
def test_cleaning_refuses_recipes_unfit_for_the_shell_line(
        tmp_path, monkeypatch, recipes, says):
    cfg = _cleaning_config(tmp_path)
    calls = _docker(monkeypatch, left="")
    with pytest.raises(RuntimeError, match=f"^Feed hd51: .*{says}"):
        clean_recipes(cfg, Machine("hd51", "mutant51"), recipes,
                      tmp_path / "clean.log")
    assert calls == []
    assert not tmp_dir(cfg, Machine("hd51", "mutant51")).exists()
    assert not (tmp_path / "clean.log").exists()
