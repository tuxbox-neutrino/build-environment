import gzip
import signal
from pathlib import Path

import pytest
from feedhelpers import make_feed, make_ipk, write_indexes

from tuxbox_release.feedindex import (Package, compare_versions,
                                      contains_bytes, ipk_contains,
                                      epoch_in_range, flatten, ipk_links,
                                      ipk_manifest, ipk_members, ipk_read,
                                      parse_index, read_feed)

SHA = "ab" * 32


@pytest.mark.parametrize("a, b, expected", [
    ("1:1+g84389f986c-r3", "25+g44767f1e80-r2", 1),
    ("2.35-r0.0", "2.35-r0", 1),
    ("4.10.12-3r0.1", "4.10.12-3r0", 1),
    ("1.0-r10", "1.0-r9", 1),
    ("1.0~rc1-r0", "1.0-r0", -1),
    ("0+abc-r1", "0+abd-r1", -1),
    ("1:2026.12.5-r35.0", "1:2026.11.1036-r35.9", 1),
    ("1:2026.11.1036-r35", "1:2026.11.1036-r35", 0),
    ("2.0", "1:1.0", -1),
    ("1.0~~", "1.0~", -1),
    ("1.0~", "1.0", -1),
    ("1.0a", "1.0+", -1),
    ("1.0", "1.0-0", 0),
    ("1.007-r0", "1.7-r0", 0),
    ("1.0-a-r1", "1.0-a-r2", -1),
])
def test_versions_order_like_opkg(a, b, expected):
    assert compare_versions(a, b) == expected
    assert compare_versions(b, a) == -expected


@pytest.mark.parametrize("a, b, expected", [
    ("x:1.0", "1.0", 1),
    ("1x:2.0", "2:1.0", -1),
    (":1.0", "1.0", 0),
    ("01:1.0", "1:1.0", 0),
    ("+1:1.0", "1:1.0", -1),
    (" 1:1.0", "1:1.0", -1),
    ("-1:1.0", "1:1.0", -1),
])
def test_only_a_run_of_digits_before_the_colon_is_an_epoch(a, b, expected):
    assert compare_versions(a, b) == expected
    assert compare_versions(b, a) == -expected


INDEX = """\
Package: kernel-image-zimage-4.10.12
Version: 4.10.12-3r0
Provides: kernel-image-zimage
Section: kernel
Architecture: hd51
Maintainer: Tuxbox Neutrino Team <team@example.org>
MD5Sum: eb246ce66c18c89e8ceaa123d208ab2b
SHA256sum: b99cd4a4c9ca08ffb95efbd78f6b8f876485987c25bd26dce662eb5228149275
Size: 4796136
Filename: kernel-image-zimage-4.10.12_4.10.12-3r0_hd51.ipk
Source: linux-gfutures_4.10.12.bb
Description: Linux kernel for hd51
 The first folded line.
 The second folded line.
OE: linux-gfutures
License: GPL-2.0-only
Priority: optional

Package: libc6
Version: 2.35-r0.0
Architecture: all
SHA256sum: 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
Size: 10
Filename: libc6_2.35-r0.0_all.ipk

Package: kernel-module-foo
Version: 4.10.12-3r0
Depends: kernel-4.10.12 (= 4.10.12-3r0), libc6 (>= 2.35)
Architecture: hd51
SHA256sum: fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210
Size: 20
Filename: kernel-module-foo_4.10.12-3r0_hd51.ipk
"""


def test_an_index_is_parsed_into_packages():
    packages = parse_index(INDEX)
    assert list(packages) == ["kernel-image-zimage-4.10.12", "libc6",
                              "kernel-module-foo"]
    kernel = packages["kernel-image-zimage-4.10.12"]
    assert kernel == Package(
        name="kernel-image-zimage-4.10.12", version="4.10.12-3r0",
        architecture="hd51",
        filename="kernel-image-zimage-4.10.12_4.10.12-3r0_hd51.ipk",
        size=4796136,
        sha256="b99cd4a4c9ca08ffb95efbd78f6b8f876485987c25bd26dce662eb5228149275",
        depends=(), recipe="linux-gfutures")
    assert packages["libc6"].recipe == ""
    assert packages["libc6"].depends == ()
    assert packages["kernel-module-foo"].depends == ("kernel-4.10.12", "libc6")


def test_fields_after_a_folded_field_are_kept():
    text = ("Package: a\nDescription: one\n two\n three\nVersion: 1\n"
            f"Architecture: all\nSHA256sum: {SHA}\nSize: 1\n"
            "Filename: a_1_all.ipk\n")
    assert parse_index(text)["a"].version == "1"


def test_trailing_blank_lines_and_tabs_are_tolerated():
    text = ("Package: a\nVersion: 1\nDepends: b,\n\tc\nArchitecture: all\n"
            f"SHA256sum: {SHA}\nSize: 1\nFilename: a_1_all.ipk\n\n\n\n")
    assert parse_index(text)["a"].depends == ("b", "c")


def test_an_empty_index_has_no_packages():
    assert parse_index("") == {}


@pytest.mark.parametrize("field", ["Package", "Version", "Architecture",
                                   "Filename", "Size", "SHA256sum"])
def test_a_missing_mandatory_field_is_refused(field):
    lines = [line for line in INDEX.split("\n\n")[1].splitlines()
             if not line.startswith(field + ":")]
    with pytest.raises(ValueError):
        parse_index("\n".join(lines) + "\n")


def test_a_duplicate_package_is_refused():
    stanza = INDEX.split("\n\n")[1]
    with pytest.raises(ValueError):
        parse_index(stanza + "\n\n" + stanza)


@pytest.mark.parametrize("text", [
    "Version: 1\n",
    "Package a\n",
    "Package: a\nVersion: 1\nArchitecture: all\nSHA256sum: x\n"
    "Size: many\nFilename: a_1_all.ipk\n",
])
def test_a_malformed_stanza_is_refused(text):
    with pytest.raises(ValueError):
        parse_index(text)


def test_a_continuation_without_a_field_is_refused():
    with pytest.raises(ValueError):
        parse_index(" orphan\nPackage: a\n")


def test_a_feed_is_read_per_architecture(tmp_path):
    make_feed(tmp_path, {
        "all": [{"name": "libc6", "version": "2.35-r0"}],
        "hd51": [{"name": "neutrino", "version": "1:2026.12.5-r35.0",
                  "depends": "libc6 (>= 2.35)"}],
    })
    (tmp_path / "stray-file").write_text("not an architecture")
    feed = read_feed(tmp_path)
    assert set(feed) == {"all", "hd51"}
    neutrino = feed["hd51"]["neutrino"]
    assert neutrino.version == "1:2026.12.5-r35.0"
    assert neutrino.filename == "neutrino_2026.12.5-r35.0_hd51.ipk"
    assert neutrino.depends == ("libc6",)
    ipk = tmp_path / "hd51" / neutrino.filename
    assert neutrino.size == ipk.stat().st_size
    assert len(neutrino.sha256) == 64
    assert list(flatten(feed)) == ["libc6", "neutrino"]


def test_an_architecture_without_an_index_is_refused(tmp_path):
    make_feed(tmp_path, {"all": [{"name": "libc6", "version": "1"}]})
    (tmp_path / "hd51").mkdir()
    with pytest.raises(RuntimeError, match=r"^Feed hd51: Packages\.gz fehlt$"):
        read_feed(tmp_path)


def test_a_plain_index_alone_is_not_enough(tmp_path):
    # Boxes fetch Packages.gz; a feed without it serves them nothing.
    make_feed(tmp_path, {"all": [{"name": "libc6", "version": "1"}]})
    (tmp_path / "all" / "Packages.gz").unlink()
    with pytest.raises(RuntimeError, match=r"^Feed all: Packages\.gz fehlt$"):
        read_feed(tmp_path)


def test_a_feed_with_only_packages_gz_is_read(tmp_path):
    make_feed(tmp_path, {"all": [{"name": "libc6", "version": "1"}],
                         "hd51": [{"name": "neutrino", "version": "2"}]})
    expected = read_feed(tmp_path)
    for arch in ("all", "hd51"):
        (tmp_path / arch / "Packages").unlink()
    assert read_feed(tmp_path) == expected
    assert set(expected["hd51"]) == {"neutrino"}


def test_a_packages_gz_that_names_other_packages_is_refused(tmp_path):
    # The guard has to judge the index the boxes install from.
    make_feed(tmp_path / "feed", {"all": [{"name": "libc6", "version": "1"}]})
    make_feed(tmp_path / "other", {"all": [{"name": "libc6", "version": "1"},
                                           {"name": "stale", "version": "1"}]})
    (tmp_path / "feed" / "all" / "Packages.gz").write_bytes(
        (tmp_path / "other" / "all" / "Packages.gz").read_bytes())
    with pytest.raises(RuntimeError, match=(
            r"^Feed all: Packages und Packages\.gz weichen voneinander ab$")):
        read_feed(tmp_path / "feed")


def test_a_packages_gz_that_is_no_gzip_is_refused(tmp_path):
    make_feed(tmp_path, {"all": [{"name": "libc6", "version": "1"}]})
    (tmp_path / "all" / "Packages.gz").write_bytes(b"not gzip")
    with pytest.raises(RuntimeError, match=r"^Feed all: Index unlesbar"):
        read_feed(tmp_path)


@pytest.mark.parametrize("name", [".hidden", "-x", "a b", "_tmp"])
def test_a_directory_that_is_no_architecture_is_refused(tmp_path, name):
    make_feed(tmp_path, {"all": [{"name": "libc6", "version": "1"}]})
    (tmp_path / name).mkdir()
    with pytest.raises(RuntimeError,
                       match=f"^Feed: unerwartetes Verzeichnis {name}$"):
        read_feed(tmp_path)


def test_the_helpers_write_both_indexes_in_step(tmp_path):
    make_feed(tmp_path, {"all": [{"name": "a", "version": "1"},
                                 {"name": "b", "version": "2",
                                  "depends": "a"}]})
    plain = (tmp_path / "all" / "Packages").read_bytes()
    assert plain.count(b"Package: ") == 2
    assert gzip.decompress(
        (tmp_path / "all" / "Packages.gz").read_bytes()) == plain


def test_a_package_in_two_architectures_is_refused(tmp_path):
    make_feed(tmp_path, {"all": [{"name": "libc6", "version": "1"}],
                         "hd51": [{"name": "libc6", "version": "1"}]})
    with pytest.raises(RuntimeError, match="Paket libc6 liegt in zwei"):
        flatten(read_feed(tmp_path))


def test_the_epoch_is_left_out_of_the_file_name(tmp_path):
    ipk = make_ipk(tmp_path, "pkg", "1:1.0-r0", "all")
    assert ipk.name == "pkg_1.0-r0_all.ipk"


@pytest.mark.parametrize("compression", ["gz", "xz", "bz2"])
def test_members_and_content_of_an_ipk(tmp_path, compression):
    ipk = make_ipk(tmp_path, "pkg", "1.0-r0", "all", compression=compression,
                   files={"usr/share/x": b"payload\n",
                          "usr/share/tuxbox/removed-packages": b"old\n"})
    assert sorted(ipk_members(ipk)) == ["usr/share/tuxbox/removed-packages",
                                        "usr/share/x"]
    assert ipk_read(ipk, "usr/share/x") == b"payload\n"
    assert ipk_read(ipk, "usr/share/missing") is None


def test_links_of_an_ipk_name_their_targets(tmp_path):
    ipk = make_ipk(tmp_path, "pkg", "1.0-r0", "all",
                   files={"boot/zImage-4.10.12": b"kernel"},
                   links={"boot/zImage": "zImage-4.10.12",
                          "usr/bin/x": "/bin/busybox"})
    assert ipk_links(ipk) == {"boot/zImage": ("symbolic", "zImage-4.10.12"),
                              "usr/bin/x": ("symbolic", "/bin/busybox")}
    assert sorted(ipk_members(ipk)) == ["boot/zImage", "boot/zImage-4.10.12",
                                        "usr/bin/x"]
    assert ipk_read(ipk, "boot/zImage") is None


def test_a_hard_link_names_the_member_it_shares(tmp_path):
    import io
    import lzma
    import tarfile
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        info = tarfile.TarInfo("./boot/zImage-4.10.12")
        info.size = 6
        tar.addfile(info, io.BytesIO(b"kernel"))
        link = tarfile.TarInfo("./boot/zImage")
        link.type = tarfile.LNKTYPE
        link.linkname = "./boot/zImage-4.10.12"
        tar.addfile(link)
    ipk = make_ipk(tmp_path, "pkg", "1.0-r0", "all")
    _replace_data(ipk, lzma.compress(raw.getvalue()))
    assert ipk_links(ipk) == {"boot/zImage": ("hard", "boot/zImage-4.10.12")}


def test_control_and_members_come_from_one_read(tmp_path, monkeypatch):
    ipk = make_ipk(tmp_path, "pkg", "1:1.0-r0", "all", depends="libc6",
                   files={"usr/bin/pkg": b"x", "lib/modules/x.ko": b"k"})
    opened = []
    real = Path.open

    def counting(self, *args, **kwargs):
        if self == ipk:
            opened.append(self)
        return real(self, *args, **kwargs)
    monkeypatch.setattr(Path, "open", counting)
    control, members = ipk_manifest(ipk)
    assert len(opened) == 1
    assert (control["Package"], control["Version"],
            control["Architecture"]) == ("pkg", "1:1.0-r0", "all")
    assert sorted(members) == ["lib/modules/x.ko", "usr/bin/pkg"]
    assert ipk_manifest(ipk, with_members=False) == (control, [])


def test_an_ipk_without_control_data_is_refused(tmp_path):
    ipk = make_ipk(tmp_path, "pkg", "1.0-r0", "all")
    blob = ipk.read_bytes().replace(b"control.tar.gz/", b"contrxl.tar.gz/")
    ipk.write_bytes(blob)
    with pytest.raises(RuntimeError, match=f"^{ipk.name}: Steuerdaten "
                                           f"fehlen$"):
        ipk_manifest(ipk)


def _replace_data(ipk: Path, data: bytes) -> None:
    """Put data in place of the data.tar.xz member of ipk."""
    blob = ipk.read_bytes()
    start = blob.index(b"data.tar.xz/")
    header = (f"{'data.tar.xz/':<16}{0:<12}{0:<6}{0:<6}{'100644':<8}"
              f"{len(data):<10}").encode() + b"`\n"
    ipk.write_bytes(blob[:start] + header + data +
                    (b"\n" if len(data) % 2 else b""))


@pytest.mark.parametrize("files", [
    [("usr/bin/x", b"one"), ("usr/bin/x", b"two")],
    [("lib/modules/x.ko", b"a"), ("./lib/modules/x.ko", b"b")],
])
def test_an_ipk_with_a_member_twice_is_refused(tmp_path, files):
    ipk = make_ipk(tmp_path, "pkg", "1.0-r0", "all", files=files)
    name = files[0][0]
    for read in (ipk_members, ipk_links, lambda path: ipk_read(path, name)):
        with pytest.raises(RuntimeError,
                           match=f"^{ipk.name}: Mitglied {name} ist doppelt$"):
            read(ipk)


def test_an_ipk_without_files_has_no_members(tmp_path):
    ipk = make_ipk(tmp_path, "pkg", "1.0-r0", "all")
    assert ipk_members(ipk) == []
    assert ipk_read(ipk, "usr/share/x") is None


def test_an_unknown_data_compression_is_refused(tmp_path):
    ipk = make_ipk(tmp_path, "pkg", "1.0-r0", "all", compression="zst")
    with pytest.raises(RuntimeError, match="unbekannte Kompression zst"):
        ipk_members(ipk)
    with pytest.raises(RuntimeError, match="unbekannte Kompression zst"):
        ipk_read(ipk, "usr/share/x")


def test_a_text_file_is_not_an_ipk(tmp_path):
    path = tmp_path / "x.ipk"
    path.write_text("this is not an archive at all, just some text\n")
    with pytest.raises(RuntimeError, match="kein ipk"):
        ipk_members(path)
    with pytest.raises(RuntimeError, match="kein ipk"):
        ipk_read(path, "usr/share/x")


def test_a_truncated_ipk_is_refused(tmp_path):
    ipk = make_ipk(tmp_path, "pkg", "1.0-r0", "all",
                   files={"usr/share/x": b"payload" * 100})
    ipk.write_bytes(ipk.read_bytes()[:-40])
    with pytest.raises(RuntimeError):
        ipk_members(ipk)


def test_an_ar_archive_without_data_is_not_an_ipk(tmp_path):
    path = tmp_path / "x.ipk"
    path.write_bytes(b"!<arch>\n")
    with pytest.raises(RuntimeError, match="kein ipk"):
        ipk_members(path)


def test_indexes_written_for_a_directory_cover_every_ipk(tmp_path):
    make_ipk(tmp_path, "a", "1", "all")
    make_ipk(tmp_path, "b", "2", "all", depends="a")
    write_indexes(tmp_path)
    assert set(parse_index((tmp_path / "Packages").read_text())) == {"a", "b"}
    assert (tmp_path / "Packages.gz").is_file()
    assert Path(tmp_path / "Packages").read_text().count("\n\n") == 1


def test_dependency_names_are_stripped_of_constraints_and_alternatives():
    text = (f"Package: a\nVersion: 1\nArchitecture: all\nSHA256sum: {SHA}\n"
            "Size: 1\nFilename: a_1_all.ipk\n"
            "Depends: b(>= 1), c (= 2) | d,  e\n")
    assert parse_index(text)["a"].depends == ("b", "c", "d", "e")


def test_pre_depends_are_read_like_depends():
    text = (f"Package: a\nVersion: 1\nArchitecture: all\nSHA256sum: {SHA}\n"
            "Size: 1\nFilename: a_1_all.ipk\n"
            "Pre-Depends: kernel-4.10.12 (= 4.10.12-r0), libc6 | musl\n")
    package = parse_index(text)["a"]
    assert package.pre_depends == ("kernel-4.10.12", "libc6", "musl")
    assert package.depends == ()


# --- every field is checked before anything uses it ---------------------------

STANZA = {"Package": "neutrino", "Version": "1:2026.12.5-r35.0",
          "Architecture": "cortexa15hf-neon-vfpv4", "SHA256sum": SHA,
          "Size": "1234",
          "Filename": "neutrino_2026.12.5-r35.0_cortexa15hf-neon-vfpv4.ipk",
          "Description": "secret-looking description text"}


def _stanza(**changes: str) -> str:
    fields = {**STANZA, **changes}
    return "".join(f"{key}: {value}\n" for key, value in fields.items())


def _refused(text: str) -> str:
    with pytest.raises(ValueError) as error:
        parse_index(text)
    message = str(error.value)
    # A message names a package and a field, never the stanza.
    assert "secret-looking" not in message and "\n" not in message
    return message


def test_a_valid_stanza_passes_every_check():
    package = parse_index(_stanza())["neutrino"]
    assert (package.size, package.sha256) == (1234, SHA)


@pytest.mark.parametrize("field", ["Package", "Version", "Architecture",
                                   "Filename", "Size", "SHA256sum"])
def test_an_empty_mandatory_value_is_refused(field):
    message = _refused(_stanza(**{field: ""}))
    assert field in message
    if field != "Package":
        assert message.startswith("neutrino: ")


@pytest.mark.parametrize("field", ["Version", "Filename", "Description"])
def test_a_field_twice_in_one_stanza_is_refused(field):
    text = _stanza() + f"{field}: {STANZA[field]}\n"
    assert _refused(text) == f"neutrino: Feld {field} steht doppelt"


def test_a_package_field_twice_is_refused():
    assert "Package" in _refused(_stanza() + "Package: other\n")


@pytest.mark.parametrize("size", ["-1", "+5", "1.5", "1_0", "0x10", "1 2",
                                  "٣", "1" * 21])
def test_a_size_that_is_no_decimal_number_is_refused(size):
    assert _refused(_stanza(Size=size)) == "neutrino: Size ist keine Zahl"


def test_a_size_of_zero_is_accepted():
    assert parse_index(_stanza(Size="0"))["neutrino"].size == 0


@pytest.mark.parametrize("sha", [SHA.upper(), SHA[:-1], SHA + "a",
                                 "g" * 64, "x"])
def test_a_checksum_that_is_no_sha256_is_refused(sha):
    message = _refused(_stanza(SHA256sum=sha))
    assert message.startswith("neutrino: SHA256sum ")


@pytest.mark.parametrize("filename", [
    "../neutrino.ipk", "sub/neutrino.ipk", ".neutrino.ipk", "neutrino.deb",
    "neutrino#1.ipk", "neutrino 1.ipk", "neutrino%20.ipk", "-x.ipk", ".ipk"])
def test_a_file_name_that_is_no_plain_ipk_name_is_refused(filename):
    message = _refused(_stanza(Filename=filename))
    assert message.startswith("neutrino: Filename ")


def test_a_file_name_with_the_usual_characters_is_accepted():
    name = "lib+x_1.0~rc1-r0.1_all.ipk"
    assert parse_index(_stanza(Filename=name))["neutrino"].filename == name


@pytest.mark.parametrize("name", ["Neutrino", "-x", "a_b", "a b", "+x",
                                  "neu/trino"])
def test_a_package_name_outside_the_pattern_is_refused(name):
    assert "Package" in _refused(_stanza(Package=name))


@pytest.mark.parametrize("version", ["1.0 r0", "1.0\tr0", "1.0\x0br0"])
def test_a_version_with_white_space_is_refused(version):
    message = _refused(_stanza(Version=version))
    assert message.startswith("neutrino: Version ")


def test_a_line_separator_inside_a_value_does_not_start_a_field():
    # opkg splits an index at line feeds only.
    message = _refused(_stanza(Version="1.0\x1cFilename: evil.ipk"))
    assert message.startswith("neutrino: Version ")


@pytest.mark.parametrize("version", ["2147483647:1.0", "0:1.0",
                                     "0000000001:1.0", "1.0", "x:1.0",
                                     ":1.0"])
def test_an_epoch_below_two_to_the_31_is_accepted(version):
    assert epoch_in_range(version)
    assert parse_index(_stanza(Version=version))["neutrino"].version == version


@pytest.mark.parametrize("version", ["2147483648:1.0", "4294967296:1.0",
                                     "00000000001:1.0", "9" * 5000 + ":1.0"])
def test_an_epoch_opkg_cannot_compare_is_refused(version):
    assert not epoch_in_range(version)
    assert _refused(_stanza(Version=version)) == (
        "neutrino: Epoch ausserhalb des Bereichs, den opkg vergleicht")


@pytest.mark.parametrize("a, b, expected", [
    ("9" * 5000 + ":1.0", "2147483647:9.0", 1),
    ("9" * 5000 + ":1.0", "9" * 5000 + ":1.0", 0),
    ("0" * 5000 + "1:1.0", "1:1.0", 0),
    ("1" + "0" * 4999 + ":1.0", "9" * 4999 + ":1.0", 1),
])
def test_comparing_any_epoch_never_raises(a, b, expected):
    assert compare_versions(a, b) == expected
    assert compare_versions(b, a) == -expected


@pytest.fixture
def no_hang():
    def expired(signum, frame):
        raise AssertionError("parser did not return")
    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(5)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, previous)


@pytest.mark.parametrize("size", ["-60", "+5", "1_0", "abc"])
def test_an_ar_header_with_a_bad_size_is_refused(tmp_path, no_hang, size):
    header = (f"{'data.tar.xz/':<16}{0:<12}{0:<6}{0:<6}{'100644':<8}"
              f"{size:<10}").encode() + b"`\n"
    path = tmp_path / "x.ipk"
    path.write_bytes(b"!<arch>\n" + header + b"x" * 200)
    with pytest.raises(RuntimeError, match="kein ipk"):
        ipk_members(path)
    with pytest.raises(RuntimeError, match="kein ipk"):
        ipk_read(path, "usr/share/x")


def test_a_negative_size_in_a_skipped_member_is_refused(tmp_path, no_hang):
    header = (f"{'debian-binary/':<16}{0:<12}{0:<6}{0:<6}{'100644':<8}"
              f"{'-60':<10}").encode() + b"`\n"
    path = tmp_path / "x.ipk"
    path.write_bytes(b"!<arch>\n" + header + b"x" * 200)
    with pytest.raises(RuntimeError, match="kein ipk"):
        ipk_members(path)


def test_a_broken_index_names_its_architecture(tmp_path):
    make_feed(tmp_path, {"all": [{"name": "libc6", "version": "1"}]})
    (tmp_path / "hd51").mkdir()
    (tmp_path / "hd51" / "Packages.gz").write_bytes(
        gzip.compress(b"Package: a\nVersion: 1\n"))
    with pytest.raises(RuntimeError, match=r"Feed hd51: Index unlesbar"):
        read_feed(tmp_path)


def test_an_index_with_invalid_utf8_names_its_architecture(tmp_path):
    (tmp_path / "hd51").mkdir()
    (tmp_path / "hd51" / "Packages.gz").write_bytes(
        gzip.compress(b"Package: \xff\xfe\n"))
    with pytest.raises(RuntimeError, match=r"Feed hd51: Index unlesbar"):
        read_feed(tmp_path)


# --- searching packages for a value -----------------------------------------

@pytest.mark.parametrize("offset", [0, 3, 4, 5, 9, 15])
def test_a_needle_is_found_wherever_the_chunks_cut_it(offset):
    import io
    data = b"." * offset + b"needle" + b"." * 7
    assert contains_bytes(io.BytesIO(data), b"needle", chunk=4)
    assert not contains_bytes(io.BytesIO(data.replace(b"needle", b"needl.")),
                              b"needle", chunk=4)


def test_an_ipk_names_the_files_that_hold_a_value(tmp_path):
    ipk = make_ipk(tmp_path, "neutrino", "1.0", "hd51",
                   files={"./usr/bin/neutrino": b"..value..",
                          "./etc/other": b"nothing",
                          "./etc/tuxbox/image-update.conf": b"value"})
    assert sorted(ipk_contains(ipk, b"value")) == [
        "etc/tuxbox/image-update.conf", "usr/bin/neutrino"]
    assert ipk_contains(ipk, b"absent") == []
