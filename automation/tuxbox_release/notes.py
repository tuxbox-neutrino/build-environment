"""Release notes built from the image manifest."""
from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from datetime import datetime

from pathlib import Path

from .collect import IMAGE_SUFFIXES, MachineArtifacts
from .publish import CALL_TIMEOUT, PublishedRelease, machine_of_asset

#: GitHub rejects release bodies beyond this many characters.
MAX_BODY = 125000
#: The guide to the feed for whoever runs a box, relative to the built tree.
FEED_GUIDE = "docs/de/PACKAGE_FEED.md"
#: Section of a package that no feed index and no archived run knows.
UNKNOWN_SECTION = "unbekannt"


def read_package_list(manifest: Path) -> dict[str, str]:
    """Package name -> version from a Yocto image manifest.

    The image manifest ("<image>.tuxbox.manifest") sits next to the image
    and lists "<package> <arch> <version>" per line. It is written by every
    build, unlike buildhistory, which has to be enabled explicitly and is
    not active here.
    """
    versions: dict[str, str] = {}
    if not manifest.exists():
        return versions
    for line in manifest.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) >= 3:
            versions[parts[0]] = parts[2]
    return versions


def write_package_list(packages: dict[str, str], dest: Path, machine: str) -> Path:
    """Keep this run's package set; once its release is published, later
    runs count their package changes against it."""
    target = dest / f"packages-{machine}.txt"
    target.write_text(
        "\n".join(f"{name} {version}" for name, version in sorted(packages.items())) + "\n",
        encoding="utf-8")
    return target


def write_package_sections(sections: dict[str, str], dest: Path, machine: str) -> Path:
    """Keep this run's sections so a later run can place removed packages.

    A package dropped from the image is usually gone from the next feed as
    well, so its section is only known from the run it was still built in.
    """
    target = dest / f"sections-{machine}.txt"
    target.write_text(
        "".join(f"{name}\t{section}\n" for name, section in sorted(sections.items())),
        encoding="utf-8")
    return target


def _read_package_file(path: Path) -> dict[str, str]:
    """A list written by write_package_list; ValueError for any other."""
    versions: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        name, _, version = line.strip().partition(" ")
        if name and not version.strip():
            raise ValueError(f"no version for {name} in {path.name}")
        if name:
            versions[name] = version
    return versions


def read_sections_file(path: Path) -> dict[str, str]:
    """The sections write_package_sections kept; {} without the file."""
    sections: dict[str, str] = {}
    if not path.exists():
        return sections
    for line in path.read_text(encoding="utf-8").splitlines():
        name, _, section = line.partition("\t")
        if name:
            sections[name] = section
    return sections


@dataclass(frozen=True)
class Baseline:
    """What the package changes of one box are counted against.

    reason is "" when release is the published release whose run gave
    packages and sections; "first" when no published release carries an
    image of the box; "no-archive" when no copy of the run of release is
    left, or none with its package list; "unreadable" when a copy could
    not be read and no other took its place; "lookup" when the list of
    releases could not be fetched.
    """
    release: PublishedRelease | None
    packages: dict[str, str]
    sections: dict[str, str]
    reason: str


def _lists_of_run(machine: str, images: list[str], root: Path,
                  below: str = "") -> tuple[dict[str, str],
                                            dict[str, str]] | None:
    """Packages and sections of the newest run that built one of images.

    Each directory in root is a run; its files lie in it, or in below. One
    that starts with a dot is a copy still being made. None when no run
    has such an image or the newest one lacks the package list; OSError
    or ValueError when that list cannot be read or is empty.
    """
    runs = sorted(run / below for run in root.iterdir()
                  if not run.name.startswith(".") and
                  any((run / below / name).is_file() for name in images)) \
        if root.is_dir() else []
    if not runs or not (runs[-1] / f"packages-{machine}.txt").exists():
        return None
    packages = _read_package_file(runs[-1] / f"packages-{machine}.txt")
    if not packages:
        # An empty list would count every package as new.
        raise ValueError(f"no package in the list of {machine}")
    return packages, read_sections_file(runs[-1] / f"sections-{machine}.txt")


def find_baseline(machine: str, machines: list[str],
                  releases: list[PublishedRelease] | None,
                  archive_root: Path, exclude_tag: str,
                  artifacts_dir: Path | None = None) -> Baseline:
    """The baseline of machine: the image boxes got last.

    That is the newest of releases (published ones, newest first) that
    carries an image of machine, leaving out exclude_tag, the release this
    run publishes. The archive also keeps runs that stayed drafts, so the
    run is found by the file name of that image, which carries the build
    time; with several matching runs the newest wins. A run whose copy is
    missing or unusable is read where it was built, below artifacts_dir:
    archiving can fail after the release went out. Reading errors never
    escape: a box without numbers is better than a month without release.
    """
    if releases is None:
        return Baseline(None, {}, {}, "lookup")
    for release in releases:
        if release.tag == exclude_tag:
            continue
        images = [name for name in release.assets
                  if name.endswith(IMAGE_SUFFIXES) and
                  machine_of_asset(name, machines) == machine]
        if images:
            break
    else:
        return Baseline(None, {}, {}, "first")
    places = [(archive_root, "")]
    if artifacts_dir is not None:
        places.append((artifacts_dir, "images"))
    reason = "no-archive"
    for root, below in places:
        try:
            lists = _lists_of_run(machine, images, Path(root), below)
        except (OSError, ValueError):
            reason = "unreadable"
            continue
        if lists is not None:
            return Baseline(release, *lists, "")
    return Baseline(release, {}, {}, reason)


def package_diff(previous: dict[str, str], current: dict[str, str]) -> dict:
    """What changed between two package sets."""
    changed = {
        name: (previous[name], current[name])
        for name in sorted(set(previous) & set(current))
        if previous[name] != current[name]
    }
    added = {name: current[name] for name in sorted(set(current) - set(previous))}
    removed = {name: previous[name] for name in sorted(set(previous) - set(current))}
    return {"changed": changed, "added": added, "removed": removed}


def section_counts(diff: dict, sections: dict[str, str]) -> dict[str, dict[str, int]]:
    """How many packages changed, arrived or left, per IPK section."""
    counts: dict[str, dict[str, int]] = {}
    for kind in ("changed", "added", "removed"):
        for name in diff[kind]:
            section = sections.get(name) or UNKNOWN_SECTION
            entry = counts.setdefault(section, {"changed": 0, "added": 0, "removed": 0})
            entry[kind] += 1
    return counts


def fetch_appimage(repo: str, token: str) -> dict | None:
    """Ask another repository for its newest AppImage release.

    Everything here is best effort. The reference is a courtesy to the
    reader, not part of the release, so no failure of this lookup may
    reach the caller.
    """
    if not repo:
        return None
    try:
        result = subprocess.run(
            ["gh", "release", "view", "--repo", repo,
             "--json", "tagName,url,publishedAt,assets"],
            capture_output=True, text=True, check=False,
            env=dict(os.environ, GH_TOKEN=token), timeout=CALL_TIMEOUT)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return parse_appimage_release(result.stdout)


def parse_appimage_release(raw: str) -> dict | None:
    """Pick the AppImage out of another repository's release, or None.

    The PC build lives in its own repository and follows its own schedule,
    so the monthly release only points at it. Anything unparseable, empty
    or without an AppImage asset yields None: a side note must never be
    able to fail the build.
    """
    try:
        data = json.loads(raw)
        assets = [a["name"] for a in data.get("assets", [])
                  if a.get("name", "").endswith(".AppImage")]
        if not assets:
            return None
        return {
            "asset": assets[0],
            "url": data["url"],
            "published": str(data.get("publishedAt", ""))[:10],
        }
    except (ValueError, KeyError, TypeError):
        return None


def source_url(repo: str, commit: str) -> str:
    """The build system's tree at the commit that was built.

    Linked instead of attached: whoever wants the source state can browse
    or clone it there, and the release carries only what goes on a box.
    """
    return f"https://github.com/{repo}/tree/{commit}"


#: Columns of the download table: heading and the file suffixes it shows,
#: the first one found wins.
DOWNLOAD_COLUMNS = (
    ("Image", IMAGE_SUFFIXES),
    ("Recovery", ("_recovery_emmc.zip",)),
)


def _short_name(suffix: str) -> str:
    """"_multi.zip" -> "multi.zip", "_recovery_emmc.zip" -> "recovery_emmc.zip"."""
    return suffix.lstrip("_")


def _megabytes(size: int) -> str:
    megabytes = size / 1e6
    return f"{megabytes:.1f} MB" if megabytes < 10 else f"{megabytes:.0f} MB"


def _download_url(release_repo: str, tag: str, name: str) -> str:
    return f"https://github.com/{release_repo}/releases/download/{tag}/{name}"


def _download_cell(result: MachineArtifacts, suffixes: tuple[str, ...],
                   release_repo: str, tag: str) -> str:
    """Link and size of the first matching file, or a dash if the box has none."""
    for suffix in suffixes:
        asset = next((a for a in result.assets if a.name.endswith(suffix)), None)
        if asset is None:
            continue
        cell = (f"[{_short_name(suffix)}]({_download_url(release_repo, tag, asset.name)})"
                if release_repo else f"`{_short_name(suffix)}`")
        if asset.exists():
            cell += f" · {_megabytes(asset.stat().st_size)}"
        return cell
    return "–"


def _build_time(stamp: str) -> datetime | None:
    """Yocto's build_date (YYYYmmddHHMMSS, UTC) as a datetime, if it is one."""
    try:
        return datetime.strptime(str(stamp), "%Y%m%d%H%M%S")
    except ValueError:
        return None


def _german_date(iso_day: str) -> str:
    try:
        return datetime.strptime(iso_day, "%Y-%m-%d").strftime("%d.%m.%Y")
    except ValueError:
        return iso_day


#: The sentence for a release whose boxes all match their baseline.
NO_CHANGES = "Keine Paketänderungen gegenüber dem letzten veröffentlichten Image."
#: Why a box has no numbers, as the page says it below the table.
_WITHOUT_BASELINE = {
    "first": "Für {names} ist es das erste veröffentlichte Image.",
    "no-archive": "Für {names} fehlt die Paketliste von `{tag}`; kein Vergleich.",
    "unreadable": "Für {names} ließ sich die Paketliste von `{tag}` nicht "
                  "lesen; kein Vergleich.",
    "lookup": "Die veröffentlichten Releases ließen sich nicht abfragen; "
              "kein Vergleich.",
}


def _german_list(names: list[str]) -> str:
    return (", ".join(names[:-1]) + " und " + names[-1]
            if len(names) > 1 else "".join(names))


def _compared_with(order: list[str], baselines: dict,
                   labels: dict[str, str]) -> list[str]:
    """The releases the counts are against, with their boxes if several."""
    boxes: dict[PublishedRelease, list[str]] = {}
    for machine in order:
        baseline = baselines.get(machine)
        if baseline is not None and baseline.reason == "":
            boxes.setdefault(baseline.release, []).append(
                labels.get(machine, machine))
    if not boxes:
        return []
    parts = [f"[`{release.tag}`]({release.url}) vom "
             f"{_german_date(release.published)}"
             + (f" ({', '.join(names)})" if len(boxes) > 1 else "")
             for release, names in boxes.items()]
    return [f"Verglichen mit {_german_list(parts)}.", ""]


def _changes_row(label: str, diff: dict, sections: dict[str, str]) -> str:
    counts = section_counts(diff, sections)
    ranked = sorted(counts.items(),
                    key=lambda item: (-sum(item[1].values()), item[0]))
    by_section = " · ".join(f"{name} {sum(count.values())}"
                            for name, count in ranked) or "–"
    return (f"| {label} | {len(diff['changed'])} | {len(diff['added'])} "
            f"| {len(diff['removed'])} | {by_section} |")


def _changes_table(order: list[str], package_diffs: dict[str, dict],
                   sections: dict[str, dict[str, str]],
                   labels: dict[str, str],
                   baselines: dict | None = None) -> list[str]:
    """One row per box, so more boxes add rows and never columns.

    With baselines every box in them gets a row; a box without a baseline
    shows dashes and a sentence below says why. "No changes" is only
    claimed when every box was compared and none changed.
    """
    empty = {"changed": {}, "added": {}, "removed": {}}
    head = ["| Box | Aktualisiert | Neu | Entfernt | nach Section |",
            "|---|---:|---:|---:|---|"]
    if baselines is None:
        if not any(any(diff.values()) for diff in package_diffs.values()):
            return [NO_CHANGES]
        return head + [_changes_row(labels.get(m, m), package_diffs[m],
                                    sections.get(m, {}))
                       for m in order if m in package_diffs]
    boxes = [m for m in order if m in baselines]
    if all(baselines[m].reason == "" and
           not any(package_diffs.get(m, empty).values()) for m in boxes):
        return [NO_CHANGES]
    lines = head[:]
    missing: dict[tuple[str, str], list[str]] = {}
    for machine in boxes:
        label = labels.get(machine, machine)
        baseline = baselines[machine]
        if baseline.reason == "":
            lines.append(_changes_row(label, package_diffs.get(machine, empty),
                                      sections.get(machine, {})))
            continue
        lines.append(f"| {label} | – | – | – | – |")
        tag = baseline.release.tag if baseline.release else ""
        missing.setdefault((baseline.reason, tag), []).append(label)
    for (reason, tag), names in missing.items():
        lines += ["", _WITHOUT_BASELINE[reason].format(
            names=_german_list(names), tag=tag)]
    return lines


#: Why a box has no image in the release, as the page says it.
_WITHOUT_IMAGE = (
    ("failed", "**Nicht gebaut:** {names} – Build fehlgeschlagen."),
    ("held", "**Ohne Image:** {names} – der Paketfeed wurde angehalten und "
             "wartet auf eine Prüfung."),
    ("feed_failed", "**Ohne Image:** {names} – der Paketfeed ließ sich nicht "
                    "veröffentlichen."),
)


def render_notes(results: list[MachineArtifacts], tag: str,
                 package_diffs: dict[str, dict],
                 failed: list[str] | None = None,
                 appimage: dict | None = None,
                 source: str = "",
                 sections: dict[str, dict[str, str]] | None = None,
                 release_repo: str = "",
                 labels: dict[str, str] | None = None,
                 feed: str = "",
                 held: list[str] | None = None,
                 feed_failed: list[str] | None = None,
                 baselines: dict[str, Baseline] | None = None,
                 online_flash: bool = False) -> str:
    """The release page: downloads first, then what changed, details last.

    Written for whoever wants to flash a box. One row per box in every
    table, so a new box adds a row and never a column. Package changes are
    counted per IPK section rather than listed: a month can touch hundreds
    of packages, and a list of all of them buries the rest of the page.
    The package lists stay in the run archive. A box without an image is
    named with the reason: not built (failed), its feed held (held) or
    its feed not published (feed_failed). baselines says per box what
    package_diffs was counted against; without it the table shows
    package_diffs as given. online_flash says that the release carries
    the manifests the boxes' online flash asks for.
    """
    without_image = {"failed": failed or [], "held": held or [],
                     "feed_failed": feed_failed or []}
    sections = sections or {}
    labels = labels or {}
    first = results[0].manifest if results else {}
    built = _build_time(first.get("build_date", ""))
    lines = [f"Monatliches Neutrino-Image für Set-Top-Boxen, gebaut am {built:%d.%m.%Y}."
             if built else "Monatliches Neutrino-Image für Set-Top-Boxen.",
             "", "## Downloads", ""]

    if results:
        lines += ["| Box | " + " | ".join(head for head, _ in DOWNLOAD_COLUMNS) + " |",
                  "|---" * (len(DOWNLOAD_COLUMNS) + 1) + "|"]
        for result in results:
            cells = [_download_cell(result, suffixes, release_repo, tag)
                     for _, suffixes in DOWNLOAD_COLUMNS]
            lines.append(f"| {labels.get(result.machine, result.machine)} | "
                         + " | ".join(cells) + " |")
    else:
        lines.append("Keine Images gebaut.")
    for reason, text in _WITHOUT_IMAGE:
        if without_image[reason]:
            names = ", ".join(labels.get(machine, machine)
                              for machine in without_image[reason])
            lines += ["", text.format(names=names)]

    hint = "**Image** ist der normale Download."
    if any(a.name.endswith("_recovery_emmc.zip") for r in results for a in r.assets):
        hint += (" Das **Recovery**-Paket wird nur gebraucht, wenn die Box ihr "
                 "Multiboot-Menü nicht mehr erreicht oder sich die Partitionierung "
                 "ändert – es kann den gesamten Flash löschen.")
    sums = (f"[`SHA256SUMS`]({_download_url(release_repo, tag, 'SHA256SUMS')})"
            if release_repo else "`SHA256SUMS`")
    lines += ["", hint, "",
              f"Prüfsummen: {sums} – im Download-Ordner `sha256sum -c SHA256SUMS` ausführen."]
    if online_flash and results:
        lines += ["", "**Online-Flash:** Der Flash-Manager in Neutrino lädt das Image "
                      "des Release, das GitHub als `latest` führt (eine Vorabversion "
                      "nie), über dessen Datei `manifest-<box>.json`, mit "
                      "SHA256-Prüfung."]
    if feed:
        update = ("**Neu flashen ist nicht nötig**, wenn die Box schon mit einem "
                  "Image dieser Linie läuft: *System aktualisieren* in Neutrinos "
                  "Paketverwaltung (in der Shell `system-update`) bringt sie auf "
                  "den Paketstand dieses Images. Ob das so ist, zeigt "
                  "`/etc/opkg/base-feeds.conf` auf der Box: Die Adressen dort "
                  f"beginnen dann mit `{feed.rstrip('/')}/`. Eine Box mit einem "
                  "älteren Monatsimage schaut in den Feed ihres Monats und "
                  "bekommt aus der Linie nichts; sie wird einmal mit einem Image "
                  "der Linie geflasht.")
        if source:
            guide = source.replace("/tree/", "/blob/", 1) + "/" + FEED_GUIDE
            update += f" Mehr dazu: [Paketfeed einer Versionslinie]({guide})."
        lines += ["", f"Pakete für opkg: `{feed.rstrip('/')}/<box>/` – die Images sind "
                      "darauf eingestellt.",
                  "", update]
    lines += ["", "## Paketänderungen gegenüber dem letzten veröffentlichten "
              "Image", ""]
    order = [r.machine for r in results]
    order += sorted(set(package_diffs) - set(order))
    if baselines is not None:
        order += sorted(set(baselines) - set(order))
        lines += _compared_with(order, baselines, labels)
    lines += _changes_table(order, package_diffs, sections, labels, baselines)

    if appimage:
        # A separate build from a separate repository: linked, not copied,
        # so nobody mistakes it for part of this month's box images.
        lines += ["", "## Neutrino für den PC", "",
                  "Die AppImage-Variante läuft auf dem Rechner statt auf der Box und "
                  "wird getrennt aus einem eigenen Quellstand gebaut: "
                  f"[{appimage['asset']}]({appimage['url']}) "
                  f"(Stand {_german_date(appimage['published'])})."]

    revision = first.get("git_hash", "unbekannt")
    if source:
        repo_name = source.split("/tree/")[0].rsplit("/", 1)[-1]
        source_cell = f"[`{repo_name}@{revision}`]({source})"
    else:
        source_cell = f"`{revision}`"
    lines += ["", "## Build-Details", "", "| | |", "|---|---|",
              f"| Image-Version | `{results[0].image_version if results else 'unbekannt'}` |",
              f"| Quellstand | {source_cell} |",
              f"| Kanal | `{first.get('channel', 'release')}` |",
              f"| Gebaut | {built:%d.%m.%Y, %H:%M} UTC |" if built
              else f"| Gebaut | {first.get('build_date', 'unbekannt')} |",
              ""]

    body = "\n".join(lines)
    if len(body) > MAX_BODY:
        body = body[:MAX_BODY - 90].rstrip() + \
            "\n\n… gekürzt; die vollständigen Paketlisten liegen im Archiv des Laufs.\n"
    return body
