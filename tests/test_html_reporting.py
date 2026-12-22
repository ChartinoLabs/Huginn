"""Unit tests for standard HTML reporting."""

from pathlib import Path
from typing import TYPE_CHECKING

from huginn.models import (
    CheckResult,
    CommandExecution,
    ExecutedPhase,
    ExecutedScenario,
    ExecutedTestCase,
    ExecutedTestCaseGroup,
    MetadataSection,
    RunSummary,
)
from huginn.reporting.html import write_standard_html_report

if TYPE_CHECKING:
    from huginn.models import RunResult


def test_write_standard_html_report_writes_dashboard_and_detail_pages(
    tmp_path: Path,
) -> None:
    """HTML reporting writes a dashboard and one detail page per test case."""
    result = _build_run_result()

    dashboard_path = write_standard_html_report(
        result=result,
        reports_dir=tmp_path / "reports",
        results_run_dir=tmp_path / "results" / "2026-Mar-07-12-00-00-testing",
        test_case_result_paths={
            "scenario-1::phase-1::group-a::test-1": "test-cases/test-1/result.json",
            "scenario-1::phase-1::group-a::test-2": "test-cases/test-2/result.json",
        },
    )

    assert dashboard_path == (
        tmp_path / "reports" / "2026-Mar-07-12-00-00-testing" / "html" / "index.html"
    )
    latest_link = tmp_path / "reports" / "latest"
    assert latest_link.is_symlink()
    assert latest_link.resolve() == dashboard_path.parent.resolve()
    dashboard = dashboard_path.read_text(encoding="utf-8")
    assert "Test Results Summary" in dashboard
    assert "scenario-1" not in dashboard
    assert "Scenario 1" in dashboard
    assert "Phase 1" in dashboard
    assert "Group A" in dashboard
    assert "show version" in dashboard
    assert "View Details" in dashboard
    assert '<dl class="summary-meta-row">' in dashboard
    assert '<div class="summary-meta-item">' in dashboard
    assert "Started" in dashboard
    assert "Mar 7th, 2026 12:00 PM UTC" in dashboard
    assert "Completed" in dashboard
    assert "Mar 7th, 2026 12:00 PM UTC" in dashboard
    assert "Execution Time" in dashboard
    assert "5.250s" in dashboard
    assert "Mode" in dashboard
    assert "Testing" in dashboard
    assert "phases 1" not in dashboard
    assert 'data-filter-scope="scenario"' in dashboard
    assert 'data-filter-scope="phase"' in dashboard
    assert 'data-filter-scope="group"' in dashboard
    assert 'data-filter-action="toggle"' in dashboard
    assert 'data-filter-action="clear"' in dashboard
    assert 'data-filter-statuses="passed"' in dashboard
    assert (
        'data-filter-statuses="failed,errored,lost_applicability,blocked"' in dashboard
    )
    assert 'data-filter-statuses="skipped,not_applicable"' in dashboard
    assert 'data-test-status="passed"' in dashboard
    assert 'data-test-status="failed"' in dashboard
    assert "phase-chip-reset phase-chip-active" in dashboard
    assert 'aria-pressed="true"' in dashboard
    assert dashboard.count("<code>show version</code>") == 1
    assert 'class="object-kind-badge object-kind-badge-scenario">Scenario<' in dashboard
    assert 'class="object-kind-badge object-kind-badge-phase">Phase<' in dashboard
    assert 'class="object-kind-badge object-kind-badge-group">Group<' in dashboard

    detail_page = (
        tmp_path
        / "reports"
        / "2026-Mar-07-12-00-00-testing"
        / "html"
        / "test-cases"
        / "test-1.html"
    )
    detail = detail_page.read_text(encoding="utf-8")
    assert "Description" in detail
    assert "Verify <strong>version</strong> output" in detail
    assert "<ul>" in detail
    assert "Parsed Output" in detail
    assert "Show Parsed Output" in detail
    assert "version" in detail
    assert "17.9" in detail
    assert "12.50 ms" in detail


def test_write_standard_html_report_renders_escaped_descriptions(
    tmp_path: Path,
) -> None:
    """Scenario, phase, and group descriptions render as escaped plain text."""
    result = _build_run_result()
    scenario = result.scenarios[0]
    scenario.description = "Scenario <script>alert(1)</script>"
    scenario.phases[0].description = "Phase **not markdown**"
    scenario.phases[0].test_case_groups[0].description = "Group & friends"

    dashboard_path = write_standard_html_report(
        result=result,
        reports_dir=tmp_path / "reports",
        results_run_dir=tmp_path / "results" / "2026-Mar-07-12-00-00-testing",
        test_case_result_paths={
            "scenario-1::phase-1::group-a::test-1": "test-cases/test-1/result.json",
            "scenario-1::phase-1::group-a::test-2": "test-cases/test-2/result.json",
        },
    )

    dashboard = dashboard_path.read_text(encoding="utf-8")
    assert "<script>alert(1)</script>" not in dashboard
    assert (
        '<p class="object-description">'
        "Scenario &lt;script&gt;alert(1)&lt;/script&gt;</p>"
    ) in dashboard
    assert '<p class="object-description">Phase **not markdown**</p>' in dashboard
    assert '<p class="object-description">Group &amp; friends</p>' in dashboard


def test_write_standard_html_report_omits_unset_descriptions(tmp_path: Path) -> None:
    """No description element renders when descriptions are unset."""
    dashboard_path = write_standard_html_report(
        result=_build_run_result(),
        reports_dir=tmp_path / "reports",
        results_run_dir=tmp_path / "results" / "2026-Mar-07-12-00-00-testing",
        test_case_result_paths={
            "scenario-1::phase-1::group-a::test-1": "test-cases/test-1/result.json",
            "scenario-1::phase-1::group-a::test-2": "test-cases/test-2/result.json",
        },
    )

    assert "object-description" not in dashboard_path.read_text(encoding="utf-8")


def test_write_standard_html_report_updates_latest_symlink(tmp_path: Path) -> None:
    """Later reports repoint reports/latest to the newest HTML output."""
    result = _build_run_result()

    first_dashboard = write_standard_html_report(
        result=result,
        reports_dir=tmp_path / "reports",
        results_run_dir=tmp_path / "results" / "2026-Mar-07-12-00-00-testing",
        test_case_result_paths={
            "scenario-1::phase-1::group-a::test-1": "test-cases/test-1/result.json",
            "scenario-1::phase-1::group-a::test-2": "test-cases/test-2/result.json",
        },
    )
    second_dashboard = write_standard_html_report(
        result=result,
        reports_dir=tmp_path / "reports",
        results_run_dir=tmp_path / "results" / "2026-Mar-07-12-05-00-testing",
        test_case_result_paths={
            "scenario-1::phase-1::group-a::test-1": "test-cases/test-1/result.json",
            "scenario-1::phase-1::group-a::test-2": "test-cases/test-2/result.json",
        },
    )

    latest_link = tmp_path / "reports" / "latest"
    assert first_dashboard.parent != second_dashboard.parent
    assert latest_link.is_symlink()
    assert latest_link.resolve() == second_dashboard.parent.resolve()


def test_write_standard_html_report_handles_duplicate_test_ids_across_scenarios(
    tmp_path: Path,
) -> None:
    """Detail pages remain distinct when scenarios reuse the same test id."""
    from huginn.models import RunResult

    result = RunResult(
        summary=RunSummary(
            status="passed",
            total=2,
            passed=2,
            failed=0,
            errored=0,
            not_applicable=0,
            skipped=0,
            blocked=0,
        ),
        scenarios=[
            ExecutedScenario(
                identifier="scenario-1",
                name="Scenario 1",
                status="passed",
                phases=[
                    ExecutedPhase(
                        identifier="steady-state",
                        name="Steady State",
                        status="passed",
                        test_case_groups=[
                            ExecutedTestCaseGroup(
                                identifier="group-a",
                                name="Group A",
                                status="passed",
                                test_cases=[
                                    ExecutedTestCase(
                                        scenario="scenario-1",
                                        phase="steady-state",
                                        group="group-a",
                                        test_id="test-1",
                                        title="Scenario 1 test",
                                        status="passed",
                                        checks=[
                                            CheckResult(
                                                status="passed",
                                                message="scenario-1 result",
                                            )
                                        ],
                                    )
                                ],
                            )
                        ],
                    )
                ],
            ),
            ExecutedScenario(
                identifier="scenario-2",
                name="Scenario 2",
                status="passed",
                phases=[
                    ExecutedPhase(
                        identifier="steady-state",
                        name="Steady State",
                        status="passed",
                        test_case_groups=[
                            ExecutedTestCaseGroup(
                                identifier="group-a",
                                name="Group A",
                                status="passed",
                                test_cases=[
                                    ExecutedTestCase(
                                        scenario="scenario-2",
                                        phase="steady-state",
                                        group="group-a",
                                        test_id="test-1",
                                        title="Scenario 2 test",
                                        status="passed",
                                        checks=[
                                            CheckResult(
                                                status="passed",
                                                message="scenario-2 result",
                                            )
                                        ],
                                    )
                                ],
                            )
                        ],
                    )
                ],
            ),
        ],
    )

    dashboard_path = write_standard_html_report(
        result=result,
        reports_dir=tmp_path / "reports",
        results_run_dir=tmp_path / "results" / "2026-Mar-07-12-00-00-testing",
        test_case_result_paths={
            "scenario-1::steady-state::group-a::test-1": (
                "test-cases/scenario-1-steady-state-test-1/result.json"
            ),
            "scenario-2::steady-state::group-a::test-1": (
                "test-cases/scenario-2-steady-state-test-1/result.json"
            ),
        },
    )

    first_detail = (
        dashboard_path.parent / "test-cases" / "scenario-1-steady-state-test-1.html"
    ).read_text(encoding="utf-8")
    second_detail = (
        dashboard_path.parent / "test-cases" / "scenario-2-steady-state-test-1.html"
    ).read_text(encoding="utf-8")

    assert "Scenario 1 test" in first_detail
    assert "scenario-1 result" in first_detail
    assert "Scenario 2 test" in second_detail
    assert "scenario-2 result" in second_detail


def test_write_standard_html_report_sanitizes_xss_in_metadata_markdown(
    tmp_path: Path,
) -> None:
    """Dangerous HTML tags and event handlers in metadata markdown are stripped."""
    result = _build_run_result()
    test_case = result.scenarios[0].phases[0].test_case_groups[0].test_cases[0]
    test_case.metadata_sections = [
        MetadataSection(
            heading="Untrusted Content",
            content=(
                "Before payload.\n\n"
                "<script>alert(1)</script>\n\n"
                "<img src=x onerror=alert(1)>\n\n"
                "<svg onload=alert(1)></svg>\n\n"
                '<iframe src="https://evil.example"></iframe>\n\n'
                '<a href="https://example.com" onclick="alert(1)">Safe text</a>\n\n'
                "After payload."
            ),
        )
    ]

    dashboard_path = write_standard_html_report(
        result=result,
        reports_dir=tmp_path / "reports",
        results_run_dir=tmp_path / "results" / "2026-Mar-07-12-00-00-testing",
        test_case_result_paths={
            "scenario-1::phase-1::group-a::test-1": "test-cases/test-1/result.json",
            "scenario-1::phase-1::group-a::test-2": "test-cases/test-2/result.json",
        },
    )

    detail = (dashboard_path.parent / "test-cases" / "test-1.html").read_text(
        encoding="utf-8"
    )
    assert "Before payload." in detail
    assert "After payload." in detail
    assert "<script>alert(1)</script>" not in detail
    assert "alert(1)" not in detail
    assert "<img" not in detail
    assert "onerror=" not in detail
    assert "<svg" not in detail
    assert "onload=" not in detail
    assert "<iframe" not in detail
    assert "https://evil.example" not in detail
    assert 'onclick="alert(1)"' not in detail
    assert 'href="https://example.com"' in detail
    assert 'rel="noopener noreferrer"' in detail


def test_write_standard_html_report_strips_dangerous_markdown_link_schemes(
    tmp_path: Path,
) -> None:
    """Markdown links with javascript: or data: URI schemes do not emit hrefs."""
    result = _build_run_result()
    test_case = result.scenarios[0].phases[0].test_case_groups[0].test_cases[0]
    test_case.metadata_sections = [
        MetadataSection(
            heading="Links",
            content=(
                "[click js](javascript:alert(1))\n\n"
                "[click data](data:text/html,<script>alert(1)</script>)"
            ),
        )
    ]

    dashboard_path = write_standard_html_report(
        result=result,
        reports_dir=tmp_path / "reports",
        results_run_dir=tmp_path / "results" / "2026-Mar-07-12-00-00-testing",
        test_case_result_paths={
            "scenario-1::phase-1::group-a::test-1": "test-cases/test-1/result.json",
            "scenario-1::phase-1::group-a::test-2": "test-cases/test-2/result.json",
        },
    )

    detail = (dashboard_path.parent / "test-cases" / "test-1.html").read_text(
        encoding="utf-8"
    )
    assert "javascript:" not in detail
    assert "data:text/html" not in detail
    assert "alert(1)" not in detail
    assert "click js" in detail
    assert "click data" in detail


def test_write_standard_html_report_preserves_safe_metadata_markdown(
    tmp_path: Path,
) -> None:
    """Safe Markdown constructs continue to render in HTML detail reports."""
    result = _build_run_result()
    test_case = result.scenarios[0].phases[0].test_case_groups[0].test_cases[0]
    test_case.metadata_sections = [
        MetadataSection(
            heading="Formatting",
            content=(
                "## Overview\n\n"
                "Check **bold**, *italic*, and `inline` formatting.\n\n"
                "- Parent item\n"
                "  - Nested child item\n\n"
                "```python\n"
                'print("hello")\n'
                "```\n\n"
                "| Device | Status |\n"
                "| --- | --- |\n"
                "| leaf-1 | up |\n\n"
                "See [docs](https://example.com/docs).\n"
            ),
        )
    ]

    dashboard_path = write_standard_html_report(
        result=result,
        reports_dir=tmp_path / "reports",
        results_run_dir=tmp_path / "results" / "2026-Mar-07-12-00-00-testing",
        test_case_result_paths={
            "scenario-1::phase-1::group-a::test-1": "test-cases/test-1/result.json",
            "scenario-1::phase-1::group-a::test-2": "test-cases/test-2/result.json",
        },
    )

    detail = (dashboard_path.parent / "test-cases" / "test-1.html").read_text(
        encoding="utf-8"
    )
    assert "<h2>Overview</h2>" in detail
    assert "<strong>bold</strong>" in detail
    assert "<em>italic</em>" in detail
    assert "<code>inline</code>" in detail
    assert "<ul>" in detail
    assert "<li>Parent item" in detail
    assert "<li>Nested child item</li>" in detail
    assert '<pre><code class="language-python">print(&quot;hello&quot;)' in detail or (
        '<pre><code class="language-python">print("hello")' in detail
    )
    assert "<table>" in detail
    assert "<thead>" in detail
    assert "<th>Device</th>" in detail
    assert "<td>leaf-1</td>" in detail
    assert '<a href="https://example.com/docs" rel="noopener noreferrer">docs</a>' in (
        detail
    )


def _build_run_result() -> "RunResult":
    """Build a run result with enough detail for HTML rendering."""
    from huginn.models import RunResult

    return RunResult(
        summary=RunSummary(
            status="failed",
            total=2,
            passed=1,
            failed=1,
            errored=0,
            not_applicable=0,
            skipped=0,
            blocked=0,
        ),
        scenarios=[
            ExecutedScenario(
                identifier="scenario-1",
                name="Scenario 1",
                status="failed",
                phases=[
                    ExecutedPhase(
                        identifier="phase-1",
                        name="Phase 1",
                        status="failed",
                        test_case_groups=[
                            ExecutedTestCaseGroup(
                                identifier="group-a",
                                name="Group A",
                                status="failed",
                                test_cases=[
                                    ExecutedTestCase(
                                        scenario="scenario-1",
                                        phase="phase-1",
                                        group="group-a",
                                        test_id="test-1",
                                        title="Version Check",
                                        status="passed",
                                        metadata_sections=[
                                            MetadataSection(
                                                heading="Description",
                                                content=(
                                                    "Verify **version** output\n\n"
                                                    "- collect evidence\n"
                                                    "- compare parsed fields"
                                                ),
                                            ),
                                            MetadataSection(
                                                heading="Procedure",
                                                content=(
                                                    "Run show version and compare "
                                                    "fields."
                                                ),
                                            ),
                                        ],
                                        checks=[
                                            CheckResult(
                                                status="info",
                                                message="Collected version details",
                                            ),
                                            CheckResult(
                                                status="passed",
                                                message=(
                                                    "Version matched expected release"
                                                ),
                                            ),
                                        ],
                                        command_executions=[
                                            CommandExecution(
                                                device="leaf-1",
                                                command="show version",
                                                output="Version 17.9",
                                                parsed={"version": "17.9"},
                                                elapsed_ms=12.5,
                                                cached=False,
                                            ),
                                            CommandExecution(
                                                device="leaf-1",
                                                command="show version",
                                                output="Version 17.9",
                                                parsed={"version": "17.9"},
                                                elapsed_ms=12.5,
                                                cached=True,
                                            ),
                                        ],
                                    ),
                                    ExecutedTestCase(
                                        scenario="scenario-1",
                                        phase="phase-1",
                                        group="group-a",
                                        test_id="test-2",
                                        title="Interface Health",
                                        status="failed",
                                        checks=[
                                            CheckResult(
                                                status="failed",
                                                message="Interface Eth1 is down",
                                            )
                                        ],
                                        command_executions=[
                                            CommandExecution(
                                                device="leaf-1",
                                                command="show interface status",
                                                output="Eth1 down",
                                                parsed=None,
                                            )
                                        ],
                                    ),
                                ],
                            )
                        ],
                    )
                ],
            )
        ],
        mode="testing",
        started_at="2026-03-07T12:00:00+00:00",
        completed_at="2026-03-07T12:00:05+00:00",
        elapsed_seconds=5.25,
    )
