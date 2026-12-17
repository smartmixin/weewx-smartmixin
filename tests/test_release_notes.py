"""tools/release_notes.py, which the release workflow uses for the tag check and the notes."""

import importlib.util
import os

import pytest

from helpers import REPO_DIR

CHANGELOG = """# Changelog

## [0.3.0] - 2026-12-17

Third beta.

### Added

- Update notice.

## [0.2.0] - Unreleased

Second beta.
"""


@pytest.fixture
def notes():
    path = os.path.join(REPO_DIR, "tools", "release_notes.py")
    spec = importlib.util.spec_from_file_location("smartmixin_release_notes", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_section_is_the_body_up_to_the_next_version(notes):
    assert notes.section("0.3.0", CHANGELOG) == "Third beta.\n\n### Added\n\n- Update notice.\n"


def test_undated_version_is_refused(notes):
    with pytest.raises(SystemExit, match="0.2.0 is not dated"):
        notes.section("0.2.0", CHANGELOG)


def test_missing_version_is_refused(notes):
    with pytest.raises(SystemExit, match="no section for 9.9.9"):
        notes.section("9.9.9", CHANGELOG)


def test_version_is_not_matched_as_a_prefix(notes):
    with pytest.raises(SystemExit, match="no section for 0.3"):
        notes.section("0.3", CHANGELOG)


def test_section_stops_at_any_level_two_heading(notes):
    text = "## [1.0.0] - 2027-01-01\n\nFirst.\n\n## [Unreleased]\n\nNot yet.\n"
    assert notes.section("1.0.0", text) == "First.\n"


def test_link_definitions_are_left_out(notes):
    text = "## [0.1.0] - 2026-12-01\n\nFirst.\n\n[0.1.0]: https://example.test/v0.1.0\n"
    assert notes.section("0.1.0", text) == "First.\n"
