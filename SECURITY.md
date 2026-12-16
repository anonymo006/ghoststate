# Security Policy

## Supported Versions

| Version | Supported |
| ------- | --------- |
| 0.2.x   | Yes       |
| 0.1.x   | Security fixes only |

## Reporting a Vulnerability

Please do not open public GitHub issues for suspected security vulnerabilities.

Report issues privately via [GitHub Security Advisories](https://github.com/anonymo006/ghoststate/security/advisories/new) or by emailing `stylehive28@gmail.com` with:

- GhostState version (`ghoststate --version`) and OS/Python details
- Steps to reproduce or a minimal proof of concept
- Affected mode (CLI, MCP server, or GitHub Action)

## Security Scope

- **Local execution backend:** `backend="local"` runs test commands directly on the host with the current user's permissions and is not a security sandbox.
- **MCP boundaries:** Restrict MCP server access with `GHOSTSTATE_ALLOWED_ROOTS` and `GHOSTSTATE_ALLOWED_COMMANDS` (`shell=False`). Note that allowlisted Python test runners (such as `pytest`) can still load project `conftest.py` files and test code.
- **Redaction:** GhostState masks captured environment variable values, key/value secrets from captured ignored files (when `--include-ignored` is enabled), and common token prefixes (`sk-`, `ghp_`, `AKIA`, `Bearer `).
