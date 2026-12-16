#!/usr/bin/env python3
"""Builds dist/weewx-smartmixin-X.Y.Z.zip, the file `weectl extension install` takes.

The archive holds exactly one top-level directory (weectl requires it) and an explicit list of
files: no tests, no CI files. Entries are sorted and carry fixed timestamps and permissions, so
the same sources always give the same bytes.

    python tools/build_zip.py [output-directory]      (default: dist/)
"""

import os
import re
import sys
import zipfile

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

MANIFEST = (
    "CHANGELOG.md",
    "LICENSE",
    "README.md",
    "bin/user/smartmixin.py",
    "install.py",
)

_FIXED_DATE = (2020, 1, 1, 0, 0, 0)
_VERSION_RE = re.compile(r'^VERSION = "(\d+\.\d+\.\d+)"$', re.MULTILINE)


def read_version(relpath):
    with open(os.path.join(REPO_DIR, relpath), encoding="utf-8") as f:
        match = _VERSION_RE.search(f.read())
    if match is None:
        raise SystemExit("no VERSION in %s" % relpath)
    return match.group(1)


def version():
    """The version, which install.py and the module must agree on."""
    versions = {read_version("install.py"), read_version("bin/user/smartmixin.py")}
    if len(versions) != 1:
        raise SystemExit(
            "install.py and bin/user/smartmixin.py disagree on VERSION: %s" % sorted(versions)
        )
    return versions.pop()


def build(out_dir=None):
    """Writes the zip into `out_dir` and returns its path."""
    out_dir = out_dir or os.path.join(REPO_DIR, "dist")
    name = "weewx-smartmixin-%s" % version()
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, name + ".zip")
    with zipfile.ZipFile(path, "w") as archive:
        for relpath in sorted(MANIFEST):
            with open(os.path.join(REPO_DIR, relpath), "rb") as f:
                data = f.read()
            info = zipfile.ZipInfo("%s/%s" % (name, relpath), date_time=_FIXED_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3  # Unix, so the permissions below are honoured
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data)
    return path


if __name__ == "__main__":
    print(build(sys.argv[1] if len(sys.argv) > 1 else None))
