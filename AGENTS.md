# Nyx Router — Agent Guide

## What This Is

A single-file Python service (`nyx_router.py`) that sits between the Hermes client and a local llama.cpp server (Qwen). It inspects every chat completion request, tracks per-session state from the transcript, and decides whether to route the request at one of three tiers before forwarding it.

## Architecture

```
Hermes client  →  :8091 (nyx-router)  →  :8081 (Qwen/llama.cpp)
                       │
                  /health endpoint
                  per-session RouterState (JSON file)
```

**Router state machine** (`maybe_escalate()`):

- `local_fast` → default tier, no thinking. Escalates to `local_thinking` when any of:
  - `loop_count >= FAST_MAX_LOOPS` (default 2)
  - `failed_tool_calls >= FAST_MAX_FAILED_TOOL_CALLS` (default 1)
  - `repeated_action_count >= REPEATED_FAST_THRESHOLD` (default 2)
  - Complex task keywords detected (debug, refactor, benchmark, etc.)
- `local_thinking` → reasoning enabled. Escalates to `cloud` (or stays) when:
  - `loop_count >= THINKING_MAX_LOOPS` (default 3)
  - `failed_tool_calls >= THINKING_MAX_FAILED_TOOL_CALLS` (default 2)
  - `repeated_action_count >= REPEATED_DEEP_THRESHOLD` (default 3)
  - Progress score drops below `THINKING_MIN_PROGRESS_SCORE` (0.35)
- `cloud` → scaffolded but currently converted to `local_thinking` with a sanitized recovery handoff.

User can override tiers explicitly via `/fast`, `/deep`, `/cloud`, `/localonly`, `/reset` slash commands in the prompt.

## File Structure

| File | Purpose |
|---|---|
| `nyx_router.py` | Everything — router logic, HTTP server, state management, sanitization |
| `nyx-router.env` | All config as env vars (deployed via systemd) |
| `README.md` | Documentation |

## Commands

```bash
# Start
python3 nyx_router.py

# Health check
curl -s http://127.0.0.1:8091/health

# Systemd (production)
systemctl --user status nyx-router.service

# Logs
tail -f /home/charles/.hermes/profiles/nyx/logs/nyx-router.log
```

## Configuration

All env vars are documented in `nyx-router.env`. Key ones:

- `NYX_BACKEND_URL` — upstream llama.cpp endpoint
- `NYX_ROUTER_PORT` — listen port (8091)
- `NYX_ROUTER_STATE` — path to per-session state JSON
- `NYX_ROUTER_LOG` — JSON-lines log path
- `NYX_CLOUD_*` — cloud fallback settings (disabled by default)

Defaults are hardcoded at module scope and read via `os.environ` with `env_bool`/`env_int`/`env_float` helpers. To change defaults, edit those module-level constants.

## State

Per-session state is stored in a single JSON file (`nyx_router_state.json`). The router:

- Loads the full file on every request
- Saves via write-to-temp + rename (atomic)
- State is keyed by `session_id_for()` which prefers `x-hermes-session-id` header, falls back to hashing the first N user messages

## Patterns

- **No external dependencies** — only stdlib (`http.server`, `json`, `urllib`, `dataclasses`, `re`)
- **Regex keyword matching** for tier classification — patterns at module scope (`COMPLEX_PATTERNS`, `THINK_DIRECTIVE_PATTERNS`, `FAST_DIRECTIVE_PATTERNS`)
- **Sanitization** strips secrets (API keys, tokens, emails, SSNs) from context before cloud handoff
- **Reasoning exposure** — the router wraps `reasoning_content` in `<think>`/`</think>` tags when `REASONING_EXPOSURE` is set, for both stream and non-stream responses
- **Slash command stripping** — `/fast`, `/deep`, etc. are consumed from prompts before forwarding; directive phrases like "think carefully" are also stripped

## Gotchas

- **Module-level config is evaluated at import time** — changing env vars after import won't affect the router. Restart to pick up changes.
- **State file is loaded every request** — no caching or TTL. It's keyed by session hash; if Hermes sends no session header, the router falls back to a deterministic hash of the conversation prefix.
- **Cloud fallback is currently a no-op** — it converts to `local_thinking` with a handoff message. The cloud provider wiring is in `apply_tier()` but commented out.
- **Progress score is heuristic** — `failed` tools subtract 0.18 each, repeated actions subtract 0.2 per extra repetition. It's a simple decay function, not an ML score.
- **The `nyx_router.py.bak` file** is a backup of the previous version — safe to delete or ignore.

## Modifying the Router

- Tier thresholds are module-level constants at the top of `nyx_router.py` (lines ~52-63)
- Keyword patterns are module-level lists (~lines 72-203)
- Tier decision logic is all in `maybe_escalate()` (~lines 411-519)
- Request transformation is in `apply_tier()` (~lines 574-613)
- The HTTP handler is a simple `BaseHTTPRequestHandler` subclass in `Handler` (~lines 685-770)
