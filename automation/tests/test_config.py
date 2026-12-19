import os
import pytest
from pathlib import Path
from tuxbox_release.config import load_config, Machine


def write_env(tmp_path: Path, **overrides) -> Path:
    values = {
        "TUXBOX_WORK_ROOT": "/mnt/C/tuxbox-build",
        "TUXBOX_TMP_ROOT": "/mnt/build",
        "TUXBOX_ARCHIVE_ROOT": "/mnt/archiv/releases",
        "TUXBOX_IMAGE": "tuxbox-build:ci",
        "TUXBOX_MACHINES": "hd51:mutant51,hd60:ax60,h7:zgemmah7",
        "TUXBOX_REPO": "tuxbox-neutrino/build-environment",
        "TUXBOX_CHANNEL": "release",
        "TUXBOX_MAIL_TO": "ops@example.org",
        "GH_TOKEN": "secret",
    }
    values.update(overrides)
    path = tmp_path / "env"
    path.write_text("\n".join(f"{k}={v}" for k, v in values.items()) + "\n")
    path.chmod(0o600)
    return path


def test_parses_machine_table(tmp_path):
    cfg = load_config(write_env(tmp_path))
    assert cfg.machines == (
        Machine("hd51", "mutant51"),
        Machine("hd60", "ax60"),
        Machine("h7", "zgemmah7"),
    )


def test_machinebuild_defaults_to_machine(tmp_path):
    cfg = load_config(write_env(tmp_path, TUXBOX_MACHINES="hd51"))
    assert cfg.machines == (Machine("hd51", "hd51"),)


def test_machine_names_with_hyphens_dots_and_underscores_are_read(tmp_path):
    cfg = load_config(write_env(
        tmp_path, TUXBOX_MACHINES="osmio4k-plus:Edision_OS.mio-4k:Box"))
    assert cfg.machines == (Machine("osmio4k-plus", "Edision_OS.mio-4k",
                                    "Box"),)


@pytest.mark.parametrize("entry", [
    "..", "../hd51", "hd51/x", "HD51", "hd_51", "-hd51", "hd 51", "hd51.x",
    "hd51:../x", "hd51:.mutant", "hd51:mut ant", "hd51:mut;ant",
    "hd51:-mutant"])
def test_an_unsafe_machine_entry_is_refused(tmp_path, entry):
    # Names become directories, container names and shell words.
    with pytest.raises(ValueError, match="TUXBOX_MACHINES") as error:
        load_config(write_env(tmp_path, TUXBOX_MACHINES=f"hd60,{entry}"))
    assert repr(entry) in str(error.value)


def test_a_machine_named_twice_is_refused(tmp_path):
    with pytest.raises(ValueError, match="'hd51:other'"):
        load_config(write_env(tmp_path,
                              TUXBOX_MACHINES="hd51:mutant51,hd51:other"))


def test_rejects_world_readable_env(tmp_path):
    path = write_env(tmp_path)
    path.chmod(0o644)
    with pytest.raises(PermissionError, match="0644"):
        load_config(path)


def test_rejects_placeholder_token(tmp_path):
    with pytest.raises(ValueError, match="GH_TOKEN"):
        load_config(write_env(tmp_path, GH_TOKEN="CHANGEME"))


def test_dry_run_may_start_without_a_real_token(tmp_path):
    # A dry run builds nothing and uploads nothing, so it must not be
    # blocked before the bot account exists.
    cfg = load_config(write_env(tmp_path, GH_TOKEN="CHANGEME"), require_secrets=False)
    assert cfg.token == "CHANGEME"


def test_checkout_is_derived_from_work_root(tmp_path):
    cfg = load_config(write_env(tmp_path))
    assert cfg.checkout == Path("/mnt/C/tuxbox-build/build-environment")


# --- mirrors belong in the environment file, not in the source ------------

def test_mirrors_are_read_from_the_environment(tmp_path):
    # Their paths name the host they come from, which has no business in a
    # public repository - and they differ per installation anyway.
    cfg = load_config(write_env(
        tmp_path, TUXBOX_MIRRORS="/mnt/sstate-mirror,/mnt/downloads-mirror"))
    assert cfg.mirrors == ("/mnt/sstate-mirror", "/mnt/downloads-mirror")


def test_no_mirrors_configured_is_fine(tmp_path):
    # An installation without a second host is the normal case; it just
    # builds without the extra cache.
    assert load_config(write_env(tmp_path)).mirrors == ()


def test_blank_entries_in_the_mirror_list_are_dropped(tmp_path):
    cfg = load_config(write_env(tmp_path, TUXBOX_MIRRORS="/mnt/a, ,/mnt/b,"))
    assert cfg.mirrors == ("/mnt/a", "/mnt/b")


# --- the release may live apart from the build system ----------------------

def test_the_release_goes_to_the_source_repo_unless_told_otherwise(tmp_path):
    cfg = load_config(write_env(tmp_path))
    assert cfg.publish_repo == "tuxbox-neutrino/build-environment"


def test_a_separate_release_repo_is_read(tmp_path):
    # GitHub attaches "Source code" archives to every release tag. In the
    # build system's own repository those are the build system, which is
    # not what anyone downloading an image is looking for.
    cfg = load_config(write_env(
        tmp_path, TUXBOX_RELEASE_REPO="tuxbox-neutrino/tuxbox-os-images"))
    assert cfg.publish_repo == "tuxbox-neutrino/tuxbox-os-images"
    assert cfg.repo == "tuxbox-neutrino/build-environment", \
        "issues and the source link still belong to the build system"


# --- boxes carry a display name for the release notes ---------------------

def test_a_machine_may_carry_a_display_name(tmp_path):
    # Adding a box is a line in the environment file, not a code change.
    cfg = load_config(write_env(
        tmp_path, TUXBOX_MACHINES="hd51:mutant51:Mut@nt HD51,h7:zgemmah7"))
    assert cfg.machines[0] == Machine("hd51", "mutant51", "Mut@nt HD51")
    assert cfg.machines[0].display_name == "Mut@nt HD51"
    assert cfg.machines[1].display_name == "h7"


# --- the package feed is optional and lives apart from the release --------

def test_without_feed_settings_there_is_no_feed(tmp_path):
    cfg = load_config(write_env(tmp_path))
    assert cfg.feed_base_url == "" and cfg.feed_dest == ""


def test_feed_settings_are_read(tmp_path):
    cfg = load_config(write_env(
        tmp_path, TUXBOX_FEED_BASE_URL="https://feed.example.org/ipk",
        TUXBOX_FEED_DEST="feed-host:"))
    assert cfg.feed_base_url == "https://feed.example.org/ipk"
    assert cfg.feed_dest == "feed-host:"


# --- the feed is one directory per version line -----------------------------

def test_the_feed_line_settings_default_to_nothing_and_sane_limits(tmp_path):
    cfg = load_config(write_env(tmp_path))
    assert (cfg.feed_line, cfg.pr_authority) == ("", "")
    assert (cfg.feed_keep_days, cfg.feed_change_limit) == (60, 300)


def test_the_feed_line_settings_are_read(tmp_path):
    cfg = load_config(write_env(
        tmp_path, TUXBOX_FEED_LINE="4.0", TUXBOX_PR_AUTHORITY="a1",
        TUXBOX_FEED_KEEP_DAYS="30", TUXBOX_FEED_CHANGE_LIMIT="0"))
    assert (cfg.feed_line, cfg.pr_authority) == ("4.0", "a1")
    assert (cfg.feed_keep_days, cfg.feed_change_limit) == (30, 0)


@pytest.mark.parametrize("key", ["TUXBOX_FEED_KEEP_DAYS",
                                 "TUXBOX_FEED_CHANGE_LIMIT"])
@pytest.mark.parametrize("value", ["abc", "-1", "1.5", ""])
def test_the_feed_limits_must_be_non_negative_integers(tmp_path, key, value):
    with pytest.raises(ValueError, match=key):
        load_config(write_env(tmp_path, **{key: value}))


def test_the_state_directories_follow_the_work_root_and_the_line(tmp_path):
    cfg = load_config(write_env(tmp_path, TUXBOX_FEED_LINE="4.0"))
    assert cfg.persist_dir == cfg.state_dir / "persist"
    assert cfg.feed_state_dir == cfg.state_dir / "feed" / "4.0"


def test_a_release_is_no_prerelease_unless_switched_on(tmp_path):
    assert load_config(write_env(tmp_path)).prerelease is False
    assert load_config(write_env(tmp_path, TUXBOX_RELEASE_PRERELEASE="0")).prerelease is False
    assert load_config(write_env(tmp_path, TUXBOX_RELEASE_PRERELEASE="1")).prerelease is True


@pytest.mark.parametrize("value", ["yes", "true", "2", "on"])
def test_the_prerelease_switch_takes_0_or_1_only(tmp_path, value):
    with pytest.raises(ValueError, match="TUXBOX_RELEASE_PRERELEASE"):
        load_config(write_env(tmp_path, TUXBOX_RELEASE_PRERELEASE=value))


def test_the_images_ask_the_latest_release_of_the_release_repo(tmp_path):
    cfg = load_config(write_env(tmp_path))
    assert cfg.image_update_url == ("https://github.com/tuxbox-neutrino/"
                                    "build-environment/releases/latest/download")
    cfg = load_config(write_env(tmp_path, TUXBOX_RELEASE_REPO="tuxbox-neutrino/images"))
    assert cfg.image_update_url == ("https://github.com/tuxbox-neutrino/"
                                    "images/releases/latest/download")
