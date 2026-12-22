"""Base test case definition for Huginn jobs."""

from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar, cast

from jinja2 import Environment

from huginn.context import Context
from huginn.enums import BrokerType, ExecutionMode, ResultStatus
from huginn.models import Device
from huginn.parameters import ParameterStoreError

_METADATA_TEMPLATE_ENV = Environment(
    autoescape=True,
    trim_blocks=True,
    lstrip_blocks=True,
)

ParametersT = TypeVar("ParametersT", bound=Mapping[str, object])

_DEFAULT_GATHER_STATE_NA_REASON = "No applicable data for this test"


def message_names_device(message: str, device_name: str) -> bool:
    """Return whether ``message`` is ``device_name``, alone or before ':' or ' '."""
    return message.startswith(device_name) and (
        message[len(device_name) :][:1] in ("", ":", " ")
    )


def _gather_state_na_reason(context: Context, device_name: str) -> str | None:
    """Return the reason the job gave when it marked a device N/A.

    Uses the text after the device name in the first NOT_APPLICABLE check
    whose message equals the device name or follows it with ':' or ' ',
    or None when there is none.
    """
    for check in context.results.checks:
        if check.status != ResultStatus.NOT_APPLICABLE.value:
            continue
        if message_names_device(check.message, device_name):
            return check.message[len(device_name) :].lstrip(": ")
    return None


@dataclass
class CommandSupportResult:
    """Outcome of command-support checks for assigned targets."""

    applicable: list[Device] = field(default_factory=list)
    not_applicable: dict[str, str] = field(default_factory=dict)


class TestCase(ABC):
    """Abstract base class for Huginn test jobs."""

    supports_fail_on_new: bool = False
    required_brokers: set[BrokerType] = {BrokerType.SSH}

    @abstractmethod
    async def setup(self, context: Context) -> None:
        """Prepare state before test execution."""

    @abstractmethod
    async def test(self, context: Context) -> None:
        """Execute test logic and record check results."""

    @abstractmethod
    async def cleanup(self, context: Context) -> None:
        """Clean up test-specific state after execution."""


class LearningTestCase(TestCase, Generic[ParametersT], ABC):
    """Reusable base class for learning/testing state comparison patterns."""

    DESCRIPTION: str | None = None
    SETUP: str | None = None
    PROCEDURE: str | None = None
    PASS_FAIL_CRITERIA: str | None = None

    async def setup(self, context: Context) -> None:
        """Default no-op setup for learning/testing style tests."""
        return None

    async def test(self, context: Context) -> None:
        """Save state in learning mode or compare state in testing mode."""
        support = await self.check_command_support(context)
        supported_targets = list(support.applicable)
        expected_state = await self._record_command_support(context, support)

        if not supported_targets:
            context.results.add_result(
                ResultStatus.INFO,
                "No supported targets after command support check",
            )
            return

        context.targets = supported_targets
        current_state = await self.gather_state(context)

        derive_status = getattr(context.results, "derive_status", None)
        if callable(derive_status) and derive_status() == ResultStatus.ERRORED:
            return

        errors = self._record_device_errors(current_state, context)
        dropped = self._capture_gather_state_na(
            current_state,
            [t for t in supported_targets if t.name not in errors],
            context,
        )
        context.targets = [
            t for t in context.targets if t.name not in dropped and t.name not in errors
        ]

        if context.mode == ExecutionMode.LEARNING:
            payload: Mapping[str, object] = current_state
            if self.supports_fail_on_new and dropped:
                payload = {**current_state, "devices_without_data": dropped}
            await context.parameters.save(payload)
            all_not_applicable = (
                callable(derive_status)
                and derive_status() == ResultStatus.NOT_APPLICABLE
            )
            # A device without data is N/A, but the ones learned still count.
            devices = cast(Mapping[str, object], current_state).get("devices")
            if (isinstance(devices, Mapping) and devices) or not all_not_applicable:
                context.results.add_result(
                    ResultStatus.PASSED,
                    "Learned parameters saved successfully",
                )
            return

        if expected_state is None:
            expected_state = cast(ParametersT, await context.parameters.load())
        if self.supports_fail_on_new and "devices_without_data" in expected_state:
            expected = dict(expected_state)
            empty = cast(list[str], expected.pop("devices_without_data"))
            expected_state = cast(ParametersT, expected)
            current_state = self._check_empty_baselines(context, current_state, empty)
        self._record_gather_state_lost(context, dropped, expected_state)
        self._add_rendered_metadata_result(context=context, parameters=expected_state)
        await self.compare_state(
            expected=expected_state,
            current=current_state,
            context=context,
        )

    @staticmethod
    def report_new_entries(context: Context, device: str, names: Iterable[str]) -> None:
        """Report entries present now but absent from a learned device."""
        entries = list(names)
        if context.fail_on_new:
            for name in entries:
                context.results.add_result(
                    ResultStatus.FAILED, f"{device}: new entry {name}"
                )
        elif entries:
            label = "entry" if len(entries) == 1 else "entries"
            preview = ", ".join(entries[:5])
            if len(entries) > 5:
                preview += ", ..."
            context.results.add_result(
                ResultStatus.INFO,
                f"{device}: {len(entries)} new {label} not checked: {preview}",
            )

    @staticmethod
    def _check_empty_baselines(
        context: Context, current: ParametersT, empty: list[str]
    ) -> ParametersT:
        """Handle newly populated devices once, outside the job's comparison."""
        devices = dict(cast(Mapping[str, object], current["devices"]))
        for name in empty:
            if name not in devices:
                if (
                    name in context.results.not_applicable_devices
                    and _gather_state_na_reason(context, name) is None
                ):
                    context.results.add_result(
                        ResultStatus.NOT_APPLICABLE,
                        f"{name}: {context.results.not_applicable_devices[name]}",
                    )
                continue
            del devices[name]
            message = f"{name}: baseline had no data"
            if context.fail_on_new:
                context.results.add_result(
                    ResultStatus.FAILED, message + " but new entries appeared"
                )
            else:
                context.results.add_result(
                    ResultStatus.PASSED, message + " and new entries were not checked"
                )
        context.targets = [t for t in context.targets if t.name in devices]
        return cast(ParametersT, {**current, "devices": devices})

    async def _record_command_support(
        self,
        context: Context,
        support: CommandSupportResult,
    ) -> ParametersT | None:
        """Record one result per unsupported target.

        In testing mode, a target the learned parameters contain (see
        ``learned_devices()``) lost applicability since learning, which fails
        the test. It is left out of ``not_applicable_devices`` so prune never
        excludes it. Any other unsupported target is NOT_APPLICABLE.

        Returns the learned parameters when they were loaded for this check,
        so ``test()`` does not load them twice.
        """
        unsupported = [t for t in context.targets if t not in support.applicable]
        expected_state = await self._load_expected_for_support_check(
            context,
            unsupported,
        )
        learned = (
            set() if expected_state is None else self.learned_devices(expected_state)
        )
        not_applicable = dict(support.not_applicable)
        for target in unsupported:
            reason = support.not_applicable.get(
                target.name,
                "Command not supported on this device",
            )
            if target.name in learned:
                context.results.add_result(
                    ResultStatus.LOST_APPLICABILITY,
                    f"{target.name}: {reason}, but it was supported when "
                    "parameters were learned",
                )
                not_applicable.pop(target.name, None)
                continue
            context.results.add_result(
                ResultStatus.NOT_APPLICABLE,
                f"{target.name}: {reason}",
            )
        context.results.not_applicable_devices = not_applicable
        return expected_state

    @staticmethod
    async def _load_expected_for_support_check(
        context: Context,
        unsupported_targets: list[Device],
    ) -> ParametersT | None:
        """Load learned parameters when unsupported targets need classifying.

        Only testing mode with at least one unsupported target loads early.
        Parameters that cannot be loaded return None here, so the targets are
        recorded as NOT_APPLICABLE. When supported targets remain, the load
        in ``test()`` after ``gather_state()`` still raises the
        ``ParameterStoreError``, as it did before this check existed.
        """
        if context.mode != ExecutionMode.TESTING or not unsupported_targets:
            return None
        try:
            return cast(ParametersT, await context.parameters.load())
        except ParameterStoreError:
            return None

    def learned_devices(self, parameters: ParametersT) -> set[str]:
        """Return the names of the devices the learned parameters cover.

        In testing mode, an unsupported target named here is recorded as
        LOST_APPLICABILITY instead of NOT_APPLICABLE. The default reads the
        keys of ``parameters["devices"]``. Override it for jobs whose
        parameters use a different schema.
        """
        devices = parameters.get("devices")
        if not isinstance(devices, Mapping):
            return set()
        return {str(name) for name in cast(Mapping[object, object], devices)}

    @staticmethod
    def _record_device_errors(current_state: object, context: Context) -> set[str]:
        """Report the devices gather_state couldn't read, and drop the key.

        A job returns them as ``errors``, a mapping of device name to message.
        Each is ERRORED, so the run doesn't pass, while the other devices are
        still learned or compared. They are neither saved nor not applicable.
        """
        if not isinstance(current_state, dict):
            return set()
        errors = cast(dict[str, Any], current_state).pop("errors", None)
        if not isinstance(errors, Mapping):
            return set()
        for name, message in cast(Mapping[object, object], errors).items():
            context.results.add_result(ResultStatus.ERRORED, f"{name}: {message}")
        return {str(name) for name in cast(Mapping[object, object], errors)}

    @staticmethod
    def _capture_gather_state_na(
        current_state: object,
        supported_targets: list[Device],
        context: Context,
    ) -> list[str]:
        """Detect devices excluded by gather_state and merge into N/A map.

        After gather_state runs, any supported target whose name does not
        appear in the returned ``devices`` dict was marked not-applicable
        by the job (e.g., empty extracted data). This method finds those
        devices and populates ``context.results.not_applicable_devices``
        so the prune command can act on them.

        Returns the names of the excluded devices, so ``test()`` can drop
        them from ``context.targets`` whether or not the job already did.
        """
        if not isinstance(current_state, dict):
            return []
        returned_devices = cast(dict[str, Any], current_state).get("devices")
        if not isinstance(returned_devices, dict):
            return []
        dropped = [t.name for t in supported_targets if t.name not in returned_devices]
        not_applicable = context.results.not_applicable_devices
        for name in dropped:
            if name not in not_applicable:
                not_applicable[name] = (
                    _gather_state_na_reason(context, name)
                    or _DEFAULT_GATHER_STATE_NA_REASON
                )
        return dropped

    def _record_gather_state_lost(
        self,
        context: Context,
        dropped: list[str],
        expected_state: ParametersT,
    ) -> None:
        """Record LOST_APPLICABILITY for dropped devices that were learned.

        A device gather_state left out of ``devices`` in testing mode, but
        that the learned parameters contain (see ``learned_devices()``), had
        data when parameters were learned. Like a device that lost command
        support, it fails the test and is removed from
        ``not_applicable_devices`` so prune never excludes it.
        """
        if not dropped:
            return
        learned = self.learned_devices(expected_state)
        not_applicable = context.results.not_applicable_devices
        for name in dropped:
            if name not in learned:
                continue
            reason = not_applicable.pop(name, _DEFAULT_GATHER_STATE_NA_REASON)
            context.results.add_result(
                ResultStatus.LOST_APPLICABILITY,
                f"{name}: {reason}, but it was supported when parameters were learned",
            )

    async def check_command_support(self, context: Context) -> CommandSupportResult:
        """Check whether target devices support the required command(s)."""
        return CommandSupportResult(applicable=list(context.targets), not_applicable={})

    async def cleanup(self, context: Context) -> None:
        """Default no-op cleanup for learning/testing style tests."""
        return None

    def _add_rendered_metadata_result(
        self,
        *,
        context: Context,
        parameters: ParametersT,
    ) -> None:
        """Render metadata templates into structured report sections."""
        metadata_sections = self._metadata_sections()
        if not metadata_sections:
            return

        for heading, template in metadata_sections:
            rendered = _METADATA_TEMPLATE_ENV.from_string(template).render(
                parameters=parameters
            )
            context.results.add_metadata_section(heading, rendered.strip())

    def _metadata_sections(self) -> list[tuple[str, str]]:
        """Return available metadata templates in report display order."""
        sections: list[tuple[str, str | None]] = [
            ("Description", self.DESCRIPTION),
            ("Setup", self.SETUP),
            ("Procedure", self.PROCEDURE),
            ("Pass/Fail Criteria", self.PASS_FAIL_CRITERIA),
        ]
        return [
            (heading, template.strip())
            for heading, template in sections
            if isinstance(template, str) and template.strip()
        ]

    @abstractmethod
    async def gather_state(self, context: Context) -> ParametersT:
        """Gather current state from targets for learning/testing flows."""

    @abstractmethod
    async def compare_state(
        self,
        *,
        expected: ParametersT,
        current: ParametersT,
        context: Context,
    ) -> None:
        """Compare expected and current state, recording test results."""
