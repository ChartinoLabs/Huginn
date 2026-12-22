"""Unit tests for the shared test plan writer."""

from collections import Counter
from pathlib import Path
from typing import Any

import pytest
import yaml

import huginn.plan_writer as plan_writer_module
from huginn.plan_writer import (
    GroupUpdate,
    PlanWriteError,
    add_group_to_phases,
    apply_group_updates,
    cases_file_path,
    extend_group,
    extend_test_case_target,
    extend_test_case_targets,
    find_group_file,
    find_scenarios_file,
    find_scenarios_files,
    groups_file_path,
    load_raw_yaml,
    write_group,
    write_test_cases,
)


def _write(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data))


def _read(path: Path) -> Any:  # noqa: ANN401
    return yaml.safe_load(path.read_text())


def test_write_test_cases_adds_and_replaces(tmp_path: Path) -> None:
    """New IDs are added, existing IDs replaced, others kept."""
    path = cases_file_path(tmp_path, "g")
    _write(path, {"test_cases": {"A": {"title": "old"}, "B": {"title": "keep"}}})
    write_test_cases(path, {"A": {"title": "new"}, "C": {"title": "added"}})
    assert _read(path)["test_cases"] == {
        "A": {"title": "new"},
        "B": {"title": "keep"},
        "C": {"title": "added"},
    }


def test_write_group_creates_file(tmp_path: Path) -> None:
    """A group is written to a new file under ``groups/``."""
    path = groups_file_path(tmp_path, "g")
    write_group(path, "g", {"tests": ["A"]})
    assert _read(path) == {"test_case_groups": {"g": {"tests": ["A"]}}}


def test_extend_group_appends_missing_ids_only(tmp_path: Path) -> None:
    """Tests and child groups already listed are not added again."""
    path = tmp_path / "groups" / "x.yml"
    _write(path, {"test_case_groups": {"g": {"tests": ["A"]}}})
    assert extend_group(tmp_path, "g", tests=["A", "B"], groups=["child"])
    assert _read(path)["test_case_groups"] == {
        "g": {"tests": ["A", "B"], "groups": ["child"]}
    }


def test_extend_group_without_changes_leaves_file(tmp_path: Path) -> None:
    """Nothing is rewritten when every ID is already listed."""
    path = tmp_path / "groups" / "x.yaml"
    path.parent.mkdir()
    path.write_text("test_case_groups:\n  g: {tests: [A]}  # keep me\n")
    assert extend_group(tmp_path, "g", tests=["A"])
    assert "# keep me" in path.read_text()


def test_extend_group_reports_missing_group(tmp_path: Path) -> None:
    """A group defined nowhere under ``groups/`` is reported, not created."""
    assert not extend_group(tmp_path, "g", tests=["A"])
    assert find_group_file(tmp_path, "g") is None


def test_add_group_to_phases_in_every_scenario(tmp_path: Path) -> None:
    """The group is added to each named phase of each scenario, once."""
    path = tmp_path / "scenarios.yaml"
    _write(
        path,
        {
            "scenarios": {
                "one": {"phases": {"pre": {"test_case_groups": ["base"]}}},
                "two": {"phases": {"pre": {}, "post": {}}},
            }
        },
    )
    add_group_to_phases(tmp_path, "new", ["pre", "missing"])
    add_group_to_phases(tmp_path, "new", ["pre"])
    scenarios = _read(path)["scenarios"]
    assert scenarios["one"]["phases"]["pre"]["test_case_groups"] == ["base", "new"]
    assert scenarios["two"]["phases"]["pre"]["test_case_groups"] == ["new"]
    assert scenarios["two"]["phases"]["post"] == {}


def test_scenarios_file_errors(tmp_path: Path) -> None:
    """A missing scenarios file or mapping is a write error."""
    with pytest.raises(PlanWriteError, match="No scenarios.yaml"):
        find_scenarios_file(tmp_path)
    _write(tmp_path / "scenarios-main.yaml", {"other": 1})
    assert find_scenarios_file(tmp_path).name == "scenarios-main.yaml"
    with pytest.raises(PlanWriteError, match="No scenarios mapping"):
        add_group_to_phases(tmp_path, "g", ["pre"])


def test_extend_test_case_target(tmp_path: Path) -> None:
    """Target values are appended to the file that defines the test case."""
    path = tmp_path / "nested" / "cases.yaml"
    _write(path, {"test_cases": {"A": {"target": {"os": ["x"]}}, "B": {}}})
    assert extend_test_case_target(tmp_path, "A", "os", ["x", "y"])
    assert _read(path)["test_cases"]["A"] == {"target": {"os": ["x", "y"]}}
    assert not extend_test_case_target(tmp_path, "B", "os", ["y"])
    assert not extend_test_case_target(tmp_path, "missing", "os", ["y"])


def test_load_raw_yaml_requires_mapping(tmp_path: Path) -> None:
    """A YAML file whose root is not a mapping is rejected."""
    path = tmp_path / "x.yaml"
    path.write_text("- a\n")
    with pytest.raises(PlanWriteError, match="Expected mapping"):
        load_raw_yaml(path)


@pytest.mark.parametrize(
    "bad_name",
    ["../../evil", "/tmp/evil", "sub/dir", "sub\\dir", "", ".", "..", "C:evil"],
)
def test_cases_and_groups_file_path_reject_unsafe_names(
    tmp_path: Path, bad_name: str
) -> None:
    """Path traversal and unsafe names raise PlanWriteError."""
    with pytest.raises(PlanWriteError, match="Invalid test cases file name"):
        cases_file_path(tmp_path, bad_name)
    with pytest.raises(PlanWriteError, match="Invalid groups file name"):
        groups_file_path(tmp_path, bad_name)


def test_find_and_extend_group_discovers_nested_and_root_files(tmp_path: Path) -> None:
    """Nested group files and root ``groups.yaml`` are found and updated in place."""
    nested = tmp_path / "groups" / "routing" / "bgp.yaml"
    root_groups = tmp_path / "groups.yaml"
    ignored = tmp_path / "groups" / "_draft.yaml"
    _write(nested, {"test_case_groups": {"bgp": {"tests": ["BGP-1"]}}})
    _write(root_groups, {"test_case_groups": {"baseline": {"groups": ["bgp"]}}})
    _write(ignored, {"test_case_groups": {"draft": {"tests": ["D-1"]}}})

    assert find_group_file(tmp_path, "bgp") == nested
    assert find_group_file(tmp_path, "baseline") == root_groups
    assert find_group_file(tmp_path, "draft") is None

    assert extend_group(tmp_path, "bgp", tests=["BGP-1", "BGP-2"])
    assert extend_group(tmp_path, "baseline", groups=["imported"])
    assert _read(nested)["test_case_groups"]["bgp"]["tests"] == ["BGP-1", "BGP-2"]
    assert _read(root_groups)["test_case_groups"]["baseline"]["groups"] == [
        "bgp",
        "imported",
    ]


def test_add_group_to_phases_updates_yml_and_multi_file_scenarios(
    tmp_path: Path,
) -> None:
    """Phases are updated across ``.yml`` and ``scenarios/*.yaml`` files."""
    core = tmp_path / "scenarios" / "core.yaml"
    edge = tmp_path / "scenarios" / "edge.yml"
    other = tmp_path / "scenarios" / "post_only.yaml"
    ignored = tmp_path / "scenarios" / "_hidden.yaml"
    _write(
        core,
        {"scenarios": {"core": {"phases": {"pre": {"test_case_groups": ["base"]}}}}},
    )
    _write(edge, {"scenarios": {"edge": {"phases": {"pre": {}}}}})
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text("scenarios:\n  p:\n    phases:\n      post: {}  # keep\n")
    _write(ignored, {"scenarios": {"hidden": {"phases": {"pre": {}}}}})

    found = find_scenarios_files(tmp_path)
    assert found == sorted([core, edge, other])
    assert find_scenarios_file(tmp_path) == found[0]

    add_group_to_phases(tmp_path, "catalog-import", ["pre"])

    assert _read(core)["scenarios"]["core"]["phases"]["pre"]["test_case_groups"] == [
        "base",
        "catalog-import",
    ]
    assert _read(edge)["scenarios"]["edge"]["phases"]["pre"]["test_case_groups"] == [
        "catalog-import"
    ]
    assert "# keep" in other.read_text()
    assert _read(ignored)["scenarios"]["hidden"]["phases"]["pre"] == {}


def test_extend_test_case_targets_batches_reads_and_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multiple target updates parse each YAML file once and write once per file."""
    file_a = tmp_path / "test_cases" / "a.yaml"
    file_b = tmp_path / "test_cases" / "b.yaml"
    unrelated = tmp_path / "groups" / "base.yaml"
    _write(
        file_a,
        {
            "test_cases": {
                "TC-1": {"target": {"os": ["iosxe"]}},
                "TC-2": {"target": {"os": ["iosxe"]}},
                "TC-NO-TARGET": {},
            }
        },
    )
    _write(
        file_b,
        {
            "test_cases": {
                "TC-3": {"target": {"os": ["nxos"]}},
                "TC-UNCHANGED": {"target": {"os": ["iosxe", "nxos"]}},
            }
        },
    )
    _write(unrelated, {"test_case_groups": {"base": {"tests": ["TC-1"]}}})

    reads: Counter[Path] = Counter()
    writes: Counter[Path] = Counter()
    orig_load = plan_writer_module.load_raw_yaml
    orig_write = plan_writer_module.write_yaml

    def counting_load(path: Path) -> dict[str, object]:
        reads[path] += 1
        return orig_load(path)

    def counting_write(path: Path, data: Any) -> None:  # noqa: ANN401
        writes[path] += 1
        orig_write(path, data)

    monkeypatch.setattr(plan_writer_module, "load_raw_yaml", counting_load)
    monkeypatch.setattr(plan_writer_module, "write_yaml", counting_write)

    applied = extend_test_case_targets(
        tmp_path,
        [
            ("TC-1", "os", ["nxos"]),
            ("TC-2", "os", ["nxos", "eos"]),
            ("TC-3", "os", ["eos"]),
            ("TC-UNCHANGED", "os", ["iosxe"]),
            ("TC-NO-TARGET", "os", ["nxos"]),
            ("TC-MISSING", "os", ["nxos"]),
        ],
    )

    assert applied == {"TC-1", "TC-2", "TC-3", "TC-UNCHANGED"}
    assert all(count <= 1 for count in reads.values())
    assert writes == {file_a: 1, file_b: 1}
    assert _read(file_a)["test_cases"]["TC-1"]["target"] == {"os": ["iosxe", "nxos"]}
    assert _read(file_a)["test_cases"]["TC-2"]["target"] == {
        "os": ["iosxe", "nxos", "eos"]
    }
    assert _read(file_b)["test_cases"]["TC-3"]["target"] == {"os": ["nxos", "eos"]}


def test_apply_group_updates_batches_reads_and_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Group extensions and creations parse each file once and write once per file."""
    nested = tmp_path / "groups" / "routing" / "bgp.yaml"
    default_path = groups_file_path(tmp_path, "imported")
    _write(nested, {"test_case_groups": {"imported-bgp": {"tests": ["BGP-1"]}}})
    _write(
        default_path,
        {"test_case_groups": {"imported": {"groups": ["imported-bgp"]}}},
    )

    reads: Counter[Path] = Counter()
    writes: Counter[Path] = Counter()
    orig_load = plan_writer_module.load_raw_yaml
    orig_write = plan_writer_module.write_yaml

    def counting_load(path: Path) -> dict[str, object]:
        reads[path] += 1
        return orig_load(path)

    def counting_write(path: Path, data: Any) -> None:  # noqa: ANN401
        writes[path] += 1
        orig_write(path, data)

    monkeypatch.setattr(plan_writer_module, "load_raw_yaml", counting_load)
    monkeypatch.setattr(plan_writer_module, "write_yaml", counting_write)

    handled = apply_group_updates(
        tmp_path,
        [
            GroupUpdate(
                "imported-bgp",
                tests=("BGP-2",),
                create_entry={"name": "bgp", "tests": ["BGP-2"]},
            ),
            GroupUpdate(
                "imported-ospf",
                tests=("OSPF-1",),
                create_entry={"name": "ospf", "tests": ["OSPF-1"]},
            ),
            GroupUpdate(
                "imported-isis",
                tests=("ISIS-1",),
                create_entry={"name": "isis", "tests": ["ISIS-1"]},
            ),
            GroupUpdate(
                "imported",
                groups=("imported-bgp", "imported-ospf", "imported-isis"),
                create_entry={"groups": ["imported-bgp", "imported-ospf"]},
            ),
        ],
        default_path=default_path,
    )

    assert handled == {"imported-bgp", "imported-ospf", "imported-isis", "imported"}
    assert reads == {nested: 1, default_path: 1}
    assert writes == {nested: 1, default_path: 1}
    assert _read(nested)["test_case_groups"] == {
        "imported-bgp": {"tests": ["BGP-1", "BGP-2"]}
    }
    assert _read(default_path)["test_case_groups"] == {
        "imported": {"groups": ["imported-bgp", "imported-ospf", "imported-isis"]},
        "imported-ospf": {"name": "ospf", "tests": ["OSPF-1"]},
        "imported-isis": {"name": "isis", "tests": ["ISIS-1"]},
    }
