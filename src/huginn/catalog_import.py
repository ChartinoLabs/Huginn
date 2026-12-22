"""Select jobs from a catalog by the features scoped on each device.

A catalog is a package of jobs plus an index describing each one. A scope lists
the features found on each device. ``compute_import_plan`` matches the two and
returns the test cases to add to a test plan, without reading or writing files,
so other tools can call it and render the result their own way.

``apply_import_plan`` writes a plan into a test plan directory, then reloads
the test plan to check that it loads and holds what was imported.

The three input formats are documented in ``docs/reference/catalog-import.md``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from importlib.util import find_spec
from pathlib import Path
from typing import cast

import yaml

from huginn._path_safety import validate_safe_identifier
from huginn.enums import MatchLevel, TargetMode
from huginn.loaders import ConfigurationError, load_test_plan
from huginn.models import Testbed, TestCaseDefinition, TestPlan
from huginn.plan_writer import (
    GroupUpdate,
    PlanWriteError,
    add_group_to_phases,
    apply_group_updates,
    cases_file_path,
    extend_test_case_targets,
    find_group_file,
    find_scenarios_files,
    groups_file_path,
    write_test_cases,
)

INDEX_FILENAMES = ("index.json", "index.yaml", "index.yml")
TAXONOMY_FILENAMES = ("taxonomy.yaml", "taxonomy.yml", "taxonomy.json")
DEFAULT_ARCHETYPES = ("static-validation", "volatile-validation")
DEFAULT_GROUP = "catalog-import"
CATALOG_TAG = "catalog"
FRAMEWORK = "huginn"

_MATCH_ORDER = (MatchLevel.SUBFEATURE, MatchLevel.FEATURE, MatchLevel.CATEGORY)


class CatalogImportError(ValueError):
    """Raised when catalog, taxonomy or scope input cannot be used."""


class ImportVerificationError(CatalogImportError):
    """Raised when a written test plan does not load or lacks the import."""


@dataclass(frozen=True)
class CatalogEntry:
    """One job described by a catalog index."""

    key: str
    job: str
    title: str
    operating_systems: tuple[str, ...]
    category: str
    feature: str
    subfeature: str
    archetype: str


@dataclass(frozen=True)
class Taxonomy:
    """Optional names and aliases that make matching broader than exact text.

    ``os_aliases`` maps each normalized alias, and each canonical name, to its
    canonical name. ``subfeatures_by_feature`` and ``features_by_category``
    hold normalized names.
    """

    os_aliases: Mapping[str, str] = field(default_factory=dict)
    subfeatures_by_feature: Mapping[str, frozenset[str]] = field(default_factory=dict)
    features_by_category: Mapping[str, frozenset[str]] = field(default_factory=dict)
    always_include: tuple[str, ...] = ()

    def canonical_os(self, name: str) -> str:
        """Return the canonical name for an operating system name or alias."""
        normalized = _normalize(name)
        return self.os_aliases.get(normalized, normalized)


@dataclass(frozen=True)
class Catalog:
    """A loaded catalog: its Huginn entries and optional taxonomy.

    ``taxonomy_path`` is the taxonomy file that was loaded, or ``None`` when
    there was none, in which case ``taxonomy`` is empty and names must match
    exactly.
    """

    entries: tuple[CatalogEntry, ...]
    taxonomy: Taxonomy = field(default_factory=Taxonomy)
    source: str = ""
    taxonomy_path: Path | None = None

    @property
    def has_taxonomy(self) -> bool:
        """Return whether a taxonomy file was loaded."""
        return self.taxonomy_path is not None


@dataclass(frozen=True)
class ScopedDevice:
    """The features found on one device.

    ``os`` is matched against the catalog. ``target_os``, when set, is the
    name new test cases target instead, for example the device's ``os`` in a
    testbed that names operating systems differently from the scope.

    ``excluded`` names subfeatures or features that do not apply to the
    device. Their jobs are never selected for it, even when a broader name in
    ``features`` matches them.
    """

    name: str
    os: str
    features: tuple[str, ...]
    target_os: str | None = None
    excluded: tuple[str, ...] = ()


@dataclass(frozen=True)
class Scope:
    """The features found on every scoped device."""

    devices: tuple[ScopedDevice, ...]


@dataclass(frozen=True)
class ImportOptions:
    """Choices that shape matching and the test cases created."""

    match_level: MatchLevel = MatchLevel.FEATURE
    archetypes: tuple[str, ...] = DEFAULT_ARCHETYPES
    target_mode: TargetMode = TargetMode.OS
    features: tuple[str, ...] = ()
    group_id: str = DEFAULT_GROUP
    tags: tuple[str, ...] = ()
    phases: tuple[str, ...] = ()
    parent_group: str | None = None


@dataclass(frozen=True)
class FeatureMatch:
    """Catalog jobs selected for one scoped feature on one device."""

    device: str
    os: str
    feature: str
    level: MatchLevel | None
    jobs: tuple[str, ...]


@dataclass(frozen=True)
class FeatureGap:
    """A scoped feature with no matching catalog job, on one or more devices."""

    feature: str
    os: str
    devices: tuple[str, ...]


@dataclass(frozen=True)
class ExcludedJob:
    """A job that matched a device but was left out by one of its exclusions."""

    device: str
    os: str
    job: str
    excluded: str


@dataclass(frozen=True)
class NewTestCase:
    """A test case the import adds, and the child group it belongs to."""

    test_id: str
    group_id: str
    group_name: str
    entry: dict[str, object]


@dataclass(frozen=True)
class TargetUpdate:
    """New targets for a catalog job already in the test plan."""

    test_id: str
    job: str
    field: str
    added: tuple[str, ...]


@dataclass(frozen=True)
class ImportPlan:
    """Everything an import would change, and why.

    ``matches`` and ``gaps`` explain the selection, and ``excluded_jobs``
    lists the jobs that scope exclusions kept out of it. ``new_test_cases``,
    ``target_updates`` and ``skipped_jobs`` describe the change to the plan.
    ``taxonomy_path`` is the taxonomy the catalog was matched with, if any.
    """

    matches: tuple[FeatureMatch, ...]
    gaps: tuple[FeatureGap, ...]
    new_test_cases: tuple[NewTestCase, ...]
    target_updates: tuple[TargetUpdate, ...]
    skipped_jobs: tuple[str, ...]
    group_id: str
    phases: tuple[str, ...] = ()
    parent_group: str | None = None
    excluded_jobs: tuple[ExcludedJob, ...] = ()
    taxonomy_path: str | None = None

    @property
    def has_changes(self) -> bool:
        """Return whether applying the plan would change any file."""
        return bool(self.new_test_cases or self.target_updates)

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-serializable form of the plan for reports."""
        return {
            "group": self.group_id,
            "phases": list(self.phases),
            "parent_group": self.parent_group,
            "taxonomy": self.taxonomy_path,
            "matches": [
                {
                    "device": m.device,
                    "os": m.os,
                    "feature": m.feature,
                    "level": str(m.level) if m.level else None,
                    "jobs": list(m.jobs),
                }
                for m in self.matches
            ],
            "gaps": [
                {"feature": g.feature, "os": g.os, "devices": list(g.devices)}
                for g in self.gaps
            ],
            "new_test_cases": [
                {"id": tc.test_id, "group": tc.group_id, **tc.entry}
                for tc in self.new_test_cases
            ],
            "target_updates": [
                {
                    "id": u.test_id,
                    "job": u.job,
                    "field": u.field,
                    "added": list(u.added),
                }
                for u in self.target_updates
            ],
            "skipped_jobs": list(self.skipped_jobs),
            "excluded_jobs": [
                {"device": e.device, "os": e.os, "job": e.job, "excluded": e.excluded}
                for e in self.excluded_jobs
            ],
        }


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def load_catalog(location: str | Path, taxonomy: Path | None = None) -> Catalog:
    """Load the Huginn entries of a catalog index.

    Args:
        location: The catalog package directory, or the name of an importable
            package. The index file must be directly inside it.
        taxonomy: Taxonomy file. Defaults to a taxonomy file beside the index,
            if there is one.

    Raises:
        CatalogImportError: If the catalog, its index or the taxonomy cannot
            be found or read.
    """
    directory, package = _resolve_catalog_location(location)
    index_path = _find_file(directory, INDEX_FILENAMES)
    if index_path is None:
        raise CatalogImportError(
            f"No catalog index ({', '.join(INDEX_FILENAMES)}) found in {directory}"
        )
    raw_index = _require_mapping(_read_data_file(index_path), str(index_path))
    entries = tuple(
        entry
        for key, raw in sorted(raw_index.items())
        if (entry := _load_entry(key, raw, package, index_path)) is not None
    )

    taxonomy_path = taxonomy or _find_file(directory, TAXONOMY_FILENAMES)
    loaded_taxonomy = load_taxonomy(taxonomy_path) if taxonomy_path else Taxonomy()
    return Catalog(
        entries=entries,
        taxonomy=loaded_taxonomy,
        source=str(directory),
        taxonomy_path=taxonomy_path,
    )


def load_taxonomy(path: Path) -> Taxonomy:
    """Load a taxonomy file.

    Raises:
        CatalogImportError: If the file is missing or malformed.
    """
    if not path.is_file():
        raise CatalogImportError(f"Taxonomy file not found: {path}")
    data = _require_mapping(_read_data_file(path), str(path))
    features_by_category: dict[str, frozenset[str]] = {}
    subfeatures_by_feature: dict[str, set[str]] = {}
    for category, raw_category in _optional_mapping(
        data.get("categories"), f"{path}: categories"
    ).items():
        raw_features = _optional_mapping(
            _require_mapping(raw_category, f"{path}: categories.{category}").get(
                "features"
            ),
            f"{path}: categories.{category}.features",
        )
        features_by_category[_normalize(category)] = frozenset(
            _normalize(name) for name in raw_features
        )
        for feature, raw_subfeatures in raw_features.items():
            names = _string_list(
                raw_subfeatures, f"{path}: categories.{category}.features.{feature}"
            )
            subfeatures_by_feature.setdefault(_normalize(feature), set()).update(
                _normalize(name) for name in names
            )

    return Taxonomy(
        os_aliases=_load_os_aliases(data.get("operating_systems"), path),
        subfeatures_by_feature={
            name: frozenset(values) for name, values in subfeatures_by_feature.items()
        },
        features_by_category=features_by_category,
        always_include=tuple(
            _normalize(name)
            for name in _string_list(
                data.get("always_include", []), f"{path}: always_include"
            )
        ),
    )


def load_scope(path: Path) -> Scope:
    """Load a scope file listing the features found on each device.

    Raises:
        CatalogImportError: If the file is missing or malformed.
    """
    if not path.is_file():
        raise CatalogImportError(f"Scope file not found: {path}")
    data = _require_mapping(_read_data_file(path), str(path))
    raw_devices = data.get("platform_metadata")
    if not isinstance(raw_devices, list):
        raise CatalogImportError(f"{path}: 'platform_metadata' must be a list")

    devices: list[ScopedDevice] = []
    for index, raw in enumerate(cast(list[object], raw_devices)):
        location = f"{path}: platform_metadata[{index}]"
        device = _require_mapping(raw, location)
        name = device.get("device_name")
        os_name = device.get("os_type")
        if not isinstance(name, str) or not name:
            raise CatalogImportError(f"{location}: 'device_name' must be a string")
        if not isinstance(os_name, str) or not os_name:
            raise CatalogImportError(f"{location}: 'os_type' must be a string")
        features = _feature_names(device.get("features", []), f"{location}: features")
        excluded = _string_list(device.get("excluded", []), f"{location}: excluded")
        devices.append(
            ScopedDevice(
                name=name,
                os=os_name,
                features=tuple(features),
                excluded=tuple(excluded),
            )
        )
    return Scope(devices=tuple(devices))


def apply_testbed(
    scope: Scope, testbed: Testbed, target_mode: TargetMode = TargetMode.OS
) -> tuple[Scope, tuple[str, ...]]:
    """Check a scope against a testbed and target its devices by testbed ``os``.

    Each scoped device the testbed defines gets ``target_os`` set to the
    testbed's ``os`` for it, so new test cases match the testbed even when the
    scope names operating systems differently. Devices it does not define are
    kept as they are.

    Args:
        scope: The scope to check.
        testbed: The testbed the test plan runs against.
        target_mode: How new test cases are targeted. With
            ``TargetMode.DEVICES`` device names become targets, so a scoped
            device the testbed does not define is an error.

    Returns:
        The scope with testbed operating systems applied, and warnings about
        scoped devices the testbed does not define.

    Raises:
        CatalogImportError: If ``target_mode`` is ``TargetMode.DEVICES`` and a
            scoped device is not in the testbed.
    """
    devices = testbed.devices
    unknown = sorted({d.name for d in scope.devices} - set(devices))
    warnings: tuple[str, ...] = ()
    if unknown:
        message = f"Scoped device(s) not in testbed: {', '.join(unknown)}"
        if target_mode is TargetMode.DEVICES:
            raise CatalogImportError(message)
        warnings = (message,)
    applied = Scope(
        devices=tuple(
            replace(d, target_os=devices[d.name].os) if d.name in devices else d
            for d in scope.devices
        )
    )
    return applied, warnings


def _resolve_catalog_location(location: str | Path) -> tuple[Path, str | None]:
    """Return the catalog directory and, when importable, its package name."""
    path = Path(location)
    if path.is_dir():
        package = path.resolve().name
        return path.resolve(), package if package.isidentifier() else None

    name = str(location)
    if not all(part.isidentifier() for part in name.split(".")):
        raise CatalogImportError(f"Catalog not found: {location}")
    try:
        spec = find_spec(name)
    except (ImportError, ValueError) as exc:
        raise CatalogImportError(f"Catalog package not importable: {name}") from exc
    if spec is None or not spec.submodule_search_locations:
        raise CatalogImportError(f"Catalog not found: {location}")
    return Path(next(iter(spec.submodule_search_locations))), name


def _find_file(directory: Path, names: Iterable[str]) -> Path | None:
    for name in names:
        candidate = directory / name
        if candidate.is_file():
            return candidate
    return None


def _read_data_file(path: Path) -> object:
    text = path.read_text(encoding="utf-8")
    try:
        if path.suffix == ".json":
            return json.loads(text)
        return yaml.safe_load(text)
    except (json.JSONDecodeError, yaml.YAMLError) as exc:
        raise CatalogImportError(f"Failed to parse {path}: {exc}") from exc


def _load_entry(
    key: object, raw: object, package: str | None, index_path: Path
) -> CatalogEntry | None:
    """Return the entry for one index item, or None if it is not a Huginn job."""
    location = f"{index_path}: {key}"
    if not isinstance(key, str):
        raise CatalogImportError(f"{index_path}: index keys must be strings")
    data = _require_mapping(raw, location)
    framework = data.get("framework")
    if framework is not None and str(framework).lower() != FRAMEWORK:
        return None

    title = _optional_string(data.get("title"), f"{location}: title")
    return CatalogEntry(
        key=key,
        job=_entry_job(key, data.get("job"), package, location),
        title=title or _title_from_key(key),
        operating_systems=tuple(
            _string_list(data.get("operating_systems", []), f"{location}: os")
        ),
        category=_optional_string(data.get("category"), f"{location}: category"),
        feature=_optional_string(data.get("feature"), f"{location}: feature"),
        subfeature=_optional_string(data.get("subfeature"), f"{location}: subfeature"),
        archetype=_optional_string(data.get("archetype"), f"{location}: archetype")
        or DEFAULT_ARCHETYPES[0],
    )


def _entry_job(key: str, explicit: object, package: str | None, location: str) -> str:
    """Return an entry's job reference, deriving it from the key if needed."""
    if explicit is not None:
        if not isinstance(explicit, str) or not explicit:
            raise CatalogImportError(f"{location}: 'job' must be a string")
        return explicit
    if package is None:
        raise CatalogImportError(
            f"{location}: no 'job' given, and the catalog directory is not "
            "a package name a job reference can be derived from"
        )
    relative = Path(key)
    if relative.suffix != ".py" or relative.is_absolute() or ".." in relative.parts:
        raise CatalogImportError(f"{location}: key must be a relative '.py' path")
    parts = relative.with_suffix("").parts
    if not all(part.isidentifier() for part in parts):
        raise CatalogImportError(
            f"{location}: key does not form an importable module path"
        )
    return ".".join((package, *parts))


def _title_from_key(key: str) -> str:
    words = Path(key).stem.replace("_", " ").strip()
    return words[:1].upper() + words[1:]


def _load_os_aliases(value: object, path: Path) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for name, raw in _optional_mapping(value, f"{path}: operating_systems").items():
        canonical = _normalize(name)
        aliases[canonical] = canonical
        details = _optional_mapping(raw, f"{path}: operating_systems.{name}")
        for alias in _string_list(
            details.get("aliases", []), f"{path}: operating_systems.{name}.aliases"
        ):
            aliases[_normalize(alias)] = canonical
    return aliases


def _require_mapping(value: object, location: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise CatalogImportError(f"{location}: expected a mapping")
    return cast(dict[str, object], value)


def _optional_mapping(value: object, location: str) -> dict[str, object]:
    return {} if value is None else _require_mapping(value, location)


def _optional_string(value: object, location: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise CatalogImportError(f"{location}: expected a string")
    return value


def _string_list(value: object, location: str) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item for item in value
    ):
        raise CatalogImportError(f"{location}: expected a list of strings")
    return cast(list[str], value)


def _feature_names(value: object, location: str) -> list[str]:
    """Return a scope's feature names, from a list or the keys of a mapping.

    Some scope producers write ``features`` as a mapping of each name to
    details such as its source. Only the names are used.
    """
    if isinstance(value, dict):
        names = list(cast(dict[object, object], value))
        if all(isinstance(name, str) and name for name in names):
            return cast(list[str], names)
        raise CatalogImportError(f"{location}: mapping keys must be strings")
    if not isinstance(value, list):
        raise CatalogImportError(
            f"{location}: expected a list of strings or a mapping of names"
        )
    return _string_list(value, location)


def _normalize(name: str) -> str:
    return " ".join(name.lower().replace("_", " ").split())


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------


@dataclass
class _Selection:
    """Jobs selected so far, with the OSes and devices each was selected for."""

    os_by_job: dict[str, set[str]] = field(default_factory=dict)
    devices_by_job: dict[str, set[str]] = field(default_factory=dict)
    excluded: set[ExcludedJob] = field(default_factory=set)

    def add(self, entry: CatalogEntry, device: ScopedDevice) -> None:
        self.os_by_job.setdefault(entry.job, set()).add(device.target_os or device.os)
        self.devices_by_job.setdefault(entry.job, set()).add(device.name)

    def targets(self, job: str, mode: TargetMode) -> list[str]:
        values = self.os_by_job if mode is TargetMode.OS else self.devices_by_job
        return sorted(values[job])


def match_feature(
    catalog: Catalog,
    entries: Iterable[CatalogEntry],
    feature: str,
    max_level: MatchLevel,
) -> tuple[MatchLevel | None, list[CatalogEntry]]:
    """Return the narrowest level at which ``feature`` matches, and its entries.

    ``entries`` should already be limited to the device's OS and the chosen
    archetypes. Levels broader than ``max_level`` are not tried.
    """
    candidates = list(entries)
    wanted = _normalize(feature)
    for level in _MATCH_ORDER[: _MATCH_ORDER.index(max_level) + 1]:
        subfeatures = _subfeatures_for(catalog.taxonomy, level, wanted)
        matched = [
            entry
            for entry in candidates
            if _entry_matches(entry, level, wanted, subfeatures)
        ]
        if matched:
            return level, matched
    return None, []


def _subfeatures_for(
    taxonomy: Taxonomy, level: MatchLevel, name: str
) -> frozenset[str]:
    """Return the subfeatures a taxonomy places under a feature or category."""
    if level is MatchLevel.FEATURE:
        return taxonomy.subfeatures_by_feature.get(name, frozenset())
    if level is MatchLevel.CATEGORY:
        features = taxonomy.features_by_category.get(name, frozenset())
        return frozenset().union(
            *(taxonomy.subfeatures_by_feature.get(f, frozenset()) for f in features)
        )
    return frozenset()


def _entry_matches(
    entry: CatalogEntry, level: MatchLevel, name: str, subfeatures: frozenset[str]
) -> bool:
    """Return whether an entry falls under ``name`` at ``level``."""
    if level is MatchLevel.SUBFEATURE:
        return _normalize(entry.subfeature) == name
    if level is MatchLevel.FEATURE:
        return _normalize(entry.feature) == name or (
            _normalize(entry.subfeature) in subfeatures
        )
    return _normalize(entry.category) == name or (
        _normalize(entry.subfeature) in subfeatures
    )


def _exclusion_for(
    taxonomy: Taxonomy, entry: CatalogEntry, device: ScopedDevice
) -> str | None:
    """Return the device exclusion that covers an entry, if any.

    An exclusion covers an entry when it names the entry's subfeature or
    feature, or a feature the taxonomy places the entry's subfeature under.
    """
    subfeature = _normalize(entry.subfeature)
    feature = _normalize(entry.feature)
    for name in device.excluded:
        wanted = _normalize(name)
        if wanted in (subfeature, feature) or subfeature in (
            taxonomy.subfeatures_by_feature.get(wanted, frozenset())
        ):
            return name
    return None


def _keep_allowed(
    taxonomy: Taxonomy,
    entries: Iterable[CatalogEntry],
    device: ScopedDevice,
    selection: _Selection,
) -> list[CatalogEntry]:
    """Return the entries no device exclusion covers, recording the others."""
    kept: list[CatalogEntry] = []
    for entry in entries:
        excluded = _exclusion_for(taxonomy, entry, device)
        if excluded is None:
            kept.append(entry)
        else:
            selection.excluded.add(
                ExcludedJob(
                    device=device.name, os=device.os, job=entry.job, excluded=excluded
                )
            )
    return kept


def _entries_for_device(
    catalog: Catalog, device: ScopedDevice, archetypes: frozenset[str]
) -> list[CatalogEntry]:
    device_os = catalog.taxonomy.canonical_os(device.os)
    return [
        entry
        for entry in catalog.entries
        if _normalize(entry.archetype) in archetypes
        and any(
            catalog.taxonomy.canonical_os(o) == device_os
            for o in entry.operating_systems
        )
    ]


def _select(
    catalog: Catalog, scope: Scope, options: ImportOptions
) -> tuple[list[FeatureMatch], list[FeatureMatch], _Selection]:
    """Match every scoped feature and return matches, misses and selection.

    A feature whose matched jobs were all excluded is neither a match nor a
    miss; its jobs are in ``selection.excluded``.
    """
    archetypes = frozenset(_normalize(name) for name in options.archetypes)
    records: list[FeatureMatch] = []
    selection = _Selection()
    for device in sorted(scope.devices, key=lambda d: d.name):
        candidates = _entries_for_device(catalog, device, archetypes)
        for feature in _device_features(device, options.features):
            records.append(
                _match_device_feature(
                    catalog, candidates, device, feature, options, selection
                )
            )
        _select_always_included(catalog.taxonomy, candidates, device, selection)
    matches = [record for record in records if record.jobs]
    misses = [record for record in records if record.level is None]
    return matches, misses, selection


def _device_features(device: ScopedDevice, only: Iterable[str]) -> list[str]:
    """Return a device's distinct features, limited to ``only`` when given."""
    wanted = {_normalize(name) for name in only}
    features = {f for f in device.features if not wanted or _normalize(f) in wanted}
    return sorted(features, key=_normalize)


def _match_device_feature(
    catalog: Catalog,
    candidates: list[CatalogEntry],
    device: ScopedDevice,
    feature: str,
    options: ImportOptions,
    selection: _Selection,
) -> FeatureMatch:
    """Match one feature on one device and add its jobs to ``selection``."""
    level, matched = match_feature(catalog, candidates, feature, options.match_level)
    entries = _keep_allowed(catalog.taxonomy, matched, device, selection)
    for entry in entries:
        selection.add(entry, device)
    return FeatureMatch(
        device=device.name,
        os=device.os,
        feature=feature,
        level=level,
        jobs=tuple(sorted(entry.job for entry in entries)),
    )


def _select_always_included(
    taxonomy: Taxonomy,
    candidates: list[CatalogEntry],
    device: ScopedDevice,
    selection: _Selection,
) -> None:
    """Add the device's entries for every ``always_include`` subfeature."""
    always = set(taxonomy.always_include)
    included = [e for e in candidates if _normalize(e.subfeature) in always]
    for entry in _keep_allowed(taxonomy, included, device, selection):
        selection.add(entry, device)


def _gaps(misses: Iterable[FeatureMatch]) -> list[FeatureGap]:
    devices_by_gap: dict[tuple[str, str], set[str]] = {}
    for miss in misses:
        devices_by_gap.setdefault((miss.feature, miss.os), set()).add(miss.device)
    return [
        FeatureGap(feature=feature, os=os_name, devices=tuple(sorted(devices)))
        for (feature, os_name), devices in sorted(devices_by_gap.items())
    ]


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


def compute_import_plan(
    catalog: Catalog,
    scope: Scope,
    test_plan: TestPlan,
    options: ImportOptions | None = None,
) -> ImportPlan:
    """Compute the test cases an import adds, without reading or writing files.

    A job already in the test plan is not added again. If the scope now
    targets it on more operating systems or devices, the existing test case
    gets a target update instead. Nothing is ever removed.
    """
    options = options or ImportOptions()
    try:
        validate_safe_identifier(options.group_id, kind="group_id")
    except ValueError as exc:
        raise CatalogImportError(str(exc)) from exc
    matches, misses, selection = _select(catalog, scope, options)
    entries_by_job = {entry.job: entry for entry in catalog.entries}
    new_jobs, updates, skipped = _partition_selected(selection, test_plan, options)

    return ImportPlan(
        matches=tuple(matches),
        gaps=tuple(_gaps(misses)),
        new_test_cases=tuple(
            _new_test_cases(new_jobs, entries_by_job, selection, test_plan, options)
        ),
        target_updates=tuple(updates),
        skipped_jobs=tuple(skipped),
        group_id=options.group_id,
        phases=options.phases,
        parent_group=options.parent_group,
        excluded_jobs=tuple(
            sorted(selection.excluded, key=lambda e: (e.device, e.job, e.excluded))
        ),
        taxonomy_path=str(catalog.taxonomy_path) if catalog.taxonomy_path else None,
    )


def _partition_selected(
    selection: _Selection, test_plan: TestPlan, options: ImportOptions
) -> tuple[list[str], list[TargetUpdate], list[str]]:
    """Split selected jobs into new jobs, target updates and skipped jobs."""
    existing_by_job: dict[str, list[TestCaseDefinition]] = {}
    for tc in test_plan.test_cases.values():
        existing_by_job.setdefault(tc.job, []).append(tc)
    new_jobs: list[str] = []
    updates: list[TargetUpdate] = []
    skipped: list[str] = []
    for job in sorted(selection.os_by_job):
        existing = existing_by_job.get(job)
        if not existing:
            new_jobs.append(job)
        elif update := _target_update(existing, job, selection, options):
            updates.append(update)
        else:
            skipped.append(job)
    return new_jobs, updates, skipped


def _target_update(
    existing: Sequence[TestCaseDefinition],
    job: str,
    selection: _Selection,
    options: ImportOptions,
) -> TargetUpdate | None:
    """Return the targets to add to an existing test case, if any.

    When multiple test cases share ``job``, their targets are combined to check
    whether the selection is already covered. Missing targets emit a
    ``TargetUpdate`` only when a single existing test case unambiguously owns
    the job with a matching list selector; otherwise the job is skipped rather
    than mutating an arbitrary test case.
    """
    field_name = "os" if options.target_mode is TargetMode.OS else "devices"
    covered: set[str] = set()
    matching: list[TestCaseDefinition] = []
    for tc in existing:
        if tc.target is None:
            # No target means every device, which already covers the selection.
            return None
        current = (
            tc.target.os if options.target_mode is TargetMode.OS else tc.target.devices
        )
        if current is not None:
            matching.append(tc)
            covered.update(current)

    added = [
        value
        for value in selection.targets(job, options.target_mode)
        if value not in covered
    ]
    if not added:
        return None
    if len(existing) != 1 or len(matching) != 1:
        # Either the test case targets by another selector, or multiple test
        # cases share the job with no single unambiguous owner to mutate.
        return None
    return TargetUpdate(
        test_id=matching[0].test_id, job=job, field=field_name, added=tuple(added)
    )


def _new_test_cases(
    jobs: list[str],
    entries_by_job: Mapping[str, CatalogEntry],
    selection: _Selection,
    test_plan: TestPlan,
    options: ImportOptions,
) -> list[NewTestCase]:
    existing_ids = set(test_plan.test_cases)
    counters: dict[str, int] = {}
    created: list[NewTestCase] = []
    for job in jobs:
        entry = entries_by_job[job]
        group_id = child_group_id(options.group_id, entry.subfeature or entry.feature)
        prefix = group_id.upper()
        counter = counters.get(prefix, _highest_counter(prefix, existing_ids)) + 1
        counters[prefix] = counter
        target_field = "os" if options.target_mode is TargetMode.OS else "devices"
        tags = [CATALOG_TAG]
        if entry.subfeature:
            tags.append(entry.subfeature)
        tags.extend(tag for tag in options.tags if tag not in tags)
        created.append(
            NewTestCase(
                test_id=f"{prefix}-{counter}",
                group_id=group_id,
                group_name=entry.subfeature or entry.feature or group_id,
                entry={
                    "title": entry.title,
                    "job": job,
                    "tags": tags,
                    "target": {
                        target_field: selection.targets(job, options.target_mode)
                    },
                },
            )
        )
    return created


def child_group_id(parent: str, name: str) -> str:
    """Return the child group ID for a subfeature under the import group."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return f"{parent}-{slug}" if slug else f"{parent}-other"


def _highest_counter(prefix: str, existing_ids: set[str]) -> int:
    pattern = re.compile(rf"^{re.escape(prefix)}-(\d+)$")
    return max(
        (int(m.group(1)) for test_id in existing_ids if (m := pattern.match(test_id))),
        default=0,
    )


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def check_import_plan(plan_path: Path, import_plan: ImportPlan) -> None:
    """Check that the plan directory can take the import, before writing.

    Raises:
        CatalogImportError: If the test plan is not a directory, the parent
            group is not defined in the plan, or a phase is named and the
            plan has no scenarios mapping.
    """
    try:
        validate_safe_identifier(import_plan.group_id, kind="group_id")
    except ValueError as exc:
        raise CatalogImportError(str(exc)) from exc
    if not plan_path.is_dir():
        raise CatalogImportError(
            f"Test plan must be a directory to import into: {plan_path}"
        )
    try:
        parent = import_plan.parent_group
        if parent and find_group_file(plan_path, parent) is None:
            raise CatalogImportError(
                f"Parent group '{parent}' not found in test plan {plan_path}"
            )
        if import_plan.phases and not find_scenarios_files(plan_path):
            raise CatalogImportError("No scenarios mapping found in test plan")
    except PlanWriteError as exc:
        raise CatalogImportError(str(exc)) from exc


def apply_import_plan(
    plan_path: Path, import_plan: ImportPlan, *, verify: bool = True
) -> None:
    """Write an import plan into a test plan directory.

    New test cases go to ``test_cases/<group>.yaml``, and the import group
    and its child groups to ``groups/<group>.yaml``. The import group is
    nested under the parent group and added to the phases, when given.
    Target updates are written into the files that define those test cases.

    Args:
        plan_path: The test plan directory.
        import_plan: The plan from ``compute_import_plan``.
        verify: After writing, reload the test plan and check it with
            ``verify_import_plan``. Pass ``False`` to skip the reload.

    Raises:
        ImportVerificationError: If ``verify`` is set and the written test
            plan does not load or does not hold the import.
        CatalogImportError: If ``check_import_plan`` fails, or a file cannot
            be updated.
    """
    if not import_plan.has_changes:
        return
    check_import_plan(plan_path, import_plan)
    try:
        _write_new_test_cases(plan_path, import_plan)
        if import_plan.target_updates:
            applied = extend_test_case_targets(
                plan_path,
                [
                    (update.test_id, update.field, update.added)
                    for update in import_plan.target_updates
                ],
            )
            for update in import_plan.target_updates:
                if update.test_id not in applied:
                    raise CatalogImportError(
                        f"Test case '{update.test_id}' has no target.{update.field} "
                        "list to extend"
                    )
    except PlanWriteError as exc:
        raise CatalogImportError(str(exc)) from exc
    if verify:
        verify_import_plan(plan_path, import_plan)


def verify_import_plan(plan_path: Path, import_plan: ImportPlan) -> None:
    """Check that a written test plan loads and holds the import.

    Every new test case must be defined with its job and targets, the import
    group must be defined, and every target update must be in place. Those
    are what a second identical import checks, so after a write that passes,
    that import would change nothing.

    Raises:
        ImportVerificationError: If the test plan does not load, or does not
            match the import plan.
    """
    try:
        loaded = load_test_plan(plan_path)
    except ConfigurationError as exc:
        raise ImportVerificationError(
            f"The test plan written to {plan_path} does not load: {exc}"
        ) from exc
    problems = _import_mismatches(loaded, import_plan)
    if problems:
        raise ImportVerificationError(
            f"The test plan written to {plan_path} does not match the import: "
            + "; ".join(problems)
        )


def _import_mismatches(loaded: TestPlan, import_plan: ImportPlan) -> list[str]:
    """Return what the import plan expects that the loaded plan lacks."""
    problems: list[str] = []
    for tc in import_plan.new_test_cases:
        problems.extend(_new_test_case_mismatches(loaded, tc))
    if import_plan.new_test_cases and (
        import_plan.group_id not in loaded.test_case_groups
    ):
        problems.append(f"group '{import_plan.group_id}' is missing")
    for update in import_plan.target_updates:
        definition = loaded.test_cases.get(update.test_id)
        if definition is None or not _has_targets(
            definition, update.field, update.added
        ):
            problems.append(
                f"test case '{update.test_id}' lacks the new target.{update.field}"
            )
    return problems


def _new_test_case_mismatches(loaded: TestPlan, tc: NewTestCase) -> list[str]:
    """Return how the loaded plan differs from one new test case."""
    definition = loaded.test_cases.get(tc.test_id)
    if definition is None or definition.job != tc.entry["job"]:
        return [f"test case '{tc.test_id}' is missing"]
    target = cast(Mapping[str, Iterable[str]], tc.entry.get("target") or {})
    return [
        f"test case '{tc.test_id}' lacks target.{name}"
        for name, values in target.items()
        if not _has_targets(definition, name, values)
    ]


def _has_targets(
    definition: TestCaseDefinition, name: str, values: Iterable[str]
) -> bool:
    """Return whether a test case targets every value under ``target.<name>``."""
    current = getattr(definition.target, name, None) or []
    return set(values) <= set(current)


def _write_new_test_cases(plan_path: Path, import_plan: ImportPlan) -> None:
    if not import_plan.new_test_cases:
        return
    group_id = import_plan.group_id

    children: dict[str, tuple[str, list[str]]] = {}
    for tc in import_plan.new_test_cases:
        children.setdefault(tc.group_id, (tc.group_name, []))[1].append(tc.test_id)

    group_updates = [
        GroupUpdate(
            group_id=child_id,
            tests=tuple(test_ids),
            create_entry={"name": name, "tests": test_ids},
        )
        for child_id, (name, test_ids) in children.items()
    ]
    group_updates.append(
        GroupUpdate(
            group_id=group_id,
            groups=tuple(children),
            create_entry={"groups": list(children)},
        )
    )
    if import_plan.parent_group:
        group_updates.append(
            GroupUpdate(group_id=import_plan.parent_group, groups=(group_id,))
        )

    apply_group_updates(
        plan_path,
        group_updates,
        default_path=groups_file_path(plan_path, group_id),
    )
    write_test_cases(
        cases_file_path(plan_path, group_id),
        {tc.test_id: tc.entry for tc in import_plan.new_test_cases},
    )
    if import_plan.phases:
        add_group_to_phases(plan_path, group_id, import_plan.phases)
