"""Unit tests for the volatile parameter base class."""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest

from huginn import (
    Context,
    ExecutionMode,
    Observation,
    ResultStatus,
    VolatileLearningTestCase,
)
from huginn.results import ResultCollector
from huginn.volatile import (
    apply_operator,
    observation_path,
    read_prior_observations,
    write_observations,
)


@dataclass
class _FakeResults:
    entries: list[tuple[ResultStatus, str]] = field(default_factory=list)

    def add_result(self, status: ResultStatus, message: str) -> None:
        self.entries.append((status, message))


@dataclass(frozen=True)
class _FakeDevice:
    name: str


@dataclass
class _DummyContext:
    """Minimal stand-in for huginn.context.Context in these tests."""

    test_id: str
    test_title: str
    mode: ExecutionMode
    targets: list[Any]
    output_dir: Path
    scenario: str
    phase: str
    test_case_group: str
    results: _FakeResults


def _make_context(
    tmp_path: Path,
    *,
    test_id: str = "vol-1",
    scenario: str = "scenario-a",
    phase: str = "pre-change",
    test_case_group: str = "baseline",
    targets: list[_FakeDevice] | None = None,
) -> Context:
    output_dir = tmp_path / "artifacts"
    output_dir.mkdir(parents=True, exist_ok=True)
    if targets is None:
        targets = [_FakeDevice(name="R1")]
    return cast(
        Context,
        _DummyContext(
            test_id=test_id,
            test_title="test",
            mode=ExecutionMode.TESTING,
            targets=targets,
            output_dir=output_dir,
            scenario=scenario,
            phase=phase,
            test_case_group=test_case_group,
            results=_FakeResults(),
        ),
    )


class _OperatorJob(VolatileLearningTestCase[dict[str, Any]]):
    """Test subclass using a simple operator-based parameter schema."""

    SERIES_PREFIX = "demo-series"

    def __init__(
        self,
        planned: list[Observation],
        default_operator: str = "gte",
    ) -> None:
        self._planned = planned
        self._default_operator = default_operator

    async def gather_state(self, context: Context) -> dict[str, Any]:
        return {"operator": self._default_operator}

    async def gather_observations(
        self,
        context: Context,
    ) -> Iterable[Observation]:
        return self._planned

    def passes_comparison(
        self,
        *,
        parameters: dict[str, Any],
        observation: Observation,
        prior: dict[str, Any],
        context: Context,
    ) -> bool:
        return apply_operator(
            parameters["operator"],
            observation.value,
            prior["value"],
        )


def test_apply_operator_gte() -> None:
    """Gte returns True when current is equal or greater than prior."""
    assert apply_operator("gte", 5, 5) is True
    assert apply_operator("gte", 6, 5) is True
    assert apply_operator("gte", 4, 5) is False


def test_apply_operator_lt() -> None:
    """Lt returns True when current is strictly less than prior."""
    assert apply_operator("lt", 3, 5) is True
    assert apply_operator("lt", 5, 5) is False
    assert apply_operator("lt", 6, 5) is False


def test_apply_operator_gt_and_lte() -> None:
    """Gt and lte behave strictly as expected."""
    assert apply_operator("gt", 6, 5) is True
    assert apply_operator("gt", 5, 5) is False
    assert apply_operator("lte", 5, 5) is True
    assert apply_operator("lte", 6, 5) is False


def test_apply_operator_rejects_unknown() -> None:
    """Unknown operators raise ValueError."""
    with pytest.raises(ValueError, match="Unsupported comparison operator"):
        apply_operator("eq", 1, 1)


def test_observation_path_uses_output_dir_and_prefix(tmp_path: Path) -> None:
    """The JSONL path is derived from output_dir and the series prefix."""
    ctx = _make_context(tmp_path)
    path = observation_path(ctx, "my-prefix")
    assert path == tmp_path / "artifacts" / "my-prefix.jsonl"


def test_read_prior_observations_empty_when_file_missing(
    tmp_path: Path,
) -> None:
    """Missing log file returns an empty dict."""
    ctx = _make_context(tmp_path)
    assert read_prior_observations(ctx, "nothing-yet") == {}


def test_write_then_read_returns_latest_per_series(tmp_path: Path) -> None:
    """Later entries for a series supersede earlier ones on read."""
    ctx = _make_context(tmp_path)
    write_observations(
        ctx,
        "demo",
        [
            {"series": "R1::a", "value": 1, "raw": "1"},
            {"series": "R1::b", "value": 10, "raw": "10"},
        ],
    )
    write_observations(
        ctx,
        "demo",
        [{"series": "R1::a", "value": 2, "raw": "2"}],
    )

    latest = read_prior_observations(ctx, "demo")
    assert latest["R1::a"]["value"] == 2
    assert latest["R1::b"]["value"] == 10


def test_subclass_missing_series_prefix_raises() -> None:
    """Concrete subclasses must declare SERIES_PREFIX."""
    with pytest.raises(TypeError, match="must define SERIES_PREFIX"):

        class _Bad(VolatileLearningTestCase[dict[str, Any]]):
            async def gather_state(self, context: Context) -> dict[str, Any]:
                return {}

            async def gather_observations(
                self,
                context: Context,
            ) -> list[Observation]:
                return []

            def passes_comparison(
                self,
                *,
                parameters: dict[str, Any],
                observation: Observation,
                prior: dict[str, Any],
                context: Context,
            ) -> bool:
                return True


def test_first_observation_records_pass_with_no_comparison(
    tmp_path: Path,
) -> None:
    """First execution writes observations and records a pass per device."""
    import asyncio

    ctx = _make_context(tmp_path)
    job = _OperatorJob(
        planned=[
            Observation(device="R1", series_key="nbr-1", value=100, raw="100"),
            Observation(device="R1", series_key="nbr-2", value=200, raw="200"),
        ],
    )

    asyncio.run(
        job.compare_state(
            expected={"operator": "gte"},
            current={"operator": "gte"},
            context=ctx,
        )
    )

    results = cast(_FakeResults, ctx.results)
    assert len(results.entries) == 1
    status, message = results.entries[0]
    assert status == ResultStatus.PASSED
    assert "first in this run" in message

    obs_file = tmp_path / "artifacts" / "demo-series.jsonl"
    records = [json.loads(line) for line in obs_file.read_text().splitlines()]
    assert [r["series"] for r in records] == ["R1::nbr-1", "R1::nbr-2"]
    for record in records:
        assert record["test_id"] == "vol-1"
        assert record["scenario"] == "scenario-a"
        assert record["phase"] == "pre-change"
        assert record["test_case_group"] == "baseline"
        assert "timestamp" in record


def test_second_observation_passes_comparison(tmp_path: Path) -> None:
    """Second execution passes when subclass comparison returns True."""
    import asyncio

    ctx1 = _make_context(tmp_path)
    asyncio.run(
        _OperatorJob(
            planned=[
                Observation(device="R1", series_key="nbr-1", value=100, raw="100"),
            ],
        ).compare_state(
            expected={"operator": "gte"},
            current={"operator": "gte"},
            context=ctx1,
        )
    )

    ctx2 = _make_context(tmp_path, phase="post-change")
    asyncio.run(
        _OperatorJob(
            planned=[
                Observation(device="R1", series_key="nbr-1", value=150, raw="150"),
            ],
        ).compare_state(
            expected={"operator": "gte"},
            current={"operator": "gte"},
            context=ctx2,
        )
    )

    results = cast(_FakeResults, ctx2.results)
    assert len(results.entries) == 1
    assert results.entries[0][0] == ResultStatus.PASSED


def test_comparison_returning_false_records_failure(tmp_path: Path) -> None:
    """A False return from passes_comparison produces a FAILED result."""
    import asyncio

    ctx1 = _make_context(tmp_path)
    asyncio.run(
        _OperatorJob(
            planned=[
                Observation(device="R1", series_key="nbr-1", value=100, raw="100"),
            ],
        ).compare_state(
            expected={"operator": "gte"},
            current={"operator": "gte"},
            context=ctx1,
        )
    )

    ctx2 = _make_context(tmp_path, phase="post-change")
    asyncio.run(
        _OperatorJob(
            planned=[
                Observation(device="R1", series_key="nbr-1", value=50, raw="50"),
            ],
        ).compare_state(
            expected={"operator": "gte"},
            current={"operator": "gte"},
            context=ctx2,
        )
    )

    results = cast(_FakeResults, ctx2.results)
    failed = [e for e in results.entries if e[0] == ResultStatus.FAILED]
    assert len(failed) == 1
    assert "failed comparison" in failed[0][1]


def test_framework_does_not_prescribe_schema(tmp_path: Path) -> None:
    """Subclasses can use completely custom parameter schemas."""
    import asyncio

    class _ToleranceJob(VolatileLearningTestCase[dict[str, Any]]):
        """Uses a tolerance band schema rather than an operator."""

        SERIES_PREFIX = "tolerance-series"

        def __init__(self, planned: list[Observation]) -> None:
            self._planned = planned

        async def gather_state(self, context: Context) -> dict[str, Any]:
            return {"tolerance": 10}

        async def gather_observations(
            self,
            context: Context,
        ) -> Iterable[Observation]:
            return self._planned

        def passes_comparison(
            self,
            *,
            parameters: dict[str, Any],
            observation: Observation,
            prior: dict[str, Any],
            context: Context,
        ) -> bool:
            tolerance = parameters["tolerance"]
            return abs(observation.value - prior["value"]) <= tolerance

    ctx1 = _make_context(tmp_path)
    asyncio.run(
        _ToleranceJob(
            planned=[
                Observation(device="R1", series_key="nbr-1", value=100, raw="100"),
            ],
        ).compare_state(
            expected={"tolerance": 10},
            current={"tolerance": 10},
            context=ctx1,
        )
    )

    # Within tolerance — passes
    ctx2 = _make_context(tmp_path, phase="post-change")
    asyncio.run(
        _ToleranceJob(
            planned=[
                Observation(device="R1", series_key="nbr-1", value=105, raw="105"),
            ],
        ).compare_state(
            expected={"tolerance": 10},
            current={"tolerance": 10},
            context=ctx2,
        )
    )
    assert cast(_FakeResults, ctx2.results).entries[0][0] == ResultStatus.PASSED

    # Outside tolerance — fails
    ctx3 = _make_context(tmp_path, phase="post-normalize")
    asyncio.run(
        _ToleranceJob(
            planned=[
                Observation(device="R1", series_key="nbr-1", value=200, raw="200"),
            ],
        ).compare_state(
            expected={"tolerance": 10},
            current={"tolerance": 10},
            context=ctx3,
        )
    )
    failed = [
        e
        for e in cast(_FakeResults, ctx3.results).entries
        if e[0] == ResultStatus.FAILED
    ]
    assert len(failed) == 1


def test_parameters_passed_to_comparison_unchanged(tmp_path: Path) -> None:
    """The parameters dict passed to passes_comparison is the full expected."""
    import asyncio

    observed_parameters: list[dict[str, Any]] = []

    class _InspectJob(VolatileLearningTestCase[dict[str, Any]]):
        SERIES_PREFIX = "inspect-series"

        async def gather_state(self, context: Context) -> dict[str, Any]:
            return {}

        async def gather_observations(
            self,
            context: Context,
        ) -> Iterable[Observation]:
            return [
                Observation(device="R1", series_key="x", value=1, raw="1"),
            ]

        def passes_comparison(
            self,
            *,
            parameters: dict[str, Any],
            observation: Observation,
            prior: dict[str, Any],
            context: Context,
        ) -> bool:
            observed_parameters.append(parameters)
            return True

    # Need a prior observation to reach the comparison call.
    ctx1 = _make_context(tmp_path)
    asyncio.run(
        _InspectJob().compare_state(
            expected={"anything": 42, "at": "all"},
            current={"anything": 42, "at": "all"},
            context=ctx1,
        )
    )
    ctx2 = _make_context(tmp_path, phase="post-change")
    asyncio.run(
        _InspectJob().compare_state(
            expected={"anything": 42, "at": "all"},
            current={"anything": 42, "at": "all"},
            context=ctx2,
        )
    )

    assert observed_parameters == [{"anything": 42, "at": "all"}]


def test_extra_fields_are_written_to_records(tmp_path: Path) -> None:
    """Subclass-supplied Observation.extra fields survive to the JSONL record."""
    import asyncio

    ctx = _make_context(tmp_path)
    job = _OperatorJob(
        planned=[
            Observation(
                device="R1",
                series_key="192.0.2.1",
                value=42,
                raw="42",
                extra={"neighbor": "192.0.2.1", "family": "ipv4-unicast"},
            ),
        ],
    )
    asyncio.run(
        job.compare_state(
            expected={"operator": "gte"},
            current={"operator": "gte"},
            context=ctx,
        )
    )

    obs_file = tmp_path / "artifacts" / "demo-series.jsonl"
    record = json.loads(obs_file.read_text().splitlines()[0])
    assert record["neighbor"] == "192.0.2.1"
    assert record["family"] == "ipv4-unicast"


def test_framework_does_not_import_parser_library() -> None:
    """The volatile module must not depend on any third-party parser."""
    import huginn.volatile as vol_mod

    forbidden = {"muninn", "textfsm", "ntc_templates", "pyats"}
    for mod in list(vol_mod.__dict__.values()):
        mod_name = getattr(mod, "__name__", "")
        for token in forbidden:
            assert not mod_name.startswith(token), (
                f"volatile module leaks parser dependency: {mod_name}"
            )


# -- OperatorVolatileLearningTestCase ----------------------------------------


def _make_operator_job(
    series_prefix: str = "operator-series",
    command: str = "show something",
    default_operator: str = "gte",
    planned: list[Observation] | None = None,
) -> type:
    """Build a concrete OperatorVolatileLearningTestCase subclass inline."""
    from huginn import OperatorVolatileLearningTestCase

    captured = list(planned or [])

    async def gather_observations(
        self: OperatorVolatileLearningTestCase,
        context: Context,
    ) -> Iterable[Observation]:
        return captured

    return type(
        "_Job",
        (OperatorVolatileLearningTestCase,),
        {
            "SERIES_PREFIX": series_prefix,
            "command": command,
            "DEFAULT_OPERATOR": default_operator,
            "gather_observations": gather_observations,
        },
    )


def test_operator_subclass_must_declare_command() -> None:
    """Concrete operator subclasses must declare a device command."""
    from huginn import OperatorVolatileLearningTestCase

    with pytest.raises(TypeError, match="must define command"):

        class _Bad(OperatorVolatileLearningTestCase):
            SERIES_PREFIX = "some-series"

            async def gather_observations(
                self, context: Context
            ) -> Iterable[Observation]:
                return []


def test_operator_passes_comparison_uses_apply_operator(tmp_path: Path) -> None:
    """Operator schema passes comparisons via apply_operator."""
    import asyncio

    cls = _make_operator_job(
        planned=[Observation(device="R1", series_key="k", value=200, raw="200")],
    )
    ctx1 = _make_context(tmp_path)
    asyncio.run(
        cls().compare_state(
            expected={"devices": {"R1": {"operator": "gte"}}},
            current={"devices": {"R1": {"operator": "gte"}}},
            context=ctx1,
        )
    )

    cls2 = _make_operator_job(
        planned=[Observation(device="R1", series_key="k", value=300, raw="300")],
    )
    ctx2 = _make_context(tmp_path, phase="post-change")
    asyncio.run(
        cls2().compare_state(
            expected={"devices": {"R1": {"operator": "gte"}}},
            current={"devices": {"R1": {"operator": "gte"}}},
            context=ctx2,
        )
    )

    results = cast(_FakeResults, ctx2.results).entries
    assert results[0][0] == ResultStatus.PASSED


def test_operator_any_always_passes(tmp_path: Path) -> None:
    """The 'any' operator records observations but always passes."""
    import asyncio

    cls = _make_operator_job(
        planned=[Observation(device="R1", series_key="k", value=500, raw="500")],
    )
    ctx1 = _make_context(tmp_path)
    asyncio.run(
        cls().compare_state(
            expected={"devices": {"R1": {"operator": "any"}}},
            current={"devices": {"R1": {"operator": "any"}}},
            context=ctx1,
        )
    )

    # A value that would fail gte (smaller than prior) still passes under 'any'.
    cls2 = _make_operator_job(
        planned=[Observation(device="R1", series_key="k", value=1, raw="1")],
    )
    ctx2 = _make_context(tmp_path, phase="post-change")
    asyncio.run(
        cls2().compare_state(
            expected={"devices": {"R1": {"operator": "any"}}},
            current={"devices": {"R1": {"operator": "any"}}},
            context=ctx2,
        )
    )

    results = cast(_FakeResults, ctx2.results).entries
    assert all(status == ResultStatus.PASSED for status, _ in results)


def test_operator_gather_state_returns_default_operator(tmp_path: Path) -> None:
    """gather_state persists the declared default operator."""
    import asyncio

    cls = _make_operator_job(default_operator="lt")
    ctx = _make_context(tmp_path, targets=[_FakeDevice(name="R1")])
    result = asyncio.run(cls().gather_state(ctx))
    assert result == {"devices": {"R1": {"operator": "lt"}}}


def _learn(
    tmp_path: Path,
    observed: list[str],
    *,
    recorded: tuple[ResultStatus, str] | None = None,
) -> tuple[ResultCollector, dict[str, Any] | None]:
    """Learn from R1 and R2, of which only ``observed`` have data.

    Returns the results and the saved parameters.
    """
    import asyncio

    base = _make_operator_job(
        planned=[
            Observation(device=n, series_key="k", value=1, raw="1") for n in observed
        ]
    )

    class _Job(base):  # ty: ignore[unsupported-base]
        async def gather_observations(self, context: Context) -> Iterable[Observation]:
            if recorded is not None:
                context.results.add_result(*recorded)
            return await super().gather_observations(context)

    ctx = cast(
        Any, _make_context(tmp_path, targets=[_FakeDevice("R1"), _FakeDevice("R2")])
    )
    ctx.mode = ExecutionMode.LEARNING
    ctx.results = ResultCollector()
    ctx.broker = _SupportedBroker()
    ctx.parameters = _SavedParameters()
    asyncio.run(_Job().test(ctx))
    return ctx.results, ctx.parameters.payload


def test_learning_leaves_out_devices_with_nothing_to_observe(tmp_path: Path) -> None:
    """Prune can only remove what learning reports as not applicable."""
    results, saved = _learn(tmp_path, ["R1"])
    assert saved == {"devices": {"R1": {"operator": "gte"}}}
    assert set(results.not_applicable_devices) == {"R2"}
    assert results.derive_status() == ResultStatus.PASSED


@pytest.mark.parametrize(
    "recorded", [None, (ResultStatus.NOT_APPLICABLE, "R1: no peers")]
)
def test_learning_with_nothing_to_observe_is_not_applicable(
    tmp_path: Path, recorded: tuple[ResultStatus, str] | None
) -> None:
    """The job's own reason is kept, and isn't reported twice."""
    results, saved = _learn(tmp_path, [], recorded=recorded)
    assert saved == {"devices": {}}
    assert results.derive_status() == ResultStatus.NOT_APPLICABLE
    assert len([c for c in results.checks if c.message.startswith("R1")]) == 1
    if recorded is not None:
        assert results.not_applicable_devices["R1"] == "no peers"


def test_learning_keeps_a_device_the_job_failed(tmp_path: Path) -> None:
    """A job that expects data fails without it; that must not be pruned."""
    results, saved = _learn(
        tmp_path, ["R1"], recorded=(ResultStatus.FAILED, "R2: no peers")
    )
    assert saved == {"devices": {"R1": {"operator": "gte"}, "R2": {"operator": "gte"}}}
    assert results.not_applicable_devices == {}
    assert results.derive_status() == ResultStatus.FAILED


def test_learning_saves_nothing_when_a_device_is_unreadable(tmp_path: Path) -> None:
    """Unreadable output doesn't show that there is nothing to observe."""
    results, saved = _learn(
        tmp_path, ["R1"], recorded=(ResultStatus.ERRORED, "R2: can't parse")
    )
    assert saved is None
    assert results.derive_status() == ResultStatus.ERRORED


@pytest.mark.parametrize("observed", [[("R1", "k", 0)], []], ids=["lower", "gone"])
def test_unlearned_device_uses_the_default_operator(
    tmp_path: Path, observed: list[tuple[str, str, int]]
) -> None:
    """A device that had nothing to observe when learning is still compared."""
    import asyncio

    for planned in ([("R1", "k", 1)], observed):
        job = _make_operator_job(
            planned=[
                Observation(device=d, series_key=k, value=v, raw=str(v))
                for d, k, v in planned
            ]
        )()
        ctx = cast(Any, _make_context(tmp_path))
        ctx.results = ResultCollector()
        parameters: Any = {"devices": {}}
        asyncio.run(
            job.compare_state(expected=parameters, current=parameters, context=ctx)
        )
    assert ctx.results.derive_status() == ResultStatus.FAILED


@dataclass(frozen=True)
class _FakeCommandResult:
    output: str


class _SupportedBroker:
    async def execute(self, device: _FakeDevice, command: str) -> _FakeCommandResult:
        return _FakeCommandResult(output="ok")


@dataclass
class _SavedParameters:
    payload: dict[str, Any] | None = None

    async def save(self, payload: dict[str, Any]) -> None:
        self.payload = payload


@dataclass
class _UnsupportedOnR2Broker:
    async def execute(self, device: _FakeDevice, command: str) -> _FakeCommandResult:
        output = "% Invalid input detected" if device.name == "R2" else "ok"
        return _FakeCommandResult(output=output)


@dataclass
class _StaticParameters:
    payload: dict[str, Any]

    async def load(self) -> dict[str, Any]:
        return self.payload


@dataclass
class _NaResults(_FakeResults):
    not_applicable_devices: dict[str, str] = field(default_factory=dict)


def test_operator_job_reports_lost_applicability_for_learned_device(
    tmp_path: Path,
) -> None:
    """A learned device that stops supporting the command lost applicability."""
    import asyncio

    cls = _make_operator_job(
        planned=[Observation(device="R1", series_key="k", value=1, raw="1")],
    )
    ctx = cast(
        Any, _make_context(tmp_path, targets=[_FakeDevice("R1"), _FakeDevice("R2")])
    )
    ctx.results = _NaResults()
    ctx.broker = _UnsupportedOnR2Broker()
    ctx.parameters = _StaticParameters(
        {"devices": {"R1": {"operator": "gte"}, "R2": {"operator": "gte"}}}
    )

    asyncio.run(cls().test(ctx))

    statuses = {status for status, _ in ctx.results.entries}
    assert ResultStatus.LOST_APPLICABILITY in statuses
    assert ResultStatus.NOT_APPLICABLE not in statuses
    assert ctx.results.not_applicable_devices == {}


def test_operator_job_keeps_unlearned_device_not_applicable(tmp_path: Path) -> None:
    """A device the operator parameters never covered stays NOT_APPLICABLE."""
    import asyncio

    cls = _make_operator_job(
        planned=[Observation(device="R1", series_key="k", value=1, raw="1")],
    )
    ctx = cast(
        Any, _make_context(tmp_path, targets=[_FakeDevice("R1"), _FakeDevice("R2")])
    )
    ctx.results = _NaResults()
    ctx.broker = _UnsupportedOnR2Broker()
    ctx.parameters = _StaticParameters({"devices": {"R1": {"operator": "gte"}}})

    asyncio.run(cls().test(ctx))

    statuses = {status for status, _ in ctx.results.entries}
    assert ResultStatus.NOT_APPLICABLE in statuses
    assert ResultStatus.LOST_APPLICABILITY not in statuses
    assert set(ctx.results.not_applicable_devices) == {"R2"}


def test_operator_failure_message_mentions_operator(tmp_path: Path) -> None:
    """Failure messages surface the operator framing."""
    import asyncio

    cls = _make_operator_job(
        planned=[Observation(device="R1", series_key="k", value=100, raw="100")],
    )
    ctx1 = _make_context(tmp_path)
    asyncio.run(
        cls().compare_state(
            expected={"devices": {"R1": {"operator": "gte"}}},
            current={"devices": {"R1": {"operator": "gte"}}},
            context=ctx1,
        )
    )

    cls2 = _make_operator_job(
        planned=[Observation(device="R1", series_key="k", value=50, raw="50")],
    )
    ctx2 = _make_context(tmp_path, phase="post-change")
    asyncio.run(
        cls2().compare_state(
            expected={"devices": {"R1": {"operator": "gte"}}},
            current={"devices": {"R1": {"operator": "gte"}}},
            context=ctx2,
        )
    )

    failed = [
        e
        for e in cast(_FakeResults, ctx2.results).entries
        if e[0] == ResultStatus.FAILED
    ]
    assert len(failed) == 1
    assert "failed operator comparison" in failed[0][1]


# -- series missing since an earlier observation (issue #293) -----------------


def _run_boundary(
    tmp_path: Path,
    keys: list[tuple[str, str]],
    *,
    operator: str = "gte",
    targets: tuple[str, ...] = ("R1",),
    recorded: tuple[ResultStatus, str] | None = None,
) -> ResultCollector:
    """Run one phase boundary observing ``keys`` as (device, series_key).

    ``recorded`` is a result the job adds itself while gathering.
    """
    import asyncio

    ctx = cast(Any, _make_context(tmp_path, targets=[_FakeDevice(n) for n in targets]))
    ctx.results = ResultCollector()
    if recorded is not None:
        ctx.results.add_result(*recorded)
    planned = [
        Observation(device=device, series_key=key, value=1, raw="1")
        for device, key in keys
    ]
    parameters: Any = {"devices": {name: {"operator": operator} for name in targets}}
    asyncio.run(
        _make_operator_job(planned=planned)().compare_state(
            expected=parameters, current=parameters, context=ctx
        )
    )
    return ctx.results


def _messages(results: ResultCollector, status: ResultStatus) -> list[str]:
    return [c.message for c in results.checks if c.status == status.value]


@pytest.mark.parametrize(
    "before, remaining",
    [(["a"], ["a"]), ([], ["new"]), ([], [])],
    ids=["partial", "renamed", "all"],
)
def test_missing_series_fails(
    tmp_path: Path, before: list[str], remaining: list[str]
) -> None:
    """A tracked series that is gone fails, and the device doesn't also pass."""
    _run_boundary(tmp_path, [("R1", key) for key in [*before, "2001:db8::2"]])

    results = _run_boundary(tmp_path, [("R1", key) for key in remaining])

    failed = _messages(results, ResultStatus.FAILED)
    assert len(failed) == 1
    assert "'2001:db8::2' is missing" in failed[0]
    assert _messages(results, ResultStatus.PASSED) == []


def test_missing_series_fails_until_it_returns(tmp_path: Path) -> None:
    """Every later boundary reports the gap, and a returning series compares."""
    both = [("R1", "a"), ("R1", "b")]
    _run_boundary(tmp_path, both)
    for _ in range(2):
        results = _run_boundary(tmp_path, both[:1])
        assert results.derive_status() == ResultStatus.FAILED
    assert _run_boundary(tmp_path, both).derive_status() == ResultStatus.PASSED


def test_missing_series_ignores_devices_not_targeted(tmp_path: Path) -> None:
    """Another device's series, even with a similar name, isn't missing."""
    _run_boundary(tmp_path, [("R1", "a"), ("R10", "b")], targets=("R1", "R10"))
    results = _run_boundary(tmp_path, [("R1", "a")])
    assert results.derive_status() == ResultStatus.PASSED


def test_missing_series_is_info_under_any(tmp_path: Path) -> None:
    """The 'any' operator never fails, but the gap is still reported."""
    _run_boundary(tmp_path, [("R1", "a"), ("R1", "b")])
    results = _run_boundary(tmp_path, [("R1", "a")], operator="any")
    assert results.derive_status() == ResultStatus.PASSED
    info = _messages(results, ResultStatus.INFO)
    assert len(info) == 1
    assert "'b' is missing" in info[0]


def test_unreadable_device_does_not_report_missing_series(tmp_path: Path) -> None:
    """Output that couldn't be read says nothing about which series are gone."""
    devices = ("R1", "R10")
    _run_boundary(tmp_path, [("R1", "a"), ("R10", "a")], targets=devices)
    results = _run_boundary(
        tmp_path,
        [("R1", "a")],
        targets=devices,
        recorded=(ResultStatus.ERRORED, "R10: cannot parse"),
    )
    assert len(results.checks) == 2  # R10's error and R1's pass.

    # R10's error doesn't excuse R1.
    results = _run_boundary(
        tmp_path,
        [],
        targets=devices,
        recorded=(ResultStatus.ERRORED, "R10: cannot parse"),
    )
    assert len(_messages(results, ResultStatus.FAILED)) == 1


# -- parse_duration_seconds --------------------------------------------------


_DAY = 86400
_WEEK = 7 * _DAY
_YEAR = 365 * _DAY


@pytest.mark.parametrize(
    "duration, expected",
    [
        ("5 minutes", 300),
        ("2 hours, 30 minutes", 9000),
        ("1 day, 2 hours", 93600),
        ("1 week, 2 days", 604800 + 2 * 86400),
        ("45 seconds", 45),
        # Cisco SD-WAN controllers abbreviate everything below a day.
        ("1 days 05 hrs 30 min 22 sec", _DAY + 5 * 3600 + 30 * 60 + 22),
        ("0 days 01 hrs 10 min 31 sec", 4231),
        (
            "3 weeks, 4 days, 5 hours, 6 minutes, 7 seconds",
            3 * 604800 + 4 * 86400 + 5 * 3600 + 6 * 60 + 7,
        ),
        ("1 year", _YEAR),
        ("1 year, 0 weeks, 1 day, 2 hours, 1 minute", _YEAR + _DAY + 2 * 3600 + 60),
        (
            "1 years, 2 weeks, 3 days, 4 hours, 5 minutes",
            _YEAR + 2 * _WEEK + 3 * _DAY + 4 * 3600 + 5 * 60,
        ),
        (
            "2 years, 51 weeks, 5 days, 11 hours, 1 minute",
            2 * _YEAR + 51 * _WEEK + 5 * _DAY + 11 * 3600 + 60,
        ),
        (
            "6 years, 2 weeks, 13 hours, 31 minutes",
            6 * _YEAR + 2 * _WEEK + 13 * 3600 + 31 * 60,
        ),
    ],
)
def test_parse_duration_verbose_forms(duration: str, expected: int) -> None:
    """Verbose Cisco-style durations parse to total seconds."""
    from huginn import parse_duration_seconds

    assert parse_duration_seconds(duration) == expected


@pytest.mark.parametrize(
    "duration, expected",
    [
        # NX-OS ``| json native`` uptimes
        ("PT1M6S", 66),
        ("PT45S", 45),
        ("P1DT2H3M4S", _DAY + 2 * 3600 + 3 * 60 + 4),
        ("P22DT10H", 22 * _DAY + 10 * 3600),
        ("P1Y2M3DT4H5M6S", _YEAR + 63 * _DAY + 4 * 3600 + 5 * 60 + 6),
        ("P3W", 3 * _WEEK),
        ("P1M", 30 * _DAY),
        ("PT1M", 60),
        ("PT12.75S", 12),
        ("PT0S", 0),
        # Not durations
        ("P", None),
        ("PT", None),
        ("P1DT", None),
        ("PT1M6S ago", None),
        ("PT1H2", None),
    ],
)
def test_parse_duration_iso_forms(duration: str, expected: int | None) -> None:
    """ISO 8601 durations parse to total seconds."""
    from huginn import parse_duration_seconds

    assert parse_duration_seconds(duration) == expected


def test_parse_duration_increases_across_year_boundary() -> None:
    """Cisco-style uptime keeps increasing across a year boundary."""
    from huginn import parse_duration_seconds

    prior = parse_duration_seconds("52 weeks, 0 days")
    current = parse_duration_seconds("1 year, 0 weeks, 0 days")

    assert prior is not None and current is not None and prior < current


@pytest.mark.parametrize(
    "duration, expected",
    [
        # Single units
        ("5y", 5 * _YEAR),
        ("3w", 3 * _WEEK),
        ("4d", 4 * _DAY),
        ("7h", 7 * 3600),
        ("33m", 33 * 60),
        ("45s", 45),
        # Two-unit forms emitted by IOS-XE, NX-OS, and IOS-XR parsers
        ("1w2d", _WEEK + 2 * _DAY),
        ("02w00d", 2 * _WEEK),
        ("1d02h", _DAY + 2 * 3600),
        ("0d04h", 4 * 3600),
        ("118d18h", 118 * _DAY + 18 * 3600),
        ("1y03w", _YEAR + 3 * _WEEK),
        ("2y3w", 2 * _YEAR + 3 * _WEEK),
        # Longer forms, including non-adjacent units
        ("25d10h18m", 25 * _DAY + 10 * 3600 + 18 * 60),
        ("1y2d", _YEAR + 2 * _DAY),
        ("1h30s", 3600 + 30),
        (
            "1y2w3d4h5m6s",
            _YEAR + 2 * _WEEK + 3 * _DAY + 4 * 3600 + 5 * 60 + 6,
        ),
        # Clock form, alone or after a compact prefix
        ("00:05:00", 5 * 60),
        ("01:00:00", 3600),
        ("01:02:03", 3723),
        ("2d03:04:05", 2 * _DAY + 3 * 3600 + 4 * 60 + 5),
        ("29w5d 22:42:36", 29 * _WEEK + 5 * _DAY + 22 * 3600 + 42 * 60 + 36),
        ("1y2d03:04:05", _YEAR + 2 * _DAY + 3 * 3600 + 4 * 60 + 5),
        ("  3d12h  ", 3 * _DAY + 12 * 3600),
    ],
)
def test_parse_duration_compact_forms(duration: str, expected: int) -> None:
    """Compact Cisco-style durations parse to total seconds."""
    from huginn import parse_duration_seconds

    assert parse_duration_seconds(duration) == expected


@pytest.mark.parametrize(
    "duration, expected",
    [
        # D:HH:MM:SS from IOS-XE ``show sdwan control connections`` / ``omp peers``
        ("0:00:16:22", 16 * 60 + 22),
        ("6:13:58:46", 6 * _DAY + 13 * 3600 + 58 * 60 + 46),
        ("90:21:24:08", 90 * _DAY + 21 * 3600 + 24 * 60 + 8),
        # DD:HH:MM:SS.mmm from the APIC, whose fraction is dropped
        ("01:07:33:32.000", _DAY + 7 * 3600 + 33 * 60 + 32),
        ("00:00:00:09.871", 9),
        # D+HH:MM:SS from Junos ``show system processes summary`` / ``brief``
        ("41+06:26:24", 41 * _DAY + 6 * 3600 + 26 * 60 + 24),
        ("87+21:25:46", 87 * _DAY + 21 * 3600 + 25 * 60 + 46),
        # N day(s), H:MM:SS from EOS and PAN-OS
        ("2 days, 2:38:49", 2 * _DAY + 2 * 3600 + 38 * 60 + 49),
        ("68 days, 0:11:28", 68 * _DAY + 11 * 60 + 28),
        ("1 day, 0:11:28", _DAY + 11 * 60 + 28),
        ("1 year, 3 days, 2:38:49", _YEAR + 3 * _DAY + 2 * 3600 + 38 * 60 + 49),
        # N day(s), HH:MM from Junos ``show system uptime`` is hours:minutes
        ("154 days, 19:16", 154 * _DAY + 19 * 3600 + 16 * 60),
        ("1 day, 19:16", _DAY + 19 * 3600 + 16 * 60),
        ("2 years, 1 day, 19:16", 2 * _YEAR + _DAY + 19 * 3600 + 16 * 60),
        # Three fields remain HH:MM:SS
        ("0:00:16", 16),
    ],
)
def test_parse_duration_day_clock_forms(duration: str, expected: int) -> None:
    """Durations with a day count before a clock include the clock."""
    from huginn import parse_duration_seconds

    assert parse_duration_seconds(duration) == expected


@pytest.mark.parametrize(
    "duration",
    [
        "never",
        "Never",
        "",
        "N/A",
        # Units out of order
        "2h1d",
        "3d2w",
        # Unknown unit or trailing garbage must not be partially parsed
        "1d02x",
        "1d02h foo",
        "00:01:04 (3d10h ago)",
        # Incomplete clock
        "12:34",
        # Malformed day-and-clock forms
        "1:2:3:4:5",
        "41+",
        "+06:26:24",
        "41+06:26",
        "0:00:16:22 ago",
        "01:07:33:32.",
    ],
)
def test_parse_duration_unknown_returns_none(duration: str) -> None:
    """Unparseable durations return None rather than raising or truncating."""
    from huginn import parse_duration_seconds

    assert parse_duration_seconds(duration) is None


@pytest.mark.parametrize("duration", ["0:00:00:00", "PT0S", "00:00:00", "0 seconds"])
def test_parse_duration_zero_is_not_unknown(duration: str) -> None:
    """A real zero duration is 0, not None."""
    from huginn import parse_duration_seconds

    assert parse_duration_seconds(duration) == 0


@pytest.mark.parametrize("operator", ["gte", "gt", "lt", "lte"])
def test_unparseable_duration_fails_every_operator(operator: str) -> None:
    """Unreadable values never pass, on either side or both (issue #292)."""
    from huginn import parse_duration_seconds

    never, known = parse_duration_seconds("never"), parse_duration_seconds("1d02h")
    assert not apply_operator(operator, never, known)
    assert not apply_operator(operator, known, never)
    assert not apply_operator(operator, never, parse_duration_seconds("n/a"))
