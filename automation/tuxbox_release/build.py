"""Run one Yocto build per machine inside a throwaway container."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path

from .config import UPDATE_MANIFEST_TEMPLATE, Config, Machine
from .feed import image_feed_url

#: A recipe name that bitbake takes and a shell line cannot misread.
RECIPE = re.compile(r"[a-z0-9][a-z0-9+._-]*")
#: Names bitbake takes for every recipe it knows, not for one recipe.
NOT_A_RECIPE = ("world", "universe")
#: The files of a machine's build configuration below builds/<machine>/conf;
#: the script that sets up the build environment writes a missing one anew.
BUILD_CONFIGURATION = ("local.conf", "bblayers.conf")


def mounted_types(proc_mounts: str) -> dict[str, str]:
    """Mount point -> filesystem type, as /proc/mounts spells it."""
    types = {}
    for line in proc_mounts.splitlines():
        fields = line.split(" ")
        if len(fields) >= 3:
            types[fields[1]] = fields[2]
    return types


def mounted_type(path: Path) -> str | None:
    """Filesystem type mounted on this path right now, or None."""
    try:
        proc_mounts = Path("/proc/mounts").read_text(encoding="utf-8")
    except OSError:
        return None
    return mounted_types(proc_mounts).get(str(path))


def mirror_is_usable(path: Path, deadline: int = 20) -> bool:
    """True only when the mirror is really mounted - waking it if need be.

    Two traps sit here, and h7 walked into the first on 2026-09-23 while
    the mirror host was switched off. The mirrors arrive over NFS with
    x-systemd.automount, so the directory exists whether or not anything
    is mounted - Path.is_dir() says yes either way, docker then refuses
    the bind mount with "no such device" and takes the build with it. And
    an idle trigger still appears in /proc/mounts, just as autofs.

    The second trap is the opposite mistake: after a reboot the mount is
    *always* just a trigger until something touches it. Refusing it there
    would silently drop the cache for the whole run - hours of rebuilding
    instead of minutes - while the server sits there perfectly reachable.

    So: read /proc/mounts first, and only when nothing but the trigger is
    there, touch the directory once under a deadline. That way a server
    that is up gets mounted, and one that is gone costs twenty seconds
    rather than the minutes an unbounded stat can block for.
    """
    if mounted_type(path) not in (None, "autofs"):
        return True
    try:
        subprocess.run(["timeout", "-k", "5", str(deadline), "ls", str(path)],
                       capture_output=True, check=False, timeout=deadline + 10)
    except (OSError, subprocess.SubprocessError):
        return False
    return mounted_type(path) not in (None, "autofs")


def _work_root_id(cfg: Config) -> str:
    """First eight hex digits of the SHA-256 of the resolved work root.

    Two installations on one host each have their own work root; what a
    run of one names on the host must not be what a run of the other
    names.
    """
    root = str(cfg.work_root.resolve()).encode("utf-8")
    return hashlib.sha256(root).hexdigest()[:8]


def container_name(cfg: Config, machine: Machine) -> str:
    """One predictable name per machine and work root.

    Without it docker invents a name and an abandoned container can only
    be found by guessing - which is how a Yocto build kept running
    unattended after a stopped run on 2026-09-24. The name ends in the
    work root's id: a run removes the leftover containers of its
    machines, and two installations on one host must not remove each
    other's running container.
    """
    return f"tuxbox-build-{machine.machine}-{_work_root_id(cfg)}"


def tmp_dir(cfg: Config, machine: Machine) -> Path:
    """The machine's TMPDIR on the host, below tmp_root.

    Named after the machine and the work root's id: two installations
    that share tmp_root build at the same time, and each removes its
    machine's TMPDIR when the machine is done.
    """
    return cfg.tmp_root / f"tmp-{machine.machine}-{_work_root_id(cfg)}"


def container_command(cfg: Config, machine: Machine, feed_url: str = "") -> list[str]:
    """Assemble the docker invocation for one machine.

    The build tree is mounted read-write; TMPDIR lives on the SSD while
    downloads and sstate stay shared so the second and third machine of a
    run are much cheaper than the first. No secret is passed in - the
    container never talks to GitHub.

    The TMPDIR target path is not a guess: "bitbake -e" reports
    TMPDIR="/work/builds/<machine>/tmp" for this build layout. Mounting
    anywhere else would leave the SSD unused and quietly put the heaviest
    I/O back onto a spinning disk.

    feed_url is where the image's opkg will look for packages. Without it
    cli.py bakes in its own address, which inside the container is the
    container's.
    """
    distro_type = "release" if cfg.channel == "release" else "development"
    inner = (
        "./cli.py build "
        f"--machine {machine.machine} "
        f"--machinebuild {machine.machinebuild} "
        "--distro tuxbox "
        f"--distro-type {distro_type}"
    )
    return _container(cfg, machine, inner, feed_url)


def _container(cfg: Config, machine: Machine, inner: str,
               feed_url: str) -> list[str]:
    """docker run of the shell line inner in machine's build container.

    Mounts, environment, name and image are those of the machine's build,
    whatever inner does.
    """
    tmpdir = tmp_dir(cfg, machine)
    mounts = [
        f"{cfg.checkout}:/work",
        f"{cfg.work_root / 'downloads'}:/work/downloads",
        f"{cfg.work_root / 'sstate-cache'}:/work/sstate-cache",
        f"{tmpdir}:/work/builds/{machine.machine}/tmp",
    ]
    # A mirror that is not mounted on the host is simply left out: a missing
    # mirror is a cache miss, but a bind mount of a missing path would make
    # docker refuse to start at all.
    # Mirrors are referenced by absolute path from the build configuration,
    # so the container has to see them under the very same path.
    for mirror in cfg.mirrors:
        if mirror_is_usable(Path(mirror)):
            mounts.append(f"{mirror}:{mirror}:ro")

    # Every release build must ask the same PR database, or published
    # package versions could stop increasing; the container only gets it
    # when an authority is configured.
    if cfg.pr_authority:
        mounts.append(f"{cfg.persist_dir}:/work/persist")

    command = ["docker", "run", "--rm", "--name",
               container_name(cfg, machine)]
    for mount in mounts:
        command += ["-v", mount]
    if feed_url:
        command += ["-e", f"LOCAL_FEED_BASE_URL={feed_url}"]
    # The images are published on the release page, so they ask it for
    # their online flash manifest. Without LOCAL_IMAGE_SERVER=0 cli.py
    # bakes its own image server's address and service key into the image
    # and into Neutrino, which then go out with the release and the feed.
    command += ["-e", "LOCAL_IMAGE_SERVER=0",
                "-e", f"TUXBOX_IMAGE_UPDATE_URL={cfg.image_update_url}",
                "-e", f"TUXBOX_IMAGE_UPDATE_MANIFEST_FILE={UPDATE_MANIFEST_TEMPLATE}"]
    if cfg.pr_authority:
        command += ["-e", f"TUXBOX_PR_AUTHORITY={cfg.pr_authority}",
                    "-e", "TUXBOX_PERSIST_DIR=/work/persist"]
    command += ["-w", "/work", cfg.image, "/bin/bash", "-lc", inner]
    return command


def build_machine(cfg: Config, machine: Machine, log_path: Path,
                  feed_url: str = "") -> int:
    """Build one machine, streaming everything into log_path."""
    _prepare_mounts(cfg, machine, log_path)
    try:
        return _run_logged(container_command(cfg, machine, feed_url),
                           log_path)
    except BaseException:
        # The container belongs to the docker daemon, not to this process:
        # abandoning it would leave a Yocto build running unattended,
        # writing to the SSD that the next run wants to use.
        remove_container(cfg, machine)
        raise


def _prepare_mounts(cfg: Config, machine: Machine, log_path: Path) -> None:
    """Create the mount sources of machine's container and log_path's
    directory."""
    tmp_dir(cfg, machine).mkdir(parents=True, exist_ok=True)
    # Create the bind-mount target ourselves. Docker would create a missing
    # one too, but the daemon runs as root - and cli.py, running as the build
    # user, then cannot create builds/<machine>/conf next to the mount.
    (cfg.checkout / "builds" / machine.machine).mkdir(parents=True, exist_ok=True)
    if cfg.pr_authority:
        # Same reason: docker would create a missing source as root.
        cfg.persist_dir.mkdir(parents=True, exist_ok=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)


def _run_logged(command: list[str], log_path: Path) -> int:
    """Run command with its output in log_path; its exit status."""
    with log_path.open("wb") as log:
        process = subprocess.run(
            command, stdout=log, stderr=subprocess.STDOUT, check=False,
        )
    return process.returncode


def clean_recipes(cfg: Config, machine: Machine, recipes, log_path: Path
                  ) -> int:
    """Drop the shared-state objects of recipes for machine; bitbake's status.

    "bitbake -c cleansstate" runs in the machine's build container, with
    the mounts and environment of its build, against the build
    configuration the host already has (every file of
    BUILD_CONFIGURATION, readable by the calling user and, checked first
    in the container, by the container's user): regenerating it here
    could change what the next run builds. Without recipes, with one
    that RECIPE does not take or that is in NOT_A_RECIPE, without that
    configuration, or while a leftover container of the machine stays,
    RuntimeError is raised and nothing is started. A TMPDIR this call
    created is removed again when the preparation fails before the
    container starts. The machine's TMPDIR is dropped once the call
    returns status 0; after any other status or an interruption the
    container is removed, and the TMPDIR dropped only when the container
    is gone, as a run does.
    """
    name = machine.machine
    recipes = tuple(recipes)
    if not recipes:
        raise RuntimeError(f"Feed {name}: keine Rezepte zum Verwerfen "
                           f"angegeben")
    for recipe in recipes:
        if (not (isinstance(recipe, str) and RECIPE.fullmatch(recipe))
                or recipe in NOT_A_RECIPE):
            raise RuntimeError(f"Feed {name}: Rezeptname {recipe!r} ist "
                               f"ungueltig")
    conf = cfg.checkout / "builds" / name / "conf"
    if not all((conf / part).is_file() and os.access(conf / part, os.R_OK)
               for part in BUILD_CONFIGURATION):
        raise RuntimeError(f"Feed {name}: fuer diese Maschine gibt es noch "
                           f"keine Baukonfiguration")
    if not remove_container(cfg, machine):
        raise RuntimeError(f"Container {container_name(cfg, machine)} laeuft "
                           f"noch und liess sich nicht entfernen")
    # The container may run as another user: a file it cannot read ends
    # the call before the setup script could write a new one.
    readable = " && ".join(f"test -r builds/{name}/conf/{part}"
                           for part in BUILD_CONFIGURATION)
    inner = (f"cd /work && {readable} && source poky/oe-init-build-env "
             f"/work/builds/{name} > /dev/null && bitbake -c cleansstate "
             f"{' '.join(recipes)}")
    command = _container(cfg, machine, inner, image_feed_url(cfg, name))
    created = not os.path.lexists(tmp_dir(cfg, machine))
    try:
        _prepare_mounts(cfg, machine, log_path)
    except BaseException:
        # No container has started; only what this call made goes.
        if created:
            cleanup_tmpdir(cfg, machine)
        raise
    try:
        status = _run_logged(command, log_path)
    except BaseException:
        # A container that stays may still work in the TMPDIR.
        if remove_container(cfg, machine):
            cleanup_tmpdir(cfg, machine)
        raise
    if status == 0 or remove_container(cfg, machine):
        cleanup_tmpdir(cfg, machine)
    return status


def remove_container(cfg: Config, machine: Machine) -> bool:
    """Force-remove this machine's container; True once none is left.

    "There was none" and "removed" both give True. False when a container
    of that name is still listed afterwards, or when docker cannot say:
    then it may still be building in the machine's TMPDIR.
    """
    name = container_name(cfg, machine)
    try:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True,
                       check=False)
        left = subprocess.run(["docker", "ps", "-aq", "--filter",
                               f"name=^/{name}$"],
                              capture_output=True, text=True, check=False)
    except OSError:
        return False
    return left.returncode == 0 and not (left.stdout or "").strip()


def cleanup_tmpdir(cfg: Config, machine: Machine) -> None:
    """Drop one machine's TMPDIR once its artefacts are safely collected.

    The SSD holds 109 GB and cannot carry three full TMPDIRs at once, so
    each machine's tree goes as soon as it is no longer needed. This is
    cheap to undo: everything worth keeping is in the shared sstate cache,
    so a later rebuild of the same machine reuses it instead of starting
    over.
    """
    shutil.rmtree(tmp_dir(cfg, machine), ignore_errors=True)


def free_gb(path: Path) -> int:
    """Free space in GB, for the decision whether the next machine fits."""
    return shutil.disk_usage(path).free // (1024 ** 3)


def keep_mirrored_objects(cfg: Config, usable=mirror_is_usable) -> tuple[int, int]:
    """Turn links into a mirror into local copies; return (copied, skipped).

    Bitbake does not copy what it takes from a file:// mirror, it links
    it. The local cache then only works while the mirror host is up: on
    2026-10-22 half of the build host's sstate cache, 7620 entries, pointed
    into the mirror. Copying after each run keeps the mirror a speed-up
    instead of a dependency. Only mirrors that answer under a deadline are
    followed, because a switched-off NFS mirror can block every access;
    links into any other mirror, and links whose target is gone, stay as
    they are.
    """
    mirrors = [Path(m) for m in cfg.mirrors]
    if not mirrors:
        return 0, 0
    reachable = [m for m in mirrors if usable(m)]
    copied = skipped = 0
    for root in (cfg.work_root / "sstate-cache", cfg.work_root / "downloads"):
        if not root.is_dir():
            continue
        for link in root.rglob("*"):
            if not link.is_symlink():
                continue
            target = Path(os.readlink(link))
            if not target.is_absolute():
                target = link.parent / target
            if not any(target.is_relative_to(m) for m in mirrors):
                continue
            if not any(target.is_relative_to(m) for m in reachable):
                skipped += 1
                continue
            partial = link.with_name(f"{link.name}.keep.{os.getpid()}")
            try:
                shutil.copy2(target, partial)
                os.replace(partial, link)
            except OSError:
                partial.unlink(missing_ok=True)
                skipped += 1
                continue
            copied += 1
    return copied, skipped
