import subprocess

import pytest
from pathlib import Path
from tuxbox_release.notes import (parse_appimage_release, package_diff,
                                  fetch_appimage, source_url, section_counts,
                                  write_package_sections,
                                  render_notes, read_package_list,
                                  write_package_list)
from tuxbox_release.collect import MachineArtifacts
from tuxbox_release.notes import Baseline, find_baseline
from tuxbox_release.publish import PublishedRelease


def artifacts(machine="hd51", version="4.0.35.501") -> MachineArtifacts:
    return MachineArtifacts(
        machine=machine, image_version=version, assets=[],
        manifest={"image_version": version, "git_hash": "277d6b8",
                  "build_date": "2026-10-01", "channel": "release"},
    )


def test_reads_the_yocto_image_manifest(tmp_path):
    m = tmp_path / "img.tuxbox.manifest"
    m.write_text("alsa-conf cortexa15hf-neon-vfpv4 1.2.6.1-r0\n"
                 "alsa-topology-conf all 1.2.5.1-r0\n")
    assert read_package_list(m) == {"alsa-conf": "1.2.6.1-r0",
                                    "alsa-topology-conf": "1.2.5.1-r0"}


def test_missing_manifest_is_empty_not_an_error(tmp_path):
    assert read_package_list(tmp_path / "nope.manifest") == {}


def test_diff_reports_added_removed_and_changed():
    diff = package_diff({"a": "1.0", "b": "2.0"}, {"a": "1.1", "c": "3.0"})
    assert diff["changed"] == {"a": ("1.0", "1.1")}
    assert diff["added"] == {"c": "3.0"}
    assert diff["removed"] == {"b": "2.0"}


def test_identical_package_sets_produce_no_entries():
    assert package_diff({"a": "1.0"}, {"a": "1.0"}) == {"changed": {}, "added": {}, "removed": {}}


def test_notes_name_every_machine_and_the_commit():
    notes = render_notes([artifacts("hd51"), artifacts("hd60")], "v4.0.35.501-2026.10", {})
    assert "hd51" in notes and "hd60" in notes
    assert "277d6b8" in notes and "4.0.35.501" in notes


def test_failed_machine_is_named_in_the_notes():
    notes = render_notes([artifacts("hd51")], "v1-2026.10", {}, failed=["hd60"])
    assert "hd60" in notes and "nicht gebaut" in notes.lower()


def test_first_run_without_previous_data_says_so():
    notes = render_notes([artifacts()], "v1-2026.10",
                         {"hd51": {"changed": {}, "added": {}, "removed": {}}})
    assert "Keine Paketänderungen" in notes


def test_notes_stay_within_github_release_limit():
    huge = {"changed": {f"pkg{i}": ("1.0", "1.1") for i in range(5000)},
            "added": {}, "removed": {}}
    notes = render_notes([artifacts()], "v1-2026.10", {"hd51": huge})
    assert len(notes) < 125000


# --- package changes are counted per IPK section, not listed --------------

def test_changes_are_counted_per_section():
    diff = {"changed": {"neutrino": ("1", "2"), "tuxcal": ("1", "2")},
            "added": {"satfind": "1"}, "removed": {"oldlib": "1"}}
    sections = {"neutrino": "libs", "tuxcal": "neutrino-plugin",
                "satfind": "neutrino-plugin", "oldlib": "libs"}
    assert section_counts(diff, sections) == {
        "libs": {"changed": 1, "added": 0, "removed": 1},
        "neutrino-plugin": {"changed": 1, "added": 1, "removed": 0},
    }


def test_a_package_without_a_known_section_is_still_counted():
    diff = {"changed": {"mystery": ("1", "2")}, "added": {}, "removed": {}}
    assert section_counts(diff, {}) == {
        "unbekannt": {"changed": 1, "added": 0, "removed": 0}}


def test_the_notes_count_changes_without_naming_packages():
    # Hundreds of names made the release page unreadable; the counts per
    # section say what kind of change a month brought.
    diff = {"changed": {f"pkg{i}": ("1.0", "1.1") for i in range(300)},
            "added": {"newpkg": "1"}, "removed": {}}
    sections = {f"pkg{i}": ("libs" if i % 2 else "devel") for i in range(300)}
    sections["newpkg"] = "neutrino-plugin"
    notes = render_notes([artifacts()], "v1-2026.10", {"hd51": diff},
                         sections={"hd51": sections})
    assert "pkg1" not in notes and "newpkg" not in notes
    assert "| hd51 | 300 | 1 | 0 | devel 150 · libs 150 · neutrino-plugin 1 |" in notes
    assert len(notes) < 2500


def test_the_busiest_section_comes_first():
    diff = {"changed": {"a": ("1", "2"), "b": ("1", "2"), "c": ("1", "2")},
            "added": {}, "removed": {}}
    notes = render_notes([artifacts()], "v1-2026.10", {"hd51": diff},
                         sections={"hd51": {"a": "x11", "b": "libs", "c": "libs"}})
    assert notes.index("libs 2") < notes.index("x11 1")


# --- the baseline is the last published image of each box ---------------

MACHINES = ["hd51", "hd60", "h7"]


def _img(machine: str, stamp: str) -> str:
    return f"tuxbox-image-{machine}-4.0.35.514-{stamp}_multi.zip"


def _pub(tag: str, day: str, *assets: str) -> PublishedRelease:
    return PublishedRelease(tag, day, f"https://github.invalid/{tag}", assets)


def _archive_run(root: Path, build_id: str, images: list[str],
                 packages: dict | None = None, sections: dict | None = None,
                 machine: str = "hd51") -> Path:
    """One run as archive_release leaves it: images and package lists."""
    run = root / build_id
    run.mkdir(parents=True)
    for name in images:
        (run / name).write_bytes(b"image")
    if packages is not None:
        write_package_list(packages, run, machine)
    if sections is not None:
        write_package_sections(sections, run, machine)
    return run


def test_baseline_is_the_newest_release_with_an_image_of_the_box(tmp_path):
    _archive_run(tmp_path, "20261101T090000Z", [_img("hd51", "1101")], {"a": "1"})
    _archive_run(tmp_path, "20261201T090000Z", [_img("hd51", "1201")], {"a": "2"})
    releases = [_pub("v-2026.12", "2026-12-01", _img("hd51", "1201"), "SHA256SUMS"),
                _pub("v-2026.11", "2026-11-01", _img("hd51", "1101"))]
    assert find_baseline("hd51", MACHINES, releases, tmp_path, "v-2027.01") == \
        Baseline(releases[0], {"a": "2"}, {}, "")


def test_baseline_skips_the_tag_of_this_run(tmp_path):
    # A second run in a month finds its own tag already published.
    _archive_run(tmp_path, "20261101T090000Z", [_img("hd51", "1101")], {"a": "1"})
    _archive_run(tmp_path, "20261201T090000Z", [_img("hd51", "1201")], {"a": "2"})
    releases = [_pub("v-2026.12", "2026-12-01", _img("hd51", "1201")),
                _pub("v-2026.11", "2026-11-01", _img("hd51", "1101"))]
    base = find_baseline("hd51", MACHINES, releases, tmp_path, "v-2026.12")
    assert base.release == releases[1] and base.packages == {"a": "1"}


def test_baseline_falls_back_to_an_older_release_for_a_missing_box(tmp_path):
    _archive_run(tmp_path, "20261101T090000Z",
                 [_img("hd51", "1101"), _img("hd60", "1101")], {"a": "1"})
    releases = [_pub("v-2026.12", "2026-12-01", _img("hd60", "1201")),
                _pub("v-2026.11", "2026-11-01", _img("hd51", "1101"),
                     _img("hd60", "1101"))]
    base = find_baseline("hd51", MACHINES, releases, tmp_path, "v-2027.01")
    assert base.release == releases[1] and base.packages == {"a": "1"}


def test_an_image_of_a_longer_machine_name_is_no_baseline(tmp_path):
    _archive_run(tmp_path, "20261101T090000Z", [_img("hd51", "1101")], {"a": "1"})
    _archive_run(tmp_path, "20261201T090000Z", [_img("hd51-se", "1201")], {"a": "2"})
    releases = [_pub("v-new", "2026-12-01", _img("hd51-se", "1201")),
                _pub("v-old", "2026-11-01", _img("hd51", "1101"))]
    base = find_baseline("hd51", ["hd51", "hd51-se"], releases, tmp_path, "v")
    assert base.release == releases[1] and base.packages == {"a": "1"}


def test_baseline_without_any_release_is_first(tmp_path):
    assert find_baseline("hd51", MACHINES, [], tmp_path, "v") == \
        Baseline(None, {}, {}, "first")
    # A recovery image is no image boxes are flashed with.
    releases = [_pub("v-2026.12", "2026-12-01", _img("hd60", "1201"),
                     "tuxbox-image-hd51-4.0.35.514-1201_recovery_emmc.zip")]
    assert find_baseline("hd51", MACHINES, releases, tmp_path, "v").reason == "first"


def test_baseline_without_its_run_in_the_archive_is_no_archive(tmp_path):
    releases = [_pub("v-2026.12", "2026-12-01", _img("hd51", "1201"))]
    assert find_baseline("hd51", MACHINES, releases, tmp_path / "gone", "v") == \
        Baseline(releases[0], {}, {}, "no-archive")
    # The run is there, its package list is not.
    _archive_run(tmp_path, "20261201T090000Z", [_img("hd51", "1201")])
    assert find_baseline("hd51", MACHINES, releases, tmp_path, "v") == \
        Baseline(releases[0], {}, {}, "no-archive")


def test_an_unfinished_archive_copy_is_no_baseline(tmp_path):
    # archive_release writes under a dot-name until the copy is complete.
    _archive_run(tmp_path, ".20261201T090000Z.abcdefgh", [_img("hd51", "1201")],
                 {"a": "9"}, {"a": "half"})
    releases = [_pub("v-2026.12", "2026-12-01", _img("hd51", "1201"))]
    assert find_baseline("hd51", MACHINES, releases, tmp_path, "v").reason == \
        "no-archive"


def test_an_unreadable_package_list_is_unreadable(tmp_path):
    releases = [_pub("v-2026.12", "2026-12-01", _img("hd51", "1201"))]
    run = _archive_run(tmp_path, "20261201T090000Z", [_img("hd51", "1201")])
    (run / "packages-hd51.txt").write_bytes(b"neutrino \xff\xfe\n")
    assert find_baseline("hd51", MACHINES, releases, tmp_path, "v") == \
        Baseline(releases[0], {}, {}, "unreadable")
    # An empty list would count every package as new.
    (run / "packages-hd51.txt").write_text("\n")
    assert find_baseline("hd51", MACHINES, releases, tmp_path, "v").reason == \
        "unreadable"
    # A row without a version is no package list either.
    (run / "packages-hd51.txt").write_text("neutrino 1.0\nbusybox\n")
    assert find_baseline("hd51", MACHINES, releases, tmp_path, "v").reason == \
        "unreadable"
    (run / "packages-hd51.txt").unlink()
    (run / "packages-hd51.txt").mkdir()
    assert find_baseline("hd51", MACHINES, releases, tmp_path, "v").reason == \
        "unreadable"


def test_the_newest_matching_archive_run_wins(tmp_path):
    # A rerun whose prune failed leaves two images of a box in the release.
    _archive_run(tmp_path, "20261201T090000Z", [_img("hd51", "1201a")], {"a": "1"})
    _archive_run(tmp_path, "20261201T120000Z", [_img("hd51", "1201b")], {"a": "2"})
    releases = [_pub("v-2026.12", "2026-12-01", _img("hd51", "1201a"),
                     _img("hd51", "1201b"))]
    assert find_baseline("hd51", MACHINES, releases, tmp_path, "v").packages == \
        {"a": "2"}


def test_baseline_without_a_release_list_is_lookup(tmp_path):
    _archive_run(tmp_path, "20261201T090000Z", [_img("hd51", "1201")], {"a": "1"})
    assert find_baseline("hd51", MACHINES, None, tmp_path, "v") == \
        Baseline(None, {}, {}, "lookup")


def test_baseline_reads_packages_and_sections_of_that_run(tmp_path):
    # 07.12.: a draft run archived after the published one must not count.
    _archive_run(tmp_path, "20261201T153825Z", [_img("hd51", "20261201153825")],
                 {"a": "1", "gone": "1"}, {"gone": "x11"})
    _archive_run(tmp_path, "20261207T200129Z", [_img("hd51", "20261207200129")],
                 {"a": "2"}, {"a": "libs"})
    releases = [_pub("v4.0.35.514-2026.12", "2026-12-01",
                     _img("hd51", "20261201153825"))]
    base = find_baseline("hd51", MACHINES, releases, tmp_path,
                         "v4.0.35.526-2026.12")
    assert base.packages == {"a": "1", "gone": "1"}
    assert base.sections == {"gone": "x11"}


def _built_run(artifacts: Path, build_id: str, *args, **kw) -> Path:
    """One run where it was built: the same files, in images/ of its own
    directory."""
    return _archive_run(artifacts / build_id, "images", *args, **kw)


def test_a_run_that_is_not_in_the_archive_is_read_where_it_was_built(tmp_path):
    archive, artifacts = tmp_path / "archive", tmp_path / "artifacts"
    _archive_run(archive, "20261101T090000Z", [_img("hd51", "1101")], {"a": "1"})
    _built_run(artifacts, "20261101T090000Z", [_img("hd51", "1101")], {"a": "1"})
    _built_run(artifacts, "20261201T090000Z", [_img("hd51", "1201")], {"a": "2"},
               {"a": "libs"})
    releases = [_pub("v-2026.12", "2026-12-01", _img("hd51", "1201"))]
    assert find_baseline("hd51", MACHINES, releases, archive, "v",
                         artifacts) == \
        Baseline(releases[0], {"a": "2"}, {"a": "libs"}, "")
    assert find_baseline("hd51", MACHINES, releases, tmp_path / "gone", "v",
                         artifacts).packages == {"a": "2"}


@pytest.mark.parametrize("content", [None, b"", b"neutrino \xff\xfe\n"])
def test_an_archive_copy_without_a_usable_list_does_not_hide_the_run(tmp_path,
                                                                    content):
    archive, artifacts = tmp_path / "archive", tmp_path / "artifacts"
    copy = _archive_run(archive, "20261201T090000Z", [_img("hd51", "1201")])
    if content is not None:
        (copy / "packages-hd51.txt").write_bytes(content)
    _built_run(artifacts, "20261201T090000Z", [_img("hd51", "1201")], {"a": "2"})
    releases = [_pub("v-2026.12", "2026-12-01", _img("hd51", "1201"))]
    assert find_baseline("hd51", MACHINES, releases, archive, "v",
                         artifacts) == Baseline(releases[0], {"a": "2"}, {}, "")


def test_the_archive_is_read_before_the_run_s_own_directory(tmp_path):
    archive, artifacts = tmp_path / "archive", tmp_path / "artifacts"
    _archive_run(archive, "20261201T090000Z", [_img("hd51", "1201")], {"a": "1"})
    _built_run(artifacts, "20261201T090000Z", [_img("hd51", "1201")], {"a": "2"})
    releases = [_pub("v-2026.12", "2026-12-01", _img("hd51", "1201"))]
    assert find_baseline("hd51", MACHINES, releases, archive, "v",
                         artifacts).packages == {"a": "1"}


@pytest.mark.parametrize("archived, built, reason", [
    (None, None, "no-archive"), ("\n", None, "unreadable"),
    (None, "\n", "unreadable"), ("\n", "\n", "unreadable")])
def test_without_a_usable_list_anywhere_there_is_a_reason(tmp_path, archived,
                                                          built, reason):
    archive, artifacts = tmp_path / "archive", tmp_path / "artifacts"
    runs = [_archive_run(archive, "20261201T090000Z", [_img("hd51", "1201")]),
            _built_run(artifacts, "20261201T090000Z", [_img("hd51", "1201")])]
    for run, content in zip(runs, (archived, built)):
        if content is not None:
            (run / "packages-hd51.txt").write_text(content)
    releases = [_pub("v-2026.12", "2026-12-01", _img("hd51", "1201"))]
    assert find_baseline("hd51", MACHINES, releases, archive, "v",
                         artifacts) == Baseline(releases[0], {}, {}, reason)


# --- the notes say what they compare with ---------------------------------

R514 = _pub("v4.0.35.514-2026.12", "2026-12-01", _img("hd51", "1201"))
R502 = _pub("v4.0.35.502-2026.10", "2026-10-22", _img("hd60", "1022"))
LABELS = {"hd51": "HD51", "hd60": "AX HD60", "h7": "H7"}
NO_DIFF = {"changed": {}, "added": {}, "removed": {}}
ONE_CHANGE = {"changed": {"neutrino": ("1", "2")}, "added": {}, "removed": {}}


def test_the_heading_names_the_last_published_image():
    notes = render_notes([artifacts()], "v1-2026.12", {"hd51": ONE_CHANGE})
    assert "## Paketänderungen gegenüber dem letzten veröffentlichten Image" in notes
    assert "Vormonat" not in notes


def test_the_notes_link_the_release_compared_with():
    notes = render_notes([artifacts()], "v1-2026.12", {"hd51": ONE_CHANGE},
                         sections={"hd51": {"neutrino": "libs"}}, labels=LABELS,
                         baselines={"hd51": Baseline(R514, {}, {}, "")})
    lines = notes.splitlines()
    assert ("Verglichen mit [`v4.0.35.514-2026.12`]"
            "(https://github.invalid/v4.0.35.514-2026.12) vom 01.12.2026.") in lines
    assert "| HD51 | 1 | 0 | 0 | libs 1 |" in lines


def test_two_baselines_name_their_boxes():
    results = [artifacts("hd51"), artifacts("hd60"), artifacts("h7")]
    notes = render_notes(results, "v1-2026.12",
                         {m: ONE_CHANGE for m in ("hd51", "hd60", "h7")},
                         labels=LABELS,
                         baselines={"hd51": Baseline(R514, {}, {}, ""),
                                    "hd60": Baseline(R502, {}, {}, ""),
                                    "h7": Baseline(R514, {}, {}, "")})
    assert ("Verglichen mit [`v4.0.35.514-2026.12`]"
            "(https://github.invalid/v4.0.35.514-2026.12) vom 01.12.2026 "
            "(HD51, H7) und [`v4.0.35.502-2026.10`]"
            "(https://github.invalid/v4.0.35.502-2026.10) vom 22.10.2026 "
            "(AX HD60).") in notes.splitlines()


@pytest.mark.parametrize("baseline, sentence", [
    (Baseline(None, {}, {}, "first"),
     "Für HD51 ist es das erste veröffentlichte Image."),
    (Baseline(R514, {}, {}, "no-archive"),
     "Für HD51 fehlt die Paketliste von `v4.0.35.514-2026.12`; kein Vergleich."),
    (Baseline(R514, {}, {}, "unreadable"),
     "Für HD51 ließ sich die Paketliste von `v4.0.35.514-2026.12` nicht "
     "lesen; kein Vergleich."),
    (Baseline(None, {}, {}, "lookup"),
     "Die veröffentlichten Releases ließen sich nicht abfragen; kein Vergleich.")])
def test_a_box_without_baseline_has_dashes_and_a_reason(baseline, sentence):
    # The diff a caller passes for such a box is never shown.
    notes = render_notes([artifacts()], "v1-2026.12", {"hd51": ONE_CHANGE},
                         labels=LABELS, baselines={"hd51": baseline})
    lines = notes.splitlines()
    assert "| HD51 | – | – | – | – |" in lines
    assert sentence in lines
    assert "Keine Paketänderungen" not in notes
    assert "Verglichen mit" not in notes


def test_one_box_unchanged_and_one_without_baseline_shows_both():
    notes = render_notes([artifacts("hd51"), artifacts("hd60")], "v1-2026.12",
                         {"hd51": NO_DIFF}, labels=LABELS,
                         baselines={"hd51": Baseline(R514, {}, {}, ""),
                                    "hd60": Baseline(R502, {}, {}, "no-archive")})
    lines = notes.splitlines()
    assert "| HD51 | 0 | 0 | 0 | – |" in lines
    assert "| AX HD60 | – | – | – | – |" in lines
    assert ("Für AX HD60 fehlt die Paketliste von `v4.0.35.502-2026.10`; "
            "kein Vergleich.") in lines
    assert "Keine Paketänderungen" not in notes


def test_no_changes_against_the_published_image_says_so():
    notes = render_notes([artifacts("hd51"), artifacts("h7")], "v1-2026.12",
                         {"hd51": NO_DIFF, "h7": NO_DIFF}, labels=LABELS,
                         baselines={"hd51": Baseline(R514, {}, {}, ""),
                                    "h7": Baseline(R514, {}, {}, "")})
    lines = notes.splitlines()
    assert "Keine Paketänderungen gegenüber dem letzten veröffentlichten Image." in lines
    assert any(line.startswith("Verglichen mit [`v4.0.35.514-2026.12`]")
               for line in lines)
    assert "| Box | Aktualisiert |" not in notes


# --- the PC build lives in its own repository and is only referenced ------

GH_ANSWER = """{
  "tagName": "build/2026.9.43.git20260920142802.g90f6850faa-bdc3e6e",
  "url": "https://github.invalid/org/pc-build/releases/tag/build%2F2026.9.43",
  "publishedAt": "2026-09-20T18:55:25Z",
  "assets": [
    {"name": "Neutrino_2026.9.43.git20260920142802.g90f6850faa_x86_64.AppImage"},
    {"name": "SHA256SUMS"}
  ]
}"""


def test_the_appimage_asset_is_picked_out_of_the_release():
    ref = parse_appimage_release(GH_ANSWER)
    assert ref["asset"].endswith(".AppImage")
    assert ref["url"].startswith("https://")
    assert ref["published"] == "2026-09-20"


def test_a_release_without_an_appimage_is_no_reference():
    assert parse_appimage_release('{"tagName":"x","url":"y","assets":[]}') is None


def test_garbage_is_no_reference():
    # The monthly build must not die because a side note could not be
    # fetched. Anything unparseable simply means: no section.
    assert parse_appimage_release("") is None
    assert parse_appimage_release("not json") is None


def test_the_notes_link_the_appimage_and_say_it_is_a_separate_build():
    ref = parse_appimage_release(GH_ANSWER)
    body = render_notes([], "v4.0.35.501-2026.10", {}, appimage=ref)
    assert ref["url"] in body
    assert "PC" in body or "Rechner" in body, \
        "the notes do not say this is not a box image"
    assert "20.09.2026" in body, "the reader cannot see it is a different build"


def test_without_a_reference_there_is_no_empty_section():
    body = render_notes([], "v4.0.35.501-2026.10", {}, appimage=None)
    assert "AppImage" not in body


def test_no_configured_repo_means_no_lookup(monkeypatch):
    # Not every installation has a PC build to point at, and an
    # unconfigured one must not cost a network call.
    called = []
    monkeypatch.setattr("tuxbox_release.notes.subprocess.run",
                        lambda *a, **k: called.append(a))
    assert fetch_appimage("", "token") is None
    assert called == [], "a lookup happened without a configured repository"


@pytest.mark.parametrize("error", [
    OSError("gh not found"), subprocess.TimeoutExpired("gh", 60),
    UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")])
def test_a_failing_lookup_is_no_reference(monkeypatch, error):
    # gh not installed, no network, repo gone - the monthly build carries
    # on regardless. A missing side note is not a failure.
    def boom(*a, **k):
        raise error
    monkeypatch.setattr("tuxbox_release.notes.subprocess.run", boom)
    assert fetch_appimage("org/pc-build", "token") is None


def test_a_successful_lookup_is_parsed(monkeypatch):
    asked = []
    monkeypatch.setattr("tuxbox_release.notes.subprocess.run",
                        lambda cmd, **k: asked.append(k) or
                        subprocess.CompletedProcess(cmd, 0, stdout=GH_ANSWER))
    ref = fetch_appimage("org/pc-build", "token")
    assert ref is not None and ref["asset"].endswith(".AppImage")
    assert asked[0]["timeout"] > 0, "the release waits for this answer"


# --- the built source state is linked, not attached ------------------------

def test_the_source_link_points_at_the_tree_of_the_built_commit():
    assert source_url("tuxbox-neutrino/build-environment", "275ce154f1") == \
        "https://github.com/tuxbox-neutrino/build-environment/tree/275ce154f1"


def test_the_notes_link_the_built_source_state():
    url = "https://github.com/tuxbox-neutrino/build-environment/tree/275ce154f1"
    notes = render_notes([artifacts()], "v4.0.35.501-2026.10", {}, source=url)
    assert f"](" + url + ")" in notes
    assert "277d6b8" in notes, "the short hash from the manifest stays readable"


def test_without_a_source_link_the_hash_stays_plain_text():
    notes = render_notes([artifacts()], "v4.0.35.501-2026.10", {})
    assert "`277d6b8`" in notes and "/tree/" not in notes


# --- the page a downloader reads -------------------------------------------

def _built(tmp_path, machine, *suffixes):
    files = []
    for suffix in suffixes:
        f = tmp_path / f"tuxbox-image-{machine}-4.0.35.502-20261022095142{suffix}"
        f.write_bytes(b"x" * 2_500_000)
        files.append(f)
    return MachineArtifacts(
        machine=machine, image_version="4.0.35.502", assets=files,
        manifest={"git_hash": "813230a", "build_date": "20261022095142",
                  "channel": "release"})


def test_downloads_are_linked_with_their_size(tmp_path):
    result = _built(tmp_path, "hd51", "_multi.zip", "_recovery_emmc.zip")
    notes = render_notes([result], "v4.0.35.502-2026.10", {},
                         release_repo="tuxbox-neutrino/images",
                         labels={"hd51": "Mut@nt HD51"})
    base = "https://github.com/tuxbox-neutrino/images/releases/download/v4.0.35.502-2026.10/"
    assert (f"| Mut@nt HD51 | [multi.zip]({base}tuxbox-image-hd51-4.0.35.502-"
            f"20261022095142_multi.zip) · 2.5 MB |") in notes
    assert f"[`SHA256SUMS`]({base}SHA256SUMS)" in notes


def test_a_missing_file_type_leaves_a_dash(tmp_path):
    # A future box without a recovery package still gets its row.
    result = _built(tmp_path, "vuduo4k", "_usb.zip")
    notes = render_notes([result], "v1-2026.11", {}, release_repo="org/images")
    row = next(line for line in notes.splitlines() if line.startswith("| vuduo4k |"))
    assert "[usb.zip](" in row and row.endswith("| – |")


def test_every_box_is_one_row_in_both_tables(tmp_path):
    # More boxes mean more rows; the columns stay the same.
    boxes = [f"box{i}" for i in range(8)]
    results = [_built(tmp_path, m, "_multi.zip") for m in boxes]
    diffs = {m: {"changed": {"neutrino": ("1", "2")}, "added": {}, "removed": {}} for m in boxes}
    notes = render_notes(results, "v1-2026.11", diffs, release_repo="org/images",
                         sections={m: {"neutrino": "libs"} for m in boxes})
    header_lines = [l for l in notes.splitlines() if l.startswith("| Box |")]
    assert len(header_lines) == 2
    assert all(len(l.split("|")) <= 7 for l in header_lines)
    assert sum(1 for l in notes.splitlines() if l.startswith("| box")) == 16


def test_build_date_and_umlauts_are_written_for_people():
    notes = render_notes([artifacts()], "v1-2026.10", {})
    assert "Prüfsummen" in notes and "Pruefsummen" not in notes
    assert "Paketänderungen" in notes


def test_the_build_timestamp_is_readable(tmp_path):
    notes = render_notes([_built(tmp_path, "hd51", "_multi.zip")], "v1-2026.10", {})
    assert "gebaut am 22.10.2026" in notes
    assert "22.10.2026, 09:51 UTC" in notes


def test_the_notes_say_why_a_box_has_no_image():
    notes = render_notes([artifacts("hd51")], "v1-2026.10", {},
                         failed=["hd60"], held=["h7"], feed_failed=["hd61"],
                         labels={"h7": "Zgemma H7"})
    assert "**Nicht gebaut:** hd60 – Build fehlgeschlagen." in notes
    assert ("**Ohne Image:** Zgemma H7 – der Paketfeed wurde angehalten und "
            "wartet auf eine Prüfung.") in notes
    assert ("**Ohne Image:** hd61 – der Paketfeed ließ sich nicht "
            "veröffentlichen.") in notes
    assert "h7" not in notes.split("**Nicht gebaut:**")[1].split("\n")[0]


def test_a_held_box_is_not_called_unbuilt():
    notes = render_notes([artifacts("hd51")], "v1-2026.10", {}, held=["hd60"])
    assert "Nicht gebaut" not in notes and "hd60" in notes


def test_a_failed_box_is_named_by_its_label(tmp_path):
    notes = render_notes([_built(tmp_path, "hd51", "_multi.zip")], "v1-2026.10", {},
                         failed=["hd60"], labels={"hd60": "AX HD60"})
    assert "**Nicht gebaut:** AX HD60" in notes


def test_a_dry_run_without_images_still_renders():
    assert "Downloads" in render_notes([], "dry-2026.10", {})



def test_the_download_table_offers_image_and_recovery_only(tmp_path):
    notes = render_notes([_built(tmp_path, "hd51", "_multi.zip")], "v1-2026.11", {})
    assert "| Box | Image | Recovery |" in notes
    assert "Root-Dateisystem" not in notes


def test_the_notes_name_the_package_feed_of_the_line():
    notes = render_notes([artifacts()], "v1-2026.11", {},
                         feed="https://feed.example.org/ipk/4.0/")
    assert "`https://feed.example.org/ipk/4.0/<box>/`" in notes


def test_without_a_feed_the_notes_do_not_mention_one():
    notes = render_notes([artifacts()], "v1-2026.11", {})
    assert "opkg" not in notes
    assert "flashen" not in notes


def test_the_notes_say_which_box_needs_no_new_image():
    notes = render_notes([artifacts()], "v1-2026.11", {},
                         feed="https://feed.example.org/ipk/4.0/")
    assert "Neu flashen ist nicht nötig" in notes
    assert "*System aktualisieren*" in notes
    assert "`system-update`" in notes
    assert "`/etc/opkg/base-feeds.conf`" in notes
    assert "beginnen dann mit `https://feed.example.org/ipk/4.0/`" in notes


def test_the_notes_say_which_box_has_to_be_flashed_once():
    notes = render_notes([artifacts()], "v1-2026.11", {},
                         feed="https://feed.example.org/ipk/4.0/")
    assert "älteren Monatsimage" in notes
    assert "einmal mit einem Image der Linie geflasht" in notes


def test_the_notes_link_the_feed_guide_of_the_built_state():
    notes = render_notes(
        [artifacts()], "v1-2026.11", {},
        feed="https://feed.example.org/ipk/4.0/",
        source="https://github.com/tuxbox-neutrino/build-environment/tree/277d6b8")
    assert ("[Paketfeed einer Versionslinie](https://github.com/tuxbox-neutrino/"
            "build-environment/blob/277d6b8/docs/de/PACKAGE_FEED.md)") in notes


def test_without_a_source_the_notes_link_no_feed_guide():
    notes = render_notes([artifacts()], "v1-2026.11", {},
                         feed="https://feed.example.org/ipk/4.0/")
    assert "PACKAGE_FEED.md" not in notes


def test_the_online_flash_is_mentioned_only_with_its_manifests():
    plain = render_notes([artifacts()], "v1-2026.10", {})
    assert "Online-Flash" not in plain
    notes = render_notes([artifacts()], "v1-2026.10", {}, online_flash=True)
    assert "**Online-Flash:**" in notes and "`manifest-<box>.json`" in notes
    assert "Online-Flash" not in render_notes([], "v1-2026.10", {},
                                              online_flash=True)
