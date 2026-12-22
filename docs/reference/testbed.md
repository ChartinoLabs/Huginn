# Testbed Specification

This document defines the YAML schema for Huginn testbed files. A testbed describes the infrastructure inventory - devices, their connection parameters, groupings, and metadata.

## Overview

The testbed file serves as the single source of truth for target infrastructure. It defines:

- **Devices**: Individual targets (network devices, servers, appliances)
- **Connections**: How to connect to each device (SSH, REST API, etc.)
- **Groups**: Logical groupings for targeting tests
- **Metadata**: Arbitrary key-value data for test logic

## Schema

### Top-Level Structure

```yaml
# testbed.yaml
---
name: <testbed-name>          # Optional: human-readable name
credentials:                   # Optional: shared credential definitions
  <credential-name>:
    username: <username>
    password: <password>
    # Additional auth fields as needed

devices:
  <device-name>:                # Device key serves as the identifier
    os: <operating-system>
    groups: [<group>, ...]      # Optional
    metadata: {}                # Optional
    connections:
      <connection-name>:
        # Connection-specific parameters
```

### Credentials

Credentials support a hierarchical resolution model, allowing global defaults with device-specific overrides.

#### Global Credentials

Define shared credentials at the top level:

```yaml
credentials:
  default:                           # Special: used when no credential specified
    username: admin
    password: ${DEFAULT_PASSWORD}

  tacacs:                            # Named credential
    username: tacacs_user
    password: ${TACACS_PASSWORD}

  api-readonly:
    username: api_reader
    token: ${API_TOKEN}
```

The `default` credential is special - it's used automatically when a connection doesn't specify a credential reference.

#### Device-Specific Credentials

Devices can define their own credentials that override or extend global credentials:

```yaml
devices:
  spine-01:
    os: nxos
    credentials:                     # Device-specific credentials
      ssh:
        username: spine_admin
        password: ${SPINE_PASSWORD}
      api:
        username: spine_api
        token: ${SPINE_API_TOKEN}
    connections:
      ssh:
        protocol: ssh
        host: 10.1.1.1
        credential: ssh              # → device.credentials.ssh
      rest:
        protocol: rest
        host: 10.1.1.1
        port: 443
        credential: api              # → device.credentials.api
```

#### Credential Resolution

When a connection specifies `credential: <name>`, resolution follows this order:

1. **Device credentials**: Look for `device.credentials.<name>`
2. **Global credentials**: If not found, look for `credentials.<name>`

When a connection has no `credential` specified:

3. **Global default**: Use `credentials.default`

```yaml
credentials:
  default:
    username: admin
    password: ${DEFAULT_PASS}
  tacacs:
    username: tacacs_user
    password: ${TACACS_PASS}

devices:
  # Device with custom credentials
  spine-01:
    os: nxos
    credentials:
      tacacs:                        # Shadows global "tacacs"
        username: spine_tacacs
        password: ${SPINE_TACACS}
    connections:
      ssh:
        protocol: ssh
        host: 10.1.1.1
        credential: tacacs           # → device.credentials.tacacs (spine_tacacs)

  # Device using global credentials
  leaf-01:
    os: nxos
    connections:
      ssh:
        protocol: ssh
        host: 10.1.1.2
        credential: tacacs           # → credentials.tacacs (tacacs_user)

  # Device using default credentials
  leaf-02:
    os: nxos
    connections:
      ssh:
        protocol: ssh
        host: 10.1.1.3
        # No credential specified   → credentials.default (admin)
```

#### Credential Fields

A credential is a mapping of string fields. No field is required by the loader, and every value must be a string. Each broker reads only the fields it supports and ignores the rest:

```yaml
credentials:
  default:
    username: admin
    password: ${PASSWORD}

  ssh-key:
    username: automation
    private_key: /home/automation/.ssh/id_ed25519

  api-token:
    token: ${API_TOKEN}
    token_type: Bearer
```

| Field         | Brokers            | Description                                                                       |
| ------------- | ------------------ | --------------------------------------------------------------------------------- |
| `username`    | SSH, NETCONF, HTTP | Authentication username                                                           |
| `password`    | SSH, NETCONF, HTTP | Authentication password                                                           |
| `private_key` | SSH, NETCONF       | Path to a private key file. See [SSH Key Authentication](#ssh-key-authentication) |
| `token`       | HTTP               | API token sent in the `Authorization` header                                      |
| `token_type`  | HTTP               | Prefix for the `Authorization` header value. Default: `Bearer`                    |

For a device with `os: apic`, the HTTP broker logs in to the APIC with `username` and `password` when it connects, and again when the session expires. For other devices, it uses basic authentication when the credential has both. Otherwise, if it has a `token`, it sends `Authorization: <token_type> <token>`. A credential with only `username` and `token` therefore authenticates with the token.

### Device Definition

Each device is a key under `devices`. The key serves as the device identifier/name:

```yaml
devices:
  spine-01:                              # Device key = identifier
    os: nxos                             # Required: operating system identifier
    groups:                              # Optional: list of group memberships
      - spine
      - datacenter-1
      - fabric-core
    metadata:                            # Optional: arbitrary key-value data
      location: DC1-Row5-Rack12
      serial: FDO12345678
      role: spine
      vendor: cisco
    connections:
      ssh:                               # Connection name (arbitrary)
        # Connection parameters...
```

#### Required Fields

| Field | Type   | Description                                                                                                      |
| ----- | ------ | ---------------------------------------------------------------------------------------------------------------- |
| `os`  | string | Operating system identifier (used for SSH platform selection, SSH/NETCONF OS validation, and OS-based targeting) |

#### Optional Fields

| Field         | Type         | Description                                                                            |
| ------------- | ------------ | -------------------------------------------------------------------------------------- |
| `groups`      | list[string] | Group memberships for targeting                                                        |
| `credentials` | dict         | Device-specific named credentials                                                      |
| `metadata`    | dict         | Arbitrary key-value data, read by jobs as `device.metadata`. See [Metadata](#metadata) |
| `connections` | dict         | Named connection configurations                                                        |

### Connection Types

Every connection accepts four common fields. Any other key is passed to the broker as a connection option.

| Field        | Type    | Required | Description                                                                                       |
| ------------ | ------- | -------- | ------------------------------------------------------------------------------------------------- |
| `protocol`   | string  | Yes      | One of `ssh`, `netconf`, `http`, `https`, or `rest`                                               |
| `host`       | string  | Yes      | IP address or hostname. Required for every protocol                                               |
| `port`       | integer | No       | Default: `22` for every protocol (see each connection below). A string of digits is also accepted |
| `credential` | string  | No       | Named credential reference. Default: `default`                                                    |

The protocol selects the broker that uses the connection:

| Protocol                | Broker  | Library                        |
| ----------------------- | ------- | ------------------------------ |
| `ssh`                   | SSH     | scrapli (preferred) or netmiko |
| `netconf`               | NETCONF | scrapli-netconf                |
| `https`, `http`, `rest` | HTTP    | aiohttp                        |

When a device has several HTTP connections, the framework prefers `https`, then `http`, then `rest`.

If `credential` is omitted, `credentials.default` is used automatically.

#### SSH Connection

For CLI-based interaction via scrapli (Linux/macOS, preferred) or netmiko (Windows, or when explicitly requested):

```yaml
connections:
  ssh:
    protocol: ssh                    # Required
    host: 10.1.1.1                   # Required: IP or hostname
    port: 22                         # Optional: default 22
    credential: default              # Optional: reference to named credential
    # SSH-specific options:
    auth_strict_key: true            # Verify SSH host keys (default on both backends)
    timeout_socket: 30               # Optional: connection timeout
    timeout_ops: 60                  # Optional: operation timeout
    ssh_transport: netmiko           # Optional: scrapli, netmiko, or auto (default)
```

The SSH broker supports two backends. When `ssh_transport` is `auto` (the default), it uses scrapli on Linux/macOS and netmiko on Windows. Set `ssh_transport: netmiko` or `ssh_transport: scrapli` to force a backend on any platform, for example to test the Windows path on a Mac:

```yaml
connections:
  ssh:
    protocol: ssh
    host: 10.1.1.1
    ssh_transport: netmiko            # Force Netmiko on macOS/Linux for testing
```

Scrapli-specific options are passed through to the scrapli driver as keyword arguments, so any scrapli driver argument is accepted. The Scrapli backend uses the `asyncssh` transport. Overriding `transport` with a synchronous transport such as `ssh2` fails, because that backend uses scrapli's async driver. Netmiko-specific options (e.g. `conn_timeout`, `banner_timeout`) are passed through to `ConnectHandler`. On Netmiko, `timeout_socket` sets `conn_timeout` and `timeout_ops` sets `read_timeout_override`, unless you set those directly. Options that only apply to one backend (e.g. `transport_options.asyncssh`) are ignored by the other.

Options can also be nested under an `options:` mapping, which is flattened into the same set of options:

```yaml
connections:
  ssh:
    protocol: ssh
    host: 10.1.1.1
    options:
      timeout_socket: 5
```

Setting the same option both directly and inside `options:`, or placing `protocol`, `host`, `port` or `credential` inside `options:`, raises a `ConfigurationError` that names the device and connection. If a driver rejects an option at connect time, the error names the device, the connection, and the rejected option.

##### SSH host key verification

Both SSH backends default to `auth_strict_key: true` and reject unknown or changed host keys. Set `ssh_known_hosts_file: true` to use the current user's `~/.ssh/known_hosts` on either backend. Set `auth_strict_key: false` only if you intend to accept unknown hosts.

| Backend            | Where trusted host keys come from                                                                                                                                                                                                                                                                           |
| ------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Scrapli (asyncssh) | With `ssh_known_hosts_file` omitted or `false`, Scrapli loads no file. Set it to `true` to search `~/.ssh/known_hosts` then `/etc/ssh/ssh_known_hosts`, or give a path to try first.                                                                                                                        |
| Netmiko (Paramiko) | With `auth_strict_key: true` (the default), Paramiko reads `~/.ssh/known_hosts`, or only `alt_key_file` when `ssh_known_hosts_file` is a path (`system_host_keys: false`). A boolean `ssh_known_hosts_file` controls system lookup. With `auth_strict_key: false`, no host key files are loaded by default. |

On Netmiko, explicit `ssh_strict`, `system_host_keys`, `alt_host_keys` and `alt_key_file` options take precedence individually. To also check `~/.ssh/known_hosts` alongside a pinned `ssh_known_hosts_file` path, set `system_host_keys: true` explicitly (Paramiko checks `~/.ssh/known_hosts` first). A rejected key raises a `ConnectionError` identifying the host and the reason.

##### SSH Key Authentication

The SSH and NETCONF brokers offer SSH keys as follows:

- **The credential has a `private_key`:** the broker offers only that key, then falls back to the password.
- **The credential has no `private_key`:** the broker offers no keys and authenticates with the password. This skips the keys in `~/.ssh` (`id_ed25519`, `id_rsa` and so on), each of which the device would reject after a full round trip.
- **`use_default_keys: true` is set on the connection:** the broker offers the default keys in `~/.ssh` before the password. Huginn 0.5.0 and earlier always did this.

```yaml
connections:
  ssh:
    protocol: ssh
    host: 192.0.2.10
    use_default_keys: true           # Optional: offer ~/.ssh default keys (default: false)
```

| Option             | Default | Description                                                                                  |
| ------------------ | ------- | -------------------------------------------------------------------------------------------- |
| `use_default_keys` | `false` | Offer the default keys in `~/.ssh` when the credential has no `private_key`. Must be boolean |

Huginn consumes `use_default_keys` itself and does not pass it to scrapli. The ssh-agent is not used in any case. Without a `private_key`, the broker sets asyncssh's `client_keys` to `None` through `transport_options.asyncssh`, merged with any `transport_options` the connection sets. A `client_keys` value set there takes precedence, for example to offer a key list:

```yaml
connections:
  ssh:
    protocol: ssh
    host: 192.0.2.10
    transport_options:
      asyncssh:
        client_keys: [/home/automation/.ssh/lab_key]
```

#### NETCONF Connection

For NETCONF interaction via scrapli-netconf:

```yaml
connections:
  netconf:
    protocol: netconf                # Required
    host: 10.1.1.1                   # Required: IP or hostname
    port: 830                        # Optional: see below
    credential: default              # Optional: reference to named credential
    # NETCONF-specific options:
    auth_strict_key: false           # Optional: host key verification
    timeout_ops: 60                  # Optional: operation timeout
```

The loader defaults `port` to `22`, and the NETCONF broker replaces port `22` with `830`. As a result, NETCONF connects to port 830 whether `port` is omitted or set to `22`, and NETCONF over port 22 is not possible. As with SSH, options are passed through to the scrapli-netconf driver. SSH keys are offered as described in [SSH Key Authentication](#ssh-key-authentication), including the `use_default_keys` option.

#### REST API Connection

For HTTP/HTTPS API interaction via aiohttp. The `http`, `https`, and `rest` protocols all use the HTTP broker and accept the same options:

```yaml
connections:
  rest:
    protocol: rest                   # Required
    host: 10.1.1.1                   # Required: IP or hostname
    port: 443                        # Optional: default 22, see below
    credential: api-admin            # Optional: reference to named credential
    # REST-specific options:
    scheme: https                    # Optional: default https
    verify_ssl: false                # Optional: SSL verification (default: true)
    timeout: 30                      # Optional: total request timeout (default: 30)
    timeout_connect: 10              # Optional: connect timeout (default: 10)
    headers:                         # Optional: extra default headers
      X-Request-Source: huginn
```

| Option            | Default | Description                                                               |
| ----------------- | ------- | ------------------------------------------------------------------------- |
| `base_url`        | (built) | Full base URL. When set, `scheme`, `host`, and `port` are not used for it |
| `scheme`          | `https` | URL scheme used to build the base URL. The protocol name does not set it  |
| `verify_ssl`      | `true`  | Verify the server TLS certificate                                         |
| `timeout`         | `30`    | Total request timeout in seconds                                          |
| `timeout_connect` | `10`    | Connection timeout in seconds                                             |
| `headers`         | (none)  | Headers merged over the defaults                                          |

Without `base_url`, the broker builds `<scheme>://<host>:<port>` and omits the port when it is 80 or 443. Because `port` defaults to `22`, a REST connection with neither `port` nor `base_url` targets `https://<host>:22`. Set `port` (for example `443`) or `base_url` on every HTTP connection. `host` is still required when `base_url` is set. A `base_url` that includes a path must end with `/`.

Requests send `Content-Type: application/json` and `Accept: application/json` by default. Entries in `headers` are added to or override these.

#### Multiple Connections

Devices can have multiple connection methods:

```yaml
devices:
  spine-01:
    os: nxos
    credentials:
      api:                           # Device-specific API credential
        username: nxapi_admin
        password: ${NXAPI_PASSWORD}
    connections:
      ssh:
        protocol: ssh
        host: 10.1.1.10
        # No credential → uses credentials.default
      netconf:
        protocol: netconf
        host: 10.1.1.10
        port: 830
      rest:
        protocol: https
        host: 10.1.1.10
        port: 443
        credential: api              # → device.credentials.api
        verify_ssl: false
```

Connection names are arbitrary. The framework picks a connection by broker, not by name: for each broker a test uses, it takes the first connection on the device whose protocol belongs to that broker. A device therefore uses at most one connection per broker.

### Groups

Groups enable logical organization for test targeting. A device can belong to multiple groups.

```yaml
devices:
  spine-01:
    os: nxos
    groups:
      - spine           # Role-based
      - datacenter-1    # Location-based
      - fabric-a        # Fabric membership
      - production      # Environment

  leaf-01:
    os: nxos
    groups:
      - leaf
      - datacenter-1
      - fabric-a
      - production
      - border          # Additional role

  leaf-02:
    os: nxos
    groups:
      - leaf
      - datacenter-1
      - fabric-a
      - production
```

Groups are arbitrary strings. Common patterns:

| Pattern       | Examples                              | Use Case                    |
| ------------- | ------------------------------------- | --------------------------- |
| Role          | `spine`, `leaf`, `border`, `firewall` | Target by function          |
| Location      | `datacenter-1`, `building-a`, `row-5` | Target by physical location |
| Environment   | `production`, `staging`, `lab`        | Target by environment       |
| Fabric/Domain | `fabric-a`, `vrf-red`, `zone-dmz`     | Target by logical domain    |

### Metadata

Arbitrary key-value data attached to a device. Jobs read it as `device.metadata`, for example to choose expected values or skip checks by role or model.

```yaml
devices:
  server-01:
    os: linux
    metadata:
      vendor: dell
      model: PowerEdge R740
      serial: ABCD1234
      oob_ip: 192.168.1.101
      oob_type: idrac
      rack: DC1-R05-U20
      owner: network-team
      criticality: high
```

`metadata` must be a mapping. Its values can be any YAML type, including nested mappings and lists. When it is omitted, `device.metadata` is an empty mapping. `${VAR}` references in its string values are expanded like the rest of the testbed; see [Environment Variable Substitution](#environment-variable-substitution).

Huginn does not interpret metadata. It passes the mapping to jobs through `context.targets` and `context.testbed`.

Every job in a run shares the same device objects, so `device.metadata` is read-only. Its mappings and lists behave like plain `dict` and `list` for reads, iteration, `isinstance()` checks and `json.dumps()`, but any change raises `TypeError`. Use `copy.deepcopy()` to get a mutable copy. See [Context API - Device](context-api.md#device).

## Complete Example

```yaml
# testbed.yaml
---
name: Production Datacenter 1

credentials:
  # Default credentials - used when no credential specified
  default:
    username: netadmin
    password: "${NETWORK_PASSWORD}"

  # Named credentials for specific use cases
  tacacs:
    username: tacacs_user
    password: "${TACACS_PASSWORD}"

  server-admin:
    username: root
    password: "${SERVER_PASSWORD}"

  api-readonly:
    username: api_reader
    token: "${API_TOKEN}"

devices:
  # Spine switches - use default credentials
  spine-01:
    os: nxos
    groups: [spine, datacenter-1, fabric-core]
    metadata:
      vendor: cisco
      model: N9K-C9336C-FX2
      serial: FDO23456789
    connections:
      ssh:
        protocol: ssh
        host: 10.1.0.1
        # No credential specified → uses credentials.default
        transport: asyncssh

  spine-02:
    os: nxos
    groups: [spine, datacenter-1, fabric-core]
    metadata:
      vendor: cisco
      model: N9K-C9336C-FX2
      serial: FDO23456790
    connections:
      ssh:
        protocol: ssh
        host: 10.1.0.2
        credential: tacacs            # → credentials.tacacs (global)

  # Leaf switches
  leaf-01:
    os: nxos
    groups: [leaf, datacenter-1, fabric-access, rack-01]
    metadata:
      vendor: cisco
      model: N9K-C93180YC-FX
      serial: FDO34567890
      vtep_ip: 10.255.0.1
    connections:
      ssh:
        protocol: ssh
        host: 10.1.1.1
        # No credential → uses credentials.default

  leaf-02:
    os: nxos
    groups: [leaf, datacenter-1, fabric-access, rack-02]
    metadata:
      vendor: cisco
      model: N9K-C93180YC-FX
      serial: FDO34567891
      vtep_ip: 10.255.0.2
    connections:
      ssh:
        protocol: ssh
        host: 10.1.1.2

  # Border leaf with device-specific credentials
  border-01:
    os: nxos
    groups: [leaf, border, datacenter-1, fabric-access]
    credentials:
      ssh:                            # Device-specific credential
        username: border_admin
        password: "${BORDER_PASSWORD}"
    metadata:
      vendor: cisco
      model: N9K-C9364C
      serial: FDO45678901
      vtep_ip: 10.255.0.10
    connections:
      ssh:
        protocol: ssh
        host: 10.1.2.1
        credential: ssh               # → device.credentials.ssh

  # ACI APIC (REST API only, device-specific credentials)
  apic-01:
    os: apic
    groups: [apic, datacenter-1, management]
    credentials:
      api:                            # Device-specific API credential
        username: apic_admin
        password: "${APIC_PASSWORD}"
    metadata:
      vendor: cisco
      model: APIC-SERVER-M3
      cluster_id: 1
    connections:
      rest:
        protocol: rest
        host: 10.1.100.1
        port: 443
        credential: api               # → device.credentials.api
        verify_ssl: false

  # Server managed through its out-of-band controller API
  server-01:
    os: linux
    groups: [server, datacenter-1, compute, rack-01]
    metadata:
      vendor: dell
      model: PowerEdge R750
      serial: SVT12345
      oob_type: idrac
    connections:
      oob:
        protocol: https
        host: 192.168.100.1
        port: 443
        credential: server-admin      # → credentials.server-admin (global)
        verify_ssl: false
```

## Environment Variable Substitution

Testbed values can reference environment variables, so secrets and per-environment values stay out of the file:

```yaml
credentials:
  default:
    username: "${HUGINN_USERNAME:-admin}"
    password: "${HUGINN_PASSWORD}"
devices:
  rtr-01:
    os: iosxe
    connections:
      ssh:
        protocol: ssh
        host: "${RTR_01_HOST}"
        port: "${RTR_01_PORT:-22}"
```

References are expanded once, when the testbed file is loaded and before it is validated. Loading fails if a referenced variable is missing, so a run never starts with a literal `${HUGINN_PASSWORD}` as a password.

### Syntax

| Form               | Result                                                              |
| ------------------ | ------------------------------------------------------------------- |
| `${VAR}`           | The value of `VAR`. Loading fails if `VAR` is not set               |
| `${VAR:-default}`  | The value of `VAR`, or `default` if `VAR` is not set or is empty    |
| `$${`              | A literal `${`. For example, `$${HOME}` loads as the text `${HOME}` |
| `$VAR`, `$5`, `$$` | Unchanged. Only the braced `${...}` form is a reference             |

`VAR` must start with a letter or underscore, followed by letters, digits, or underscores (`[A-Za-z_][A-Za-z0-9_]*`). A value can contain several references and surrounding text, such as `"https://${API_HOST}:${API_PORT:-443}/"`.

`${VAR:-default}` follows the POSIX shell `:-` rule: a variable that is set to the empty string uses the default. `${VAR}` with `VAR` set to the empty string expands to the empty string, which a required field such as `host` then rejects.

The default is everything between `:-` and the next `}`, taken literally. It cannot contain `}` or another `${...}` reference. Other shell forms such as `${VAR-default}`, `${VAR:=default}`, and `${VAR:?message}` are not supported.

Quote values that start with `${`. YAML reads an unquoted `${VAR}` as a plain string, but quoting avoids surprises when a default contains YAML syntax such as `: ` or ` #`.

### Where references are expanded

Every string value in the testbed file is expanded, including credential fields, `os`, `groups`, `metadata`, connection `host`, `credential`, and connection options. Mapping keys, such as device, credential, and connection names, are not expanded. Numbers, booleans, and `null` are not changed.

Each value is expanded once. If a variable's value contains `${`, that text is kept as-is and is not expanded again.

A reference always expands to a string. A connection `port` therefore accepts a string of digits, such as `"830"` or `"${RTR_01_PORT}"`, as well as an integer. Other fields with a non-string type, such as a boolean connection option like `auth_strict_key`, receive the expanded string, so write those values directly in the file.

### Errors

Loading stops with a `ConfigurationError` when:

- A referenced variable is not set and has no default
- A `${` has no closing `}`
- The text inside `${...}` is not a valid name, optionally followed by `:-default`, for example `${}`, `${1X}`, or `${VAR-default}`
- A default contains `${`

The message names the testbed file and the dotted key path of the value, and for an unset variable, the variable name. It never includes the value of a variable, a default, or the rest of the string:

```text
Environment variable 'DEVICE_PASSWORD' referenced at 'devices.rtr-01.credentials.default.password' in testbed.yaml is not set and has no default
```

Expanded values are not logged.

### Scope

Expansion applies only to testbed files loaded with `--testbed`, or through the built-in `file` inventory plugin. It does not apply to:

- Inventory plugins other than `file`, which build `Testbed` objects directly without reading a testbed file. A plugin that needs environment variables must read them itself
- Test plans and `pyproject.toml` settings, including `[tool.huginn.plugins.*]` sections

## Operating System Identifiers

The loader accepts any non-empty string for `os`. The SSH and NETCONF brokers check it when they connect, and fail with `Unsupported OS` for any value they do not know. The SSH broker also maps it to a scrapli platform. The NETCONF broker only validates it:

| Identifier | Platform                  | SSH | NETCONF |
| ---------- | ------------------------- | --- | ------- |
| `ios`      | Cisco IOS                 | Yes | Yes     |
| `iosxe`    | Cisco IOS-XE              | Yes | Yes     |
| `nxos`     | Cisco NX-OS               | Yes | Yes     |
| `aci`      | Cisco ACI                 | Yes | No      |
| `iosxr`    | Cisco IOS-XR              | Yes | Yes     |
| `eos`      | Arista EOS                | Yes | No      |
| `junos`    | Juniper Junos             | Yes | Yes     |
| `viptela`  | Cisco SD-WAN (Viptela OS) | Yes | No      |
| `ise`      | Cisco ISE                 | Yes | No      |

For SSH, `ios` and `iosxe` both map to scrapli's `cisco_iosxe` platform, and `nxos` and `aci` both map to `cisco_nxos`. ACI leaf and spine switches run an NX-OS-derived OS, so their SSH CLI behaves like NX-OS. `viptela` covers SD-WAN Manager, Controller and Validator and vEdge routers: scrapli drives them with its generic driver and sends `paginate false` after login, and Netmiko uses `cisco_viptela`. Describe Catalyst SD-WAN routers (cEdge) as `iosxe`. `ise` is the ISE admin CLI, driven as IOS-XE by scrapli and as `cisco_ios` by Netmiko. ISE still pages some output after `terminal length 0`, so the broker adds `| nomore` to every command. An ISE node can have both an SSH and an HTTP connection. The HTTP broker uses only `apic`, to log in to the APIC, so any other device reached only over HTTP can use any identifier.

The `os` value is also used for OS-based test targeting (`target.os` in the test plan) and is available to tests as `device.os`. It does not set any connection parameter defaults.

### ACI Fabric

Describe leaf and spine switches as `os: aci` and the APIC as `os: apic`. ACI jobs that run CLI commands on a switch target `aci`, and jobs that call the APIC REST API target `apic`, so `huginn import` selects each kind only for the devices it can run on.

- Leaf and spine switches connect over SSH. The SSH broker drives them as NX-OS. Jobs that call `mn.parse(os=device.os, ...)` use Muninn's Cisco ACI OS, which needs a Muninn release newer than 0.8.0 (Muninn 0.8.0 rejects `aci`). ACI is its own OS in Muninn: only the NX-OS parsers registered for ACI parse ACI output, and any other command raises `ParserNotFoundError`.
- The APIC connects over REST, and the broker logs in with the credential's `username` and `password`. Give the APIC no SSH connection: the SSH broker does not know `apic` and fails with `Unsupported OS 'apic'`.

```yaml
devices:
  apic-1:
    os: apic
    groups: [apic]
    connections:
      rest:
        protocol: rest
        host: 192.0.2.1
        port: 443
        verify_ssl: false

  spine-201:
    os: aci
    groups: [spine]
    connections:
      ssh:
        protocol: ssh
        host: 192.0.2.21

  leaf-101:
    os: aci
    groups: [leaf]
    connections:
      ssh:
        protocol: ssh
        host: 192.0.2.11
```

## Validation

Checks happen at three points.

### At load time

Commands that read a testbed, such as `huginn run`, `huginn validate`, and `huginn execute`, load it first and stop with a `ConfigurationError` naming the device or connection when:

- The file is not valid YAML, or its root is not a mapping
- An environment variable reference is malformed, or names a variable that is not set and has no default (see [Environment Variable Substitution](#environment-variable-substitution))
- `name` is present but is not a string
- `devices` is missing or empty
- A device does not define a non-empty `os`
- `groups` is present but is not a non-empty list of non-empty strings
- A device `metadata` is present but is not a mapping
- `credentials` (global or device) is not a mapping of names to mappings, or a credential field value is not a string
- A connection does not define `protocol` or `host`, or `protocol` is not one of `ssh`, `netconf`, `http`, `https`, or `rest`
- A connection `port` is not an integer or a string of digits, or `credential` is not a string

The loader does not check which options a connection sets, whether a named credential exists, or whether `os` is supported by a broker. Duplicate device keys are not detected: the YAML parser keeps the last entry.

### Unknown keys

Every command that loads the testbed warns about each key that Huginn does not read, and suggests the closest recognized key when there is one:

```txt
WARNING [unknown_key]: Unknown key 'group' at 'devices.spine-01.group' in testbed.yaml; did you mean 'groups'?
```

Keys are checked for the top level (`name`, `credentials`, `devices`), each credential (`username`, `password`, `private_key`, `token`, `token_type`) and each device (`os`, `groups`, `credentials`, `connections`, `metadata`). Connections are not checked, because any key other than the four common fields is passed to the broker as an option. Keys inside `metadata` are not checked either.

The top-level `name` must be a string. Huginn stores it but does not use it otherwise.

Unknown keys are warnings, not errors, and `huginn validate` still exits 0 when nothing else is wrong. To turn them off, see [CLI Reference - Unknown key warnings](cli.md#unknown-key-warnings).

### In huginn validate

`huginn validate` loads the testbed as above and then resolves each test case's targets against it. It reports an error for an unknown device named in `target.devices`, and a warning for a test case that matches no devices. It does not open connections, so it does not check credentials, `os` support, or reachability.

### At connect time

When a run opens a connection, it fails that device's connection if:

- The device has no connection for a broker a test requires
- The connection's `credential` (or `default`, when omitted) is not defined on the device or globally
- The SSH or NETCONF broker does not support the device's `os`
- An SSH or NETCONF connection option is not accepted by the scrapli driver (the HTTP broker ignores options it does not use)
- The device is unreachable or authentication fails

## Related Documents

- [Test Plan Specification](test-plan.md): How to target devices in tests
- [Context API](context-api.md): Accessing testbed data in tests
- [Configuration](configuration.md): Default connection settings
