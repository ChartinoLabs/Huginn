"""Unit tests for shared identifier validation and path containment helpers."""

from __future__ import annotations

from pathlib import Path

import pytest

from huginn._path_safety import safe_child_path, validate_safe_identifier


@pytest.mark.parametrize(
    "identifier",
    [
        "1.0.0",
        "3.0.0-post-change",
        "IOSXE-CDP-GLOBAL-1",
        "bgp:peer-state",
        "suite_1.v2",
        "a",
    ],
)
def test_validate_safe_identifier_accepts_valid_names(identifier: str) -> None:
    """Legitimate identifier characters including dots, hyphens, colons pass."""
    assert validate_safe_identifier(identifier, kind="test_id") == identifier


@pytest.mark.parametrize(
    "bad_identifier",
    [
        "",
        "   ",
        ".",
        "..",
        " .. ",
        "..hidden",
        "trailing..",
        "../escape",
        "../../escape",
        "bgp/peer-state",
        "bgp\\peer-state",
        "/tmp/pwned",
        "C:evil",
        "d:relative",
        "bad\x00id",
    ],
)
def test_validate_safe_identifier_rejects_unsafe_names(bad_identifier: str) -> None:
    """Empty, traversal, separator, drive-prefix, and NUL values are rejected."""
    with pytest.raises(ValueError, match="Invalid test_id"):
        validate_safe_identifier(bad_identifier, kind="test_id")


def test_safe_child_path_returns_contained_child(tmp_path: Path) -> None:
    """Valid child filename resolves inside base_dir."""
    base_dir = tmp_path / "parameters"
    assert safe_child_path(base_dir, "1.0.0.json", kind="test_id") == (
        base_dir / "1.0.0.json"
    )


def test_safe_child_path_rejects_symlink_escape(tmp_path: Path) -> None:
    """A symlink inside base_dir pointing outside base_dir is rejected."""
    base_dir = tmp_path / "parameters"
    base_dir.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    link = base_dir / "escape.json"
    link.symlink_to(outside)

    with pytest.raises(ValueError, match="escapes"):
        safe_child_path(base_dir, "escape.json", kind="test_id")
