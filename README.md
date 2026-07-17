# Nyx Escalation Router

OpenAI-compatible proxy for the Hermes `nyx` profile.

## Flow

- Hermes/Nyx calls `http://127.0.0.1:8091/v1`.
- `nyx-router` evaluates the chat transcript and slash commands.
- The router forwards to local Qwen at `http://127.0.0.1:8081/v1`.
- Cloud fallback is scaffolded but disabled until a cloud OpenAI-compatible endpoint/model is supplied.

## Tiers

- `local_fast`: `enable_thinking=false`, `reasoning=off`, `reasoning_budget=0`.
- `local_thinking`: `enable_thinking=true`, `reasoning=on`, `reasoning_budget=4096`.
- `cloud`: currently converted into `local_thinking` with a sanitized handoff note because cloud credentials/model are not configured yet.

## User Controls

- `/fast`: force local non-thinking.
- `/deep`: force local thinking.
- `/cloud`: request cloud fallback when configured.
- `/localonly` or `/nocloud`: block cloud fallback.
- `/reset`: reset router state for the inferred session.

The router consumes those commands before forwarding the prompt to the model.

## Installed Paths On Precision

- Service code: `/home/charles/services/nyx-router/nyx_router.py`
- Env/config: `/home/charles/services/nyx-router/nyx-router.env`
- Service unit: `/home/charles/.config/systemd/user/nyx-router.service`
- State: `/home/charles/.hermes/profiles/nyx/nyx_router_state.json`
- Logs: `/home/charles/.hermes/profiles/nyx/logs/nyx-router.log`

## Useful Commands

```bash
systemctl --user status nyx-router.service
curl -s http://127.0.0.1:8091/health
tail -f /home/charles/.hermes/profiles/nyx/logs/nyx-router.log
```
