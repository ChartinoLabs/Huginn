"""Base class and utilities for volatile parameter jobs.

Volatile parameter jobs validate device state values that change continuously
during normal operation (uptimes, counters, version numbers). Rather than
storing absolute captured values, these jobs chain observations across
phases via JSONL log files in the run's ``context.output_dir`` and defer
the comparison decision to job-defined logic.

See ``docs/design/volatile-parameters.md`` for the full design rationale.

## Usage

Subclasses implement three methods:

- :meth:`gather_observations` — yield one :class:`Observation` per logical
  object on each execution.
- :meth:`gather_state` — return the parameters to persist in learning
  mode (inherited from :class:`LearningTestCase`). Schema is entirely up
  to the subclass.
- :meth:`passes_comparison` — return whether a current observation is
  acceptable given its most recent prior observation. The subclass
  interprets its own parameter schema here.

And declare:

- ``SERIES_PREFIX`` — stable identifier that determines the JSONL filename
  and survives across reconciled test case variants.

The framework-level base class is parser-agnostic and schema-agnostic.
It is the subclass's responsibility to execute device commands, parse
their output, produce observations, and decide how each observation
compares against its prior. Projects can build intermediate subclasses
that fix a particular schema (e.g. a single operator key) while leaving
parsing concerns to their own concrete jobs.

## Observation schema

Each observation record written to the JSONL log includes:

- ``series`` — ``"{device}::{series_key}"`` identifying the observed object
- ``value`` — numeric value used for comparison
- ``raw`` — original representation (preserved for display)
- ``device`` — device name
- ``timestamp`` — UTC ISO-8601 timestamp of the execution
- ``test_id``, ``scenario``, ``phase``, ``test_case_group`` — execution context
- Any additional fields supplied via :attr:`Observation.extra`
"""

from __future__ import annotations

import json
import re
from abc import abstractmethod
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar, Generic, TypedDict, TypeVar

from huginn.context import Context
from huginn.testcase import (
    CommandSupportResult,
    LearningTestCase,
    message_names_device,
)
from huginn.utils.commands import is_command_unsupported

VolatileParametersT = TypeVar("VolatileParametersT", bound=Mapping[str, object])

_SUPPORTED_OPERATORS = frozenset({"gte", "lt", "gt", "lte"})
_OPERATOR_ANY = "any"

_NOT_SUPPORTED_REASON = "Device does not support '{command}'"


@dataclass
class Observation:
    """One observation of a logical object captured during a test execution.

    ``series_key`` identifies the object within a device (e.g. a BGP
    neighbor address or an interface name). The full series identity in
    the observation log is ``"{device}::{series_key}"``.

    ``extra`` carries any job-specific metadata that should be written to
    the observation record alongside the framework-supplied fields.

    ``value`` is ``None`` when it couldn't be read, such as an unparseable
    duration. :func:`apply_operator` then fails the comparison.
    """

    device: str
    series_key: str
    value: int | None
    raw: str
    extra: dict[str, Any] = field(default_factory=dict)


def apply_operator(operator: str, current: int | None, prior: int | None) -> bool:
    """Return whether ``current`` satisfies ``operator`` relative to ``prior``.

    Supported operators: ``"gte"``, ``"gt"``, ``"lt"``, ``"lte"``. A
    ``None`` on either side, such as an unparseable duration, fails.

    This is a convenience helper for jobs that want to use a simple
    operator-based comparison scheme. The framework itself does not
    prescribe any particular scheme — subclasses of
    :class:`VolatileLearningTestCase` implement their own
    :meth:`~VolatileLearningTestCase.passes_comparison` and can use this
    helper or not, as they see fit.
    """
    if operator not in _SUPPORTED_OPERATORS:
        msg = f"Unsupported comparison operator: {operator}"
        raise ValueError(msg)
    if current is None or prior is None:
        return False
    if operator == "gte":
        return current >= prior
    if operator == "gt":
        return current > prior
    if operator == "lt":
        return current < prior
    return current <= prior


def observation_path(context: Context, series_prefix: str) -> Path:
    """Return the JSONL log path for a given series prefix in this run."""
    return context.output_dir / f"{series_prefix}.jsonl"


def read_prior_observations(
    context: Context,
    series_prefix: str,
) -> dict[str, dict[str, Any]]:
    """Return the most recent observation per series from the log file.

    Later entries in the log supersede earlier ones. Returns an empty dict
    if the log file does not exist yet (e.g. first execution of a run).
    """
    path = observation_path(context, series_prefix)
    latest: dict[str, dict[str, Any]] = {}
    if not path.exists():
        return latest
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        latest[record["series"]] = record
    return latest


def write_observations(
    context: Context,
    series_prefix: str,
    observations: list[dict[str, Any]],
) -> None:
    """Append observation records to the JSONL log."""
    path = observation_path(context, series_prefix)
    with path.open("a", encoding="utf-8") as fh:
        for obs in observations:
            fh.write(json.dumps(obs, separators=(",", ":")) + "\n")


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _build_observation_metadata(context: Context) -> dict[str, Any]:
    return {
        "timestamp": _now_iso(),
        "test_id": context.test_id,
        "scenario": context.scenario,
        "phase": context.phase,
        "test_case_group": context.test_case_group,
    }


class VolatileLearningTestCase(
    LearningTestCase[VolatileParametersT],
    Generic[VolatileParametersT],
):
    """Base class for volatile parameter jobs using observation chains.

    This class implements the observation chain lifecycle and delegates
    three concerns to subclasses:

    1. What parameters to persist (:meth:`gather_state`)
    2. How to produce observations (:meth:`gather_observations`)
    3. How to compare a current observation against its prior
       (:meth:`passes_comparison`)

    The parameter schema is entirely subclass-defined. The framework does
    not prescribe a particular shape — subclasses can persist a single
    operator, a per-series operator map, tolerance thresholds, or
    anything else they need to make a comparison decision.

    The framework is also parser-agnostic: the subclass is responsible
    for executing device commands, parsing output, and yielding
    observations via :meth:`gather_observations`.
    """

    SERIES_PREFIX: ClassVar[str] = ""

    def __init_subclass__(cls, **kwargs: object) -> None:
        """Validate required class attributes on concrete subclasses.

        Intermediate abstract subclasses (those that still declare at least
        one abstract method directly, or inherit unimplemented abstract
        methods) are exempt from the check — ``__abstractmethods__`` is
        populated by ``ABCMeta.__new__`` after ``__init_subclass__`` runs,
        so we scan for abstract methods explicitly here.
        """
        super().__init_subclass__(**kwargs)
        cls.supports_fail_on_new = False
        declares_abstract = any(
            getattr(value, "__isabstractmethod__", False)
            for value in cls.__dict__.values()
        )
        if declares_abstract:
            return
        if getattr(cls, "__abstractmethods__", frozenset()):
            return
        if not cls.SERIES_PREFIX:
            msg = f"{cls.__name__} must define SERIES_PREFIX"
            raise TypeError(msg)

    @abstractmethod
    async def gather_observations(
        self,
        context: Context,
    ) -> Iterable[Observation]:
        """Yield current observations from devices.

        Implementations execute device commands, parse output, and yield
        one :class:`Observation` per logical object being tracked. The
        framework takes care of the observation chain from there.
        """

    @abstractmethod
    def passes_comparison(
        self,
        *,
        parameters: VolatileParametersT,
        observation: Observation,
        prior: dict[str, Any],
        context: Context,
    ) -> bool:
        """Return whether ``observation`` is acceptable given ``prior``.

        The subclass interprets ``parameters`` (the payload loaded from the
        parameter file) however it likes — a single operator key, a
        per-series operator map, tolerance thresholds, etc. ``prior`` is
        the most recent prior observation record for the same series,
        with the full record shape (``series``, ``value``, ``raw``,
        ``device``, metadata fields, etc.).

        Return ``True`` to record a pass for this boundary, ``False`` to
        record a fail.
        """

    def allows_missing_series(
        self,
        *,
        parameters: VolatileParametersT,
        device_name: str,
        prior: dict[str, Any],
        context: Context,
    ) -> bool:
        """Return whether the series in ``prior`` may be absent this time.

        Called for each series observed earlier in the run that the device
        didn't yield now. ``False`` (the default) records FAILED, ``True``
        records INFO.
        """
        return False

    def build_first_observation_message(self, device_name: str) -> str:
        """Result message for the first execution in a run (no prior)."""
        return (
            f"{device_name}: observations for {self.SERIES_PREFIX} recorded "
            "(first in this run, no prior to compare against)"
        )

    def build_success_message(self, device_name: str) -> str:
        """Result message when all current observations pass comparison."""
        return (
            f"{device_name}: observations for {self.SERIES_PREFIX} pass "
            "comparison against the prior observation"
        )

    def build_failure_message(
        self,
        *,
        device_name: str,
        series_key: str,
        prior: dict[str, Any],
        current: Observation,
    ) -> str:
        """Result message when an observation fails comparison.

        Overridable if a subclass wants to surface operator-specific or
        threshold-specific detail in the message.
        """
        return (
            f"{device_name}'s {self.SERIES_PREFIX} for '{series_key}' "
            f"failed comparison: prior={prior['raw']!r}, "
            f"current={current.raw!r}"
        )

    def build_missing_message(
        self,
        *,
        device_name: str,
        series_key: str,
        prior: dict[str, Any],
    ) -> str:
        """Result message when an earlier series has no current observation."""
        return (
            f"{device_name}'s {self.SERIES_PREFIX} for '{series_key}' "
            f"is missing: prior={prior['raw']!r}, no current observation"
        )

    def _report_missing_series(
        self,
        *,
        parameters: VolatileParametersT,
        device_name: str,
        prior_observations: dict[str, dict[str, Any]],
        observed: set[str],
        context: Context,
    ) -> bool:
        """Report the device's earlier series not observed now.

        Returns whether any of them failed. A device the job reported as
        ERRORED is skipped: its output couldn't be read, so an absent series
        says nothing about the device.
        """
        from huginn.enums import ResultStatus  # local import to avoid cycles

        prefix = f"{device_name}::"
        missing = {
            series: prior
            for series, prior in prior_observations.items()
            if series.startswith(prefix) and series not in observed
        }
        if not missing or any(
            check.status == ResultStatus.ERRORED.value
            and message_names_device(check.message, device_name)
            for check in context.results.checks
        ):
            return False

        failed = False
        for series, prior in missing.items():
            allowed = self.allows_missing_series(
                parameters=parameters,
                device_name=device_name,
                prior=prior,
                context=context,
            )
            failed = failed or not allowed
            context.results.add_result(
                ResultStatus.INFO if allowed else ResultStatus.FAILED,
                self.build_missing_message(
                    device_name=device_name,
                    series_key=series.removeprefix(prefix),
                    prior=prior,
                ),
            )
        return failed

    async def compare_state(
        self,
        *,
        expected: VolatileParametersT,
        current: VolatileParametersT,
        context: Context,
    ) -> None:
        """Run the observation chain comparison for this phase boundary."""
        from huginn.enums import ResultStatus  # local import to avoid cycles

        prior_observations = read_prior_observations(context, self.SERIES_PREFIX)
        metadata = _build_observation_metadata(context)

        observations = list(await self.gather_observations(context))

        new_records: list[dict[str, Any]] = []
        per_device_state: dict[str, dict[str, bool]] = {}

        for obs in observations:
            series = f"{obs.device}::{obs.series_key}"
            record = {
                "series": series,
                "value": obs.value,
                "raw": obs.raw,
                "device": obs.device,
                **obs.extra,
                **metadata,
            }
            new_records.append(record)

            state = per_device_state.setdefault(
                obs.device,
                {"has_prior": False, "has_failures": False},
            )

            prior = prior_observations.get(series)
            if prior is None:
                continue

            state["has_prior"] = True
            if not self.passes_comparison(
                parameters=expected,
                observation=obs,
                prior=prior,
                context=context,
            ):
                context.results.add_result(
                    ResultStatus.FAILED,
                    self.build_failure_message(
                        device_name=obs.device,
                        series_key=obs.series_key,
                        prior=prior,
                        current=obs,
                    ),
                )
                state["has_failures"] = True

        observed = {record["series"] for record in new_records}
        for device in context.targets:
            missing_failed = self._report_missing_series(
                parameters=expected,
                device_name=device.name,
                prior_observations=prior_observations,
                observed=observed,
                context=context,
            )
            state = per_device_state.get(device.name)
            if state is None or missing_failed:
                continue
            if not state["has_prior"]:
                context.results.add_result(
                    ResultStatus.PASSED,
                    self.build_first_observation_message(device.name),
                )
            elif not state["has_failures"]:
                context.results.add_result(
                    ResultStatus.PASSED,
                    self.build_success_message(device.name),
                )

        write_observations(context, self.SERIES_PREFIX, new_records)


class OperatorVolatileDeviceParameters(TypedDict):
    """Per-device operator configuration for volatile jobs."""

    operator: str


class OperatorVolatileParameters(TypedDict):
    """Parameter schema for operator-based volatile jobs.

    Each device has its own ``operator`` that drives the comparison
    between a new observation and its prior. Supported values are
    ``"gte"``, ``"gt"``, ``"lt"``, ``"lte"``, and the special value
    ``"any"`` - which records the observation in the chain but always
    passes the comparison. The ``"any"`` operator is useful at phase
    boundaries where the impact on individual series is heterogeneous
    (e.g. a process restart resets some sessions but leaves others
    untouched), so a single directional operator cannot satisfy every
    series at once.
    """

    devices: dict[str, OperatorVolatileDeviceParameters]


class OperatorVolatileLearningTestCase(
    VolatileLearningTestCase[OperatorVolatileParameters],
):
    """Volatile base class using a single-operator parameter schema.

    This intermediate sits between :class:`VolatileLearningTestCase` and
    concrete jobs that follow the common pattern of:

    1. Executing a single device command (declared via :attr:`command`).
    2. Producing one or more monotonic-style observations per device.
    3. Comparing each observation against its prior using a single
       operator persisted as the parameter payload.

    Subclasses must still implement :meth:`gather_observations` — the
    parsing step is intentionally left to each subclass so the framework
    does not depend on any particular parser library.

    Typical subclass structure:

    .. code-block:: python

        class VerifyUptimeIncreased(OperatorVolatileLearningTestCase):
            SERIES_PREFIX = "version-uptime"
            command = "show version"

            async def gather_observations(self, context):
                ...
    """

    command: ClassVar[str] = ""
    DEFAULT_OPERATOR: ClassVar[str] = "gte"

    @abstractmethod
    async def gather_observations(
        self,
        context: Context,
    ) -> Iterable[Observation]:
        """Yield current observations from devices.

        Subclasses implement this to execute :attr:`command` on each
        target, parse the output with their chosen parser, and yield
        one :class:`Observation` per tracked object. The framework does
        not prescribe a parser library — this hook is the boundary.
        """

    def __init_subclass__(cls, **kwargs: object) -> None:
        """Validate that concrete subclasses declare a device command."""
        super().__init_subclass__(**kwargs)
        declares_abstract = any(
            getattr(value, "__isabstractmethod__", False)
            for value in cls.__dict__.values()
        )
        if declares_abstract:
            return
        if getattr(cls, "__abstractmethods__", frozenset()):
            return
        if not cls.command:
            msg = f"{cls.__name__} must define command"
            raise TypeError(msg)

    async def check_command_support(
        self,
        context: Context,
    ) -> CommandSupportResult:
        """Check whether target devices support the configured command."""
        applicable = []
        not_applicable: dict[str, str] = {}
        for device in context.targets:
            result = await context.broker.execute(device, self.command)
            if is_command_unsupported(result.output):
                not_applicable[device.name] = _NOT_SUPPORTED_REASON.format(
                    command=self.command,
                )
                continue
            applicable.append(device)
        return CommandSupportResult(
            applicable=applicable,
            not_applicable=not_applicable,
        )

    async def gather_state(
        self,
        context: Context,
    ) -> OperatorVolatileParameters:
        """Persist a per-device operator as the learned parameter payload.

        In learning mode, a device with nothing to observe is left out and
        recorded as NOT_APPLICABLE, so that prune can exclude it. A device
        the job reported otherwise, such as FAILED, is kept.
        """
        from huginn.enums import (  # local import to avoid cycles
            ExecutionMode,
            ResultStatus,
        )

        names = [device.name for device in context.targets]
        if context.mode == ExecutionMode.LEARNING:
            observed = {o.device for o in await self.gather_observations(context)}
            for name in [name for name in names if name not in observed]:
                reported = {
                    check.status
                    for check in context.results.checks
                    if message_names_device(check.message, name)
                } - {ResultStatus.INFO.value}
                if not reported:
                    context.results.add_result(
                        ResultStatus.NOT_APPLICABLE, f"{name}: nothing to observe"
                    )
                if reported <= {ResultStatus.NOT_APPLICABLE.value}:
                    names.remove(name)
        return {
            "devices": {name: {"operator": self.DEFAULT_OPERATOR} for name in names}
        }

    def _operator_for(
        self, parameters: OperatorVolatileParameters, device_name: str
    ) -> str:
        """Return the learned operator, or the default for an unlearned device."""
        device_params = parameters["devices"].get(device_name)
        return device_params["operator"] if device_params else self.DEFAULT_OPERATOR

    def passes_comparison(
        self,
        *,
        parameters: OperatorVolatileParameters,
        observation: Observation,
        prior: dict[str, Any],
        context: Context,
    ) -> bool:
        """Compare current and prior via the per-device learned operator.

        The ``"any"`` operator records the observation in the chain but
        always passes. Any other value is delegated to
        :func:`apply_operator`.
        """
        operator = self._operator_for(parameters, observation.device)
        if operator == _OPERATOR_ANY:
            return True
        return apply_operator(operator, observation.value, prior["value"])

    def allows_missing_series(
        self,
        *,
        parameters: OperatorVolatileParameters,
        device_name: str,
        prior: dict[str, Any],
        context: Context,
    ) -> bool:
        """Allow it where every comparison passes: under ``"any"``."""
        return self._operator_for(parameters, device_name) == _OPERATOR_ANY

    def build_failure_message(
        self,
        *,
        device_name: str,
        series_key: str,
        prior: dict[str, Any],
        current: Observation,
    ) -> str:
        """Surface the operator framing in failure messages."""
        return (
            f"{device_name}'s {self.SERIES_PREFIX} for '{series_key}' "
            f"failed operator comparison: prior={prior['raw']!r}, "
            f"current={current.raw!r}"
        )


_DURATION_UNIT_SECONDS = {
    "y": 365 * 86400,
    "w": 604800,
    "d": 86400,
    "h": 3600,
    "m": 60,
    "s": 1,
}

# ``[Ny][Nw][Nd][Nh][Nm][Ns]`` in order, optionally followed by ``H:MM:SS``.
_COMPACT_DURATION_RE = re.compile(
    r"(?:(?P<y>\d+)y)?(?:(?P<w>\d+)w)?(?:(?P<d>\d+)d)?"
    r"(?:(?P<h>\d+)h)?(?:(?P<m>\d+)m)?(?:(?P<s>\d+)s)?"
    r"\s*(?:(?P<hh>\d+):(?P<mm>\d+):(?P<ss>\d+))?"
)


def _parse_compact_duration(duration: str) -> int | None:
    """Parse a compact duration, or return ``None`` unless the whole string matches."""
    match = _COMPACT_DURATION_RE.fullmatch(duration.strip())
    if match is None:
        return None
    parts = match.groupdict()
    if not any(parts.values()):
        return None  # Every part is optional, so the empty string matches.
    total = sum(
        int(parts[unit]) * seconds
        for unit, seconds in _DURATION_UNIT_SECONDS.items()
        if parts[unit] is not None
    )
    if parts["hh"] is not None:
        total += int(parts["hh"]) * 3600 + int(parts["mm"]) * 60 + int(parts["ss"])
    return total


# ``D:HH:MM:SS`` (IOS-XE SD-WAN), ``D:HH:MM:SS.mmm`` (APIC) or
# ``D+HH:MM:SS`` (Junos process summary).
_DAY_CLOCK_DURATION_RE = re.compile(
    r"(?P<d>\d+)[:+](?P<hh>\d+):(?P<mm>\d+):(?P<ss>\d+)(?:\.\d+)?"
)

# ``N day(s), HH:MM[:SS]`` (EOS, PAN-OS, Junos), optionally prefixed by years.
# A two-field clock is hours and minutes, as in the BSD-style ``uptime`` line
# Junos prints.
_VERBOSE_DAY_CLOCK_RE = re.compile(
    r"(?:(?P<y>\d+)\s+years?,\s*)?"
    r"(?P<d>\d+)\s+days?,\s*(?P<hh>\d+):(?P<mm>\d+)(?::(?P<ss>\d+))?"
)


def _parse_day_clock_duration(duration: str) -> int | None:
    """Parse days plus a clock, or return ``None`` unless the whole string matches."""
    stripped = duration.strip()
    match = _DAY_CLOCK_DURATION_RE.fullmatch(stripped)
    if match is None:
        match = _VERBOSE_DAY_CLOCK_RE.fullmatch(stripped)
    if match is None:
        return None
    parts = match.groupdict()
    return (
        int(parts.get("y") or 0) * _DURATION_UNIT_SECONDS["y"]
        + int(parts["d"]) * _DURATION_UNIT_SECONDS["d"]
        + int(parts["hh"]) * 3600
        + int(parts["mm"]) * 60
        + int(parts["ss"] or 0)
    )


# ISO 8601 (``P1DT2H3M4S``), from NX-OS ``| json native`` and REST APIs.
_ISO_DURATION_RE = re.compile(
    r"P(?=.)(?:(?P<y>\d+)Y)?(?:(?P<mo>\d+)M)?(?:(?P<w>\d+)W)?(?:(?P<d>\d+)D)?"
    r"(?:T(?=.)(?:(?P<h>\d+)H)?(?:(?P<m>\d+)M)?(?:(?P<s>\d+)(?:\.\d+)?S)?)?"
)


def _parse_iso_duration(duration: str) -> int | None:
    """Parse an ISO 8601 duration, or return ``None`` unless it all matches."""
    match = _ISO_DURATION_RE.fullmatch(duration.strip())
    if match is None:
        return None
    parts = {unit: int(count or 0) for unit, count in match.groupdict().items()}
    # A month has no fixed length. 30 days keeps P1M below P31D and P12M below P1Y.
    total = parts.pop("mo") * 30 * _DURATION_UNIT_SECONDS["d"]
    return total + sum(
        count * _DURATION_UNIT_SECONDS[unit] for unit, count in parts.items()
    )


def parse_duration_seconds(duration: str) -> int | None:
    """Parse a Cisco-style duration string to total seconds.

    Handles both verbose and compact forms emitted across different IOS
    commands:

    - Verbose: ``"1 year, 5 weeks, 2 days, 13 hours, 30 minutes, 45 seconds"``,
      with ``hrs``, ``min`` and ``sec`` also accepted
    - Compact: ``[Ny][Nw][Nd][Nh][Nm][Ns]`` in that order with every part
      optional (``"1d02h"``, ``"2w3d"``, ``"1y2w"``, ``"33m"``), optionally
      followed by ``"HH:MM:SS"`` (``"2d03:04:05"``, ``"29w5d 22:42:36"``)
    - Clock: ``"HH:MM:SS"``
    - Days and clock: ``"D:HH:MM:SS"`` (``"0:00:16:22"``, and
      ``"01:07:33:32.000"`` with the fraction dropped), ``"D+HH:MM:SS"``
      (``"41+06:26:24"``), and ``"N days, HH:MM[:SS]"``
      (``"2 days, 2:38:49"``, ``"154 days, 19:16"``). The verbose form can
      include a year count before the day count (``"1 year, 3 days, 2:38:49"``).
      A two-field clock after ``days,`` is hours and minutes.
    - ISO 8601: ``"P1DT2H3M4S"``, ``"PT45S"``, with fractions of a second dropped

    Years count as 365 days and ISO 8601 months as 30. A compact or ISO
    string must match the grammar in full, so trailing or unknown content is
    never partially parsed.

    Unknown formats return ``None`` rather than raising. Don't treat it as
    ``0``: ``0`` passes ``lt`` and ``lte``, and ``0 >= 0`` passes ``gte``, so
    unreadable data would pass a check. :func:`apply_operator` fails any
    comparison involving ``None``.
    """
    for parse in (_parse_day_clock_duration, _parse_iso_duration):
        total = parse(duration)
        if total is not None:
            return total
    verbose = re.findall(
        r"(\d+)\s+(year|week|day|hour|hr|minute|min|second|sec)s?\b", duration
    )
    if verbose:
        return sum(
            int(count) * _DURATION_UNIT_SECONDS[unit[0]] for count, unit in verbose
        )
    return _parse_compact_duration(duration)
