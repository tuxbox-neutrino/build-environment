import importlib.util
from pathlib import Path

import pytest

CLI = Path(__file__).resolve().parents[2] / "cli.py"
URL = "https://github.com/tuxbox-neutrino/images/releases/latest/download"


@pytest.fixture
def builder(monkeypatch):
    spec = importlib.util.spec_from_file_location("tuxbox_cli_under_test", CLI)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.TuxboxBuilder, "__init__", lambda self: None)
    for name in ("LOCAL_IMAGE_SERVER", "TUXBOX_IMAGE_UPDATE_URL",
                 "TUXBOX_IMAGE_UPDATE_MANIFEST_FILE", "TUXBOX_SERVICE_KEY"):
        monkeypatch.delenv(name, raising=False)
    return module.TuxboxBuilder()


@pytest.fixture
def conf_dir(tmp_path):
    conf = tmp_path / "conf"
    conf.mkdir()
    (conf / "local.conf").write_text("include conf/local-feed.inc\n")
    return conf


def test_a_release_build_names_the_release_page_and_no_key(builder, conf_dir,
                                                           monkeypatch):
    monkeypatch.setenv("LOCAL_IMAGE_SERVER", "0")
    monkeypatch.setenv("TUXBOX_IMAGE_UPDATE_URL", URL)
    monkeypatch.setenv("TUXBOX_IMAGE_UPDATE_MANIFEST_FILE",
                       "manifest-${MACHINE}.json")
    builder.ensure_local_image_server_config(conf_dir, "hd51")
    text = (conf_dir / "local-image-server.inc").read_text()
    assert f'TUXBOX_IMAGE_UPDATE_URL ?= "{URL}"\n' in text
    assert 'TUXBOX_IMAGE_UPDATE_MANIFEST_FILE ?= "manifest-${MACHINE}.json"\n' in text
    assert "TUXBOX_SERVICE_KEY" not in text
    assert "TUXBOX_IMAGE_UPDATE_BASE_URL ?=" not in text
    lines = (conf_dir / "local.conf").read_text().splitlines()
    assert "include conf/local-image-server.inc" in lines


def test_without_an_update_address_in_the_environment_nothing_is_added(
        builder, conf_dir, monkeypatch):
    monkeypatch.setenv("LOCAL_IMAGE_SERVER", "0")
    builder.ensure_local_image_server_config(conf_dir, "hd51")
    text = (conf_dir / "local-image-server.inc").read_text()
    assert "TUXBOX_IMAGE_UPDATE_URL" not in text
    assert "TUXBOX_IMAGE_UPDATE_MANIFEST_FILE" not in text


@pytest.mark.parametrize("url", ["github.com/x", 'https://x/"y', "https://x y",
                                 "ftp://x/y", "https://x/\\y"])
def test_an_unusable_update_address_stops_the_configuration(builder, conf_dir,
                                                            monkeypatch, url):
    monkeypatch.setenv("LOCAL_IMAGE_SERVER", "0")
    monkeypatch.setenv("TUXBOX_IMAGE_UPDATE_URL", url)
    with pytest.raises(SystemExit):
        builder.ensure_local_image_server_config(conf_dir, "hd51")
    assert not (conf_dir / "local-image-server.inc").exists()


@pytest.mark.parametrize("name", ["../manifest.json", "a/b.json", 'm".json',
                                  "m json", "..json"])
def test_an_unusable_manifest_name_stops_the_configuration(builder, conf_dir,
                                                           monkeypatch, name):
    monkeypatch.setenv("LOCAL_IMAGE_SERVER", "0")
    monkeypatch.setenv("TUXBOX_IMAGE_UPDATE_MANIFEST_FILE", name)
    with pytest.raises(SystemExit):
        builder.ensure_local_image_server_config(conf_dir, "hd51")
    assert not (conf_dir / "local-image-server.inc").exists()


def test_an_update_address_with_the_local_image_server_on_is_refused(
        builder, conf_dir, monkeypatch):
    # The local server's key would be baked in beside the other address.
    monkeypatch.setenv("TUXBOX_IMAGE_UPDATE_URL", URL)
    called = []
    monkeypatch.setattr(type(builder), "_service_key_for_bake",
                        lambda self, c, m: called.append(1) or "k" * 16)
    monkeypatch.setattr(type(builder), "_local_image_update_base_url",
                        lambda self: "http://192.0.2.1:33334/feed")
    with pytest.raises(SystemExit):
        builder.ensure_local_image_server_config(conf_dir, "hd51")
    assert not (conf_dir / "local-image-server.inc").exists()
    assert called == []


def test_a_key_conflict_names_no_key(builder, conf_dir, monkeypatch, capsys):
    env_key, file_key = "EnvKey0123456789", "FileKey012345678"
    monkeypatch.setenv("TUXBOX_SERVICE_KEY", env_key)
    monkeypatch.setattr(type(builder), "_detect_service_key_assignment",
                        lambda self, c, m: ("conf/local.conf", 3, file_key))
    messages = []
    monkeypatch.setattr(type(builder), "error",
                        lambda self, text: messages.append(text), raising=False)
    monkeypatch.setattr(type(builder), "info",
                        lambda self, text: messages.append(text), raising=False)
    with pytest.raises(SystemExit):
        builder._service_key_for_bake(conf_dir, "hd51")
    shown = "\n".join(messages) + capsys.readouterr().out
    assert "conflict" in shown
    assert env_key not in shown and file_key not in shown
