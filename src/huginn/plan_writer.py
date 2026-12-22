"""Add test cases, groups and phase references to a test plan directory.

Shared by the commands that grow a test plan (`huginn inject` and
`huginn import`). Each helper loads one YAML file, changes it, and writes it
back only when something changed. Files are written with PyYAML, so comments
in a file that a helper rewrites are not kept.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import yaml

from huginn._path_safety import safe_child_path, validate_safe_identifier
from huginn.loaders import discover_yaml_files


class PlanWriteError(ValueError):
    """Raised when the test plan files cannot be updated."""


@dataclass(frozen=True)
class GroupUpdate:
    """Changes to apply to one test case group in a batched write.

    If the group already exists in any YAML file in the plan directory,
    ``tests`` and ``groups`` are appended to it in place. Otherwise, when
    ``create_entry`` is provided and ``apply_group_updates`` is given a
    ``default_path``, the group is created there.
    """

    group_id: str
    tests: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()
    create_entry: Mapping[str, object] | None = None


def cases_file_path(plan_path: Path, name: str) -> Path:
    """Return the file under ``test_cases/`` that holds a set of test cases."""
    try:
        validate_safe_identifier(name, kind="test cases file name")
        return safe_child_path(
            plan_path / "test_cases", f"{name}.yaml", kind="test cases file name"
        )
    except ValueError as exc:
        raise PlanWriteError(str(exc)) from exc


def groups_file_path(plan_path: Path, name: str) -> Path:
    """Return the file under ``groups/`` that holds a set of groups."""
    try:
        validate_safe_identifier(name, kind="groups file name")
        return safe_child_path(
            plan_path / "groups", f"{name}.yaml", kind="groups file name"
        )
    except ValueError as exc:
        raise PlanWriteError(str(exc)) from exc


def write_test_cases(
    path: Path, test_cases: Mapping[str, Mapping[str, object]]
) -> None:
    """Add or replace test case definitions in one YAML file."""
    data = load_raw_yaml(path) if path.exists() else {}
    existing = cast(dict[str, object], data.get("test_cases", {}))
    for test_id, entry in test_cases.items():
        existing[test_id] = dict(entry)
    data["test_cases"] = existing
    write_yaml(path, data)


def write_group(path: Path, group_id: str, entry: Mapping[str, object]) -> None:
    """Add or replace one group definition in one YAML file."""
    data = load_raw_yaml(path) if path.exists() else {}
    groups = cast(dict[str, object], data.get("test_case_groups", {}))
    groups[group_id] = dict(entry)
    data["test_case_groups"] = groups
    write_yaml(path, data)


def find_group_file(plan_path: Path, group_id: str) -> Path | None:
    """Return the YAML file in the plan directory that defines a group."""
    for path in discover_yaml_files(plan_path):
        data = load_raw_yaml(path)
        groups = data.get("test_case_groups")
        if isinstance(groups, dict) and isinstance(groups.get(group_id), dict):
            return path
    return None


def extend_group(
    plan_path: Path,
    group_id: str,
    *,
    tests: Iterable[str] = (),
    groups: Iterable[str] = (),
) -> bool:
    """Append tests and child groups to a group anywhere in the plan.

    IDs the group already lists are not added again.

    Returns:
        False if no YAML file in the plan directory defines the group.
    """
    return group_id in apply_group_updates(
        plan_path,
        [GroupUpdate(group_id=group_id, tests=tuple(tests), groups=tuple(groups))],
    )


def apply_group_updates(
    plan_path: Path,
    updates: Sequence[GroupUpdate],
    *,
    default_path: Path | None = None,
) -> set[str]:
    """Apply multiple group extensions and creations in one scan.

    Discovers YAML files in ``plan_path`` once, parses each file at most once,
    applies all extensions to existing groups in memory, writes any newly
    created groups to ``default_path``, and writes each modified file once.

    Returns:
        The IDs of groups that were found or created.
    """
    if not updates:
        return set()

    wanted_ids = {update.group_id for update in updates}
    loaded_files, group_locations, default_loaded = _scan_group_files(
        plan_path, wanted_ids, default_path
    )
    default_file_key, default_data = default_loaded or (default_path, None)

    dirty_files: dict[Path, dict[str, object]] = {}
    handled: set[str] = set()

    for update in updates:
        existing_path = group_locations.get(update.group_id)
        if existing_path is not None:
            data = loaded_files[existing_path]
            if _extend_group_in_data(data, update):
                dirty_files[existing_path] = data
            handled.add(update.group_id)
        elif update.create_entry is not None and default_file_key is not None:
            if default_data is None:
                default_data = (
                    load_raw_yaml(default_file_key) if default_file_key.exists() else {}
                )
            _ensure_groups_mapping(default_data)[update.group_id] = dict(
                update.create_entry
            )
            loaded_files[default_file_key] = default_data
            group_locations[update.group_id] = default_file_key
            dirty_files[default_file_key] = default_data
            handled.add(update.group_id)

    for path, data in dirty_files.items():
        write_yaml(path, data)

    return handled


def _scan_group_files(
    plan_path: Path,
    wanted_ids: set[str],
    default_path: Path | None,
) -> tuple[
    dict[Path, dict[str, object]],
    dict[str, Path],
    tuple[Path, dict[str, object]] | None,
]:
    """Locate requested groups in one scan, also capturing ``default_path`` if seen."""
    resolved_default = default_path.resolve() if default_path is not None else None
    loaded_files: dict[Path, dict[str, object]] = {}
    group_locations: dict[str, Path] = {}
    default_loaded: tuple[Path, dict[str, object]] | None = None

    for path in discover_yaml_files(plan_path):
        data = load_raw_yaml(path)
        if resolved_default is not None and path.resolve() == resolved_default:
            default_loaded = (path, data)
        if _record_group_matches(path, data, wanted_ids, group_locations):
            loaded_files[path] = data
        if len(group_locations) == len(wanted_ids):
            break

    return loaded_files, group_locations, default_loaded


def _record_group_matches(
    path: Path,
    data: dict[str, object],
    wanted_ids: set[str],
    group_locations: dict[str, Path],
) -> bool:
    """Record any unlocated ``wanted_ids`` defined in ``data``."""
    groups = data.get("test_case_groups")
    if not isinstance(groups, dict):
        return False
    matched_any = False
    for group_id in wanted_ids:
        if group_id not in group_locations and isinstance(groups.get(group_id), dict):
            group_locations[group_id] = path
            matched_any = True
    return matched_any


def _extend_group_in_data(data: dict[str, object], update: GroupUpdate) -> bool:
    """Apply ``update``'s tests and child groups to an existing group in ``data``."""
    groups_map = cast(dict[str, object], data["test_case_groups"])
    group = cast(dict[str, object], groups_map[update.group_id])
    changed = _append_missing(group, "tests", update.tests)
    return _append_missing(group, "groups", update.groups) or changed


def _ensure_groups_mapping(data: dict[str, object]) -> dict[str, object]:
    """Return ``data['test_case_groups']``, creating a mapping if absent."""
    groups_map = data.get("test_case_groups")
    if not isinstance(groups_map, dict):
        groups_map = {}
        data["test_case_groups"] = groups_map
    return cast(dict[str, object], groups_map)


def add_group_to_phases(plan_path: Path, group_id: str, phases: Iterable[str]) -> None:
    """Add a group to each named phase, in every scenario that has the phase.

    Updates every discovered YAML file containing a ``scenarios`` mapping.

    Raises:
        PlanWriteError: If no YAML file in the plan has a ``scenarios`` mapping.
    """
    scenario_files = _load_scenarios_files(plan_path)
    if not scenario_files:
        raise PlanWriteError("No scenarios mapping found in test plan")

    wanted = list(phases)
    for path, data in scenario_files:
        scenarios = cast(dict[str, object], data["scenarios"])
        changed = False
        for scenario in scenarios.values():
            if not isinstance(scenario, dict):
                continue
            raw_phases = cast(dict[str, object], scenario).get("phases")
            if not isinstance(raw_phases, dict):
                continue
            for name in wanted:
                phase = cast(dict[str, object], raw_phases).get(name)
                if isinstance(phase, dict):
                    changed = (
                        _append_missing(
                            cast(dict[str, object], phase),
                            "test_case_groups",
                            [group_id],
                        )
                        or changed
                    )
        if changed:
            write_yaml(path, data)


def find_scenarios_files(plan_path: Path) -> list[Path]:
    """Return every discovered YAML file that defines a ``scenarios`` mapping."""
    return [path for path, _ in _load_scenarios_files(plan_path)]


def find_scenarios_file(plan_path: Path) -> Path:
    """Locate a scenarios YAML file in a test plan directory.

    Prefers a discovered YAML file containing a ``scenarios`` mapping,
    falling back to top-level ``scenarios*.yaml`` or ``scenarios*.yml``.

    Raises:
        PlanWriteError: If no scenarios file is found.
    """
    scenario_files = find_scenarios_files(plan_path)
    if scenario_files:
        default = plan_path / "scenarios.yaml"
        return default if default in scenario_files else scenario_files[0]
    path = plan_path / "scenarios.yaml"
    if path.exists():
        return path
    candidates = sorted(plan_path.glob("scenarios*.yaml")) + sorted(
        plan_path.glob("scenarios*.yml")
    )
    if candidates:
        return candidates[0]
    raise PlanWriteError("No scenarios.yaml found in test plan")


def load_raw_yaml(path: Path) -> dict[str, object]:
    """Load a YAML file into a raw dictionary.

    Raises:
        PlanWriteError: If the root of the file is not a mapping.
    """
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise PlanWriteError(f"Expected mapping at root of {path}")
    return cast(dict[str, object], loaded)


def write_yaml(path: Path, data: Mapping[str, object]) -> None:
    """Write a dictionary to a YAML file, creating parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.dump(dict(data), default_flow_style=False, sort_keys=False),
        encoding="utf-8",
    )


def _load_scenarios_files(plan_path: Path) -> list[tuple[Path, dict[str, object]]]:
    """Load every discovered YAML file that contains a ``scenarios`` mapping."""
    found: list[tuple[Path, dict[str, object]]] = []
    for path in discover_yaml_files(plan_path):
        data = load_raw_yaml(path)
        if isinstance(data.get("scenarios"), dict):
            found.append((path, data))
    return found


def _append_missing(
    mapping: dict[str, object], key: str, values: Iterable[str]
) -> bool:
    """Append values missing from ``mapping[key]``, creating the list if needed."""
    new = list(values)
    if not new:
        return False
    current = mapping.get(key)
    items = cast(list[str], current) if isinstance(current, list) else []
    added = [value for value in new if value not in items]
    if not added:
        return False
    items.extend(added)
    mapping[key] = items
    return True


def extend_test_case_targets(
    plan_path: Path,
    updates: Sequence[tuple[str, str, Iterable[str]]],
) -> set[str]:
    """Apply multiple ``target.<field>`` updates across the plan in one scan.

    Discovers YAML files in ``plan_path`` once, parses each file at most once,
    applies every matching update in memory, and writes each modified file once.

    Returns:
        The ``test_id`` values whose requested ``target.<field>`` lists were
        found and updated (or already contained all values).
    """
    if not updates:
        return set()

    updates_by_id: dict[str, list[tuple[str, list[str]]]] = {}
    for test_id, field, values in updates:
        updates_by_id.setdefault(test_id, []).append((field, list(values)))

    remaining = set(updates_by_id)
    updated_ids: set[str] = set()

    for path in discover_yaml_files(plan_path):
        if not remaining:
            break
        data = load_raw_yaml(path)
        matched_ids, file_changed = _apply_target_updates_to_file(
            data, remaining, updates_by_id
        )
        updated_ids.update(matched_ids)
        if file_changed:
            write_yaml(path, data)

    return updated_ids


def _apply_target_updates_to_file(
    data: dict[str, object],
    remaining: set[str],
    updates_by_id: Mapping[str, list[tuple[str, list[str]]]],
) -> tuple[set[str], bool]:
    """Apply pending target updates to test cases defined in ``data``."""
    test_cases = data.get("test_cases")
    if not isinstance(test_cases, dict):
        return set(), False
    cases_map = cast(dict[str, object], test_cases)
    updated_ids: set[str] = set()
    file_changed = False
    for test_id in list(remaining):
        entry = cases_map.get(test_id)
        if not isinstance(entry, dict):
            continue
        remaining.remove(test_id)
        all_valid, entry_changed = _apply_target_updates_to_entry(
            cast(dict[str, object], entry), updates_by_id[test_id]
        )
        if all_valid:
            updated_ids.add(test_id)
        file_changed = entry_changed or file_changed
    return updated_ids, file_changed


def _apply_target_updates_to_entry(
    entry: dict[str, object],
    field_updates: Sequence[tuple[str, list[str]]],
) -> tuple[bool, bool]:
    """Append missing values to ``entry['target'][field]`` for each update."""
    target = entry.get("target")
    if not isinstance(target, dict):
        return False, False
    target_map = cast(dict[str, object], target)
    all_valid = True
    changed = False
    for field, values in field_updates:
        if not isinstance(target_map.get(field), list):
            all_valid = False
            continue
        if _append_missing(target_map, field, values):
            changed = True
    return all_valid, changed


def extend_test_case_target(
    plan_path: Path, test_id: str, field: str, values: Iterable[str]
) -> bool:
    """Append values to ``target.<field>`` of a test case anywhere in the plan.

    Returns:
        False if no YAML file in the plan directory defines the test case
        with a ``target.<field>`` list.
    """
    return test_id in extend_test_case_targets(plan_path, [(test_id, field, values)])
