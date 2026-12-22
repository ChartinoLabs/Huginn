"""Core data models for first-slice plan execution."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, TypeAlias, cast

from huginn.enums import ConnectionProtocol
from huginn.read_only import ReadOnlyDict, freeze

CredentialFields: TypeAlias = dict[str, str]
CredentialMap: TypeAlias = dict[str, CredentialFields]


@dataclass(frozen=True)
class ExecutionStrategy:
    """Execution strategy for phase groups or test cases in a group."""

    mode: Literal["serial", "parallel"]
    maximum: int | None = None


@dataclass
class Device:
    """A device defined in the testbed."""

    name: str
    os: str
    groups: list[str] = field(default_factory=list)
    credentials: CredentialMap = field(default_factory=dict)
    connections: dict[str, "ConnectionDefinition"] = field(default_factory=dict)
    # Arbitrary testbed data for jobs. It is shared by every job, so it is
    # frozen read-only here, which also covers devices built by inventory
    # plugins. Device is unhashable (a non-frozen dataclass), so this mapping
    # takes part in equality only.
    metadata: Mapping[str, object] = field(default_factory=ReadOnlyDict)

    def __post_init__(self) -> None:
        """Freeze `metadata` so jobs cannot change it for each other."""
        self.metadata = cast(Mapping[str, object], freeze(dict(self.metadata)))


@dataclass
class ConnectionDefinition:
    """A named device connection from the testbed."""

    name: str
    protocol: ConnectionProtocol
    host: str
    port: int
    credential: str | None = None
    options: dict[str, object] = field(default_factory=dict)


@dataclass
class TargetDefinition:
    """Target filter subset for a test case."""

    devices: list[str] | None = None
    groups: list[str] | None = None
    os: list[str] | None = None
    exclude_devices: list[str] | None = None


@dataclass
class Testbed:
    """In-memory representation of a testbed file."""

    devices: dict[str, Device]
    credentials: CredentialMap = field(default_factory=dict)
    name: str | None = None


@dataclass
class TestCaseDefinition:
    """A single test case definition from a test plan."""

    test_id: str
    title: str
    job: str
    tags: list[str] = field(default_factory=list)
    target: TargetDefinition | None = None
    description: str | None = None
    priority: str | None = None
    category: str | None = None
    is_automated: bool = True
    metadata: dict[str, object] | None = None
    fail_on_new: bool | None = None


@dataclass(frozen=True)
class InclusionPath:
    """How a flattened group includes a test through nested ``groups``.

    ``targets`` pairs each included group that defines a ``target`` with that
    target, from the group the parent names in its ``groups`` down to the
    group that lists the test in ``tests``. ``tags`` holds the union of the
    included groups' ``tags``. Target resolution and tag filtering read only
    these two fields. ``fail_on_new`` holds the innermost explicit override
    below the parent group, if any.

    Paths with equal ``fail_on_new``, targets and tag sets select the
    same devices and tags, so flattening merges them into one. ``groups`` then
    holds every group ID on any of the merged paths, so that
    ``--test-case-group`` selects the merged path when any of them includes a
    selected group. An empty path means the parent group lists the test in its
    own ``tests``.
    """

    groups: tuple[str, ...] = ()
    targets: tuple[tuple[str, TargetDefinition], ...] = ()
    tags: tuple[str, ...] = ()
    fail_on_new: bool | None = None


DIRECT_INCLUSION = InclusionPath()


def nested_inclusion_paths(
    paths: Mapping[str, tuple[InclusionPath, ...]],
) -> dict[str, tuple[InclusionPath, ...]]:
    """Return ``paths`` without the tests that are only directly included."""
    return {
        test_id: test_paths
        for test_id, test_paths in paths.items()
        if test_paths != (DIRECT_INCLUSION,)
    }


@dataclass
class TestCaseGroup:
    """A group of test case identifiers from a test plan."""

    tests: list[str]
    identifier: str = ""
    name: str | None = None
    description: str | None = None
    tags: list[str] = field(default_factory=list)
    target: TargetDefinition | None = None
    strategy: ExecutionStrategy = field(
        default_factory=lambda: ExecutionStrategy(mode="parallel")
    )
    exclude_tests: list[str] = field(default_factory=list)
    # Tests included through nested ``groups``, mapped to every path that
    # includes them. Tests the group lists only in ``tests`` are absent.
    inclusion_paths: dict[str, tuple[InclusionPath, ...]] = field(default_factory=dict)
    fail_on_new: bool | None = None

    def __post_init__(self) -> None:
        """Normalize identifier/name fallbacks for in-memory construction."""
        if not self.identifier:
            self.identifier = self.name or ""
        if not self.identifier:
            raise ValueError("TestCaseGroup requires an identifier or name")

    @property
    def display_name(self) -> str:
        """Return the configured display name or fall back to the identifier."""
        return self.name or self.identifier

    def paths_for(self, test_id: str) -> tuple[InclusionPath, ...]:
        """Return the inclusion paths for a test, direct inclusion by default."""
        return self.inclusion_paths.get(test_id, (DIRECT_INCLUSION,))


@dataclass
class Phase:
    """A phase that references test case groups for execution."""

    test_case_groups: list[str]
    identifier: str = ""
    name: str | None = None
    description: str | None = None
    depends_on: list[str] = field(default_factory=list)
    target: TargetDefinition | None = None
    strategy: ExecutionStrategy = field(
        default_factory=lambda: ExecutionStrategy(mode="parallel")
    )
    preserve_cache: bool = False

    def __post_init__(self) -> None:
        """Normalize identifier/name fallbacks for in-memory construction."""
        if not self.identifier:
            self.identifier = self.name or ""
        if not self.identifier:
            raise ValueError("Phase requires an identifier or name")

    @property
    def display_name(self) -> str:
        """Return the configured display name or fall back to the identifier."""
        return self.name or self.identifier


@dataclass
class Scenario:
    """A scenario that groups ordered phases toward one testing outcome."""

    phases: dict[str, Phase]
    identifier: str = ""
    name: str | None = None
    description: str | None = None

    def __post_init__(self) -> None:
        """Normalize identifier/name fallbacks for in-memory construction."""
        if not self.identifier:
            self.identifier = self.name or ""
        if not self.identifier:
            raise ValueError("Scenario requires an identifier or name")

    @property
    def display_name(self) -> str:
        """Return the configured display name or fall back to the identifier."""
        return self.name or self.identifier


@dataclass
class TestPlan:
    """In-memory representation of a test plan file."""

    scenarios: dict[str, Scenario]
    test_case_groups: dict[str, TestCaseGroup]
    test_cases: dict[str, TestCaseDefinition]
    name: str | None = None
    description: str | None = None
    data_model: dict[str, object] | None = None
    fail_on_new: bool | None = None

    def resolve_fail_on_new(self, group: TestCaseGroup, test_id: str) -> bool:
        """Prefer the case, then the nearest group on each path, then the plan."""
        override = self.test_cases[test_id].fail_on_new
        if override is not None:
            return override
        default = group.fail_on_new
        if default is None:
            default = bool(self.fail_on_new)
        return any(
            path.fail_on_new if path.fail_on_new is not None else default
            for path in group.paths_for(test_id)
        )


@dataclass
class CheckResult:
    """A single check emitted by a test case."""

    status: str
    message: str


@dataclass
class MetadataSection:
    """One rendered metadata section for a test case."""

    heading: str
    content: str


@dataclass
class CommandExecution:
    """Recorded command execution details for reporting/debugging."""

    device: str
    command: str
    output: str
    parsed: dict[str, object] | None = None
    elapsed_ms: float | None = None
    cached: bool | None = None


@dataclass
class ExecutedTestCase:
    """Execution output for a single test case."""

    scenario: str
    phase: str
    group: str
    test_id: str
    title: str
    status: str
    metadata_sections: list[MetadataSection] = field(default_factory=list)
    checks: list[CheckResult] = field(default_factory=list)
    command_executions: list[CommandExecution] = field(default_factory=list)
    not_applicable_devices: dict[str, str] = field(default_factory=dict)
    error: str | None = None
    error_code: str | None = None
    error_traceback: str | None = None
    # A SkipKind value when status is SKIPPED, else None.
    skip_kind: str | None = None
    # A BlockKind value when status is BLOCKED, else None.
    block_kind: str | None = None
    # Wall-clock seconds the test case took to run, or None when its job did
    # not run (skipped by a hook, blocked or aborted).
    elapsed_seconds: float | None = None


@dataclass
class ExecutedTestCaseGroup:
    """Execution output for a test case group."""

    status: str
    identifier: str = ""
    name: str | None = None
    description: str | None = None
    test_cases: list[ExecutedTestCase] = field(default_factory=list)

    def __post_init__(self) -> None:
        """Normalize identifier/name fallbacks for execution output."""
        if not self.identifier:
            self.identifier = self.name or ""
        if not self.identifier:
            raise ValueError("ExecutedTestCaseGroup requires an identifier or name")

    @property
    def display_name(self) -> str:
        """Return the configured display name or fall back to the identifier."""
        return self.name or self.identifier


@dataclass
class ExecutedPhase:
    """Execution output for a phase."""

    status: str
    identifier: str = ""
    name: str | None = None
    description: str | None = None
    test_case_groups: list[ExecutedTestCaseGroup] = field(default_factory=list)
    elapsed_seconds: float | None = None

    def __post_init__(self) -> None:
        """Normalize identifier/name fallbacks for execution output."""
        if not self.identifier:
            self.identifier = self.name or ""
        if not self.identifier:
            raise ValueError("ExecutedPhase requires an identifier or name")

    @property
    def display_name(self) -> str:
        """Return the configured display name or fall back to the identifier."""
        return self.name or self.identifier


@dataclass
class ExecutedScenario:
    """Execution output for a scenario."""

    status: str
    identifier: str = ""
    name: str | None = None
    description: str | None = None
    phases: list[ExecutedPhase] = field(default_factory=list)

    def __post_init__(self) -> None:
        """Normalize identifier/name fallbacks for execution output."""
        if not self.identifier:
            self.identifier = self.name or ""
        if not self.identifier:
            raise ValueError("ExecutedScenario requires an identifier or name")

    @property
    def display_name(self) -> str:
        """Return the configured display name or fall back to the identifier."""
        return self.name or self.identifier


@dataclass
class RunSummary:
    """Aggregate counters and status for a run."""

    status: str
    total: int
    passed: int
    failed: int
    errored: int
    not_applicable: int
    skipped: int
    blocked: int
    lost_applicability: int = 0
    # Blocked test cases, included in ``blocked``, whose phase depends on a
    # phase that was not run in learning mode. They do not fail the run.
    learning_mode_blocked: int = 0


@dataclass(frozen=True)
class RunAbort:
    """A hook plugin that aborted the run, with the event and its reason."""

    hook: str
    event: str
    reason: str

    @property
    def message(self) -> str:
        """Return the reason recorded on every test case the abort blocked."""
        message = f"Run aborted by hook '{self.hook}'"
        return f"{message}: {self.reason}" if self.reason else message


@dataclass
class RunResult:
    """Top-level run result payload written to disk."""

    summary: RunSummary
    scenarios: list[ExecutedScenario]
    mode: str | None = None
    started_at: str | None = None
    completed_at: str | None = None
    elapsed_seconds: float | None = None
    # The hook abort that stopped the run early, or None.
    aborted: RunAbort | None = None
    run_dir: Path | None = None
    report_path: Path | None = None
