"""Unit tests for job loading helpers."""

import abc
import sys
import typing
from pathlib import Path
from types import ModuleType

import pytest

from huginn import TestCase
from huginn.jobs import (
    JobLoadError,
    _is_module_path,
    _load_explicit_class,
    _split_job,
    extract_test_case_metadata,
    load_test_case_class,
    read_job_source,
    resolve_job_file_path,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "jobs"
PACKAGE_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "packages"


@pytest.fixture
def importable_fake_package(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the fixture package importable for module-path loader tests."""
    monkeypatch.syspath_prepend(str(PACKAGE_FIXTURES))
    for mod in list(sys.modules):
        if mod == "fake_job_package" or mod.startswith("fake_job_package."):
            monkeypatch.delitem(sys.modules, mod, raising=False)


def test_split_job_without_explicit_class() -> None:
    """Split returns module path with no explicit class."""
    module_path, class_name = _split_job("jobs/verify.py")
    assert module_path == "jobs/verify.py"
    assert class_name is None


@pytest.mark.parametrize("job", [":MyCase", "jobs/verify.py:"])
def test_split_job_invalid_format_raises(job: str) -> None:
    """Invalid split syntax raises a clear job format error."""
    with pytest.raises(JobLoadError, match="Job format must be"):
        _split_job(job)


def test_load_test_case_class_implicit_subclass() -> None:
    """Loader finds first TestCase subclass when class is omitted."""
    loaded = load_test_case_class(job="test_verify_single.py", project_root=FIXTURES)
    assert loaded.__name__ == "VerifySomething"


def test_load_test_case_class_explicit_subclass() -> None:
    """Loader resolves an explicitly named TestCase subclass."""
    loaded = load_test_case_class(
        job="test_verify_multiple.py:SecondCase",
        project_root=FIXTURES,
    )
    assert loaded.__name__ == "SecondCase"


def test_load_test_case_class_missing_module_raises(tmp_path: Path) -> None:
    """Missing job module path raises a not found error."""
    with pytest.raises(JobLoadError, match="Job module not found"):
        load_test_case_class(job="missing.py", project_root=tmp_path)


def test_load_test_case_class_missing_explicit_class_raises() -> None:
    """Missing explicit class name raises a class-not-found error."""
    with pytest.raises(JobLoadError, match="Job class 'Nope' not found"):
        load_test_case_class(job="test_verify_single.py:Nope", project_root=FIXTURES)


def test_load_test_case_class_explicit_class_must_inherit() -> None:
    """Explicit class must inherit from TestCase."""
    with pytest.raises(JobLoadError, match="must inherit from TestCase"):
        load_test_case_class(
            job="test_non_testcase.py:NotATestCase",
            project_root=FIXTURES,
        )


def test_load_test_case_class_explicit_class_rejects_virtual_subclass() -> None:
    """A class only registered with TestCase.register() is not a loadable job."""

    class Registered:
        pass

    module = ModuleType("virtual_job")
    module.__dict__["Registered"] = Registered
    TestCase.register(Registered)
    with pytest.raises(JobLoadError, match="must inherit from TestCase"):
        _load_explicit_class(module, "Registered", "virtual_job:Registered")


def test_load_test_case_class_does_not_grow_abc_negative_cache() -> None:
    """Job discovery leaves TestCase's ABC negative cache untouched.

    ABCMeta caches every failed issubclass() check on TestCase and on each
    subclass it recurses into, so scanning every class in every job module
    grew those caches quadratically with the number of loaded jobs.
    """
    abc._reset_caches(TestCase)  # ty: ignore[missing-attribute]
    for _ in range(20):
        loaded = load_test_case_class(
            job="test_verify_with_helpers.py", project_root=FIXTURES
        )
        assert loaded.__name__ == "VerifyWithHelpers"
    negative_cache = abc._get_dump(TestCase)[2]  # ty: ignore[missing-attribute]
    assert len(negative_cache) == 0


def test_load_test_case_class_no_subclasses_raises() -> None:
    """Module with no TestCase subclasses raises a clear error."""
    with pytest.raises(JobLoadError, match="No TestCase subclass found"):
        load_test_case_class(job="test_no_subclasses.py", project_root=FIXTURES)


@pytest.mark.parametrize(
    "reference, expected",
    [
        ("jobs/verify.py", False),
        ("jobs/subdir/verify.py", False),
        ("verify.py", False),
        ("huginn_jobs_network.bgp.verify_peering", True),
        ("fake_job_package.verify_thing", True),
        ("single_module", True),
    ],
)
def test_is_module_path(reference: str, expected: bool) -> None:
    """Detection distinguishes filesystem paths from dotted module paths."""
    assert _is_module_path(reference) is expected


def test_load_test_case_class_from_module_path(
    importable_fake_package: None,
) -> None:
    """Loader imports module paths and returns the first TestCase subclass."""
    loaded = load_test_case_class(
        job="fake_job_package.verify_thing",
        project_root=Path("/nonexistent"),
    )
    assert loaded.__name__ == "VerifyThing"


def test_load_test_case_class_from_nested_module_path_with_class(
    importable_fake_package: None,
) -> None:
    """Loader resolves explicit class names from nested package modules."""
    loaded = load_test_case_class(
        job="fake_job_package.subpkg.verify_nested:SecondNestedCase",
        project_root=Path("/nonexistent"),
    )
    assert loaded.__name__ == "SecondNestedCase"


def test_load_test_case_class_module_path_import_error_raises() -> None:
    """Unimportable module paths raise a clear job load error."""
    with pytest.raises(JobLoadError, match="Unable to import job module"):
        load_test_case_class(
            job="definitely_not_a_real_package.verify",
            project_root=Path("/nonexistent"),
        )


@pytest.mark.parametrize(
    "source, expected",
    [
        ("import not_installed_pkg\n", "ModuleNotFoundError: No module named"),
        ('raise RuntimeError("boom")\n', "RuntimeError: boom"),
        ("def broken(:\n", "SyntaxError"),
    ],
)
def test_load_test_case_class_file_path_import_time_error_raises(
    tmp_path: Path,
    source: str,
    expected: str,
) -> None:
    """Errors raised while importing a job file become job load errors."""
    (tmp_path / "broken.py").write_text(source, encoding="utf-8")
    with pytest.raises(JobLoadError, match="Error importing job file") as exc_info:
        load_test_case_class(job="broken.py", project_root=tmp_path)
    assert str(tmp_path / "broken.py") in str(exc_info.value)
    assert expected in str(exc_info.value)
    assert exc_info.value.__cause__ is not None
    assert not any(name.startswith("huginn_user_job_broken") for name in sys.modules)


def test_load_test_case_class_file_path_does_not_swallow_system_exit(
    tmp_path: Path,
) -> None:
    """SystemExit raised by a job file propagates unchanged and cleans up."""
    (tmp_path / "exits.py").write_text("raise SystemExit(7)\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        load_test_case_class(job="exits.py", project_root=tmp_path)
    assert not any(name.startswith("huginn_user_job_exits") for name in sys.modules)


def test_load_test_case_class_supports_future_annotations_and_dataclass(
    tmp_path: Path,
) -> None:
    """File jobs using future annotations and @dataclass load and resolve hints."""
    job_file = tmp_path / "verify_bgp_dataclass.py"
    job_file.write_text(
        "from __future__ import annotations\n"
        "\n"
        "from dataclasses import dataclass\n"
        "from typing import ClassVar\n"
        "\n"
        "from huginn import TestCase\n"
        "\n"
        "\n"
        "@dataclass(slots=True)\n"
        "class BgpPeer:\n"
        '    kind: ClassVar[str] = "bgp"\n'
        "    address: str\n"
        "    asn: int\n"
        "    backup: BgpPeer | None = None\n"
        "\n"
        "\n"
        "class VerifyBgpDataclass(TestCase):\n"
        "    PEER_CLASS = BgpPeer\n"
        "\n"
        "    async def setup(self, context: object) -> None:\n"
        "        return None\n"
        "\n"
        "    async def test(self, context: object) -> None:\n"
        '        peer = BgpPeer(address="192.0.2.1", asn=65001)\n'
        "        assert peer.address\n"
        "\n"
        "    async def cleanup(self, context: object) -> None:\n"
        "        return None\n",
        encoding="utf-8",
    )

    loaded = load_test_case_class(job="verify_bgp_dataclass.py", project_root=tmp_path)
    try:
        assert loaded.__name__ == "VerifyBgpDataclass"
        assert loaded.__module__ in sys.modules

        peer_cls = vars(loaded)["PEER_CLASS"]
        peer = peer_cls(address="192.0.2.1", asn=65001)
        assert peer.address == "192.0.2.1"
        assert peer.asn == 65001
        assert peer.kind == "bgp"
        assert peer.backup is None

        hints = typing.get_type_hints(peer_cls)
        assert hints == {
            "kind": typing.ClassVar[str],
            "address": str,
            "asn": int,
            "backup": peer_cls | None,
        }
    finally:
        sys.modules.pop(loaded.__module__, None)


def test_load_test_case_class_same_filename_different_dirs_do_not_collide(
    tmp_path: Path,
) -> None:
    """File jobs with identical basenames in separate folders get distinct modules."""
    iosxe_dir = tmp_path / "iosxe"
    nxos_dir = tmp_path / "nxos"
    iosxe_dir.mkdir()
    nxos_dir.mkdir()

    (iosxe_dir / "bgp.py").write_text(
        "from huginn import TestCase\n"
        "\n"
        'PLATFORM = "iosxe"\n'
        "\n"
        "class VerifyIosxeBgp(TestCase):\n"
        "    async def setup(self, context: object) -> None:\n"
        "        return None\n"
        "\n"
        "    async def test(self, context: object) -> None:\n"
        "        return None\n"
        "\n"
        "    async def cleanup(self, context: object) -> None:\n"
        "        return None\n",
        encoding="utf-8",
    )
    (nxos_dir / "bgp.py").write_text(
        "from huginn import TestCase\n"
        "\n"
        'PLATFORM = "nxos"\n'
        "\n"
        "class VerifyNxosBgp(TestCase):\n"
        "    async def setup(self, context: object) -> None:\n"
        "        return None\n"
        "\n"
        "    async def test(self, context: object) -> None:\n"
        "        return None\n"
        "\n"
        "    async def cleanup(self, context: object) -> None:\n"
        "        return None\n",
        encoding="utf-8",
    )

    iosxe_cls = load_test_case_class(job="iosxe/bgp.py", project_root=tmp_path)
    nxos_cls = load_test_case_class(job="nxos/bgp.py", project_root=tmp_path)
    try:
        assert iosxe_cls.__name__ == "VerifyIosxeBgp"
        assert nxos_cls.__name__ == "VerifyNxosBgp"
        assert iosxe_cls.__module__ != nxos_cls.__module__
        assert iosxe_cls.__module__ in sys.modules
        assert nxos_cls.__module__ in sys.modules
        assert vars(sys.modules[iosxe_cls.__module__])["PLATFORM"] == "iosxe"
        assert vars(sys.modules[nxos_cls.__module__])["PLATFORM"] == "nxos"
    finally:
        sys.modules.pop(iosxe_cls.__module__, None)
        sys.modules.pop(nxos_cls.__module__, None)


def test_load_test_case_class_failed_import_cleans_up_sys_modules(
    tmp_path: Path,
) -> None:
    """Failed file-job imports remove their temporary sys.modules registration."""
    job_file = tmp_path / "fails_after_registration.py"
    job_file.write_text(
        "import sys\n"
        "assert __name__ in sys.modules\n"
        'raise RuntimeError("import failed after registration")\n',
        encoding="utf-8",
    )

    before = set(sys.modules)
    with pytest.raises(JobLoadError, match="import failed after registration"):
        load_test_case_class(job="fails_after_registration.py", project_root=tmp_path)

    leaked = [
        name
        for name in set(sys.modules) - before
        if name.startswith("huginn_user_job_fails_after_registration")
    ]
    assert leaked == []


def test_load_test_case_class_module_path_import_time_error_raises(
    importable_fake_package: None,
) -> None:
    """Non-ImportError failures while importing a module path become load errors."""
    with pytest.raises(JobLoadError, match="Error importing job module") as exc_info:
        load_test_case_class(
            job="fake_job_package.raises_on_import",
            project_root=Path("/nonexistent"),
        )
    message = str(exc_info.value)
    assert "fake_job_package.raises_on_import" in message
    assert "RuntimeError: fixture module failed at import time" in message
    assert isinstance(exc_info.value.__cause__, RuntimeError)
    assert "fake_job_package.raises_on_import" not in sys.modules


def test_load_test_case_class_module_path_missing_class_raises(
    importable_fake_package: None,
) -> None:
    """Missing explicit class name in a module path raises a class-not-found error."""
    with pytest.raises(JobLoadError, match="Job class 'Nope' not found"):
        load_test_case_class(
            job="fake_job_package.verify_thing:Nope",
            project_root=Path("/nonexistent"),
        )


# --- Read-only introspection helpers ---


def test_resolve_job_file_path_returns_path_for_file_reference() -> None:
    """File-based job references resolve to the file's Path."""
    result = resolve_job_file_path("test_verify_single.py", FIXTURES)
    assert result == FIXTURES / "test_verify_single.py"


def test_resolve_job_file_path_returns_path_with_explicit_class() -> None:
    """Explicit class suffix is stripped before resolving the file path."""
    result = resolve_job_file_path("test_verify_single.py:VerifySomething", FIXTURES)
    assert result == FIXTURES / "test_verify_single.py"


def test_resolve_job_file_path_returns_none_for_module_path() -> None:
    """Module paths have no single local file."""
    assert resolve_job_file_path("huginn_jobs.bgp.verify", Path("/any")) is None


def test_resolve_job_file_path_returns_none_for_missing_file() -> None:
    """Non-existent file paths return None."""
    assert resolve_job_file_path("nonexistent.py", FIXTURES) is None


def test_read_job_source_returns_file_content() -> None:
    """read_job_source returns the source code of a job file."""
    source = read_job_source("test_verify_single.py", FIXTURES)
    assert source is not None
    assert "class VerifySomething" in source


def test_read_job_source_returns_none_for_module_path() -> None:
    """Module paths return None since there is no local file."""
    assert read_job_source("huginn_jobs.bgp.verify", Path("/any")) is None


def test_read_job_source_returns_none_for_missing_file() -> None:
    """Missing files return None."""
    assert read_job_source("nonexistent.py", FIXTURES) is None


def test_extract_test_case_metadata_reads_class_attributes() -> None:
    """extract_test_case_metadata returns all four documentation attributes."""
    meta = extract_test_case_metadata("test_verify_with_metadata.py", FIXTURES)
    assert meta == {
        "description": "Verify BGP neighbor adjacency",
        "setup": "Ensure BGP is configured on both peers",
        "procedure": "Check neighbor state via show commands",
        "pass_fail_criteria": "Neighbor must be in Established state",
    }


def test_extract_test_case_metadata_returns_none_for_missing_attributes() -> None:
    """Classes without metadata attributes return None values."""
    meta = extract_test_case_metadata("test_verify_single.py", FIXTURES)
    assert meta == {
        "description": None,
        "setup": None,
        "procedure": None,
        "pass_fail_criteria": None,
    }
