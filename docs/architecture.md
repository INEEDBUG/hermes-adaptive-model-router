# Architecture

## Components

| Component | Responsibility | Does not do |
|---|---|---|
| Plugin (`plugin/`) | Resolve mode, apply provenance gates in one admission hook, and observe outcomes for admitted turns | Modify requests, choose models |
| Rejection counters (`router/skip_telemetry.py`) | Content-free per-turn counters for turns the boundary rejected | Store any content |
| Dossier builder (`router/dossier.py`) | Turn → minimal structured features | Read history, memory or tool output |
| Redaction (`router/redact.py`) | Deterministic local sanitisation + unsafe detection | Call any external service |
| Decision engine | One configured classifier, with a single attempt per admitted turn | Retry via another engine or switch providers |
| Shadow worker (`router/shadow.py`) | Bounded queue, daemon worker, telemetry, simulation | Delay the request path |
| State (`router/state.py`) | Per-turn runtime mode resolution (fail-safe off) | Touch provider/model selection |

## Insertion point

The Hermes core patch supplies a structural `turn_origin` field to the
`pre_api_request` observer hook. Without a usable origin, the router rejects the turn.

| Hermes source | Core integration |
|---|---|
| v1.1.2, commit `d8778557` | [v1.1.2 patch](../patches/hermes-v1.1.2-turn-origin.patch) |
| Legacy v0.21.5 | [v0.21.5 patch](../patches/hermes-v0.21.5-turn-origin.patch) |

Run `python3 tools/check_turn_origin_patch.py --hermes-root PATH` against the
patched source tree. For v1.1.2 the checker uses `install-stamp.json` or the Git
commit. The tag's `pyproject.toml` still reports `1.0.6`.

The hook receives the current user message, turn identifier, selected model and
provider, and API-call counter. The plugin's handler always returns `None`.
Recommendations and outcome records leave Hermes' model selection unchanged.

### Runtime mode authority and durable installation

The mode is resolved **once per turn from the state file** (`mode.json`); the
`ROUTER_MODE` variable is only a default inside the library's config helper and does
not enable collection by itself. A missing, unreadable or corrupt state file resolves
to `off`. `tools/init_state.py` writes that file explicitly and atomically, refuses to
write while a `KILL` sentinel exists, and never writes `auto`.

Because a gateway restart runs a fresh process, the plugin's import path must survive
it: `tools/install_plugin.sh` copies the plugin into `$HERMES_HOME/plugins/`, persists
`JEV_ROUTER_ROOT` in the Hermes `.env` (append-only, never overwriting an existing
value), **merges** `jev-shadow-router` into the existing `plugins.enabled` list instead
of replacing it, and initialises the state file. Every touched file is backed up.

Automatic switching is not implemented in this release: a state file recording `auto`
is resolved to `shadow` and audited as `auto_not_implemented`.

### Decision engines

`JEV_DECISION_ENGINE` selects a single engine for each decision. With the setting
unset, the legacy `jev` engine uses TypeSafe JEV. `deepseek_flash` sends a
JSON classification request to `https://api.deepseek.com/chat/completions`
with `deepseek-flash` and thinking disabled. It uses `DEEPSEEK_API_KEY` from
the process environment or Hermes `.env`. `rules` evaluates structured features
locally without HTTP. `local` requires `JEV_LOCAL_BASE_URL` set to
`http://127.0.0.1:<port>/v1` and an explicit `JEV_LOCAL_MODEL`. It calls an
existing OpenAI-compatible chat service directly over loopback, without proxying,
a remote API key, or an inference service installed by the plugin.

Switch an engine while collection is `off`, then restart the gateway before
resuming shadow collection. `mode.json` and the `KILL` sentinel still control
collection. An engine error ends that decision attempt. Hermes continues the
turn with its configured model.

Every HTTP engine can make up to one extra request per eligible human turn. The
text sent to it is redacted and capped at 1,200 characters. Remote requests may
incur charges. Read [the privacy model](privacy-model.md) for the data boundary.

### Human-turn provenance boundary

> The router only observes human-origin turns. Internal, subagent, background and
> continuation turns are rejected before Routing Dossier construction.

An HTTP decision engine can receive a sanitised fragment of a human-origin turn.
All engines share the same provenance gates, applied before the dossier is built:

```
pre_api_request
  → resolve mode from the state file        (anything unexpected → off)
  → first API call of this turn?            (retries and tool-loop iterations dropped)
  → gate 1: platform      ∈ JEV_ALLOWED_PLATFORMS
  → gate 2: turn_origin   == "user"         (authoritative)
  → redact → dossier.build → shadow.submit  → selected engine
```

Both gates live in one function (`plugin/__init__.py`, `_admit`) that runs before
`dossier.build` is ever called. Failing either gate returns immediately: the
`redact → dossier.build → shadow.submit` chain is never entered, no dossier exists, nothing
is enqueued and the routing service is never reached. The only trace a rejected turn leaves
is a content-free counter (`router/skip_telemetry.py`), written once per turn rather than
once per API call.

**Gate 1 alone is not a privacy boundary.** An internal notification, a background-review
fork, a compaction continuation or a subagent turn can carry the same platform label as a
human message, because a fork inherits `platform` from the session that spawned it — a
background review of a Feishu conversation reports `platform=feishu`. In historical
v0.21.5 validation, internal-notification and background-review turns both arrived with
`platform=feishu` and were stopped only by gate 2.

The core decides `turn_origin` before the request is assembled, without inferring
human authorship from message text. On v1.1.2, the gateway verifies the official
Feishu adapter's live `im.message.receive_v1` event, including the human sender and
matching message and chat IDs. The verified receipt is carried in memory to the
matching turn. CLI, replayed, batched, and automated turns remain ineligible,
even when they share a Feishu session or platform label. Missing, empty and
unrecognised origins also fail the gate.

Validation: `tools/check_turn_origin_patch.py` checks the version target, every patch
marker, the plugin's two gates and an offline behavioural proof (missing/unknown/non-`user`
origin → zero calls to the routing service; allow-listed human turn → exactly one). Exit 3
means drift: keep the router fail-closed/off until the patch is re-applied. Offline,
`tests/test_turn_boundary.py` (37 checks, groups A–G) covers the gate matrix, the
fail-closed paths, per-turn counting, concurrency isolation, content-free telemetry and
provenance in the record. See `docs/privacy-model.md` for the privacy statement and
`docs/shadow-mode.md` for what the record and the counters contain.

Hermes Agent is a Nous Research project. This repository provides an independent integration.

## Data flow (shadow)

```mermaid
sequenceDiagram
    participant U as User
    participant G as Hermes Gateway
    participant P as Router plugin
    participant W as Shadow worker
    participant E as Selected engine
    U->>G: turn
    G->>P: pre_api_request(user_message, turn_id, model, platform, turn_origin)
    P->>P: provenance gates (allow-listed platform AND turn_origin == "user")
    alt not a human-origin turn
        P->>P: count content-free, send nothing
    else human-origin turn (admitted)
        P->>P: redact + build dossier
        P->>W: enqueue (non-blocking)
        W->>E: Evaluate features or send one HTTP classification request
        E-->>W: Recommendation and scores
        W->>W: append telemetry record
    end
    P-->>G: None (request unchanged)
    G->>G: LLM call with the configured model
```

The user-visible path is `U → G → LLM`. The routing path is a side channel; the rejection
path is a local counter and nothing else.

Records identify the classifier with `decision_engine`, `decision_model` and
`score_kind`. `actual_model` identifies the model that answered the turn.
Flash and local scores are uncalibrated model self-scores (`self_report`).
Rules scores are heuristic (`heuristic`). Keep these separate from JEV
accuracy metrics when evaluating results.

## Failure containment

| Failure | Handling |
|---|---|
| Selected engine is unavailable or returns an error | Records a failed decision, without retrying via another engine. The turn continues. |
| HTTP 401/429/5xx | Classified `http_<code>`, turn unaffected |
| `http_403_organization_deactivated` | Keep shadow collection off until TypeSafe restores the organization, then retest. Changing the model does not clear this error. |
| Malformed or partial answer | Classified `malformed_*`, record rejected |
| Worker exception | Swallowed inside the worker thread |
| Queue saturation | Sample dropped (bounded queue, size 8) |
| Plugin exception | Swallowed; hook returns `None` |
| State resolution error | Resolves to `off` |
| Turn is not provably human (origin missing, empty, unknown or ≠ `user`) | Rejected before dossier construction; content-free counter; routing service never called |
| `JEV_ALLOWED_PLATFORMS` empty (the public default) | Nothing is observed until an operator names a platform |
| Core integration patch absent or drifted | Every turn lacks a usable origin → zero routing calls; `tools/check_turn_origin_patch.py` exits 3 |

### JEV access check

`python3 tools/check_jev_access.py` checks the legacy `jev` engine. It queries
TypeSafe’s model list by default. Flash access is outside its scope.
`--synthetic` also tests the routing endpoint with one fixed synthetic request
and may use credits. Either check can run with real-message collection off.

## Concurrency model (as analysed for future auto mode)

Findings from reading the gateway implementation, not assumptions:

- The gateway caches **one agent instance per session** (LRU-capped, idle-evicted), so
  an agent object is session-local rather than shared across sessions.
- A second message for the same routing key cannot slip past an in-flight turn: the
  in-flight marker is registered before any `await`.
- Two routing keys that resolve to the same session are still serialised by a
  per-session turn lease, so a session's turns do not overlap.
- Different sessions can run concurrently in different worker threads, each with its
  own agent instance.
- The runtime switched by a model change is an attribute of the agent instance
  (with an official restore primitive), not a global; provider clients are rebuilt
  per agent, and retries/fallback live above the client layer.

Consequence: a turn-scoped switch would be safe *by construction* provided it is
issued only for the session's own agent and always restored. This has **not** been
empirically tested under concurrent traffic, so auto mode remains disabled and the
required isolation is specified in `docs/auto-routing-design.md` rather than claimed.

The provenance boundary does not wait for that work: it is decided per turn and holds no
shared state beyond the per-turn de-duplication set, and group D of
`tests/test_turn_boundary.py` exercises a human turn and a background turn running
concurrently — one routing observation for the human turn, zero for the background turn.

## Why no proxy or parallel stack

A LiteLLM-style proxy in front of the gateway would (a) put every raw prompt of every
platform into a second component, (b) add a mandatory hop and a new single point of
failure, and (c) duplicate routing/credential logic that Hermes already owns. The
observer-hook design keeps the decision advisory, local and cheap to remove.
