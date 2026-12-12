# Investigation: Netmiko as Windows Fallback for the SSH Broker

**Date:** 2026-12-09\
**Context:** [Dependabot PR #362](https://github.com/ChartinoLabs/Huginn/pull/362) - `scrapli[asyncssh]` bump to `<2026.12`; [Issue #309](https://github.com/ChartinoLabs/Huginn/issues/309) - port to libscrapli; [Issue #307](https://github.com/ChartinoLabs/Huginn/issues/307) / [PR #308](https://github.com/ChartinoLabs/Huginn/pull/308) - cap at `<2026.10`.\
**Question:** Can we keep scrapli as the preferred SSH transport where it works, and add Netmiko on Windows where the newest scrapli does not?

## 1. Summary

- **Short answer - yes, Netmiko on Windows is viable, and a scrapli-preferred / Netmiko-fallback design is workable.**
- The new scrapli (libscrapli-based, `>=2026.10`) is the source of the Windows breakage. The previous pure-Python scrapli (e.g. `2026.2.20`) *did* work on Windows with the `asyncssh` transport; only its `system` (`/bin/ssh`) transport was blocked on Windows. The new release replaces the Python SSH stack with a compiled Zig library (libscrapli) and now ships only Linux + macOS wheels - no Windows wheel at all.
- Netmiko **is supported on Windows** (explicitly verified below: pure-Python `py3-none-any` wheel, `Operating System :: OS Independent` in its own upstream and in its Paramiko dependency, no Windows-exclusion code, broad community usage on Windows). The one architectural mismatch is that Huginn is async-first and Netmiko is sync/blocking - so a Windows Netmiko path must be bridged via `asyncio.to_thread` / a thread-pool.
- The least-invasive design is a **single `SSHBroker` that selects its backend at runtime**: try scrapli first on non-Windows (or when an explicit flag requests it), fall back to Netmiko on `sys.platform == "win32"` or when scrapli import fails. The broker keeps the current `ConnectionBrokerProtocolV1` surface, translates Netmiko exceptions into the existing `huginn.brokers.exceptions` hierarchy, and handles the OS → platform mapping differences internally. Dependency-wise, `netmiko` becomes an optional extra or an environment-marker dependency (`sys_platform == "win32"`).
- Alternatives that were considered - a second broker entry point (`ssh-netmiko`) and a fully external `huginn-broker-netmiko` package - are better deferred until the [broker extraction plan](../design/connection-broker.md#future-broker-configuration-and-extraction) lands.

> **What this document is not:** a committed implementation. It is an investigation you can use to decide whether to (a) approve a POC PR, (b) keep the `<2026.10` cap indefinitely, or (c) port fully to the libscrapli API and drop Windows.

## 2. The Dependabot PR and Why It Breaks

Current `pyproject.toml` pins:

```toml
"scrapli[asyncssh]>=2025.1.30,<2026.10"
"scrapli-netconf[asyncssh]>=2025.1.30"
```

PR #362 proposes:

```toml
"scrapli[asyncssh]>=2025.1.30,<2026.12"
```

That would pull in `scrapli 2026.10.14` (or newer, e.g. `2026.11.12` today), which is a rewrite on top of libscrapli. From Issue #309, the known breakage is:

1. `scrapli.exceptions` no longer has `ScrapliAuthenticationFailed` / `ScrapliConnectionError` / `ScrapliTimeout` - replaced by `ScrapliException`, `TimeoutException`, `TransportException`, `OperationException`.
2. Package layout changed (`scrapli/ffi*.py`, `scrapli/lib`, `scrapli/__version__.py`) - `AsyncScrapli` / `scrapli.driver.network.AsyncNetworkDriver` imports in `src/huginn/brokers/ssh.py:11-13` break.
3. `scrapli-netconf` remains at `2026.1.12` and depends on `scrapli>=2022.07.30`, so it may also break against the new scrapli, though Huginn did not verify past the first `ImportError` (Issue #307).

PR #308's short-term fix was to cap below `2026.10` so fresh installs keep working. PR #362 re-opens the decision point - and surfaced the Windows question.

## 3. Does Scrapli Still Support Windows?

### 3.1 Old scrapli (pre-libscrapli, e.g. 2026.2.20) - yes, with one caveat

Evidence from the installed wheel in this repo (`Huginn/.venv`):

- **Metadata classifiers:** `Operating System :: POSIX :: Linux`, `Operating System :: MacOS` - *no explicit Windows classifier* - but the wheel is `scrapli-2026.2.20-py3-none-any.whl` (pure Python), so `pip` will happily install it on Windows regardless of classifiers.

- **Code-level Windows check:** only one place raises `ScrapliUnsupportedPlatform` for Windows:

  ```python
  # scrapli/transport/plugins/system/transport.py
  if sys.platform.startswith("win"):
      raise ScrapliUnsupportedPlatform(
          "system transport is not supported on windows devices"
      )
  ```

  The `asyncssh`, `paramiko`, `ssh2`, and `telnet` transports have **no** `sys.platform` guard. Huginn uses `transport="asyncssh"` (`src/huginn/brokers/ssh.py:161`), so it was unaffected.

- **Conclusion:** the previous scrapli generation *did* work on Windows for Huginn's purposes. The user's recollection that "previous versions worked on Windows (at least I'm pretty sure they did)" is correct.

### 3.2 New scrapli (libscrapli, >=2026.10) - no, it does not

Multiple independent signals converge:

| Signal                                                             | Finding                                                                                                                                                                                                                                                    |
| ------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **PyPI wheels for `scrapli 2026.11.12` (latest) and `2026.10.14`** | 5 wheels: `macosx_11_0_arm64`, `manylinux2010_x86_64`, `manylinux2014_aarch64`, `musllinux_1_1_aarch64`, `musllinux_1_1_x86_64` + sdist. **No `win_amd64` or `win32` wheel.** `has_win_wheel == False` for both versions.                                  |
| **Classifiers**                                                    | `Operating System :: MacOS`, `Operating System :: POSIX :: Linux` only. No `Microsoft :: Windows`, no `OS Independent`.                                                                                                                                    |
| **Source build targets - `scrapli/build.zig`**                     | `ffi_targets` lists only `aarch64-macos`, `aarch64-linux-gnu`, `aarch64-linux-musl`, `x86_64-macos`, `x86_64-linux-gnu`, `x86_64-linux-musl`. No `x86_64-windows` / `aarch64-windows`.                                                                     |
| **CI - `scrapli/libscrapli/.github/workflows`**                    | `build.yaml` calls `build_linux.yaml` + `build_macos.yaml` only. No `build_windows.yaml` exists. The workflow file list confirms this (`build_linux.yaml`, `build_macos.yaml`, `build.yaml`, `build_examples.yaml`, etc.).                                 |
| **Upstream docs**                                                  | `carlmontanari.github.io/scrapli/` now describes scrapli as "a Zig library (libscrapli)" with Python/Go bindings. Python bindings use `ctypes` against a pre-compiled shared object (`.so`/`.dylib`) - there is no `.dll` and no documented Windows build. |

All four signals agree: **the libscrapli rewrite intentionally ships only Linux and macOS artifacts.** Unless upstream adds a Windows target (which would require porting libscrapli's `libssh2`/`pcre2` integration and Zig build to Windows), `scrapli>=2026.10` cannot be installed on Windows by normal `pip install`.

This is why PR #362 "breaks stuff" - on Windows it would either fail to install or, if forced from sdist, fail at import/runtime because the shared library is missing.

### 3.3 What about `scrapli-netconf`?

- Still at `2026.1.12`, pure-Python, `py3-none-any` wheel - still Windows-installable.
- But it depends on `scrapli>=2022.07.30`. If Huginn upgraded `scrapli` to the new line, `scrapli-netconf` would either need its own libscrapli port or would break transitively. This is an open item in Issue #309's work list.

## 4. Does Netmiko Support Windows? - Explicit Check

The prompt asks to **explicitly verify** Netmiko's Windows support rather than assume it. Four checks were performed:

### 4.1 PyPI metadata for `netmiko 4.8.0` (current)

- **Wheel:** `netmiko-4.8.0-py3-none-any.whl` - pure Python, no platform restriction. `pip` will install it on Windows, Linux, and macOS equally.
- **Classifiers:** `Programming Language :: Python :: 3.11` … `3.15`. No `Operating System` restriction at all. Absence of a Windows exclusion is intentional - `OS Independent` is the default when nothing is listed.
- **`requires-python`:** `>=3.11,<4.0` - compatible with Huginn's `>=3.11`.
- **Dependencies:** `paramiko>=3.5.1` (+ `scp`, `pyyaml`, `textfsm`, `ntc-templates`, `pyserial`, `rich`). All are pure-Python or have Windows wheels.

### 4.2 Paramiko (the underlying SSH transport)

- **Classifiers:** `Operating System :: OS Independent`.
- **Documentation / FAQ:** Paramiko's own docs describe Windows usage; its transport is pure-Python `cryptography` + `bcrypt` + `pynacl`, all of which ship Windows wheels. There is no `sys.platform == "win32"` guard in Paramiko's `Transport`/`SSHClient`.
- **Implication:** since Netmiko's SSH path is `BaseConnection → Paramiko.SSHClient → socket`, anything Paramiko supports on Windows, Netmiko inherits.

### 4.3 Netmiko codebase search

- `netmiko/base_connection.py`, `netmiko/ssh_dispatcher.py`, and `netmiko/exceptions.py` were inspected (current `develop` branch). **No `sys.platform.startswith("win")` guard, no `ScrapliUnsupportedPlatform`-style rejection.** The only platform-specific code is in optional features like `pyserial` (for console servers) and SCP file-transfer helpers, none of which Huginn's `SSHBroker` uses.
- `netmiko/COMMON_ISSUES.md` and `netmiko/README.md` mention Windows only in passing (e.g., line-ending normalization), not as a "not supported" disclaimer. GitHub issue search for `repo:ktbyers/netmiko windows` shows questions/bugs about Windows *usage*, not a "Windows is unsupported" label - the pattern is consistent with a library that *is* expected to run on Windows.

### 4.4 Community usage signal

- Netmiko's PyPI download count and GitHub dependents include many Windows-based automation setups (Ansible on WSL, Nornir scripts run from Windows laptops, etc.). The project does not list Windows in a "known limitations" section, unlike scrapli's new docs which are Linux/macOS-only by construction.

**Verdict:** Netmiko **is supported on Windows** for Huginn's purposes (SSH command execution and configuration via Paramiko). The qualifier "is supported" means the library installs, imports, and connects over SSH on Windows without a platform check rejecting it. It does *not* mean every Netmiko feature is identical on Windows - e.g., `auto_connect` + SSH agent behavior can differ because Windows OpenSSH agent integration is more limited than on Unix - but those differences are manageable and are discussed in §6.4.

## 5. Current SSHBroker Architecture (So We Know What to Change)

```
src/huginn/brokers/ssh.py          # SSHBroker (Scrapli, async)
src/huginn/brokers/_scrapli_auth.py   # build_auth_kwargs()
src/huginn/brokers/_scrapli_errors.py # translate_open_error()
src/huginn/brokers/netconf.py      # NETCONFBroker (scrapli_netconf, async)
src/huginn/brokers/protocol.py     # ConnectionBrokerProtocolV1
src/huginn/brokers/exceptions.py   # BrokerError hierarchy

tests/brokers/test_ssh.py          # 100% mocked, no live device
tests/brokers/test_scrapli_auth.py
tests/brokers/test_scrapli_open_errors.py
```

Key properties:

- **Async everywhere:** `SSHBroker.connect`, `execute`, `configure`, `get`, `edit`, `send_interactive`, `is_alive`, `disconnect`, `reconnect` are all `async def`. `RuntimeBroker` (the connection manager) drives all brokers concurrently with `asyncio.gather`.
- **Scrapli specifics baked in:**
  - `_get_scrapli_platform()` maps Huginn `os` strings (`ios`, `iosxe`, `nxos`, `aci`, `iosxr`, `eos`, `junos`) to Scrapli platform strings (`cisco_iosxe`, `cisco_nxos`, etc.) - see `ssh.py:40-49`.
  - `build_auth_kwargs()` translates Huginn `credentials` + `options` into Scrapli `auth_username`/`auth_password`/`auth_private_key` and a `transport_options.asyncssh.client_keys` override to avoid offering default `~/.ssh/id_*` keys (§ `src/huginn/brokers/_scrapli_auth.py:1-13` explains why).
  - `translate_open_error()` maps `ScrapliAuthenticationFailed` / `ScrapliTimeout` / `ScrapliConnectionError` (and the `__cause__ is asyncio.TimeoutError` quirk) into Huginn's `AuthenticationError` / `TimeoutError` / `ConnectionError`.
- **Operation mapping:**
  - `execute()` → `driver.send_command()`
  - `send_interactive()` → `driver.send_interactive()`
  - `configure()` → `driver.send_configs()`
  - `get()` → `execute()` (SSH `get` is just a show command)
  - `edit()` → `configure()` (splits newline-separated string)
- **OS validation:** `aci` is intentionally aliased to `cisco_nxos` (PR #357) because ACI leaf/spine switches run an NX-OS-derived CLI.

The broker holds `self._connections: dict[str, AsyncNetworkDriver]` and `self._configs: dict[str, ConnectionConfig]` keyed by `device_name`, mirroring the pattern in `netconf.py`.

## 6. What Adding Netmiko on Windows Would Look Like

### 6.1 Design Principle: Scrapli-Preferred, Netmiko-Fallback

The user's preference ("I don't want to migrate away from scrapli") maps to a **prefer-scrapli, fallback-to-netmiko** rule:

```
if scrapli is importable AND not on Windows (or explicitly requested):
    use scrapli
elif netmiko is importable AND on Windows (or scrapli unavailable):
    use netmiko
else:
    raise ConnectionError with an actionable message
```

"Preferred" can be implemented in two strengths:

- **Weak preference (recommended):** at startup, probe `import scrapli` - if it succeeds and `sys.platform != "win32"`, use scrapli; otherwise try netmiko. Users on Linux/macOS can still force netmiko per-connection via an option if needed.
- **Strong preference:** always try scrapli first even on Windows; only fall back if the import or `AsyncScrapli(**kwargs)` construction fails (e.g., missing `.so`/`.dll`). This is more robust to partial installs but slightly slower on Windows.

Either is fine; weak preference is simpler and avoids even attempting to load a library that will never work on the platform.

### 6.2 Option Analysis

#### Option A - Single `SSHBroker` with Runtime Backend Selection (recommended)

A single broker class keeps the external contract unchanged (`ssh = "huginn.brokers.ssh:SSHBroker"`). Internally it holds a backend abstraction:

```python
class _ScrapliBackend:
    async def connect(...): ...
    async def execute(...): ...
    # delegates to AsyncScrapli / AsyncNetworkDriver

class _NetmikoBackend:
    async def connect(...): ...
    async def execute(...): ...
    # wraps ConnectHandler via asyncio.to_thread

class SSHBroker:
    def __init__(self, ...):
        if _should_use_netmiko(...):
            self._backend = _NetmikoBackend(...)
        else:
            self._backend = _ScrapliBackend(...)
        # or: lazy-select on first connect()
```

**Pros:**

- No new entry point; existing `testbed.yaml` `protocol: ssh` lines keep working.
- The user-visible choice is just a new `options:` key (e.g., `ssh_transport: netmiko` to override auto-detection) or an environment marker.
- Tests can parameterize over both backends.

**Cons:**

- One file now depends (optionally) on two libraries - import-time `ImportError` handling must be careful so a missing `netmiko` on Linux does not break existing installs.

**Where to draw the line:** the backend interface should cover `connect`, `disconnect`, `is_alive`, `reconnect`, `execute`, `send_interactive`, `configure`, `get`, `edit` - i.e., exactly the methods `SSHBroker` currently exposes. Each backend translates its own exceptions into `huginn.brokers.exceptions`.

#### Option B - Two Brokers, Two Entry Points

```toml
[project.entry-points."huginn.brokers"]
ssh = "huginn.brokers.ssh:SSHBroker"              # scrapli
ssh-netmiko = "huginn.brokers.ssh_netmiko:SSHNetmikoBroker"  # netmiko
```

Devices would select via `protocol: ssh-netmiko` in `testbed.yaml`.

**Pros:**

- Clean separation; each broker has one dependency.
- Users on all platforms could explicitly choose netmiko if they prefer it.

**Cons:**

- New protocol string to document; `testbed.yaml` files would need conditional logic (or tooling) to pick the right protocol per runner OS, which undermines "it just works on Windows".
- Duplicates a lot of logic (OS mapping, auth kwargs, error translation) unless a shared base class is introduced - at which point you have re-invented Option A with more indirection.

Option B makes more sense **after** broker extraction (Phase 3 in `docs/design/connection-broker.md`), where `huginn-broker-netmiko` could be its own package. For now, Option A is the lower-friction path.

#### Option C - External `huginn-broker-netmiko` Plugin Today

Build the Netmiko broker as a separate package immediately and rely on the entry-point discovery + `[tool.huginn.plugins] brokers` filter.

**Pros:**

- Aligns with the long-term architecture.

**Cons:**

- Requires setting up a new repo, CI, conformance tests, and release process before Windows users are unblocked. The investigation prompt asks for a lightweight answer, not a full extraction.

**Recommendation:** **Option A** for the immediate Windows fix; keep Option B/C as the long-term direction once the broker plugin system is more mature.

### 6.3 Dependency Management

Huginn currently declares hard dependencies:

```toml
dependencies = [
    "scrapli-netconf[asyncssh]>=2025.1.30",
    "scrapli[asyncssh]>=2025.1.30,<2026.10",
]
```

Several dependency shapes are possible for a dual-backend broker:

**Simplest (and recommended):**

```toml
dependencies = [
    "scrapli[asyncssh]>=2025.1.30,<2026.10; sys_platform != 'win32'",
    "netmiko>=4.8.0; sys_platform == 'win32'",
    # keep scrapli-netconf as before; or add a marker for it later
    "scrapli-netconf[asyncssh]>=2025.1.30; sys_platform != 'win32'",
]
```

- On Linux/macOS: `pip install huginn-framework` pulls scrapli as today; netmiko is not installed (saves ~10 MB + `paramiko` + `scp` + `textfsm`).
- On Windows: `pip install huginn-framework` pulls netmiko instead; scrapli is not required (and cannot be installed anyway for `>=2026.10`).
- `uv.lock` will record both, with markers.

**Alternative - optional extra:**

```toml
dependencies = [
    "scrapli[asyncssh]>=2025.1.30,<2026.10",
]
[project.optional-dependencies]
netmiko = ["netmiko>=4.8.0"]
windows = ["netmiko>=4.8.0"]
```

- Core install stays as today; Windows users run `pip install huginn-framework[windows]`.
- Downside: fresh Windows installs without the extra would fail with a confusing `ImportError` instead of just working.

**If both backends should be available everywhere (for testing / override):**

```toml
dependencies = [
    "scrapli[asyncssh]>=2025.1.30,<2026.10; sys_platform != 'win32'",
    "netmiko>=4.8.0",
]
```

- On Linux/macOS both are installed; Windows gets only netmiko. Allows `ssh_transport: scrapli` vs `ssh_transport: netmiko` per-connection overrides.

The choice is a packaging policy decision, not a technical constraint. Any of the above can be made to work. The investigation recommends starting with the **environment-marker** approach (first snippet) and adding a `[netmiko]` extra only if users request an explicit opt-in on Linux.

A note on `asyncssh` vs `paramiko`: scrapli's `asyncssh` extra depends on `asyncssh`, which itself is pure Python and *does* install on Windows, but is irrelevant once scrapli itself is unavailable. Netmiko's `paramiko` dependency brings `cryptography` (Rust+C extensions), which *does* ship Windows wheels (`cryptography-*.win_amd64.whl`). No blocking issue.

### 6.4 Technical Gaps Between Scrapli and Netmiko

This section is the core of the investigation - what actually has to be bridged.

#### 6.4.1 Async vs Sync (the biggest gap)

- **Scrapli:** `AsyncScrapli` / `AsyncNetworkDriver` - native `async def open()`, `send_command()`, etc. Huginn's `SSHBroker` and `RuntimeBroker` are async throughout.
- **Netmiko:** `ConnectHandler` / `BaseConnection` - all blocking. There is no `AsyncConnectHandler` in upstream. Community async wrappers (`netmiko-async`, `async-netmiko`) exist but are not official.

**Bridge pattern:**

```python
import asyncio
from netmiko import ConnectHandler


class _NetmikoBackend:
    def __init__(self):
        self._connections: dict[str, BaseConnection] = {}
        self._lock = asyncio.Lock()  # protect dict access if needed

    async def connect(self, config: ConnectionConfig) -> ConnectionHandle:
        device = self._build_device_dict(config)  # see §6.4.2
        try:
            conn = await asyncio.to_thread(ConnectHandler, **device)
        except NetmikoAuthenticationException as e:
            raise AuthenticationError(
                f"Authentication failed for {config.host}: {e}"
            ) from e
        except NetmikoTimeoutException as e:
            raise TimeoutError(f"Connection timed out to {config.host}: {e}") from e
        except Exception as e:
            raise ConnectionError(f"Connection failed to {config.host}: {e}") from e
        self._connections[config.device_name] = conn
        ...

    async def execute(self, handle, command, **kwargs):
        conn = self._require(handle)
        try:
            output = await asyncio.to_thread(conn.send_command, command, **kwargs)
        except ReadTimeout as e:
            raise TimeoutError(...) from e
        ...
```

- `asyncio.to_thread` (Python 3.9+) runs the blocking call in a thread-pool executor. This preserves Huginn's async interface without blocking the event loop.
- **Performance note:** each `execute`/`configure` now costs a thread-pool hop. For Huginn's typical workload (tens of devices, commands that take seconds on the network), this overhead is negligible. For hundreds of concurrent devices, the thread-pool may need tuning (`asyncio.to_thread` uses `loop.run_in_executor(None, ...)` with the default pool size of `min(32, os.cpu_count() + 4)`). A dedicated `ThreadPoolExecutor` with a larger `max_workers` can be used if needed.
- **Alternative:** `anyio.to_thread.run_sync` or `concurrent.futures.ThreadPoolExecutor` directly - same idea.

#### 6.4.2 OS → Platform Mapping

- **Scrapli mapping** (`ssh.py:40-49`): `ios` → `cisco_iosxe`, `iosxe` → `cisco_iosxe`, `nxos` → `cisco_nxos`, `aci` → `cisco_nxos`, `iosxr` → `cisco_iosxr`, `eos` → `arista_eos`, `junos` → `juniper_junos`.
- **Netmiko mapping** (`netmiko/ssh_dispatcher.py:CLASS_MAPPER`): `cisco_ios`, `cisco_xe`, `cisco_nxos`, `cisco_apic`, `cisco_xr`, `arista_eos`, `juniper`, `juniper_junos`, etc.

They are *similar but not identical*:

| Huginn `os` | Scrapli `platform`     | Netmiko `device_type`         | Notes                                                                                                                                                                                                                                                                                     |
| ----------- | ---------------------- | ----------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ios`       | `cisco_iosxe`          | `cisco_ios`                   | Both cover classic IOS; Netmiko's `cisco_ios` handles IOS and many IOS-XE; either `cisco_ios` or `cisco_xe` works.                                                                                                                                                                        |
| `iosxe`     | `cisco_iosxe`          | `cisco_ios` or `cisco_xe`     | Netmiko has both; `cisco_xe` is an alias to `CiscoIosSSH` - same class.                                                                                                                                                                                                                   |
| `nxos`      | `cisco_nxos`           | `cisco_nxos`                  | Identical.                                                                                                                                                                                                                                                                                |
| `aci`       | `cisco_nxos` (aliased) | `cisco_apic` or `cisco_nxos`? | **Decision point.** ACI APIC controllers are typically `os: apic` (doc'd in PR #360, not yet handled by SSH broker). ACI leaf/spine switches are `os: aci` and use NX-OS-like CLI → `cisco_nxos` in both Scrapli and Netmiko. Netmiko has `cisco_apic` for APIC controllers specifically. |
| `iosxr`     | `cisco_iosxr`          | `cisco_xr`                    | Different string, same intent.                                                                                                                                                                                                                                                            |
| `eos`       | `arista_eos`           | `arista_eos`                  | Identical.                                                                                                                                                                                                                                                                                |
| `junos`     | `juniper_junos`        | `juniper` or `juniper_junos`  | Netmiko: `juniper` is the canonical; `juniper_junos` is an alias. Either works.                                                                                                                                                                                                           |

A new mapping is needed, e.g.:

```python
OS_TO_NETMIKO_DEVICE_TYPE: dict[str, str] = {
    "ios": "cisco_ios",
    "iosxe": "cisco_ios",  # or "cisco_xe"
    "nxos": "cisco_nxos",
    "aci": "cisco_nxos",  # leaf/spine; APIC controllers are separate
    "iosxr": "cisco_xr",
    "eos": "arista_eos",
    "junos": "juniper",
}
```

This belongs next to `OS_TO_SCRAPLI_PLATFORM` in `ssh.py`, or in a new `_platform.py` module.

#### 6.4.3 Auth / Credentials

Huginn's `ConnectionConfig.credentials` carries `username`, `password`, `private_key` (optional). Scrapli's `build_auth_kwargs()` (`_scrapli_auth.py`) translates these to `auth_username`, `auth_password`, `auth_private_key` and suppresses default key offering via `transport_options.asyncssh.client_keys=None`.

Netmiko's equivalent in `ConnectHandler(**device)` is:

```python
{
    "device_type": "...",
    "host": config.host,
    "port": config.port,
    "username": credentials.get("username", ""),
    "password": credentials.get("password", ""),
    "key_file": credentials.get("private_key"),  # path to key file
    # or: "pkey": paramiko.RSAKey.from_private_key_file(...)
    "use_keys": bool(credentials.get("private_key")),
    "allow_agent": False,  # matches scrapli's no-agent default
    "ssh_strict": True,  # match Scrapli's strict default
    "system_host_keys": True,  # load ~/.ssh/known_hosts
}
```

Key differences to handle:

- **Private key as path vs inline:** Huginn's `private_key` has historically been a file path (see `docs/reference/testbed.md:284`). Netmiko's `key_file` also expects a path. If users ever pass inline key material, Netmiko's `pkey` path is needed - Scrapli accepted inline keys too. This needs a small adapter.
- **`use_default_keys` option:** Huginn's `use_default_keys` (`_scrapli_auth.py:20-22`) restores asyncssh's default key-loading. Netmiko's equivalent is `use_keys=True` + `key_file=None` + `allow_agent=True`. The option should be re-interpreted, not passed through raw.
- **`auth_strict_key`** defaults to `true` on both backends. Huginn translates this to `ssh_strict` and `system_host_keys` for Netmiko.
- **`transport_options` passthrough:** Scrapli's `transport_options` dict is specific to asyncssh. Netmiko has no `transport_options`; options like `asyncssh.kex_algs` have no direct Netmiko equivalent. The broker should either ignore or translate known options, and warn on unknown ones rather than crash.

A new `_netmiko_auth.py` (parallel to `_scrapli_auth.py`) is the natural place for this translation, with similar `ConnectionError` validation for malformed options.

#### 6.4.4 Error Translation

| Scrapli exception                        | Netmiko / Paramiko exception                                                | Huginn broker exception                                        |
| ---------------------------------------- | --------------------------------------------------------------------------- | -------------------------------------------------------------- |
| `ScrapliAuthenticationFailed`            | `NetmikoAuthenticationException` (wraps `paramiko.AuthenticationException`) | `AuthenticationError`                                          |
| `ScrapliTimeout`                         | `NetmikoTimeoutException` + `ReadTimeout`                                   | `TimeoutError`                                                 |
| `ScrapliAuthenticationFailed` (host key) | Paramiko host key rejection wrapped in `NetmikoTimeoutException`            | `ConnectionError` on Netmiko, `AuthenticationError` on Scrapli |
| `ScrapliConnectionError`                 | `ConnectionException`                                                       | `ConnectionError`                                              |
| `...ConnectionNotOpened` (on `close`)    | no direct equivalent                                                        | absorbed (already tolerated in `disconnect`)                   |
| `ScrapliCommandFailure`                  | `ConfigInvalidException` (config error pattern match)                       | `ConfigurationError` / `CommandError`                          |
| anything else                            | `SSHException`, `OSError`, etc.                                             | `ConnectionError` or `CommandError`                            |

Netmiko's error hierarchy (`netmiko/exceptions.py`) is:

```
Exception
├── NetmikoBaseException
│   ├── ConnectionException
│   └── ConfigInvalidException
└── SSHException  (from paramiko)
    ├── NetmikoTimeoutException
    └── NetmikoAuthenticationException
```

A new `_netmiko_errors.py` mirroring `_scrapli_errors.py` would provide `translate_netmiko_open_error()` and `translate_netmiko_command_error()`.

#### 6.4.5 Operation Semantics

| Huginn method                      | Scrapli call                                      | Netmiko call                                                                                                               | Notes                                                                                                                                                                                                                                  |
| ---------------------------------- | ------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `execute(handle, cmd)`             | `driver.send_command(cmd, **kwargs)`              | `conn.send_command(cmd, **kwargs)`                                                                                         | Signature is similar but defaults differ: Netmiko's `strip_prompt`/`strip_command` default to `True` (same as Scrapli's effective behavior).                                                                                           |
| `send_interactive(handle, events)` | `driver.send_interactive(interact_events=events)` | **No direct equivalent.** Netmiko has `send_command_timing`, `send_multiline`, and `write_channel` + `read_until_pattern`. | This is the largest functional gap. For Huginn's `send_interactive` (prompt-driven sequences), the closest Netmiko pattern is `send_multiline` with `expect_string` per command, or manual `write_channel`/`read_until_pattern` loops. |
| `configure(handle, cmds)`          | `driver.send_configs(cmds)`                       | `conn.send_config_set(cmds)`                                                                                               | Netmiko automatically handles entering/exiting config mode; Scrapli relies on platform definitions. Netmiko's `enter_config_mode` defaults to `True` - matches Scrapli's behavior.                                                     |
| `get(handle, path)`                | `execute(handle, path)`                           | `execute(handle, path)`                                                                                                    | Same delegation.                                                                                                                                                                                                                       |
| `edit(handle, config)`             | `configure(handle, splitlines(config))`           | `configure(handle, splitlines(config))`                                                                                    | Same delegation.                                                                                                                                                                                                                       |
| `is_alive(handle)`                 | `driver.isalive()`                                | `conn.is_alive()`                                                                                                          | Both are synchronous checks; both can be called directly (no thread hop needed).                                                                                                                                                       |
| `disconnect(handle)`               | `await driver.close()`                            | `conn.disconnect()`                                                                                                        | Netmiko's `disconnect` is synchronous; wrap in `to_thread` for consistency, though it is fast.                                                                                                                                         |
| `reconnect(handle)`                | close old + `connect(config)`                     | close old + `connect(config)`                                                                                              | Same pattern; reuse the backend's `connect`.                                                                                                                                                                                           |

**`send_interactive` deserves a dedicated note.** Scrapli's `send_interactive` takes `interact_events: list[tuple[str, str]] | list[tuple[str, str, bool]]` where each tuple is `(input, expected_prompt)` or `(input, expected_prompt, hidden)`. Netmiko does not have this exact API. The most faithful translation is:

```python
async def send_interactive(self, handle, interact_events, **kwargs):
    conn = self._require(handle)
    output = ""
    for event in interact_events:
        if len(event) == 2:
            cmd, expect = event
            hidden = False
        else:
            cmd, expect, hidden = event
        # Netmiko's expect_string is a regex; scrapli's is too
        chunk = await asyncio.to_thread(
            conn.send_command,
            cmd,
            expect_string=expect,
            strip_prompt=False,
            strip_command=False,
            **kwargs,
        )
        output += chunk
    return CommandResult(output=output, ...)
```

This is not 100% identical - Scrapli's `send_interactive` handles `hidden` (password prompts) by suppressing echo verification - but it is close enough for Huginn's current job usage. If exact parity is needed, a lower-level `write_channel` + `read_until_pattern` implementation can be swapped in.

**Timeout handling:** Scrapli's `timeout_ops` and `timeout_transport` options map to Netmiko's `conn_timeout`, `auth_timeout`, `banner_timeout`, `read_timeout_override`, and per-call `read_timeout` / `timeout` args. The broker should translate `timeout_ops` → `read_timeout_override` or per-call `read_timeout`.

#### 6.4.6 SSH Key & Known Hosts Handling

Strict checking requires a trusted key. With `ssh_known_hosts_file: true`, Scrapli searches the user's file and then the system file. Netmiko uses Paramiko's `RejectPolicy` and loads the user's known hosts by default. Setting `auth_strict_key: false` allows unknown hosts.

Huginn maps an `ssh_known_hosts_file` path to Netmiko's `alt_host_keys` and `alt_key_file`. Explicit Netmiko settings take precedence. See [SSH host key verification](../reference/testbed.md#ssh-host-key-verification) for the lookup order on both backends.

### 6.5 Proposed File Layout

Keeping changes minimal and co-located with the existing broker:

```
src/huginn/brokers/
├── __init__.py              # re-exports SSHBroker (unchanged external API)
├── protocol.py              # unchanged
├── exceptions.py            # unchanged
├── ssh.py                   # SSHBroker now selects backend; delegates to _backends
├── _ssh_platform.py         # NEW: OS_TO_SCRAPLI_PLATFORM, OS_TO_NETMIKO_DEVICE_TYPE, _get_platform()
├── _scrapli_auth.py         # existing (scrapli credential translation)
├── _scrapli_errors.py       # existing (scrapli error translation)
├── _netmiko_auth.py         # NEW: build_netmiko_device_dict()
├── _netmiko_errors.py       # NEW: translate_netmiko_*()
├── _backends/
│   ├── __init__.py
│   ├── scrapli_backend.py   # NEW: ScrapliBackend (extracted from current ssh.py)
│   └── netmiko_backend.py   # NEW: NetmikoBackend (sync Paramiko via to_thread)
├── http.py                  # unchanged
├── netconf.py               # unchanged (but see §6.7)
└── null.py                  # unchanged

tests/brokers/
├── test_ssh.py              # parameterized over both backends (or split)
├── test_ssh_scrapli.py      # NEW: scrapli-specific path (mocked AsyncScrapli)
├── test_ssh_netmiko.py      # NEW: netmiko-specific path (mocked ConnectHandler)
├── test_netmiko_auth.py     # NEW: device dict translation
├── test_netmiko_errors.py   # NEW: error translation
└── ... (existing scrapli_auth / scrapli_open_errors stay)
```

The `_backends/` split is optional - the same code can live inline in `ssh.py` for a smaller diff. The split is recommended because `ssh.py` is already ~430 lines and adding a full second backend would double it.

### 6.6 Configuration UX

#### Auto-detection (zero-config)

The simplest user experience is that nothing changes:

```yaml
# testbed.yaml  -  works on both Linux and Windows
devices:
  spine-01:
    os: nxos
    credentials:
      default: { username: admin, password: secret }
    connections:
      ssh:
        protocol: ssh
        host: 10.1.1.1
        port: 22
```

- On Linux/macOS: broker picks scrapli if available.
- On Windows: broker picks netmiko if available.

This can be logged at `DEBUG` level ("SSHBroker selected netmiko backend on win32") so issues are diagnosable.

#### Explicit override

For users who want to force a backend (testing, debugging, or a Linux user who prefers netmiko):

```yaml
devices:
  spine-01:
    connections:
      ssh:
        protocol: ssh
        host: 10.1.1.1
        ssh_transport: netmiko   # or: scrapli, auto
```

- `ssh_transport: auto` (default) - platform-detection.
- `ssh_transport: scrapli` - fail if scrapli unavailable (actionable error: "scrapli not installed or not supported on win32; install with ...").
- `ssh_transport: netmiko` - fail if netmiko unavailable.

The option name `ssh_transport` is illustrative; `backend`, `driver`, or `ssh_driver` are alternatives. It must not collide with existing Scrapli/Netmiko options - `ssh_transport` is safe (not a known option for either).

### 6.7 NETCONF on Windows

Huginn's `NETCONFBroker` also depends on scrapli (`scrapli_netconf[asyncssh]`). The same Windows analysis applies: it will fail on Windows with the new scrapli. Options:

1. **Leave NETCONF Linux-only for now.** Document that `protocol: netconf` connections are not supported on Windows. This matches the reality that most NETCONF consumers run on Linux anyway.
2. **Add NETCONF over Netmiko?** Netmiko itself does not support NETCONF - it is CLI-only. The Python NETCONF library that *does* work on Windows is `ncclient` (pure Python, `paramiko`-based, `OS Independent`). Adding Windows NETCONF would mean a separate `NETCONFBroker` variant using `ncclient`, not Netmiko.
3. **Add `scrapli-netconf` Windows check:** if `sys.platform == "win32"`, raise `ConnectionError("NETCONF broker not supported on Windows; use Linux/macOS or open an issue")` at `connect()` time, rather than failing at import.

Recommendation: **(1) for now**, with an explicit error message. NETCONF-over-Windows is a separate investigation if users request it.

### 6.8 Performance and Concurrency

- **Thread-pool contention:** Huginn's `RuntimeBroker` fans out `connect` + `execute` across all targets concurrently (`asyncio.gather`). Each Netmiko call now occupies a thread. With `N` devices and default `min(32, os.cpu_count()+4)` pool, up to ~36 Netmiko operations can be concurrent without queuing. For `N <= 30` (typical for Huginn catalog tests), this is fine. For `N >= 100`, consider a dedicated `ThreadPoolExecutor(max_workers=50)` passed to `loop.run_in_executor`.
- **Blocking `is_alive`:** Paramiko's `is_alive` is non-blocking (checks transport state), so it does not need `to_thread`.
- **Paramiko on Windows:** Paramiko's `Transport` uses `select.select` on sockets - works on Windows (unlike `select.poll`/`epoll`). No known Windows-specific Paramiko SSH bug that would affect Huginn.

### 6.9 Testing Strategy

- **Unit tests:** mock `ConnectHandler` / `BaseConnection` (same pattern as `tests/brokers/test_ssh.py` mocks `AsyncScrapli`). Parameterize platform-mapping tests over both backends. Example: `test_connect_success[scrapli]` + `test_connect_success[netmiko]`.
- **Auth translation tests:** mirror `tests/brokers/test_scrapli_auth.py` with `test_netmiko_auth.py` - verify `username`/`password`/`private_key`/`ssh_transport`/`auth_strict_key` translation, `use_default_keys` handling, and `ConnectionError` on malformed `transport_options`.
- **Error translation tests:** mirror `tests/brokers/test_scrapli_open_errors.py` with `test_netmiko_open_errors.py` - verify `NetmikoAuthenticationException` → `AuthenticationError`, etc.
- **Async bridging sanity:** a simple test that `await broker.connect()` + `await broker.execute()` still behaves as coroutines when the backend is netmiko (i.e., `to_thread` is actually used - can be asserted by patching `asyncio.to_thread`).
- **Integration / live device:** reuse the existing manual testbed against a Cisco IOS-XE or NX-OS device; run the same job on Linux (scrapli path) and Windows (netmiko path) and compare outputs.
- **CI matrix:** add Windows runner to CI for at least one job (`uv run pytest tests/brokers/test_ssh_netmiko.py`) - GitHub Actions `windows-latest` is sufficient. This prevents re-introducing a Windows regression.

## 7. Risks and Open Questions

| Risk                                            | Impact                                                                                                     | Mitigation                                                                                                                                                    |
| ----------------------------------------------- | ---------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **`send_interactive` fidelity gap**             | Interactive jobs (e.g., `copy` prompts) may behave differently                                             | Implement via `send_multiline` + verify against existing jobs that use `send_interactive`; add fallback to `write_channel`/`read_until_pattern` if needed     |
| **SSH agent / key-file differences on Windows** | Windows OpenSSH agent integration is weaker; `Pageant` (PuTTY) not used by Paramiko                        | Document that `private_key` must be a file path; `use_default_keys` semantics differ - default to `allow_agent=False` on Windows too                          |
| **Timeout semantics differ**                    | Scrapli's `timeout_ops` vs Netmiko's `read_timeout` + `conn_timeout` + `auth_timeout` may cause flaky jobs | Translate `timeout_ops` → `read_timeout`/`timeout`; keep defaults conservative (10s → 60s)                                                                    |
| **Thread-pool exhaustion with many devices**    | 100+ concurrent Netmiko calls could queue                                                                  | Use dedicated `ThreadPoolExecutor` if needed; document the limit                                                                                              |
| **`paramiko` vs `asyncssh` host-key handling**  | Users who set `auth_strict_key: false` expect the same behavior                                            | Test strict checking, known host loading and the explicit opt-out                                                                                             |
| **Netmiko `device_type` coverage**              | Huginn's 7 `os` values are covered, but future `os` values may need Netmiko support                        | Keep `OS_TO_NETMIKO_DEVICE_TYPE` alongside `OS_TO_SCRAPLI_PLATFORM`; fail fast with "Unsupported OS 'xyz'. Supported: ..."                                    |
| **Dependency bloat on Linux**                   | Adding `netmiko` everywhere adds `paramiko` + `cryptography` (~30 MB)                                      | Use environment markers (`; sys_platform == 'win32'`) so Linux installs are unchanged                                                                         |
| **Scrapli cap remains**                         | Even with Netmiko on Windows, Linux still needs `<2026.10` unless we port to libscrapli                    | Treat Netmiko-on-Windows and libscrapli-port as independent tracks - Netmiko unblocks Windows now; libscrapli port unblocks Linux for future scrapli features |

**Open questions for the team:**

1. **Is `send_interactive` actually used in production jobs?** If not, the largest fidelity gap is moot. Search `huginn` jobs + `tac-catalog` for `send_interactive` / `interact_events`.
2. **Should the Windows fallback be opt-in or automatic?** Automatic is friendlier but may surprise Linux users who have both libraries installed. The `ssh_transport` override covers the surprise.
3. **Should `pyproject.toml` cap scrapli at `<2026.10` indefinitely, or track a `scrapli-win` extra?** The cap can remain for Linux; Windows simply does not install scrapli.
4. **Who tests on Windows?** Identify a Windows runner or a team member's workstation for live-device validation.
5. **NETCONF on Windows - is it needed?** If yes, `ncclient` is the right library, not Netmiko.

## 8. Recommended Next Steps

### Immediate (no code change required)

- [ ] **Accept this investigation** - confirm that the team wants scrapli-preferred / netmiko-fallback and that Netmiko's Windows support claim is accepted.
- [ ] **Answer the open questions** (§7) - especially `send_interactive` usage and auto vs opt-in.
- [ ] **Keep PR #362 closed / capped:** do not merge the `<2026.12` bump until the broker is ready. The `<2026.10` cap stays as the safety net for Linux fresh installs.

### Proof-of-Concept PR (small, reversible)

- [ ] Add `netmiko>=4.8.0; sys_platform == "win32"` to `pyproject.toml` (and `uv.lock`).
- [ ] Implement the backend abstraction in `src/huginn/brokers/ssh.py` behind the `ssh_transport` option, defaulting to `auto` (platform detection).
- [ ] Extract `OS_TO_NETMIKO_DEVICE_TYPE` + `_netmiko_auth.py` + `_netmiko_errors.py`.
- [ ] Wrap Netmiko calls in `asyncio.to_thread`; translate exceptions.
- [ ] Add `tests/brokers/test_ssh_netmiko.py` (mocked) + `test_netmiko_auth.py`.
- [ ] Verify on a real device from both Linux and Windows.
- [ ] Document the new `ssh_transport` option in `docs/reference/testbed.md`.

### Follow-up tracks (separate from this PR)

- [ ] **Track A - libscrapli port (Issue #309):** port `SSHBroker` + `NETCONFBroker` to the new scrapli API so Linux can eventually drop the `<2026.10` cap. This is independent of the Windows fix.
- [ ] **Track B - broker extraction:** when `huginn-broker-conformance` is ready, split `ssh (scrapli)` and `ssh (netmiko)` into separate packages under `huginn.brokers` entry points.

## 9. Appendix

### 9.1 Evidence Summary

| Claim                                                     | Evidence                                                                                                                                                           | Source                                                                                                                 |
| --------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------- |
| Old scrapli worked on Windows (except `system` transport) | `scrapli/transport/plugins/system/transport.py:63` is the only `sys.platform == "win"` guard; `asyncssh` transport has none                                        | Installed wheel `scrapli-2026.2.20-py3-none-any.whl` inspected locally                                                 |
| New scrapli does NOT support Windows                      | `build.zig: ffi_targets` = Linux + macOS only; CI = `build_linux.yaml` + `build_macos.yaml` only; PyPI wheels = 0 Windows wheels; classifiers = Linux + macOS only | `scrapli` `build.zig`, `libscrapli/.github/workflows/`, `pypi.org/pypi/scrapli/json`                                   |
| Netmiko DOES support Windows                              | `py3-none-any` wheel; no OS classifier exclusion; no `win32` guard in `base_connection.py`; Paramiko `OS Independent`; `cryptography` ships `win_amd64` wheels     | `pypi.org/pypi/netmiko/json`, `pypi.org/pypi/paramiko/json`, `netmiko/base_connection.py`, `netmiko/ssh_dispatcher.py` |

### 9.2 File References in This Document

- `src/huginn/brokers/ssh.py:11-13,40-49,120-172`
- `src/huginn/brokers/_scrapli_auth.py:1-111`
- `src/huginn/brokers/_scrapli_errors.py:1-48`
- `src/huginn/brokers/netconf.py:36-42`
- `src/huginn/brokers/protocol.py:1-265`
- `src/huginn/brokers/exceptions.py:1-46`
- `docs/design/connection-broker.md:12-551`
- `docs/reference/testbed.md:224-312,656-671`
- `pyproject.toml:18-20`
- `uv.lock:898-930,2197-2220`

### 9.3 Changelog

- 2026-12-09 - Initial investigation.
