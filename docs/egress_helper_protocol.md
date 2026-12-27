# Egress helper protocol v1

SugarAgent uses an operating-system launcher to apply filesystem and network
permissions to restricted commands. A successful health check describes the
backend. The runtime also checks the capabilities needed for each command.

## Discovery and health

The helper is resolved from `SUGAR_AGENT_EGRESS_HELPER`, then from
`app/native/sugaragent-egress-helper[.exe]`, then from `PATH`.

```text
sugaragent-egress-helper health --json
```

Successful implementations exit with zero and print one JSON object. Full
destination-scoped backends report `strong`. Backends that implement only a
subset of the policy report `partial`. For example, a network namespace can
disable networking without constraining an approved connection to one host.

```json
{"protocol":1,"enforcement":"strong","backend":"windows-wfp"}
```

Bundled backends include `windows-appcontainer`, `linux-landlock-netns`,
`linux-landlock`, `linux-network-namespace` and `macos-sandbox-profile`.
The default policy permits partial enforcement. An unavailable helper falls
back to application policy with a `degraded` audit entry.

Set `EGRESS_HELPER_ENABLED=0` to disable helper discovery and command wrapping
when fallback is allowed. Application-level analysis and approvals stay enabled.

By default `SANDBOX_FAIL_CLOSED_REMOTE=1` requires a sandbox for every
untrusted remote shell launch (`private`, `group`, `stranger`), even in
sessions where the global permission mode is full access. The turn identity
determines this policy regardless of transport. Trusted identities (`owner` and
`whitelist`) keep the full-access shell exemption unless `SANDBOX_FAIL_CLOSED=1`
is set (which still exempts `owner` in full-access mode while forcing
`whitelist` into the sandbox). Sandboxed remote shells use the restricted
environment. Persistent terminals cannot enforce a per-command ticket, so
opening them and sending input are blocked when isolation is required. Use
`run_shell` instead.

`SANDBOX_FAIL_CLOSED=0` keeps the owner's normal fallback policy. Setting it
to `1` disallows fallback for all restricted commands and takes precedence over
the remote switch. Setting both switches to `0` restores optional isolation.
Both settings reject a missing or disabled helper in their scope. They require `filesystem-grants`
plus `deny-network` for local commands or `network-in-sandbox` for approved
network commands. A Windows helper must also support `scoped-filesystem`.

## Atomic launch

```text
sugaragent-egress-helper launch --ticket BASE64URL_JSON -- executable args...
```

The helper must verify the HMAC envelope using the one-process session key,
remove `SUGAR_AGENT_EGRESS_SESSION_KEY` from the child environment, install the
policy before the first child instruction, launch the command, forward standard
I/O and signals, and return the child's exit code.

Ticket payloads contain the protocol version, ticket/session/request IDs,
command digest, `deny` or `allow` network mode, egress intent, normalized
destination constraints, wildcard marker, issue/expiry times and a nonce.
Nonces are single-use. All descendants inherit the root policy and cannot
request a broader policy.

The signed `required_capabilities` records what the runtime expects to enforce.
The POSIX helper checks again before launch to catch changes since a cached probe.
The signed `filesystem` includes the workspace, approved write and read roots,
runtime directories, scratch, protected paths and the strict-read flag. Tier 2
uses the application policy's narrower roots. Tier 3 and owner turns include
approved external directories. Neither the process cwd nor TEMP grants access.

Each Windows session gets a profile in a new namespace. The helper attaches
directory capabilities to the child token for this launch only. Workspace and
runtime ACLs can be reused for the same path, rights and exclusions. Ordinary
external writes and scratch use a unique temporary capability. The helper removes
its rules on exit, including after a launch failure. A forced termination can
leave an unused rule on disk. Later tickets never reuse that temporary SID.
Previously installed ACLs, including any older grants to ALL APPLICATION PACKAGES,
are preserved. A real shell request fails if its cwd is unavailable.

Windows and Linux split grants around protected descendants such as
`workspace/sessions`. Existing safe sibling trees keep normal access. On Windows
a file created directly in the split parent may only be reopened at the next
launch. On Linux Landlock cannot grant listing or creation in that parent
without covering its protected subtree. Use a dedicated project subdirectory
for unrestricted file creation within the approved workspace.

Windows rewrites `TEMP`/`TMP` when creating an AppContainer, as described by
[Microsoft's AppContainer launch documentation](https://learn.microsoft.com/en-us/windows/win32/secauthz/implementing-an-appcontainer).
The helper passes the signed scratch path in `SUGAR_AGENT_EGRESS_SCRATCH`; the
PowerShell bootstrap restores `TEMP`, `TMP` and `TMPDIR` before user commands.
It also sets the provider location to the actual cwd. When Windows PowerShell 5
cannot normalize inaccessible ancestor directories, it uses a `SugarAgentWork:`
filesystem provider drive rooted at that cwd, without granting access to system
or user directory ancestors. The process cwd remains the real filesystem path.

## Bundled implementation

- Windows runs both command types in an AppContainer. Only approved network
  launches receive network capabilities. The optional
  `-InstallAcl -WorkDir <directory>` build switch remains available for an
  administrator to pre-provision the workspace and bundled Python using the same
  capability derivation and protected paths as the runtime. It is not
  required for ordinary user-owned workspaces. While enabled, Windows `run_shell` uses the system
  PowerShell backend because arbitrary Git Bash installations are not normally
  AppContainer-readable.
- `RUN.bat` and Windows desktop payload preparation invoke the build script with
  `-IfNeeded`, which rebuilds missing, older or incompatible helpers and reuses
  an up-to-date binary. This does not run the optional `-InstallAcl` step.
- Linux uses Landlock for filesystem grants and `unshare` for network denial
  when available. It inherits captured stdout and stderr as open descriptors.
- macOS uses a Seatbelt profile for filesystem grants and network denial.

These bundled implementations report `partial`. An approved network command
can connect beyond the parsed host. Application approval still applies.

## Strong backend requirements

- Windows: register the suspended root and descendants with WFP before resume;
  filter IPv4, IPv6 and DNS, and bind policy to the process tree.
- Ubuntu: place the suspended root in a dedicated cgroup before resume and
  attach connect/send eBPF hooks (or an equivalent network namespace policy).
- macOS: register the source process audit token with the Network Extension
  before resume and propagate the policy to descendants.

For known destinations, the helper denies connections outside the ticket's
host/IP, protocol and port set. Wildcard tickets are valid for one execution
only. An owner in full-access mode intentionally bypasses the helper.
