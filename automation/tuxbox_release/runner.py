"""Phase orchestration for one run: an image release or packages only."""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timezone
from pathlib import Path

from .build import (RECIPE, build_machine, clean_recipes, cleanup_tmpdir,
                    container_name, free_gb, keep_mirrored_objects,
                    remove_container)
from .collect import (MachineArtifacts, archive_release, collect_machine,
                      scan_build_log, stored_release, write_release_manifest,
                      write_sha256sums)
from .config import Config, Machine, update_manifest_name
from .feed import (collect_feed, drop_unsafe_leftovers, feed_config_problem,
                   feed_dest_path, image_feed_url, local_service_key,
                   verify_feed_secret,
                   verify_feed_update, verify_image_feed,
                   verify_image_update)
from .feedguard import (APPROVABLE, Finding, GuardResult, evaluate,
                        fingerprint, indexed_control, is_approvable,
                        is_kernel_image, merge_highwater)
from .feedindex import Package, compare_versions, flatten, read_feed
from .feedpublish import (GenerationExists, RecordUnreadable,
                          published_feed, published_highwater,
                          published_line, require_new_generation,
                          switch_pointer, upload_generation,
                          verify_generation_online, verify_line_online,
                          verify_pointer_online)
from .feedstore import Feed, FeedStore, Pending
from .notes import (Baseline, fetch_appimage, find_baseline, package_diff,
                    read_package_list, read_sections_file, render_notes,
                    source_url, write_package_list, write_package_sections)
from .notify import (issue_fingerprint, log_excerpt, mail_subject,
                     mask_credentials, open_issue, send_mail)
from .prdb import backup_pr_database
from .publish import (foreign_machines, goes_out_as_prerelease,
                      lookup_release, publish, published_releases,
                      release_tag)
from .retry import CallFailed, RunAborted, retried
from .state import (WITHDRAWN, BuildState, LockHeld, acquire_lock,
                    finish_command, is_build_id, left_release_alone,
                    new_build_id, release_gap, run_mode, update_run)

#: Phases in the order they run. Verification is not a phase of its own:
#: deploy-info refuses missing images or manifests and select_assets refuses
#: a missing artefact, so an incomplete build never reaches collect.
PHASES = ("preflight", "update", "build", "collect", "publish", "finish")

#: Below this, a machine build cannot finish - skip it instead of filling
#: the disk and failing hours later.
MIN_FREE_GB = 60

#: The idle check powers the host off once this marker exists and no build
#: is running. Waiting out the six idle hours would just burn electricity.
SHUTDOWN_MARKER = Path("/tmp/.shutdown")

#: Feed states that let a machine's image be released.
FEED_OK = ("released", "unchanged")
#: Artefact directories of earlier packages-only runs that are kept.
KEEP_PACKAGE_RUNS = 3
#: Package changes listed per machine in the mail of a packages-only run.
MAIL_CHANGES = 40
#: Marks the artefact directory of a rollback; it stays after a failure.
ROLLBACK_STAGE = "rollback-stage"
#: What mail and command say of a release that went out as a prerelease.
PRERELEASE_LINE = ("Vorabversion: ja (latest bleibt beim vorigen Release, bis "
                   "sie von Hand freigegeben wird)")


#: Set in the environment of a run that replaced itself because its update
#: changed the automation; such a run does not replace itself again.
RESTARTED_ENV = "TUXBOX_RELEASE_RESTARTED"


class RestartRun(BaseException):
    """The update pulled a new state of the automation; the run starts over.

    Not an Exception, so the handlers that record and mail a failed run
    let it pass; the run lock is released on its way out of run(). It
    carries the run's state and kind for restart_failed.
    """

    def __init__(self, state: BuildState, kind: str):
        super().__init__(state.build_id)
        self.state = state
        self.kind = kind


def commit_is_published(checkout: Path, commit: str) -> bool:
    """True when at least one remote branch contains the commit.

    gh release create --target refuses a SHA that GitHub has never seen,
    and it refuses it after the build rather than before it. Asking git
    first costs milliseconds and saves hours.
    """
    result = subprocess.run(["git", "branch", "-r", "--contains", commit],
                            cwd=checkout, capture_output=True, text=True,
                            check=False)
    return bool(result.stdout.strip())


def install_signal_handlers() -> None:
    """Turn SIGTERM and SIGINT into an ordinary exception.

    Python's default for SIGTERM is to die on the spot: no finally, no
    context manager exit, so acquire_lock never removes run.lock. The
    stale file then blocks idle-poweroff-check forever, because it tests
    for the file rather than for the lock. Raising instead lets the normal
    teardown run and the phase be recorded as failed.
    """
    def raise_on_signal(signum, _frame):
        raise RunAborted(
            f"{signal.Signals(signum).name} erhalten, Lauf abgebrochen")

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, raise_on_signal)


def should_power_off(dry_run: bool, keep_draft: bool) -> bool:
    """Only a real, publishing run has earned the shutdown.

    A rehearsal is started by hand, usually while someone is still working
    on the host.
    """
    return not dry_run and not keep_draft


def preflight(cfg: Config, require_feed: bool = False) -> list[str]:
    """Everything that must hold before a run may start."""
    problems = []
    if not cfg.work_root.is_dir():
        problems.append(f"work_root fehlt: {cfg.work_root}")
    if not cfg.tmp_root.is_dir():
        problems.append(f"tmp_root fehlt: {cfg.tmp_root}")
    if not cfg.archive_root.is_dir():
        problems.append(f"archive_root fehlt: {cfg.archive_root}")
    if not (cfg.checkout / ".git").is_dir():
        problems.append(f"build-environment-Checkout fehlt: {cfg.checkout}")
    for root in (cfg.tmp_root, cfg.work_root):
        if root.is_dir() and free_gb(root) < MIN_FREE_GB:
            problems.append(f"zu wenig Platz auf {root}: {free_gb(root)} GB frei")
    if require_feed:
        problem = feed_config_problem(cfg)
        if problem:
            problems.append(problem)
    return problems


def _update(cfg: Config, run_dir: Path) -> str:
    """Pull the checkout and report the commit that will be built.

    Raises when git keeps failing or a submodule is not at the commit the
    checkout pins: the run would build, and publish, a state nobody
    committed.
    """
    log_path = run_dir / "update.log"
    with log_path.open("w") as log:
        def git(command: str, *options: str) -> None:
            def call(again: bool) -> None:
                result = subprocess.run(
                    ["git", *command.split(), *options], cwd=cfg.checkout,
                    check=False, stdout=log, stderr=subprocess.STDOUT)
                if result.returncode != 0:
                    raise CallFailed(f"git {command} fehlgeschlagen "
                                     f"({result.returncode}), siehe {log_path}")
            retried(call)

        git("pull", "--rebase", "--recurse-submodules")
        git("submodule update", "--init", "--recursive")
    status = subprocess.run(["git", "submodule", "status", "--recursive"],
                            cwd=cfg.checkout, capture_output=True, text=True,
                            check=False)
    off = [line for line in status.stdout.splitlines()
           if line[:1] in ("+", "-", "U")]
    if status.returncode != 0 or off:
        raise RuntimeError("Submodule passen nicht zum Stand des Checkouts: "
                           + ("; ".join(line.strip() for line in off)
                              or f"git submodule status endete mit "
                                 f"{status.returncode}"))
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=cfg.checkout,
                          capture_output=True, text=True, check=False)
    if head.returncode != 0 or not head.stdout.strip():
        raise RuntimeError("git pull fehlgeschlagen: HEAD ist nicht lesbar")
    return head.stdout.strip()


def _automation_tree(checkout: Path) -> str | None:
    """Id of the tree of the directory automation at HEAD; None if unreadable.

    The modules of a running process come from this tree. cli.py, the
    Makefile and the layers run in subprocesses and always use the state
    on disk, so they do not count.
    """
    try:
        result = subprocess.run(["git", "rev-parse", "HEAD:automation"],
                                cwd=checkout, capture_output=True, text=True,
                                check=False)
    except OSError:
        return None
    tree = result.stdout.strip()
    return tree if result.returncode == 0 and tree else None


def restart_failed(cfg: Config, restart: RestartRun, reason: str) -> None:
    """Report that the process of a restart could not be replaced.

    The problem goes to stderr, the update phase of the run turns from
    "restart" into "failed" and the mail is sent as for the other
    failures of the update phase; a mail that fails is printed and kept.
    The run lock is not taken again: only the run's own state file is
    written, last.json is left to the newest writer.
    """
    problem = (f"Neustart mit dem neuen Stand der Automatik fehlgeschlagen: "
               f"{mask_credentials(reason)}")
    print(problem, file=sys.stderr)
    restart.state.end()
    restart.state.finish("update", "failed", was="restart", problem=problem)
    _report_mail(cfg, restart.state,
                 mail_subject(f"{restart.kind} nicht gestartet"), problem)


def _await_next_build_id(build_id: str) -> None:
    """Wait, at most a second, until the clock has left build_id's second.

    Build ids count seconds; the run that takes over after a restart
    needs one of its own.
    """
    started = datetime.strptime(build_id, "%Y%m%dT%H%M%SZ").replace(
        tzinfo=timezone.utc).timestamp()
    wait = started + 1 - time.time()
    if wait > 0:
        time.sleep(min(wait, 1.0))


def _fenced(text: str) -> str:
    """text as a Markdown code block that no backtick run inside can close."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{text}\n{fence}"


def _public(cfg: Config, text: str) -> str:
    """text without the upload destination and the host's own paths.

    Build and feed errors go into public issues; rsync, ssh, the feed
    store and build logs name all of them. The destination goes in every
    form: as configured, as user@host, its path and the bare host name;
    then the artefact, archive, temp and work roots and the mirrors. The
    longest name goes first, so a path below a root keeps its own mark.
    """
    named: list[tuple[str, str]] = []
    host = ""
    if cfg.feed_dest:
        named.append((cfg.feed_dest, "<feed-dest>"))
        user_host, sep, _ = cfg.feed_dest.partition(":")
        if sep and "/" not in user_host:
            named.append((user_host, "<feed-dest>"))
            host = user_host.rpartition("@")[2]
        named.append((feed_dest_path(cfg.feed_dest).rstrip("/"),
                      "<feed-dest>"))
    named += [(str(cfg.artifacts_dir), "<artifacts>"),
              (str(cfg.archive_root), "<archive_root>"),
              (str(cfg.tmp_root), "<tmp_root>"),
              (str(cfg.work_root), "<work_root>")]
    named += [(mirror.rstrip("/"), "<mirror>") for mirror in cfg.mirrors]
    for private, name in sorted(named, key=lambda item: -len(item[0])):
        if len(private) > 1:
            text = text.replace(private, name)
    if host:
        # The bare name only where it stands on its own, not inside a word.
        text = re.sub(rf"(?<![\w.-]){re.escape(host)}(?![\w.-])",
                      "<feed-dest>", text)
    return text


def _report_issue(cfg: Config, state: BuildState, unreported: list[str],
                  machine: str, title: str, body: str, key: str) -> None:
    """Open or update an issue; an error of its own does not stop the run.

    The error is printed, recorded with the machine in the run state and
    added to unreported for the run's mail. RunAborted still ends the run.
    """
    try:
        open_issue(cfg, title, body, key)
    except RunAborted:
        raise
    except Exception as exc:
        text = mask_credentials(f'Issue "{title}" liess sich nicht anlegen: '
                                f'{exc}')
        print(text, file=sys.stderr)
        state.append("notification_errors", text, machine=machine)
        unreported.append(text)


def deliver_mail(cfg: Config, subject: str, body: str,
                 once: bool = False) -> str:
    """Send a mail, again while the server does not take it.

    With once there is a single attempt. An error of its own is printed
    and returned; "" when the mail is out.
    """
    def send(_again: bool) -> None:
        try:
            send_mail(cfg, subject, body)
        except RunAborted:
            raise
        except (RuntimeError, OSError) as exc:
            raise CallFailed(str(exc)) from exc
    try:
        if once:
            send(False)
        else:
            retried(send)
    except RunAborted:
        raise
    except Exception as exc:
        text = mask_credentials(f'Mail "{subject}" liess sich nicht senden: '
                                f'{exc}')
        print(text, file=sys.stderr)
        return text
    return ""


def _report_mail(cfg: Config, state: BuildState, subject: str, body: str,
                 once: bool = False) -> None:
    """Send a mail as deliver_mail does and keep its error in the state."""
    error = deliver_mail(cfg, subject, body, once)
    if error:
        state.append("mail_errors", error)


def _remove_containers(cfg: Config, state: BuildState, unreported: list[str],
                       build_id: str) -> list[Machine]:
    """Remove the leftover container and TMPDIR of every configured machine.

    A machine's TMPDIR goes once its container is confirmed gone; nothing
    else can still be writing to it. Returns the machines whose container
    is still there; each keeps its TMPDIR, is recorded as failed with an
    issue, and the run goes on without it.
    """
    stuck = []
    for machine in cfg.machines:
        if remove_container(cfg, machine):
            cleanup_tmpdir(cfg, machine)
            continue
        stuck.append(machine)
        reason = (f"Container {container_name(cfg, machine)} laeuft noch und "
                  f"liess sich nicht entfernen")
        state.machine_result(machine.machine, "failed", reason=reason)
        _report_issue(cfg, state, unreported, machine.machine,
                      f"[build] {machine.machine} fehlgeschlagen",
                      f"Lauf `{build_id}`: {reason}.",
                      issue_fingerprint(machine.machine, reason))
    return stuck


def _run_phases(cfg: Config, today: date, state: BuildState,
                run_dir: Path, build_id: str, dry_run: bool,
                keep_draft: bool, packages_only: bool = False) -> int:
    """Every phase of one run, in order.

    Raises on anything unexpected; run() turns that into a recorded and
    reported failure. Raises RestartRun once an update that changed the
    automation is recorded as "restart"; the variable RESTARTED_ENV turns
    a second change into a failed update.
    """
    kind = "Paketlauf" if packages_only else "Monatsbuild"
    state.start("preflight")
    # What could not be removed and which reports failed; both go into
    # the run's mail, neither is a reason to stop.
    cleanup: list[str] = []
    unreported: list[str] = []
    if packages_only:
        # Daily runs would otherwise fill the disk with images nobody
        # needs. Before the space check: their leftovers may be what
        # fills it.
        cleanup += _prune_old_runs(cfg, build_id)
    # A runner that was killed leaves its containers building and their
    # TMPDIRs behind, which may be what fills the disk, so both go before
    # any space check. A machine whose container stays fails and keeps its
    # TMPDIR.
    stuck = ([] if dry_run else
             _remove_containers(cfg, state, unreported, build_id))
    problems = preflight(cfg, require_feed=not dry_run)
    if problems:
        _note_cleanup(run_dir, cleanup)
        state.finish("preflight", "failed", problems=problems,
                     **_cleanup_state(cleanup))
        _report_mail(cfg, state, mail_subject(f"{kind} nicht gestartet"),
                     "\n".join(problems + _cleanup_lines(cleanup) +
                               _unreported_lines(unreported)))
        return 1
    state.finish("preflight", "ok")

    state.start("update")
    automation = _automation_tree(cfg.checkout)
    commit = _update(cfg, run_dir)
    pulled = _automation_tree(cfg.checkout)
    problem = ""
    if pulled is None:
        problem = ("Der Stand der Automatik ist nach der Aktualisierung "
                   "nicht lesbar")
    elif automation is None and RESTARTED_ENV in os.environ:
        problem = ("Der Stand der Automatik war vor der Aktualisierung "
                   "nicht lesbar; den Lauf neu starten")
    elif pulled != automation and RESTARTED_ENV in os.environ:
        problem = ("Die Automatik hat sich waehrend des Laufs erneut "
                   "geaendert; den Lauf neu starten")
    elif pulled != automation:
        # This process still runs the modules it imported before the pull.
        # The wait comes while the phase is open, so that a signal during
        # it fails the phase instead of leaving "restart" behind.
        _await_next_build_id(build_id)
        state.finish("update", "restart", commit=commit)
        raise RestartRun(state, kind)
    elif not dry_run and not commit_is_published(cfg.checkout, commit):
        # A release points at a commit. If GitHub has never seen it,
        # gh release create --target refuses - after the build, not before.
        problem = (f"Commit {commit} liegt auf keinem Remote-Branch. "
                   f"gh release create --target wuerde ihn ablehnen. "
                   f"Erst pushen, dann den Lauf wiederholen.")
    if problem:
        state.finish("update", "failed", commit=commit, problem=problem)
        _report_mail(cfg, state, mail_subject(f"{kind} nicht gestartet"),
                     problem)
        return 1
    state.finish("update", "ok", commit=commit)

    # Build, collect and clean up one machine at a time. The SSD cannot
    # hold three TMPDIRs, so each tree goes as soon as its artefacts are
    # safely copied - and the next machine only starts if space allows.
    state.start("build")
    artefact_dir = cfg.artifacts_dir / build_id / "images"
    # The feed is staged beside the images and leaves once it is online.
    feed_dir = cfg.artifacts_dir / build_id / "feed"
    built, failed, results = [], list(stuck), []
    # Machines whose feed could not be staged: they fail on their own.
    staging: dict[str, str] = {}

    for machine in cfg.machines:
        if dry_run:
            state.machine_result(machine.machine, "skipped (dry-run)")
            continue
        if machine in stuck:
            continue
        if free_gb(cfg.tmp_root) < MIN_FREE_GB:
            failed.append(machine)
            state.machine_result(machine.machine, "skipped",
                                 reason=f"nur {free_gb(cfg.tmp_root)} GB frei")
            continue

        log_path = run_dir / f"{machine.machine}.log"
        feed_url = image_feed_url(cfg, machine.machine)
        code = build_machine(cfg, machine, log_path, feed_url=feed_url)
        if code != 0:
            failed.append(machine)
            state.machine_result(machine.machine, "failed", returncode=code)
            reason = f"cli.py build endete mit {code}"
            body = f"Lauf `{build_id}`, Log `{log_path}`.\n\n{reason}"
            excerpt = log_excerpt(log_path)
            if excerpt:
                body += f"\n\n{_fenced(excerpt)}"
            _report_issue(cfg, state, unreported, machine.machine,
                          f"[build] {machine.machine} fehlgeschlagen",
                          _public(cfg, body),
                          issue_fingerprint(machine.machine, reason))
            cleanup_tmpdir(cfg, machine)
            continue

        result = collect_machine(cfg, machine, artefact_dir)
        # The feed lives in TMPDIR, so it has to be taken now or never.
        if result.deploy_ipk:
            try:
                collect_feed(result.deploy_ipk, feed_dir / machine.machine)
            except RunAborted:
                raise
            except (RuntimeError, OSError, ValueError) as exc:
                staging[machine.machine] = (
                    f"Feed-Staging fuer {machine.machine} fehlgeschlagen: "
                    f"{exc}")
        # The report stays beside the artefacts and goes into the archive
        # with a released image, but not into the release: nobody flashes
        # a log scan.
        report, criticals = scan_build_log(cfg, machine, artefact_dir)

        packages = _image_packages(result)
        if packages:
            write_package_list(packages, artefact_dir, machine.machine)
            write_package_sections(
                {name: result.package_sections[name] for name in packages
                 if name in result.package_sections},
                artefact_dir, machine.machine)

        built.append(machine)
        results.append(result)
        state.machine_result(machine.machine, "ok",
                             image_version=result.image_version,
                             criticals=criticals)
        if criticals:
            reason = f"{criticals} kritische Logfunde"
            where = (f"Der Bericht liegt auf dem Build-Host unter `{report}`"
                     if report else "Einen Bericht hat der Scanner nicht "
                                    "geschrieben")
            _report_issue(cfg, state, unreported, machine.machine,
                          f"[build-log-critical] {machine.machine}",
                          _public(cfg, f"Lauf `{build_id}`: {reason}. "
                                       f"{where}. Ins Archiv kommt er nur, "
                                       f"wenn das Image von {machine.machine} "
                                       f"veroeffentlicht wird; ein Paketlauf "
                                       f"loescht ihn an seinem Ende."),
                          issue_fingerprint(machine.machine, reason))
        cleanup_tmpdir(cfg, machine)

    # Whatever came from a mirror is only linked; copy it, so next month
    # builds just as fast with the mirror host switched off.
    kept = keep_mirrored_objects(cfg) if not dry_run else (0, 0)
    # The PR database is the only record of the revisions handed out; it
    # is saved once the builds that may have extended it are done.
    if cfg.pr_authority and built:
        backup_pr_database(cfg, build_id)

    # A dry run builds nothing on purpose, so an empty result is not a
    # failure - otherwise every rehearsal would look like a broken month
    # and the dead man's switch would alarm on it.
    state.finish("build", "ok" if (built or dry_run) else "failed",
                 built=[m.machine for m in built],
                 failed=[m.machine for m in failed],
                 dry_run=dry_run,
                 kept_from_mirror=kept[0], left_linked=kept[1])
    if not built and not dry_run:
        _report_mail(cfg, state,
                     mail_subject(f"{kind} komplett fehlgeschlagen"),
                     "\n".join([f"Kein Image gebaut. Lauf {build_id}, Logs "
                                f"in {run_dir}.",
                                *_unreported_lines(unreported)]))
        return 1

    state.start("collect")
    state.finish("collect", "ok", artefacts=str(artefact_dir),
                 asset_count=sum(len(r.assets) for r in results))

    state.start("publish")
    feeds = {} if dry_run else _release_feeds(cfg, build_id, feed_dir,
                                              results, today, state, staging,
                                              unreported)
    cleanup += _drop_staged_feeds(feed_dir, feeds)
    feed_status = {machine: status for machine, (status, _) in feeds.items()}
    build_failed = [m.machine for m in failed]

    if packages_only:
        cleanup += _remove_run_artefacts(cfg, build_id)
        _note_cleanup(run_dir, cleanup)
        state.finish("publish", "ok", feed=feed_status,
                     **_cleanup_state(cleanup))
        state.start("finish")
        if (any(status != "unchanged" for status in feed_status.values())
                or build_failed or cleanup or unreported):
            _report_mail(cfg, state, mail_subject(f"Paketlauf {build_id}"),
                         _packages_mail(build_id, feeds, build_failed, state,
                                        cleanup, unreported))
        if should_power_off(dry_run, keep_draft):
            SHUTDOWN_MARKER.touch()
        state.finish("finish", "ok")
        everything_ok = not build_failed and all(
            status in FEED_OK for status in feed_status.values())
        clean = everything_ok and not _notices_failed(state, unreported)
        return 0 if clean else 2

    # Only a machine whose packages are online may get an image: the image
    # installs from that feed.
    ok_results = [r for r in results if feed_status.get(r.machine) in FEED_OK]
    held = [r.machine for r in results if feed_status.get(r.machine) == "held"]
    feed_failed = [r.machine for r in results
                   if feed_status.get(r.machine) not in (*FEED_OK, "held")]
    not_released = build_failed + held + feed_failed
    if not ok_results and not dry_run:
        _note_cleanup(run_dir, cleanup)
        state.finish("publish", "failed", feed=feed_status,
                     **_cleanup_state(cleanup))
        _report_mail(cfg, state, mail_subject("Monatsbuild ohne Release"),
                     "\n".join([f"Lauf {build_id}: kein Feed freigegeben, "
                                f"daher kein Release.", "",
                                _feed_summary(state), *_cleanup_lines(cleanup),
                                *_unreported_lines(unreported)]))
        return 1

    assets: list[Path] = [a for r in ok_results for a in r.assets]
    if assets:
        # What the boxes' online flash asks for, one per machine.
        assets += [write_release_manifest(r, artefact_dir) for r in ok_results]
        assets.append(write_sha256sums(assets, artefact_dir))
    version = ok_results[0].image_version if ok_results else "0.0.0.0"
    tag = release_tag(version, today) if ok_results else f"dry-{today:%Y.%m}"
    prepared = PreparedRelease(
        tag=tag, commit=commit, keep_draft=keep_draft,
        released=[r.machine for r in ok_results], failed=build_failed,
        held=held, feed_failed=feed_failed)
    if not dry_run:
        # From here on finish_release can do the rest without a build.
        state.set("release", asdict(prepared))
    # The feeds of this run are online already, whatever becomes of it.
    release = _release_images(cfg, build_id, prepared, ok_results, assets,
                              dry_run)
    if release.left:
        return _leave_release(cfg, state, run_dir, build_id, tag, feed_status,
                              cleanup, unreported, keep_draft, release)
    url = release.url
    archive_error = release.record.get("archive_error", "")
    if archive_error:
        print(f"Archivieren fehlgeschlagen: {archive_error}", file=sys.stderr)
    _note_cleanup(run_dir, cleanup)
    state.finish("publish", "ok", tag=tag, url=url, feed=feed_status,
                 **release.record, **_cleanup_state(cleanup))

    state.start("finish")
    summary = (f"Lauf {build_id}\nTag: {tag}\nRelease: {url}\n"
               + (f"{PRERELEASE_LINE}\n" if release.prerelease else "")
               + f"Gebaut: {[m.machine for m in built]}\n"
               f"Fehlgeschlagen: {build_failed}\n")
    if feeds:
        summary += f"\n{_feed_summary(state)}\n"
    extra_lines = (_archive_lines(build_id, archive_error) +
                   _cleanup_lines(cleanup) + _unreported_lines(unreported))
    if extra_lines:
        summary += "\n".join(extra_lines) + "\n"
    _report_mail(cfg, state, mail_subject(f"Monatsbuild {tag}"), summary)
    if should_power_off(dry_run, keep_draft):
        SHUTDOWN_MARKER.touch()
    state.finish("finish", "ok")
    clean = not not_released and not _notices_failed(state, unreported)
    return 0 if clean else 2


def _notices_failed(state: BuildState, unreported: list[str]) -> bool:
    """True when an issue or a mail of this run could not be delivered."""
    return bool(unreported) or bool(state.read().get("mail_errors"))


def _leave_release(cfg: Config, state: BuildState, run_dir: Path,
                   build_id: str, tag: str, feed_status: dict,
                   cleanup: list[str], unreported: list[str],
                   keep_draft: bool, release: ImageRelease) -> int:
    """End a run that leaves the release of tag as it is, and say why.

    When nobody knows whether the month has its image release, the finish
    phase records "release-open", which the dead man's switch does not
    count as a finished month.
    """
    _note_cleanup(run_dir, cleanup)
    state.finish("publish", "kept", tag=tag, feed=feed_status,
                 **release.record, **_cleanup_state(cleanup))
    release_open = bool(release_gap(state.read()))
    state.start("finish")
    lines = [f"Lauf {build_id}: {release.left}. Es bleibt unveraendert; die "
             f"Paketfeeds sind veroeffentlicht."]
    if release_open:
        lines.append(f"Das Image-Release des Monats ist damit noch offen. "
                     f"Sobald GitHub antwortet, ohne neuen Bau fertigstellen:"
                     f"\n\n    {finish_command(build_id)}")
    _report_mail(cfg, state,
                 mail_subject(f"Monatsbuild {tag} nicht aktualisiert"),
                 "\n".join([*lines, "", _feed_summary(state),
                            *_cleanup_lines(cleanup),
                            *_unreported_lines(unreported)]))
    if should_power_off(False, keep_draft):
        SHUTDOWN_MARKER.touch()
    state.finish("finish", "release-open" if release_open else "ok")
    return 2


# --- the image release --------------------------------------------------------

@dataclass
class PreparedRelease:
    """The image release a run is about to make; its state keeps this.

    With the files in the run's artefact directory it is all that is
    needed to make the release: the machines whose image is in it, and
    those the notes name as missing, by reason.
    """
    tag: str
    commit: str
    keep_draft: bool
    released: list[str]
    failed: list[str]
    held: list[str]
    feed_failed: list[str]


@dataclass
class ImageRelease:
    """What an attempt at the image release of a run came to."""
    #: Its page; for a draft or a dry run a description instead.
    url: str = ""
    #: Why it was left as it is; "" when it was made.
    left: str = ""
    prerelease: bool = False
    #: What the publish phase of the run's state says about it.
    record: dict = field(default_factory=dict)


def _image_packages(result: MachineArtifacts) -> dict[str, str]:
    return (read_package_list(result.package_manifest)
            if result.package_manifest else {})


def _release_images(cfg: Config, build_id: str, prepared: PreparedRelease,
                    results: list[MachineArtifacts], assets: list[Path],
                    dry_run: bool = False) -> ImageRelease:
    """Publish assets, the images of results, as prepared, and archive them.

    One lookup decides whether the release exists and what it holds. A
    lookup that failed, or a published release with images of a machine
    this one does not have, leaves the release as it is. With keep_draft
    a published release stays as it is unless it holds no file but the
    run's own, as its own draft does that somebody published by hand.
    """
    tag = prepared.tag
    release = None if dry_run else lookup_release(cfg, tag)
    if release is not None and release.state == "unknown":
        return ImageRelease(
            left=f"das Release {tag} liess sich nicht abfragen "
                 f"({release.error})",
            record={"release_lookup_failed": release.error})
    if prepared.keep_draft and release is not None and release.is_out:
        others = set(release.assets) - {asset.name for asset in assets}
        if others:
            return ImageRelease(
                left=f"das Release {tag} ist schon veroeffentlicht, und der "
                     f"Lauf sollte mit --keep-draft nur einen Entwurf "
                     f"hochladen",
                record={"release_kept_for": sorted(others)})
    kept_for = (foreign_machines(cfg, release, prepared.released)
                if release is not None else [])
    if kept_for:
        return ImageRelease(
            left=f"das veroeffentlichte Release {tag} enthaelt Images von "
                 f"{', '.join(kept_for)}, die dieser Lauf nicht "
                 f"veroeffentlicht",
            record={"release_kept_for": kept_for})
    baselines, record = _notes_baselines(cfg, results, tag, dry_run)
    diffs: dict[str, dict] = {}
    sections: dict[str, dict[str, str]] = {}
    for result in results:
        baseline = (baselines or {}).get(result.machine)
        if baseline is None or baseline.reason:
            continue
        diffs[result.machine] = package_diff(baseline.packages,
                                             _image_packages(result))
        # Removed packages are usually gone from this month's feed as well.
        sections[result.machine] = {**baseline.sections,
                                    **result.package_sections}
    notes = render_notes(results, tag, diffs,
                         failed=prepared.failed, held=prepared.held,
                         feed_failed=prepared.feed_failed,
                         appimage=fetch_appimage(cfg.appimage_repo, cfg.token),
                         source=source_url(cfg.repo, prepared.commit)
                         if prepared.commit else "",
                         sections=sections,
                         release_repo=cfg.publish_repo,
                         labels={m.machine: m.display_name for m in cfg.machines},
                         feed=f"{cfg.feed_base_url.rstrip('/')}/{cfg.feed_line}/"
                         if results else "",
                         baselines=baselines,
                         online_flash=bool(results))
    url = publish(cfg, tag, notes, assets, prepared.commit, dry_run=dry_run,
                  keep_draft=prepared.keep_draft, release=release)
    if results and not dry_run:
        error = _archive(cfg, build_id, results, assets)
        if error:
            record["archive_error"] = error
    return ImageRelease(url, record=record, prerelease=(
        release is not None and not prepared.keep_draft and
        goes_out_as_prerelease(cfg, release)))


def finish_release(cfg: Config, run: str) -> str:
    """Do what run left open of its image release, without a build.

    That is the release run prepared, made here from the files in its
    artefact directory exactly as the run makes it, or only its copy in
    the archive (release_gap). The run's state then says that the month
    is finished. Returns what was done; when something stays open, the
    exception says why and the next call goes on from there. The caller
    holds the run lock.

    A published release that must stay as it is (_release_images) is an
    exception as well, but nothing stays open: the month has that release.

    A release is refused when a later run prepared one, whose images it
    would replace with older ones, unless that run only ever left the
    published release alone. It is refused as well when the line of one of
    its machines went back to a generation before the image's packages:
    the image has what was taken back, whatever the line serves by now.
    """
    path = cfg.state_dir / f"{run}.json"
    if not path.is_file():
        raise RuntimeError(f"Lauf {run} ist unbekannt: {path} fehlt")
    state = BuildState(cfg.state_dir, run)
    state.end()
    recorded = state.read()
    if "release" not in recorded:
        raise RuntimeError(f"Lauf {run} hat kein Image-Release vorbereitet; "
                           f"dafuer braucht es einen neuen Lauf")
    try:
        prepared = PreparedRelease(**recorded["release"])
    except TypeError as exc:
        raise RuntimeError(f"Lauf {run} hat sein Image-Release mit einer "
                           f"anderen Fassung der Automatik vorbereitet; "
                           f"dafuer braucht es einen neuen Lauf") from exc
    gap = release_gap(recorded)
    if not gap:
        return f"Am Release {prepared.tag} des Laufs {run} ist nichts offen"
    if gap != "archive":
        _refuse_outdated(cfg, run, prepared, recorded["machines"])
    images = cfg.artifacts_dir / run / "images"
    results, assets = stored_release(images, prepared.released)
    if gap == "archive":
        error = _archive(cfg, run, results, assets)
        if error:
            raise RuntimeError(f"Release {prepared.tag} liess sich nicht "
                               f"archivieren: {error}")
        state.finish("publish", "ok", was="ok", archive_error="")
        return f"Release {prepared.tag} archiviert"
    for result in results:
        result.package_sections = read_sections_file(
            images / f"sections-{result.machine}.txt")
    print(f"Release {prepared.tag} des Laufs {run} wird fertiggestellt "
          f"({len(assets)} Dateien, das kann dauern)", flush=True)
    release = _release_images(cfg, run, prepared, results, assets)
    if release.left:
        if "release_kept_for" in release.record:
            # What a killed run left open stays an attempt of its own, which
            # may have uploaded files (left_release_alone).
            state.fail_running("Der Lauf wurde abgebrochen")
            # Nothing is open any more, as when the run itself leaves it.
            state.finish("publish", "kept", tag=prepared.tag,
                         **release.record)
            state.finish("finish", "ok")
        raise RuntimeError(f"Nichts geaendert: {release.left}")
    state.finish("publish", "ok", tag=prepared.tag, url=release.url,
                 **release.record)
    state.finish("finish", "ok")
    done = f"Release des Laufs {run} fertig: {release.url}"
    if release.prerelease:
        done += f"\n{PRERELEASE_LINE}"
    if error := release.record.get("archive_error"):
        raise RuntimeError(f"{done}\nEs liess sich nicht archivieren: {error}")
    return done


def _refuse_outdated(cfg: Config, run: str, prepared: PreparedRelease,
                     machines: dict[str, dict]) -> None:
    """RuntimeError when the images of run are no longer the ones to release.

    machines is what the state of run says of them. A rollback leaves its
    mark there (_withdraw_images); the hold it sets counts as well, for a
    mark that could not be written.
    """
    for later, data in _later_runs(cfg, run):
        try:
            if data is None:
                raise ValueError("no state")
            if "release" not in data or left_release_alone(data):
                continue
        except (AttributeError, TypeError, ValueError) as exc:
            raise RuntimeError(f"{cfg.state_dir / later}.json ist nicht "
                               f"lesbar; dieser spaetere Lauf hat vielleicht "
                               f"selbst ein Image-Release vorbereitet"
                               ) from exc
        raise RuntimeError(f"Der spaetere Lauf {later} hat selbst ein "
                           f"Image-Release vorbereitet; das des Laufs "
                           f"{run} wuerde es durch aeltere Images ersetzen")
    for machine in prepared.released:
        held = FeedStore(cfg.feed_state_dir / machine).rollback()
        generation = (machines[machine].get("rolled_back") or
                      (held if held < machines[machine]["generation"] else ""))
        if generation:
            raise RuntimeError(f"Der Feed von {machine} wurde auf "
                               f"{generation} zurueckgedreht; das Image des "
                               f"Laufs {run} hat die zurueckgenommenen "
                               f"Pakete, es braucht einen neuen Lauf")


# --- the package feed ---------------------------------------------------------

def _merged(machine: str, first: dict[str, dict], second: dict[str, dict],
            conflict: str) -> dict[str, dict]:
    """first with every entry of second merged in; the higher version wins.

    At an equal version the checksums must agree (else RuntimeError with
    conflict) and the entry of first stays, its gone mark included.
    """
    merged = merge_highwater(first, {})  # validated copy
    for name, entry in merge_highwater(second, {}).items():
        mine = merged.get(name)
        if mine is None:
            merged[name] = entry
            continue
        order = compare_versions(entry["version"], mine["version"])
        if order > 0:
            merged[name] = entry
        elif order == 0 and entry["sha256"] != mine["sha256"]:
            raise RuntimeError(
                f"Feed {machine}: {name} {mine['version']} {conflict}")
    return merged


@dataclass
class LineView:
    """What _reconcile learned of the line besides table and indexes."""
    #: The generation the line serves; "" when it names none.
    generation: str = ""
    #: The generation a rollback holds the line at; "" when none.
    rollback: str = ""
    #: Records a rollback went without, e.g. "line.json fehlt".
    missing: list[str] = field(default_factory=list)


def _served_table(cfg: Config, machine: str, once: bool = False
                  ) -> dict[str, dict] | None:
    """The table the line serves with every entry checked; None if none.

    A table with an entry the guard cannot use raises RecordUnreadable,
    like one that is not JSON.
    """
    table = published_highwater(cfg, machine, once=once)
    if table is None:
        return None
    try:
        return merge_highwater(table, {})
    except RuntimeError as exc:
        raise RecordUnreadable(
            f"Feed {machine}/highwater.json: {exc}") from exc


def _unreadable(exc: RuntimeError) -> str:
    """What is wrong with a record of the line whose read raised exc."""
    if isinstance(exc, RecordUnreadable):
        return "unlesbar"
    return f"nicht lesbar: {exc}"


def _record(read, cfg: Config, machine: str, lenient: bool = False):
    """A record of the line and what is wrong with it: "", fehlt, unlesbar.

    A read that fails otherwise raises; with lenient it gives "nicht
    lesbar: <reason>" instead, unless it is an interruption, and is not
    repeated.
    """
    try:
        record = read(cfg, machine, once=lenient)
    except RunAborted:
        raise
    except RuntimeError as exc:
        if not (lenient or isinstance(exc, RecordUnreadable)):
            raise
        return None, _unreadable(exc)
    return record, ("" if record is not None else "fehlt")


def _reconcile(cfg: Config, machine: str, store: FeedStore,
               architectures=None, view: LineView | None = None
               ) -> tuple[dict[str, dict], Feed | None]:
    """The table to guard against and the indexes the line serves.

    What the line serves counts as published even when this host lost
    its record or went back to an older copy of it. The store's table,
    the served table and, for the given architectures, the served
    indexes are merged; the higher version wins. At an equal version the
    checksums must agree, and the entry (gone mark included) comes from
    the line when it is ahead, i.e. serves a generation newer than the
    store's recorded one, and from the store otherwise: after a failed
    switch the line still serves what the store has already let go. The
    store takes the line's kernel baseline when it has none; two
    different ones are an error. A line ahead that names a rollback sets
    the store's rollback hold, which a store restored from an older copy
    would not know. Saves the merged table.

    A line that serves indexes serves line.json and highwater.json too;
    for a release a missing or unreadable one (a table entry the guard
    cannot use included) is an error, since the line can then not be
    compared, and so is a read of one that fails. Without architectures
    no index is read and such records, those whose read fails included
    (an interruption apart), are only noted in view and otherwise
    ignored, so a rollback repairs a line whose indexes or records are
    broken.
    """
    recorded = store.released_generation()
    lenient = architectures is None
    line, line_problem = _record(published_line, cfg, machine, lenient)
    served_table, table_problem = _record(_served_table, cfg, machine,
                                          lenient)
    problems = [f"{name} {problem}" for name, problem in
                (("line.json", line_problem),
                 ("highwater.json", table_problem)) if problem]
    served = (published_feed(cfg, machine, architectures)
              if architectures is not None else None)
    if architectures is not None:
        if problems and (served is not None or "unlesbar" in
                         (line_problem, table_problem)):
            raise RuntimeError(
                f"Feed {machine}: die Linie ist unvollstaendig "
                f"({', '.join(problems)}); mit \"tuxbox-release "
                f"feed-rollback\" wiederherstellen")
    elif view is not None:
        view.missing = problems
    remote = _merged(machine, served_table or {},
                     merge_highwater({}, served) if served else {},
                     "steht auf dem Server mit zwei Pruefsummen")
    ahead = line is not None and (not recorded or
                                  line["generation"] > recorded)
    if view is not None:
        view.generation = line["generation"] if line else ""
        view.rollback = line["rollback"] if line else ""
    local = store.load_highwater()
    conflict = "hat lokal und auf dem Server verschiedene Pruefsummen"
    table = (_merged(machine, remote, local, conflict) if ahead
             else _merged(machine, local, remote, conflict))
    served_baseline = line["kernel_baseline"] if line else ""
    baseline = store.kernel_baseline()
    if served_baseline and baseline and served_baseline != baseline:
        raise RuntimeError(f"Feed {machine}: Kernel-Baseline lokal und auf "
                           f"dem Server verschieden")
    store.save_highwater(table)
    if served_baseline and not baseline:
        store.set_kernel_baseline(served_baseline)
    if ahead and line["rollback"]:
        store.set_rollback(line["rollback"])
    return table, served


def _write_public_json(path: Path, data: dict) -> None:
    """A file the line serves: sorted keys, one trailing newline."""
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")


def _versions(feed: Feed) -> dict:
    """Version and checksum of every package, by architecture."""
    return {arch: {name: (package.version, package.sha256)
                   for name, package in packages.items()}
            for arch, packages in feed.items()}


def _guard(cfg: Config, machine: str, source: Path, feed: Feed,
           store: FeedStore
           ) -> tuple[GuardResult, dict[str, dict], Feed | None]:
    """The guard's decision on the staged tree source of machine.

    Reconciles the store with the line, evaluates the tree against the
    table, the released files and the indexes the line serves (the
    evidence for a companion's recipe) and adds the rolled-back finding
    while a rollback holds the line. The fingerprint an approval must name
    covers the findings together with the newer of the generation the
    store had recorded and the one the line serves. Returns the result,
    the reconciled table and the indexes the line serves.
    """
    recorded = store.released_generation()
    view = LineView()
    table, served = _reconcile(cfg, machine, store, feed.keys(), view)
    released = store.released_dir if store.released_dir.is_dir() else None
    result = evaluate(source, feed, table, released, store.kernel_baseline(),
                      cfg.feed_change_limit,
                      previous=flatten(served) if served else None)
    rolled_back = store.rollback()
    if rolled_back:
        result = replace(result, findings=result.findings + (
            Finding("rolled-back", "", rolled_back,
                    detail="Linie wurde zurueckgedreht"),))
    result = replace(result, fingerprint=fingerprint(
        result.findings, max(recorded, view.generation)))
    return result, table, served


def release_feed(cfg: Config, machine: str, build_id: str, source: Path,
                 today: date, secret: bytes | None = None
                 ) -> tuple[str, GuardResult | None]:
    """Guard the staged feed source of machine and release it as build_id.

    Returns "released", "unchanged" (the line already serves exactly this
    feed) or "held": every feed with findings is held, and after a
    rollback every feed has one until a held build is approved. The tree
    of a held feed stays where it is, so that release_held can publish
    exactly it. Any RuntimeError leaves the pointer where it was. An open
    approval is resolved before anything is judged (_resolve_approval);
    one that is still recorded after a release is obsolete and removed.
    Superseded packages that hold secret or name a wrong update address
    are not carried into the new generation (drop_unsafe_leftovers).
    """
    store = FeedStore(cfg.feed_state_dir / machine)
    _resolve_approval(cfg, machine, store)
    feed = read_feed(source)
    result, table, served = _guard(cfg, machine, source, feed, store)
    if result.findings:
        return "held", result
    if (not result.changes and not result.removed and served is not None
            and _versions(served) == _versions(feed)):
        # Only a line whose packages are all there is left as it is.
        verify_line_online(cfg, machine, served)
        return "unchanged", result

    new_table = merge_highwater(table, feed, gone=result.removed)
    kept = store.stage(source, feed, today, cfg.feed_keep_days)
    _drop_unsafe(cfg, machine, source, kept, secret)
    _publish_generation(cfg, machine, build_id, source, feed, today, store,
                        new_table, result.kernel_digest)
    store.clear_pending()
    return "released", result


def _drop_unsafe(cfg: Config, machine: str, source: Path, kept: list[str],
                 secret: bytes | None) -> None:
    drop_unsafe_leftovers(source, kept, secret, cfg.image_update_url,
                          update_manifest_name(machine))


def _linked_copy(tree: Path) -> Path:
    """A copy of tree beside it, its files hard linked where possible."""
    copy = Path(tempfile.mkdtemp(dir=tree.parent, prefix=f".{tree.name}."))

    def link(src: str, dst: str) -> None:
        try:
            os.link(src, dst)
        except OSError:
            shutil.copy2(src, dst)
    try:
        shutil.copytree(tree, copy, symlinks=True, copy_function=link,
                        dirs_exist_ok=True)
    except BaseException:
        shutil.rmtree(copy, ignore_errors=True)
        raise
    return copy


def _held_entry(cfg: Config, run: str, machine: str) -> dict | None:
    """machine's entry in the state of run when it records a held feed.

    None when the state is missing, unreadable or records anything else.
    """
    try:
        data = json.loads((cfg.state_dir / f"{run}.json")
                          .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    machines = data.get("machines") if isinstance(data, dict) else None
    entry = machines.get(machine) if isinstance(machines, dict) else None
    if isinstance(entry, dict) and entry.get("feed") == "held":
        return entry
    return None


def _tree_gone(machine: str, run: str) -> RuntimeError:
    return RuntimeError(f"Feed {machine}: der angehaltene Stand des Laufs "
                        f"{run} liegt nicht mehr vor; den naechsten Lauf "
                        f"abwarten")


def release_held(cfg: Config, machine: str, run: str, given: str,
                 today: date, warn=None) -> None:
    """Publish the feed tree that run held for machine, exactly as built.

    The tree is the one the run kept under <artifacts_dir>/<run>/feed/
    <machine>, and the run's state must record that it held machine's
    feed; a fingerprint the state records for it must be the given one.
    A run the state records as spent is refused before the tree or the
    line is read. Then the store's open approval is resolved
    (_resolve_approval); when that settled the approval of run, the
    approve is done. When the store records generation run, an earlier
    attempt got as far as that record: with the approval of run still
    open it is repeated (_repeat_approval), without one it is refused.

    Otherwise the guard decides on the tree again, as the release did,
    against the line as it is now: it is published only when it still
    has findings, all of them approvable, and their fingerprint is given.
    A run whose recorded fingerprint the guard no longer finds, with
    other findings, none or ones that cannot be approved, can never be
    approved, nor can a run whose generation an earlier attempt uploaded
    without recording it: the run's state then records the machine as
    spent first. Then the approval is recorded in the store (the table
    and line record its generation publishes) and the tree goes online
    as generation run. The tree is published from a linked copy, so a
    failed attempt leaves it as built for the next one. Raises
    RuntimeError with the reason when nothing is published; an attempt
    that stops before the store records the generation removes the
    approval's record, one after it keeps it for the next operation.

    The approval is settled only once the pointer serves run (_approved),
    in this order: the guard's state (_settle_guard: the approved vanished
    packages are marked gone and a rollback hold ends), the run's state,
    which records the machine as released and approved, the record, and
    then the tree with the feed directory and the run's directory above
    it as far as they are empty. The feed is online then: a failure of
    the run's state or of removing the tree goes to warn as one line of
    text instead of being raised.
    """
    if not is_build_id(run):
        raise RuntimeError(f"Lauf {run!r}: ungueltige Kennung")
    tree = cfg.artifacts_dir / run / "feed" / machine
    entry = _held_entry(cfg, run, machine)
    if entry is not None and entry.get("spent") is True:
        raise RuntimeError(f"Feed {machine}: der Lauf {run} ist verbraucht; "
                           f"den naechsten Lauf abwarten")
    if entry is None:
        if not tree.is_dir():
            raise _tree_gone(machine, run)
        raise RuntimeError(f"Feed {machine}: der Lauf {run} hat den Feed "
                           f"dieser Maschine nicht angehalten")
    recorded = entry.get("fingerprint")
    if isinstance(recorded, str) and recorded and recorded != given:
        # A fingerprint the run never named is a typing error, not a
        # change of the findings.
        raise RuntimeError(f"Feed {machine}: der Fingerabdruck passt nicht "
                           f"zu Lauf {run} (dort {recorded}); nichts "
                           f"freigegeben")
    store = FeedStore(cfg.feed_state_dir / machine)
    if _resolve_approval(cfg, machine, store, warn=warn) == run:
        return
    if store.released_generation() == run:
        approval = store.pending()
        if approval is None or approval.run != run:
            raise RuntimeError(f"Feed {machine}: zur Generation {run} gibt es "
                               f"keine offene Freigabe; den naechsten Lauf "
                               f"abwarten")
        _repeat_approval(cfg, machine, run, tree, store, approval)
        _approved(cfg, machine, store, approval, tree, warn)
        return
    if not tree.is_dir():
        raise _tree_gone(machine, run)
    feed = read_feed(tree)
    result, table, _ = _guard(cfg, machine, tree, feed, store)
    # The run's issue named other findings than the guard finds now; the
    # operator has to see the new ones, which the next run reports.
    changed = (isinstance(recorded, str) and bool(recorded)
               and result.fingerprint != recorded)
    if not result.findings:
        if changed:
            _mark_spent(cfg, run, machine)
        raise RuntimeError(f"Feed {machine}: der Stand des Laufs {run} hat "
                           f"keine Befunde mehr; der naechste Lauf gibt ihn "
                           f"frei")
    if not is_approvable(result.findings):
        if changed:
            _mark_spent(cfg, run, machine)
        raise RuntimeError(f"Feed {machine}: die Befunde des Laufs {run} sind "
                           f"nicht freigebbar")
    if changed:
        _mark_spent(cfg, run, machine)
        raise RuntimeError(f"Feed {machine}: die Befunde haben sich seit dem "
                           f"Lauf {run} geaendert; nichts freigegeben, den "
                           f"naechsten Lauf abwarten")
    if result.fingerprint != given:
        raise RuntimeError(f"Feed {machine}: die Befunde haben sich seit dem "
                           f"Lauf {run} geaendert (jetzt "
                           f"{result.fingerprint}); nichts freigegeben")

    # The checks _release_feeds makes before a feed goes out; a feed kept
    # by an earlier version of this program never had them.
    secret = local_service_key(cfg)
    verify_feed_update(tree, cfg.image_update_url, update_manifest_name(machine))
    verify_feed_secret(tree, secret)

    gone = result.removed | {f.package for f in result.findings
                             if f.kind == "vanished"}
    new_table = merge_highwater(table, feed, gone=frozenset(gone))
    source = _linked_copy(tree)
    try:
        _drop_unsafe(cfg, machine, source,
                     store.stage(source, feed, today, cfg.feed_keep_days),
                     secret)
        records = _generation_records(store, run, new_table,
                                      result.kernel_digest, "")
        approval = Pending(run, records["highwater.json"],
                           records["line.json"])
        store.set_pending(approval.run, approval.table, approval.line)
        try:
            _publish_generation(cfg, machine, run, source, feed, today, store,
                                new_table, result.kernel_digest,
                                defer_guard=True)
        except BaseException:
            # Without the store's record of the generation nothing of the
            # approval can be online.
            if store.released_generation() != run:
                store.clear_pending()
            raise
    except GenerationExists:
        # An earlier attempt got as far as the upload; the run id cannot
        # be used again.
        _mark_spent(cfg, run, machine)
        raise RuntimeError(f"Feed {machine}: die Generation {run} liegt nach "
                           f"einem abgebrochenen Versuch schon auf dem "
                           f"Server; den naechsten Lauf abwarten") from None
    finally:
        shutil.rmtree(source, ignore_errors=True)
    _approved(cfg, machine, store, approval, tree, warn)


def _settle_guard(store: FeedStore, approval: Pending) -> None:
    """Write the guard's state of an approval whose generation is live.

    From the approval's record, in the order _publish_generation writes
    it: the rollback hold ends unless its line record names one, its
    table is saved, and its kernel baseline becomes the store's when the
    store has none.
    """
    if not approval.line["rollback"]:
        store.clear_rollback()
    store.save_highwater(approval.table)
    baseline = approval.line["kernel_baseline"]
    if baseline and not store.kernel_baseline():
        store.set_kernel_baseline(baseline)


def _resolve_approval(cfg: Config, machine: str, store: FeedStore,
                      rollback: bool = False, warn=None) -> str:
    """Settle or drop the store's open approval before anything is judged.

    Without a record nothing happens. With one for run P the line is
    read. A line that serves P makes the approval live: for a release or
    an approve the table the line serves must pass the guard's check of
    table entries and be the record's, and while P's kept tree is there
    the pointer is checked against a copy of it with the record's table
    and line record (_approval_copy), so the indexes the line serves are
    the tree's; a failed check is raised as it is and nothing is settled.
    A rollback, the way out of a broken line, checks neither. Then the
    approval is settled as an approve settles it (_approved, its failures
    to warn). A line that serves another generation leaves the record
    while the store names P, since the approval can still be given again;
    with another generation recorded it is obsolete and removed. A line
    that cannot be read (it is missing, unusable or its read fails; an
    interruption apart) stops a release or an approve; a rollback, which
    asks for it once, warns, takes the record's table into the store's
    (the higher version wins, at an equal one the record's entry) and
    removes the record. Returns P when its approval was settled, ""
    otherwise.
    """
    approval = store.pending()
    if approval is None:
        return ""
    run = approval.run
    try:
        line = published_line(cfg, machine, once=rollback)
    except RunAborted:
        raise
    except RuntimeError:
        line = None
    if line is None:
        if not rollback:
            raise RuntimeError(f"Feed {machine}: die Freigabe des Laufs {run} "
                               f"ist nicht abgeschlossen und die Linie laesst "
                               f"sich nicht lesen")
        if warn is not None:
            warn(f"Warnung: Freigabe des Laufs {run} nicht abgeschlossen, "
                 f"Linie nicht lesbar: Tabelle der Freigabe uebernommen")
        store.save_highwater(_merged(
            machine, approval.table, store.load_highwater(),
            "hat lokal und in der Freigabe verschiedene Pruefsummen"))
        store.clear_pending()
        return ""
    if line["generation"] != run:
        if store.released_generation() != run:
            store.clear_pending()
        return ""
    tree = cfg.artifacts_dir / run / "feed" / machine
    if not rollback:
        try:
            served = _served_table(cfg, machine)
        except RecordUnreadable:
            served = None
        if served != approval.table:
            raise RuntimeError(f"Feed {machine}: die Tabelle der Generation "
                               f"{run} auf dem Server weicht von der "
                               f"freigegebenen ab")
        if tree.is_dir():
            copy = _approval_copy(tree, approval)
            try:
                verify_pointer_online(cfg, machine, run, copy)
            finally:
                shutil.rmtree(copy, ignore_errors=True)
    _approved(cfg, machine, store, approval, tree, warn)
    return run


def _approval_copy(tree: Path, approval: Pending) -> Path:
    """A linked copy of tree with the approval's table and line record as
    highwater.json and line.json: what generation approval.run serves."""
    copy = _linked_copy(tree)
    try:
        for name, data in (("highwater.json", approval.table),
                           ("line.json", approval.line)):
            # A link would write the record into the kept tree.
            (copy / name).unlink(missing_ok=True)
            _write_public_json(copy / name, data)
    except BaseException:
        shutil.rmtree(copy, ignore_errors=True)
        raise
    return copy


def _repeat_approval(cfg: Config, machine: str, run: str, tree: Path,
                     store: FeedStore, approval: Pending) -> None:
    """Bring the open approval of run online that the store recorded.

    An earlier attempt uploaded, verified and recorded generation run and
    stopped before the line served it; the line serves another generation.
    The kept tree must still be there, and the line must not serve a
    generation newer than run: switching back would take it below what boxes
    may have installed. The store's released state, which is generation run
    with the superseded packages it carries, must pass verify_feed_update
    and verify_feed_secret, since an earlier version of this program
    uploaded it without them. A copy of the tree with the record's table and
    line record (_approval_copy) is checked at the generation's own address
    (indexes, every package, both records) before the pointer is switched; a
    switch that reports a failure counts as done only when the line serves
    run then, and the pointer is checked against the copy after it. The copy
    goes in any case; nothing is uploaded, the tree is not judged again and
    nothing is settled: the caller settles the approval (_approved).
    """
    if not tree.is_dir():
        raise _tree_gone(machine, run)
    verify_feed_update(store.released_dir, cfg.image_update_url,
                       update_manifest_name(machine))
    verify_feed_secret(store.released_dir, local_service_key(cfg))
    line = published_line(cfg, machine)
    serving = line["generation"] if line else ""
    if serving > run:
        raise RuntimeError(f"Feed {machine}: die Linie bedient schon die "
                           f"neuere Generation {serving}; nichts freigegeben, "
                           f"den naechsten Lauf abwarten")
    copy = _approval_copy(tree, approval)
    try:
        verify_generation_online(cfg, machine, run, copy)
        try:
            switch_pointer(cfg, machine, run)
        except RunAborted:
            raise
        except RuntimeError:
            if not _line_serves(cfg, machine, run):
                raise
        verify_pointer_online(cfg, machine, run, copy)
    finally:
        shutil.rmtree(copy, ignore_errors=True)


def _approved(cfg: Config, machine: str, store: FeedStore,
              approval: Pending, tree: Path, warn=None) -> None:
    """Settle an approval whose generation the line serves, then tidy up.

    In this order: the guard's state is written from the record
    (_settle_guard), the run's state records machine as released and
    approved, the record is removed, and only then the kept tree goes,
    then the feed directory and the run's directory as far as they are
    empty. Each step gives the same result when it is repeated, so an
    operation that finds the record still there settles again. A failure
    of the run's state or of the tree's removal goes to warn as one line
    of text; a failed run's state leaves the record and the tree for the
    next operation.
    """
    run = approval.run

    def failed(what: str, exc: Exception) -> None:
        if warn is not None:
            warn(f"Warnung: Feed von {machine} ist online, aber {what} ist "
                 f"fehlgeschlagen: {exc}")
    _settle_guard(store, approval)
    try:
        update_run(cfg.state_dir, run, machine, feed="released",
                   generation=run, approved=True)
    except RunAborted:
        raise
    except (KeyError, TypeError, ValueError, OSError) as exc:
        failed("das Vermerken im Laufzustand", exc)
        return
    store.clear_pending()
    try:
        _remove(tree)
    except RunAborted:
        raise
    except OSError as exc:
        failed("das Entfernen des angehaltenen Stands", exc)
        return
    for directory in (tree.parent, tree.parent.parent):
        try:
            directory.rmdir()
        except OSError:
            return  # other machines' trees or the run's images are there


def _mark_spent(cfg: Config, run: str, machine: str) -> None:
    """Record in the state of run that machine's hold can no longer be
    approved, so status stops naming the command.

    Best effort: the refusal that follows says the same.
    """
    try:
        update_run(cfg.state_dir, run, machine, spent=True)
    except (KeyError, TypeError, ValueError, OSError):
        pass


def renumber_helps(kinds) -> bool:
    """True when backwards is the only kind among kinds that is not approvable.

    Such a hold waits for the packages to be built and numbered again.
    """
    return set(kinds) - APPROVABLE == {"backwards"}


def renumber_held(cfg: Config, machine: str, run: str,
                  allow_kernel: bool = False
                  ) -> tuple[tuple[str, ...], bool]:
    """Have the recipes whose packages run brought back lower built again.

    A layer state that is taken back makes recipes' task hashes equal to
    an earlier build's; the shared-state cache then hands out that
    build's packages with their lower revision, and every run is held for
    them as backwards. Dropping the recipes' cached objects makes the
    next run build them again, and the PR service numbers that build
    above every earlier one.

    The state of run must record machine's feed as held with backwards
    findings, and no later run may have recorded a feed result for
    machine: only the newest result is acted on. A run whose state
    already records the recipes as renumbered starts nothing again;
    those recipes are returned with False. Otherwise the tree the run
    kept must still be there, and its index must name every package once
    across its architectures, as the guard requires, before any recipe
    is resolved: the recipe of each backwards package is the OE field of
    its control data, read from the file the tree's index names
    (indexed_control). Without allow_kernel the recipes of every kernel
    image package of the tree are determined the same way, and a
    selected recipe among them is refused: its new build may differ from
    the image the line started with, and the guard would then hold every
    later run for a changed kernel image, which cannot be approved in
    this line. Nothing is uploaded and the feed store is not touched; the
    run's state records the recipes as renumbered. Returns the recipes
    sorted and True. Raises RuntimeError with the reason; nothing is
    started unless every recipe is known and allowed.
    """
    if not is_build_id(run):
        raise RuntimeError(f"Lauf {run!r}: ungueltige Kennung")
    target = next((m for m in cfg.machines if m.machine == machine), None)
    if target is None:
        raise RuntimeError(f"Maschine {machine} ist nicht konfiguriert")
    if not (cfg.state_dir / f"{run}.json").is_file():
        raise RuntimeError(f"Lauf {run} ist nicht aufgezeichnet")
    entry = _held_entry(cfg, run, machine)
    if entry is None:
        raise RuntimeError(f"Feed {machine}: der Lauf {run} hat ihn nicht "
                           f"angehalten")
    newer = _newer_feed_result(cfg, machine, run)
    if newer:
        raise RuntimeError(f"Feed {machine}: der Lauf {run} ist nicht mehr "
                           f"der neueste Stand dieser Maschine (neuer: "
                           f"{newer}); nichts verworfen")
    done = entry.get("renumbered")
    if isinstance(done, list):
        return tuple(str(recipe) for recipe in done), False
    findings = entry.get("findings")
    if not isinstance(findings, list):
        findings = []
    packages = sorted({str(f.get("package", "")) for f in findings
                       if isinstance(f, dict)
                       and f.get("kind") == "backwards"})
    if not packages:
        raise RuntimeError(f'Feed {machine}: der Lauf {run} hat keinen Befund '
                           f'"backwards"; eine neue Nummer hilft hier nicht')
    tree = cfg.artifacts_dir / run / "feed" / machine
    if not tree.is_dir():
        raise _tree_gone(machine, run)
    feed = read_feed(tree)
    # The guard's check: a name in two architectures leaves open which
    # file names the recipe.
    flatten(feed)
    indexed = {name: (arch, package)
               for arch, packages_of in feed.items()
               for name, package in packages_of.items()}

    def recipe_of(name: str) -> str:
        recipe = _recipe(tree, *indexed[name]) if name in indexed else ""
        if not recipe:
            raise RuntimeError(f"Feed {machine}: zu Paket {name} laesst "
                               f"sich kein Rezept bestimmen")
        return recipe
    names = tuple(sorted({recipe_of(package) for package in packages}))
    if not allow_kernel:
        shipping = {recipe_of(name) for name in sorted(indexed)
                    if is_kernel_image(name)}
        kernel = [recipe for recipe in names if recipe in shipping]
        if kernel:
            raise RuntimeError(f"Feed {machine}: {kernel[0]} liefert das "
                               f"Kernel-Abbild; ein neuer Bau kann von dem "
                               f"der Linie abweichen und waere dann in dieser "
                               f"Linie nicht veroeffentlichbar. Mit "
                               f"--allow-kernel trotzdem neu bauen lassen")
    log_path = cfg.runs_dir / run / f"renumber-{machine}.log"
    if clean_recipes(cfg, target, names, log_path) != 0:
        raise RuntimeError(f"Feed {machine}: das Verwerfen der gebauten "
                           f"Staende ist gescheitert, siehe {log_path}")
    update_run(cfg.state_dir, run, machine, renumbered=list(names))
    return names, True


def _later_runs(cfg: Config, run: str) -> Iterator[tuple[str, dict | None]]:
    """The build id and the state of every run after run, in no order; None
    for a state that cannot be read."""
    for path in cfg.state_dir.glob("*.json"):
        if not is_build_id(path.stem) or path.stem <= run:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        yield path.stem, data if isinstance(data, dict) else None


def _newer_feed_result(cfg: Config, machine: str, run: str) -> str:
    """The newest run after run that recorded a feed result for machine.

    "" when there is none. A later state that cannot be read counts as
    one, since it may record a result.
    """
    newest = ""
    for build_id, data in _later_runs(cfg, run):
        machines = data.get("machines") if data else None
        if isinstance(machines, dict):
            entry = machines.get(machine)
            if not (isinstance(entry, dict) and "feed" in entry):
                continue
        newest = max(newest, build_id)
    return newest


def _recipe(tree: Path, arch: str, package: Package) -> str:
    """The recipe the OE field of package's ipk in tree names; "" if none.

    The ipk must be the file the index entry names, as the guard checks
    it; one that is not, or cannot be read, names no recipe.
    """
    try:
        control = indexed_control(tree, arch, package)
    except RunAborted:
        raise
    except RuntimeError:
        return ""
    recipe = control.get("OE", "")
    return recipe if RECIPE.fullmatch(recipe) else ""


def _publish_generation(cfg: Config, machine: str, build_id: str,
                        source: Path, feed: Feed, today: date,
                        store: FeedStore, table: dict[str, dict],
                        kernel_digest: str, rollback: str = "",
                        lacks=None, defer_guard: bool = False) -> None:
    """Publish the staged tree source as generation build_id of machine.

    Writes table to source/highwater.json, so the line serves the very
    table the store keeps, and source/line.json, which names build_id,
    the line's kernel baseline and the generation a rollback holds the
    line at (rollback; "" for a release, which ends a hold). Uploads and
    verifies the generation while the line still serves the previous
    one, records it locally, and only then switches the pointer: a
    failure up to the record leaves everything as it was; one after it
    leaves a recorded generation that the next run uploads against.

    After the record a release clears the rollback hold first, then the
    table and the kernel baseline are saved: a crash before the clear
    leaves the line held, so the next run asks for an approval again.
    With defer_guard none of the three is written: the caller does that
    once the pointer serves build_id, so a failed switch leaves the guard
    as it was.

    A generation is written once. build_id must sort after the recorded
    generation, every generation the store keeps and the one the line
    serves, and the server must not have it yet. Unchanged files are
    linked against the recorded generation or, when the store has none,
    the served one. A rollback passes lacks: a line.json that is unusable
    or whose read fails (an interruption apart) is then reported to it
    and taken as no served generation; a release fails on it.
    """
    try:
        line = published_line(cfg, machine, once=lacks is not None)
    except RunAborted:
        raise
    except RuntimeError as exc:
        if lacks is None:
            raise
        lacks([f"line.json {_unreadable(exc)}"])
        line = None
    served = line["generation"] if line else ""
    recorded = store.released_generation()
    newest = max([recorded, served, *store.generations()])
    if build_id <= newest:
        raise RuntimeError(f"Generation {build_id} ist nicht neuer als "
                           f"{newest} (Uhr des Hosts pruefen)")
    require_new_generation(cfg, machine, build_id, feed.keys())
    for name, data in _generation_records(store, build_id, table,
                                          kernel_digest, rollback).items():
        _write_public_json(source / name, data)
    upload_generation(cfg, machine, build_id, source, recorded or served)
    verify_generation_online(cfg, machine, build_id, source)
    store.record(build_id, source, feed, today)
    if not defer_guard:
        if not rollback:
            store.clear_rollback()
        store.save_highwater(table)
        if kernel_digest and not store.kernel_baseline():
            store.set_kernel_baseline(kernel_digest)
    store.prune_generations()
    try:
        switch_pointer(cfg, machine, build_id)
    except RunAborted:
        raise
    except RuntimeError:
        # The switch can take effect on the server and still report a
        # failure: the line itself says which generation it serves.
        if not _line_serves(cfg, machine, build_id):
            raise
    verify_pointer_online(cfg, machine, build_id, source)


def _generation_records(store: FeedStore, build_id: str,
                        table: dict[str, dict], kernel_digest: str,
                        rollback: str) -> dict[str, dict]:
    """highwater.json and line.json of generation build_id, by file name.

    line.json names build_id, the line's kernel baseline (the store's, or
    kernel_digest while it has none) and the generation a rollback holds
    the line at ("" for a release).
    """
    return {"highwater.json": table,
            "line.json": {"generation": build_id,
                          "kernel_baseline": (store.kernel_baseline()
                                              or kernel_digest),
                          "rollback": rollback}}


def _line_serves(cfg: Config, machine: str, build_id: str) -> bool:
    """True when the line's line.json names build_id; False if unsure."""
    try:
        line = published_line(cfg, machine)
    except RunAborted:
        raise
    except RuntimeError:
        return False
    return line is not None and line["generation"] == build_id


def _withdraw_images(cfg: Config, machine: str, generation: str,
                     warn=None) -> None:
    """Mark the open image releases that a rollback of machine overtakes.

    Those are the releases still open (release_gap) whose image of machine
    was built with a generation after the one the line goes back to; their
    run's state gets it as rolled_back. The hold ends with the next
    approved feed, the mark stays. Each release marked and each state that
    cannot be read or written goes to warn as one line of text.
    """
    for run, data in _later_runs(cfg, generation):
        try:
            if data is None:
                raise ValueError("nicht lesbar")
            if (release_gap(data) == "release"
                    and machine in data["release"]["released"]
                    and data["machines"][machine]["generation"] > generation):
                update_run(cfg.state_dir, run, machine,
                           rolled_back=generation)
                if warn is not None:
                    warn(f"Warnung: das offene Release "
                         f"{data['release']['tag']} des Laufs {run} "
                         f"{WITHDRAWN}")
        except (AttributeError, KeyError, TypeError, ValueError,
                OSError) as exc:
            if warn is not None:
                warn(f"Warnung: im Zustand des Laufs {run} liess sich die "
                     f"Rueckdrehung nicht vermerken ({exc}); sein Image fuer "
                     f"{machine} nicht mehr veroeffentlichen")


def rollback_feed(cfg: Config, machine: str, generation: str,
                  today: date, warn=None) -> str:
    """Publish the recorded generation of machine again as a new generation.

    The tree is rebuilt from the store under <artifacts_dir>/<new build
    id>/feed/<machine>. It keeps every ipk the released state retains, as
    a release does, so a box that read the newer index still finds its
    files. It is published without the guard, with the table reconciled
    with the line and otherwise unchanged: boxes may already run the
    newer versions, so every later feed is still guarded against them.
    Holds the next release of machine until a held build is approved and
    returns the new build id. The hold is set before anything is
    published: a switch can take effect on the server and still report a
    failure, so the hold stays whatever happens after it, and so do the
    marks in the image releases it overtakes, each of which warn is told
    of (_withdraw_images). The tree is removed once the pointer is
    switched and kept for diagnosis after a failure, marked by
    ROLLBACK_STAGE so housekeeping finds it. A rollback is the repair of a
    broken line: wherever it reads a record of the line that is missing,
    unusable or cannot be read (an interrupted read apart), it goes on
    with what the store holds, and each such record is passed to warn once
    as one line of text. An open approval is resolved first
    (_resolve_approval, as a rollback); one still recorded after the
    rollback is obsolete and removed. A generation whose packages name
    another update address or hold the build host's image server key is
    refused before anything is published; superseded packages that would
    fail these checks stay out.
    """
    store = FeedStore(cfg.feed_state_dir / machine)
    if store.generation_indexes(generation) is None:
        raise RuntimeError(f"Generation {generation} ist unbekannt")
    _resolve_approval(cfg, machine, store, rollback=True, warn=warn)
    reported: set[str] = set()

    def lacks(missing: list[str]) -> None:
        new = [problem for problem in missing if problem not in reported]
        reported.update(new)
        if new and warn is not None:
            warn(f"Warnung: der Linie von {machine} fehlen Angaben "
                 f"({', '.join(new)}); die Rueckdrehung nimmt, was der "
                 f"Feed-Zustand hat")

    view = LineView()
    table, _ = _reconcile(cfg, machine, store, view=view)
    lacks(view.missing)
    build_id = new_build_id()
    root = cfg.artifacts_dir / build_id
    source = root / "feed" / machine
    root.mkdir(parents=True)
    (root / ROLLBACK_STAGE).write_text(f"{machine} {generation}\n",
                                       encoding="utf-8")
    store.restage(generation, source)
    feed = read_feed(source)
    # A generation from before these checks may name packages that ask
    # the local image server or carry its key; those must not return.
    secret = local_service_key(cfg)
    verify_feed_update(source, cfg.image_update_url,
                       update_manifest_name(machine))
    verify_feed_secret(source, secret)
    _drop_unsafe(cfg, machine, source,
                 store.stage(source, feed, today, cfg.feed_keep_days), secret)
    store.set_rollback(generation)
    _withdraw_images(cfg, machine, generation, warn)
    _publish_generation(cfg, machine, build_id, source, feed,
                        today, store, table, kernel_digest="",
                        rollback=generation, lacks=lacks)
    store.clear_pending()
    shutil.rmtree(root, ignore_errors=True)
    return build_id


def _held_issue(machine: str, build_id: str, result: GuardResult,
                packages: bool) -> str:
    """Body of the issue for a held feed: findings and how to go on.

    packages tells a packages-only run, whose kept tree housekeeping
    prunes, from an image run, whose tree nothing removes.
    """
    lines = [f"Lauf `{build_id}`: der Paketfeed von {machine} wurde nicht "
             f"veroeffentlicht.", "", "Befunde:", ""]
    for f in result.findings:
        package = f" `{f.package}`" if f.package else ""
        line = f"- `{f.kind}`{package}: `{f.old or '-'}` -> `{f.new or '-'}`"
        if f.detail:
            line += f" ({f.detail})"
        lines.append(line)
    held_fp = result.fingerprint
    lines.append("")
    if renumber_helps(f.kind for f in result.findings):
        lines += [f"Die Befunde sind nicht freigebbar (Fingerabdruck "
                  f"`{held_fp}`). Kommen die Pakete nach einem "
                  f"zurueckgenommenen Layer-Stand mit ihrer alten Revision "
                  f"aus dem Zwischenspeicher, auf dem Build-Host neu bauen "
                  f"und neu nummerieren lassen; der naechste Lauf prueft den "
                  f"Stand dann neu:", "",
                  f"    tuxbox-release renumber --machine {machine} "
                  f"--run {build_id}", "",
                  "Ist dagegen die Version selbst niedriger als die "
                  "veroeffentlichte, hilft das nicht: dann im Rezept die "
                  "Epoche (PE) anheben."]
        return "\n".join(lines)
    if not is_approvable(result.findings):
        lines.append(f"Die Befunde sind nicht freigebbar (Fingerabdruck "
                     f"`{held_fp}`): erst die Pakete korrigieren, dann neu "
                     f"bauen.")
        return "\n".join(lines)
    lines += ["Die Befunde sind freigebbar. Wenn sie gewollt sind, auf dem "
              "Build-Host freigeben; das veroeffentlicht sofort genau den "
              "Stand dieses Laufs, sofern die Befunde dann noch dieselben "
              "sind:", "",
              f"    tuxbox-release approve --machine {machine} "
              f"--run {build_id} --fingerprint {held_fp}", ""]
    if packages:
        lines.append("Jeder Paketlauf entfernt zu Beginn die Verzeichnisse "
                     "aelterer Paketlaeufe bis auf die drei neuesten, die "
                     "noch angehaltene oder fehlgeschlagene Feeds enthalten. "
                     "Haelt jeder Lauf diese Maschine weiter an, ist dieser "
                     "Stand mit dem Beginn des vierten Paketlaufs nach diesem "
                     "fort; dann den Stand eines spaeteren Laufs freigeben.")
    else:
        lines.append("Den Stand eines Monatsbuilds entfernt kein "
                     "Aufraeumschritt: er bleibt, bis er freigegeben oder von "
                     "Hand geloescht wird.")
    return "\n".join(lines)


def _release_feeds(cfg: Config, build_id: str, feed_dir: Path,
                   results: list[MachineArtifacts], today: date,
                   state: BuildState, staging: dict[str, str] | None = None,
                   unreported: list[str] | None = None
                   ) -> dict[str, tuple[str, GuardResult | None]]:
    """Release the staged feed of every built machine on its own.

    Everything from the staging copy to the pointer check belongs to one
    machine: a RuntimeError, OSError or ValueError (decoding errors
    included) fails that machine with an issue and the others go on; only
    RunAborted stops the run. staging names the machines whose feed could
    not be copied out of the build. An issue that cannot be opened is
    added to unreported. Returns per machine the status (released,
    unchanged, held, failed) and the guard result when there is one.
    """
    staging = staging or {}
    unreported = [] if unreported is None else unreported
    packages = run_mode(state.read()) == "packages"
    # The build host's own image server key; neither image nor feed may
    # carry it. Never printed. A key that cannot be read fails every
    # machine below.
    secret: bytes | None = None
    secret_error = ""
    try:
        secret = local_service_key(cfg)
    except RuntimeError as exc:
        secret_error = str(exc)
    feeds: dict[str, tuple[str, GuardResult | None]] = {}
    for artefacts in results:
        machine = artefacts.machine
        # Issues are found again by a key of line, machine and reason, so
        # two machines never share one.
        issue_key = f"{cfg.feed_line}/{machine}"
        result: GuardResult | None = None
        extra: dict = {}
        try:
            if machine in staging:
                raise RuntimeError(staging[machine])
            source = feed_dir / machine
            if not source.is_dir():
                raise RuntimeError(f"Feed-Staging fuer {machine} fehlt: {source}")
            verify_image_feed(artefacts.assets[0], image_feed_url(cfg, machine),
                              {p.name for p in source.iterdir() if p.is_dir()})
            if secret_error:
                raise RuntimeError(secret_error)
            # The online flash of the image and of every box that takes
            # this feed's update file asks the release page.
            verify_image_update(artefacts.assets[0], cfg.image_update_url,
                                update_manifest_name(machine), secret)
            if artefacts.manifest.get("machine") != machine:
                raise RuntimeError(f"Manifest von {machine} nennt die Maschine "
                                   f"{artefacts.manifest.get('machine')!r}")
            verify_feed_update(source, cfg.image_update_url,
                               update_manifest_name(machine))
            verify_feed_secret(source, secret)
            status, result = release_feed(cfg, machine, build_id, source, today,
                                          secret)
        except RunAborted:
            raise
        except (RuntimeError, OSError, ValueError) as exc:
            # rsync and the HTTP checks quote what they were given, URLs
            # with credentials included.
            error = mask_credentials(str(exc))
            status, extra = "failed", {"error": error}
        if status == "held":
            extra = {"fingerprint": result.fingerprint,
                     "findings": [asdict(f) for f in result.findings]}
        recorded = (build_id if status == "released"
                    else _released_generation(cfg, machine))
        # A failed feed may be recorded locally without being online.
        key = "recorded_generation" if status == "failed" else "generation"
        state.update_machine(machine, feed=status, **{key: recorded},
                             changes=len(result.changes) if result else 0,
                             **extra)
        feeds[machine] = (status, result)
        if status == "failed":
            # One issue per machine: the message names generations and
            # changes from run to run, the failure does not.
            body = f"Lauf `{build_id}`.\n\n{_public(cfg, extra['error'])}"
            _report_issue(cfg, state, unreported, machine,
                          f"[feed] {machine} fehlgeschlagen", body,
                          issue_fingerprint(issue_key, "feed fehlgeschlagen"))
        elif status == "held":
            held_fp = result.fingerprint
            _report_issue(cfg, state, unreported, machine,
                          f"[feed] {machine} angehalten",
                          _held_issue(machine, build_id, result, packages),
                          issue_fingerprint(issue_key, f"angehalten {held_fp}"))
    return feeds


def _released_generation(cfg: Config, machine: str) -> str:
    """The generation the store last recorded; "" when it cannot tell."""
    try:
        return FeedStore(cfg.feed_state_dir / machine).released_generation()
    except RunAborted:
        raise
    except (RuntimeError, OSError, ValueError):
        return ""


def _feed_line(machine: str, entry: dict) -> str:
    """One machine's feed status as the run state recorded it."""
    line = f"{machine}: {entry.get('feed', '?')}"
    if entry.get("recorded_generation"):
        line += f", aufgezeichnete Generation {entry['recorded_generation']}"
    elif entry.get("generation"):
        line += f", Generation {entry['generation']}"
    if entry.get("error"):
        line += f" - {entry['error']}"
    if entry.get("fingerprint"):
        line += f" (Fingerabdruck {entry['fingerprint']})"
    return line


def _archive_lines(build_id: str, error: str) -> list[str]:
    """Mail lines for a release that could not be archived."""
    if not error:
        return []
    return ["", "Archivieren fehlgeschlagen (das Release bleibt, wie es ist):",
            f"  {error}", "Nachholen:", "", f"    {finish_command(build_id)}"]


def _cleanup_lines(cleanup: list[str]) -> list[str]:
    """Mail lines for what could not be removed; none when all went."""
    if not cleanup:
        return []
    return ["", "Aufraeumen fehlgeschlagen (Feeds und Release bleiben, wie "
                "sie sind):", *(f"  {error}" for error in cleanup)]


def _unreported_lines(unreported: list[str]) -> list[str]:
    """Mail lines for issues that could not be opened; none when all were."""
    if not unreported:
        return []
    return ["", "Benachrichtigungen fehlgeschlagen:",
            *(f"  {error}" for error in unreported)]


def _cleanup_state(cleanup: list[str]) -> dict:
    return {"cleanup_errors": cleanup} if cleanup else {}


def _note_cleanup(run_dir: Path, cleanup: list[str]) -> None:
    """Keep what could not be removed in the run's cleanup.log."""
    if not cleanup:
        return
    try:
        (run_dir / "cleanup.log").write_text(
            "".join(f"{error}\n" for error in cleanup), encoding="utf-8")
    except OSError:
        pass  # the state and the mail carry the same lines


def _feed_summary(state: BuildState) -> str:
    machines = state.read()["machines"]
    return "\n".join(_feed_line(machine, entry)
                     for machine, entry in sorted(machines.items())
                     if "feed" in entry)


def _packages_mail(build_id: str,
                   feeds: dict[str, tuple[str, GuardResult | None]],
                   build_failed: list[str], state: BuildState,
                   cleanup: list[str] | None = None,
                   unreported: list[str] | None = None) -> str:
    """Per machine the feed status, its generation and what changed."""
    machines = state.read()["machines"]
    lines = [f"Paketlauf {build_id}", ""]
    for machine in build_failed:
        lines += [f"{machine}: Build fehlgeschlagen", ""]
    for machine, (status, result) in sorted(feeds.items()):
        entry = machines.get(machine, {"feed": status})
        lines.append(_feed_line(machine, entry))
        changes = list(result.changes) if result else []
        for change in changes[:MAIL_CHANGES]:
            lines.append(f"  {change.package} {change.old or '(neu)'} -> "
                         f"{change.new}")
        if len(changes) > MAIL_CHANGES:
            lines.append(f"  ... und {len(changes) - MAIL_CHANGES} weitere")
        lines.append("")
    lines += _cleanup_lines(cleanup or [])
    lines += _unreported_lines(unreported or [])
    return "\n".join(lines)


# --- artefact directories -----------------------------------------------------

def _notes_baselines(cfg: Config, ok_results: list[MachineArtifacts],
                     tag: str, dry_run: bool
                     ) -> tuple[dict[str, Baseline] | None, dict]:
    """What each released box is compared with in the notes, and why.

    The baseline is the release boxes got last, as GitHub lists it: the
    archive also keeps runs that stayed drafts, and only GitHub knows
    which draft was published by hand later. A dry run builds nothing and
    asks nothing. The second value goes into the state of the publish
    phase: per box the tag compared with, or the reason there is none.
    """
    if dry_run:
        return None, {}
    releases, error = published_releases(cfg)
    machines = [m.machine for m in cfg.machines]
    baselines = {r.machine: find_baseline(r.machine, machines, releases,
                                          cfg.archive_root, tag,
                                          cfg.artifacts_dir)
                 for r in ok_results}
    record = {"notes_baseline": {
        machine: (base.release.tag if not base.reason else
                  f"{base.reason}:{base.release.tag}" if base.release else
                  base.reason)
        for machine, base in baselines.items()}}
    if releases is None:
        record["notes_baseline_error"] = error
    return baselines, record


def _published_files(artefact_dir: Path, ok_results: list[MachineArtifacts],
                     assets: list[Path]) -> list[Path]:
    """The release assets plus the records of the machines that got them.

    Per released machine: its manifests, package list, sections and log
    scan report, as far as they exist. Nothing of a machine without an
    image in the release.
    """
    files = list(assets)
    for result in ok_results:
        if result.package_manifest:
            files.append(result.package_manifest)
        files += [path for name in (update_manifest_name(result.machine),
                                    f"packages-{result.machine}.txt",
                                    f"sections-{result.machine}.txt",
                                    f"build-log-scan-{result.machine}.md",
                                    f"build-log-scan-{result.machine}.env")
                  if (path := artefact_dir / name).is_file() and path not in files]
    return files


def _archive(cfg: Config, build_id: str, results: list[MachineArtifacts],
             assets: list[Path]) -> str:
    """Archive a release that is out; return what went wrong, else "".

    A failed copy is reported, never raised: it does not undo the release.
    The files are still where they were built, and find_baseline reads the
    package lists there.
    """
    images = cfg.artifacts_dir / build_id / "images"
    try:
        archive_release(cfg, build_id,
                        _published_files(images, results, assets))
    except OSError as exc:
        return str(exc)
    return ""


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _removed(paths, parent: Path | None = None) -> list[str]:
    """Remove paths, then parent when it is empty; return what failed.

    A removal that fails is reported, never raised: it must not undo or
    hide a feed that is online or stop the release of other machines.
    """
    errors = []
    for path in paths:
        try:
            _remove(path)
        except OSError as exc:
            errors.append(f"{path}: {exc}")
    if parent is not None:
        try:
            if not any(parent.iterdir()):
                parent.rmdir()
        except OSError as exc:
            errors.append(f"{parent}: {exc}")
    return errors


def _drop_staged_feeds(feed_dir: Path,
                       feeds: dict[str, tuple[str, GuardResult | None]]
                       ) -> list[str]:
    """Remove the staged feeds that are online; held or failed ones stay.

    Returns what could not be removed.
    """
    try:
        if not feed_dir.is_dir():
            return []
        online = [staged for staged in sorted(feed_dir.iterdir())
                  if feeds.get(staged.name, ("", None))[0] in FEED_OK]
    except OSError as exc:
        return [f"{feed_dir}: {exc}"]
    return _removed(online, feed_dir)


def _remove_run_artefacts(cfg: Config, build_id: str) -> list[str]:
    """Remove a packages-only run's artefacts except its kept staged feeds.

    Returns what could not be removed.
    """
    root = cfg.artifacts_dir / build_id
    try:
        if not root.is_dir() or root.is_symlink():
            return []
        paths = [path for path in sorted(root.iterdir()) if path.name != "feed"]
    except OSError as exc:
        return [f"{root}: {exc}"]
    return _removed(paths, root)


def _state_mode(cfg: Config, build_id: str) -> str | None:
    """Mode of the run build_id from its state file; None when unknown."""
    try:
        data = json.loads((cfg.state_dir / f"{build_id}.json")
                          .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return run_mode(data) if isinstance(data, dict) else None


def _prune_old_runs(cfg: Config, build_id: str) -> list[str]:
    """Remove artefact directories of older packages-only runs and rollbacks.

    Only real directories directly below artifacts_dir that are named by a
    build id: those whose state file says "packages", and those a rollback
    that failed left with ROLLBACK_STAGE in them. The newest
    KEEP_PACKAGE_RUNS of each kind stay. Returns what could not be removed.
    """
    root = cfg.artifacts_dir
    kinds: dict[str, list[Path]] = {"packages": [], "rollback": []}
    try:
        if not root.is_dir():
            return []
        for path in sorted(root.iterdir()):
            if (path.name == build_id or not is_build_id(path.name)
                    or not path.is_dir() or path.is_symlink()):
                continue
            if (path / ROLLBACK_STAGE).is_file():
                kinds["rollback"].append(path)
            elif _state_mode(cfg, path.name) == "packages":
                kinds["packages"].append(path)
    except OSError as exc:
        return [f"{root}: {exc}"]
    return _removed(path for paths in kinds.values()
                    for path in paths[:max(len(paths) - KEEP_PACKAGE_RUNS, 0)])


def _run_locked(cfg: Config, today: date, kind: str, dry_run: bool,
                keep_draft: bool, packages_only: bool) -> int:
    """run() once it has the run lock: every failure is recorded and mailed."""
    build_id = new_build_id()
    state = BuildState(cfg.state_dir, build_id,
                       mode="packages" if packages_only else "image")
    run_dir = cfg.runs_dir / build_id
    run_dir.mkdir(parents=True, exist_ok=True)

    try:
        return _run_phases(cfg, today, state, run_dir, build_id,
                           dry_run, keep_draft, packages_only)
    except Exception as exc:
        # Without this the run just dies: the state file keeps claiming
        # "running", nobody is told, and the traceback goes wherever
        # stdout happened to point, which was a tmpfs here.
        (run_dir / "error.log").write_text(traceback.format_exc(),
                                           encoding="utf-8")
        error = mask_credentials(str(exc))
        state.fail_running(error)
        body = (f"Lauf {build_id} brach ab:\n\n{error}\n\n"
                f"Vollstaendiger Traceback: {run_dir / 'error.log'}")
        recorded = state.read()
        if release_gap(recorded) == "release":
            body += (f"\n\nGebaut ist er; nur das Release "
                     f"{recorded['release']['tag']} ist nicht fertig. Ohne "
                     f"neuen Bau fertigstellen:\n\n"
                     f"    {finish_command(build_id)}\n")
        # A run that was told to stop gets killed soon: it has the time for
        # one attempt, not for the pauses.
        _report_mail(cfg, state, mail_subject(f"{kind} abgebrochen"), body,
                     once=isinstance(exc, RunAborted))
        return 1


def run(cfg: Config, today: date, dry_run: bool = False,
        keep_draft: bool = False, packages_only: bool = False) -> int:
    """One complete run. Returns a process exit code.

    packages_only releases the machines' feeds and stops before any image
    release. A run that finds the run lock taken builds nothing and leaves
    no state; that goes out by mail, since its timer starts it only once.
    A dry run, which nobody waits for, just prints it.
    """
    kind = "Paketlauf" if packages_only else "Monatsbuild"
    try:
        with acquire_lock(cfg.state_dir):
            return _run_locked(cfg, today, kind, dry_run, keep_draft,
                               packages_only)
    except LockHeld as exc:
        print(exc, file=sys.stderr)
        if not dry_run:
            deliver_mail(cfg, mail_subject(f"{kind} nicht gestartet"),
                         f"{exc}\n\nEin anderer Lauf oder ein Befehl wie "
                         f"\"tuxbox-release publish\" hat sie. Dieser Lauf "
                         f"hat nichts gebaut und nichts veroeffentlicht; "
                         f"sobald sie frei ist, neu starten.")
        return 1
