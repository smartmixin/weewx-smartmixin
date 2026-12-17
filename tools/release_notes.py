#!/usr/bin/env python3
"""Prints the CHANGELOG section of a release, for the GitHub Release description.

Fails unless CHANGELOG.md has `## [X.Y.Z] - YYYY-MM-DD` for that version: a version still
marked "Unreleased", or missing, is not released.

    python tools/release_notes.py X.Y.Z      the section's body
    python tools/release_notes.py --version  the code's version (tools/build_zip.py)
"""

import os
import re
import sys

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_HEADING_RE = re.compile(r"^## \[(\d+\.\d+\.\d+)\](.*)$")
_DATED_RE = re.compile(r"^ - \d{4}-\d{2}-\d{2}$")
# Keep a Changelog link definitions, e.g. "[0.1.0]: https://...", usually at the end of the file.
_LINK_DEFINITION_RE = re.compile(r"^\[[^\]]+\]: ")


def section(version, text):
    """The body of `version`'s section in `text`, without its heading."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        match = _HEADING_RE.match(line)
        if match is None or match.group(1) != version:
            continue
        if not _DATED_RE.match(match.group(2)):
            raise SystemExit("CHANGELOG.md: %s is not dated (%r)" % (version, line))
        body = []
        for following in lines[i + 1 :]:
            if following.startswith("## "):
                break
            if not _LINK_DEFINITION_RE.match(following):
                body.append(following)
        return "\n".join(body).strip() + "\n"
    raise SystemExit("CHANGELOG.md has no section for %s" % version)


def main(argv):
    if argv == ["--version"]:
        sys.path.insert(0, os.path.join(REPO_DIR, "tools"))
        import build_zip

        print(build_zip.version())
        return
    if len(argv) != 1:
        raise SystemExit(__doc__)
    with open(os.path.join(REPO_DIR, "CHANGELOG.md"), encoding="utf-8") as f:
        sys.stdout.write(section(argv[0], f.read()))


if __name__ == "__main__":
    main(sys.argv[1:])
