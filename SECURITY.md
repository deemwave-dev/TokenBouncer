# Security Policy

## Supported Versions

Security fixes are applied to the latest `3.2.x` release line on `main`.

| Version | Supported |
| :--- | :--- |
| `3.2.x` | Yes |
| `< 3.2.0` | No |

## Local-Only Threat Model

TokenBouncer is a **100% local, zero-daemon, non-commercial open-source tool** that runs over standard input/output (`stdio`) inside your local IDE or CLI agent session:

- **No cloud backend or telemetry:** TokenBouncer transmits zero source code, prompts, logs, or analytics to external servers. All cached command logs (`.tokenbouncer/cache/`), loop-guard state (`.tokenbouncer/state.db`), and metrics stay on your machine.
- **Defense-in-depth, not a VM sandbox:** Workspace path jailing, `.env`/credential file blocks, and `shell=False` command execution help prevent accidental secret reads and runaway agent loops, but TokenBouncer runs with your local OS user permissions and is **not** a substitute for container or VM isolation when running untrusted code.

## Keep `bouncer_run` on Per-Call Approval

`bouncer_run` executes local commands (`pytest`, `ruff`, `git`, build tools, etc.) on behalf of your AI coding agent.

- **Always keep `bouncer_run` (and native terminal tools) on per-call user approval** in your host editor or CLI agent.
- **Never enable blanket "always allow / auto-approve" for command execution** unless you are operating inside a disposable, isolated sandbox environment that you explicitly trust.

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for exploitable security vulnerabilities (such as path-jail escapes, command-injection vectors, or credential-scrubber bypasses).

- **Private disclosure (preferred):** Report vulnerabilities privately via [GitHub Security Advisories](https://github.com/deemwave-dev/TokenBouncer/security/advisories/new) under the repository's **Security** tab.
- **Non-sensitive hardening ideas:** General security hardening suggestions that do not expose an active vulnerability may be opened via [GitHub Issues](https://github.com/deemwave-dev/TokenBouncer/issues).

As an independent volunteer open-source project, responses are provided on a best-effort basis.

## Warranty & Liability Disclaimer

TokenBouncer is free, non-commercial open-source software provided **"AS IS"**, without warranty of any kind, express or implied, and without any liability for damages, under the terms of the [MIT License](LICENSE). Users are solely responsible for reviewing and approving commands executed in their local environments.
