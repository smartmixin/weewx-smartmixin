"""install.py, the release zip and weectl's extension engine (plan §11)."""

import importlib.util
import inspect
import os
import re
import zipfile

import configobj
import pytest

from helpers import KEY, REPO_DIR, WEEWX_VERSION
from user import smartmixin as sm

needs_weewx5 = pytest.mark.skipif(
    WEEWX_VERSION < (5, 0), reason="ExtensionEngine API differs on WeeWX 4 (best effort)"
)


def load_module(name, relpath):
    spec = importlib.util.spec_from_file_location(name, os.path.join(REPO_DIR, relpath))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def installer():
    return load_module("smartmixin_install", "install.py").loader()


@pytest.fixture
def build_zip():
    return load_module("smartmixin_build_zip", os.path.join("tools", "build_zip.py"))


def changelog_top_version():
    with open(os.path.join(REPO_DIR, "CHANGELOG.md")) as f:
        for line in f:
            m = re.match(r"^## \[(\d+\.\d+\.\d+)\]", line)
            if m:
                return m.group(1)
    raise AssertionError("no version entry in CHANGELOG.md")


def test_loader(installer):
    from weecfg.extension import ExtensionInstaller

    assert isinstance(installer, ExtensionInstaller)
    assert installer["name"] == "smartmixin"
    assert installer["version"] == sm.VERSION == changelog_top_version()
    assert re.fullmatch(r"\d+\.\d+\.\d+", sm.VERSION)
    assert installer["restful_services"] == "user.smartmixin.SmartMixin"
    assert installer["files"] == [("bin/user", ["bin/user/smartmixin.py"])]
    for _dest, files in installer["files"]:
        for path in files:
            assert os.path.isfile(os.path.join(REPO_DIR, path)), path
    section = installer["config"]["StdRESTful"]["SmartMixin"]
    assert section["key"] == "replace_me"
    assert "server_url" not in section


def test_installer_config_keeps_comments(installer):
    config = installer["config"]
    assert isinstance(config, configobj.ConfigObj)
    comments = " ".join(config["StdRESTful"]["SmartMixin"].comments["key"])
    assert "upload key" in comments


def test_installer_config_hints_backfill(installer):
    """backfill and backfill_days are commented hints, not set: the defaults apply."""
    section = installer["config"]["StdRESTful"]["SmartMixin"]
    assert "backfill" not in section and "backfill_days" not in section
    comments = "\n".join(section.comments["key"])
    assert "# backfill_days = 365" in comments
    assert "# backfill = false" in comments


def test_no_user_package_init_shipped():
    assert not os.path.exists(os.path.join(REPO_DIR, "bin", "user", "__init__.py"))


# -- the release zip -------------------------------------------------------------------------


def test_manifest_matches_installer(installer, build_zip):
    manifest = set(build_zip.MANIFEST)
    for _dest, files in installer["files"]:
        assert set(files) <= manifest
    assert {"install.py", "README.md", "CHANGELOG.md", "LICENSE"} <= manifest
    for path in manifest:
        assert os.path.isfile(os.path.join(REPO_DIR, path)), path
        assert not path.startswith("tests/") and not path.startswith(".")


def test_zip_layout_and_reproducible(build_zip, tmp_path):
    first = build_zip.build(str(tmp_path / "a"))
    second = build_zip.build(str(tmp_path / "b"))
    assert os.path.basename(first) == "weewx-smartmixin-%s.zip" % sm.VERSION
    with open(first, "rb") as f1, open(second, "rb") as f2:
        assert f1.read() == f2.read()
    with zipfile.ZipFile(first) as z:
        names = z.namelist()
    top = "weewx-smartmixin-%s/" % sm.VERSION
    assert all(n.startswith(top) for n in names)
    assert names == sorted(names)
    assert sorted(n[len(top) :] for n in names) == sorted(build_zip.MANIFEST)


# -- weectl's ExtensionEngine ----------------------------------------------------------------

WEEWX_CONF = """
WEEWX_ROOT = {root}

[StdRESTful]
    [[StationRegistry]]
        register_this_station = false

[StdReport]
    SKIN_ROOT = skins
    HTML_ROOT = public_html

[Engine]
    [[Services]]
        archive_services = weewx.engine.StdArchive
        restful_services = weewx.restx.StdStationRegistry, weewx.restx.StdWunderground
"""


@pytest.fixture
def station(tmp_path):
    root = tmp_path / "weewx-data"
    root.mkdir()
    path = root / "weewx.conf"
    path.write_text(WEEWX_CONF.format(root=str(root)))
    return str(root), str(path)


def _engine(config_path):
    import weecfg
    from weecfg.extension import ExtensionEngine
    from weeutil.printer import Printer

    # Read the way weectl does (it tracks whether WEEWX_ROOT was set in the file).
    config_path, config_dict = weecfg.read_config(config_path)
    return ExtensionEngine(config_path, config_dict, printer=Printer(verbosity=0))


def _install(config_path):
    engine = _engine(config_path)
    if len(inspect.signature(engine.install_from_dir).parameters) >= 2:
        engine.install_from_dir(REPO_DIR, None)  # WeeWX >= 5.2: extra_args
    else:
        engine.install_from_dir(REPO_DIR)


def _services(config):
    services = config["Engine"]["Services"]["restful_services"]
    return services if isinstance(services, list) else [services]


@needs_weewx5
def test_install_adds_section_and_service(station):
    root, config_path = station
    _install(config_path)
    config = configobj.ConfigObj(config_path, encoding="utf-8")
    assert config["StdRESTful"]["SmartMixin"]["key"] == "replace_me"
    assert _services(config) == [
        "weewx.restx.StdStationRegistry",
        "weewx.restx.StdWunderground",
        "user.smartmixin.SmartMixin",
    ]
    assert os.path.isfile(os.path.join(root, "bin", "user", "smartmixin.py"))
    assert os.path.isfile(
        os.path.join(root, "bin", "user", "installer", "smartmixin", "install.py")
    )
    assert not os.path.exists(os.path.join(root, "bin", "user", "__init__.py"))


@needs_weewx5
def test_reinstall_keeps_real_key(station):
    _root, config_path = station
    _install(config_path)
    config = configobj.ConfigObj(config_path, encoding="utf-8")
    config["StdRESTful"]["SmartMixin"]["key"] = KEY
    config["StdRESTful"]["SmartMixin"]["exclude_fields"] = "lightning_distance"
    config.write()
    _install(config_path)
    config = configobj.ConfigObj(config_path, encoding="utf-8")
    assert config["StdRESTful"]["SmartMixin"]["key"] == KEY
    assert config["StdRESTful"]["SmartMixin"]["exclude_fields"] == "lightning_distance"
    assert _services(config).count("user.smartmixin.SmartMixin") == 1


@needs_weewx5
def test_uninstall_removes_section_and_service(station):
    root, config_path = station
    _install(config_path)
    config = configobj.ConfigObj(config_path, encoding="utf-8")
    config["StdRESTful"]["SmartMixin"]["key"] = KEY
    config.write()
    _engine(config_path).uninstall_extension("smartmixin", no_confirm=True)
    config = configobj.ConfigObj(config_path, encoding="utf-8")
    assert "SmartMixin" not in config["StdRESTful"]
    assert "StationRegistry" in config["StdRESTful"]
    assert "user.smartmixin.SmartMixin" not in _services(config)
    assert not os.path.exists(os.path.join(root, "bin", "user", "smartmixin.py"))
    assert not os.path.exists(os.path.join(root, "bin", "user", "installer", "smartmixin"))
