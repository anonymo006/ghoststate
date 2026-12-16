# Using GhostState with Coding Agents

Configure coding agents to verify repository cleanliness before reporting a task complete.

## Prompt Rule (`CLAUDE.md`, `AGENTS.md`, Cursor Rules)

Paste this rule into `CLAUDE.md`, `AGENTS.md`, or `.cursor/rules/ghoststate.mdc`:

```markdown
Before saying a task is done, run the verify_clean MCP tool (or ghoststate verify). If it fails, fix the hidden state first.
```

## MCP Server

Register `ghoststate mcp` in your agent's MCP configuration so the agent can call `verify_clean` and `explain_failure` directly:

```json
{
  "mcpServers": {
    "ghoststate": {
      "command": "uvx",
      "args": ["ghoststate", "mcp"]
    }
  }
}
```

Restrict host access if needed via `GHOSTSTATE_ALLOWED_ROOTS` and `GHOSTSTATE_ALLOWED_COMMANDS`.

## Claude Code Stop Hook (`.claude/settings.json`)

Claude Code treats hook exit code `2` as a blocking failure and feeds `stderr` back to the model. Since `ghoststate verify` exits `1` when hidden state is detected and `2` on configuration/runtime errors, the Stop hook maps any non-zero exit code to `2` and forwards diagnostics to `stderr`:

```json
{
  "hooks": {
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "python -c \"import subprocess, sys; p = subprocess.run(['ghoststate', 'verify', '.', '--cmd', 'pytest -q'], capture_output=True, text=True); sys.stderr.write((p.stdout or '') + (p.stderr or '')) if p.returncode != 0 else None; sys.exit(0 if p.returncode == 0 else 2)\""
          }
        ]
      }
    ]
  }
}
```

Adjust `--cmd` (for example, `python -m unittest` or `pytest -q`) to match the repository's test command.
