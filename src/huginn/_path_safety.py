"""Validation helpers for plan identifiers and filesystem path containment."""

from __future__ import annotations

from pathlib import Path, PureWindowsPath


def validate_safe_identifier(value: str, *, kind: str) -> str:
    """Validate that a plan identifier is safe to use in file names.

    Rejects empty or whitespace-only values, NUL bytes, path separators,
    absolute paths, Windows drive prefixes, dot-only names (``"."`` and
    ``".."``), and leading or trailing ``".."`` traversal patterns.

    Args:
        value: Identifier string to validate.
        kind: Human-readable label included in error messages.

    Returns:
        The validated identifier unchanged.

    Raises:
        ValueError: If *value* is not a safe single-segment identifier.
    """
    if not value or not value.strip():
        raise ValueError(f"Invalid {kind}: identifier must be a non-empty string")
    if "\x00" in value:
        raise ValueError(f"Invalid {kind} {value!r}: must not contain NUL bytes")
    if "/" in value or "\\" in value:
        raise ValueError(f"Invalid {kind} {value!r}: must not contain path separators")
    if Path(value).is_absolute() or PureWindowsPath(value).drive:
        raise ValueError(
            f"Invalid {kind} {value!r}: must not be an absolute path or drive prefix"
        )
    stripped = value.strip()
    if stripped in {".", ".."} or stripped.startswith("..") or stripped.endswith(".."):
        raise ValueError(
            f"Invalid {kind} {value!r}: must not contain path traversal segments"
        )
    return value


def safe_child_path(base_dir: Path, filename: str, *, kind: str) -> Path:
    """Resolve a direct child path under *base_dir* and enforce containment.

    Args:
        base_dir: Parent directory that must contain the resulting file path.
        filename: Direct child file name (for example ``"1.0.0.json"``).
        kind: Human-readable label included in error messages.

    Returns:
        The child path ``base_dir / filename``.

    Raises:
        ValueError: If *filename* is unsafe or resolves outside *base_dir*.
    """
    validate_safe_identifier(filename, kind=kind)
    resolved_base = base_dir.resolve()
    candidate = base_dir / filename
    resolved_candidate = candidate.resolve()
    if (
        not resolved_candidate.is_relative_to(resolved_base)
        or resolved_candidate == resolved_base
    ):
        raise ValueError(
            f"Invalid {kind} {filename!r}: resolved path escapes {base_dir}"
        )
    return candidate
