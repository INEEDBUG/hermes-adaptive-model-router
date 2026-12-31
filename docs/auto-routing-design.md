# Auto routing design (not enabled)

**Decision for the v1.1.2 maintenance branch — keep automatic routing off.**
The observer has no switching authority. The state reader checks operator intent,
but `AUTO_IMPLEMENTED` remains false even with a valid approval, lease and heartbeat.
The experiments below are isolated from the gateway.

## What has been verified on v1.1.2

| Requirement | Evidence | Still needed before a limited trial |
|---|---|---|
| G0 / G0b | The origin suite applies the [version-specific patch](../patches/hermes-v1.1.2-turn-origin.patch) to the pinned sources. It checks that only live, verified Feishu text qualifies. | Run the integration checker on each deployment after upgrades. |
| G1 | The [200-case timing comparison](async-review.md) measures simulated agreement. It gives no credit to a correction after the decision. | Evaluate consecutive real human turns on the same generation and engine, actual route availability, context, prompt cache and outcomes. A routing dossier's length cannot stand in for conversation context. |
| G2 | The resolver rejects non-finite clocks, expired leases, stale or future heartbeats and unreadable stop markers. An isolated breaker exercise simulates two consecutive failures. | Verify the live breaker and heartbeat producer, approval and bounded lease. The failure count in the fixture is illustrative. |
| G3 | The [concurrency rehearsal](../tools/rehearse_turn_scope.py) covers contention, interruption, cancellation, cooldown, stale restore attempts and KILL under load. [Upstream runtime checks](../tests/test_one_turn_runtime_112.py) isolate native per-admission overrides. | Exercise the complete Feishu path with validated providers, session persistence, agent eviction, interruption, fallback and recovery on restart. |
| G4 | No execution changes. | Separate operator approval for a time-limited window after the preceding checks. |

### Native execution boundary

The pinned [turn runner](https://github.com/NousResearch/hermes-agent/blob/d8778557d325ba4ad5c7da02ec9717c7e7b72e66/gateway/run_turn_runner.py#L1675-L1724)
already resolves a [one-turn override](https://github.com/NousResearch/hermes-agent/blob/d8778557d325ba4ad5c7da02ec9717c7e7b72e66/gateway/session_cli_turn.py#L145-L189)
before building the agent. Its CLI scope is bound to a specific admission.
This does not give an observer a Feishu override. The observer receives an already
assembled request. A future bridge must preserve explicit operator choices, bind
one authenticated message before agent construction and reject batches, replay
and uncertain origins. Never turn a stored message field into approval.

The pinned resolver copies the runtime before replacing the provider. It can carry
the original `max_tokens` into the new runtime. Check target limits and the provider
actually used after fallback. The runner's local-viewer cleanup is conditional.
Verify the following turn, cached agent and persisted session independently.

Skipping the gateway's model sync alone cannot establish restoration. The
[usage writer](https://github.com/NousResearch/hermes-agent/blob/d8778557d325ba4ad5c7da02ec9717c7e7b72e66/persistence/sqlite/conversation/_store/usage.py#L168-L185)
can replace the stored route on the first accounted non-task call. In an
in-memory SQLite check of the pinned transaction, a session with zero prior
API calls adopted the first billed model and provider. With one prior call it
retained the original pair. Both incremental and absolute updates showed this
behavior. These are billing fields. A real resume test must establish which
route actually executes. Never rewrite billing history to force a preferred route.

Three different decisions are easy to conflate on v1.1.2.

1. Billing records show the provider attributed to a call. Verifying which
   endpoint handled it requires separate transport evidence.
2. The [resume projection](https://github.com/NousResearch/hermes-agent/blob/d8778557d325ba4ad5c7da02ec9717c7e7b72e66/persistence/gateway/routing.py#L201-L237)
   used by the CLI and TUI prefers a stored model and provider pair. In a temporary database reopened
   after the first accounted call, an explicit pair survived. A missing config
   inherited the billed pair. A legacy nested provider without a model could
   pair that provider with the billed model.
3. The [ordinary gateway resolver](https://github.com/NousResearch/hermes-agent/blob/d8778557d325ba4ad5c7da02ec9717c7e7b72e66/gateway/run_turn_prepare.py#L288-L399)
   checks the session override, channel and default configuration. With fixture
   credentials and no channel override, a fresh runner recovered an explicit
   session selection. When its provider was unavailable the runner used the
   default or its fallback and retained the stored selection. These checks
   exercised resolution only. The resume projection alone cannot establish
   what a Feishu turn will send.

Before a live trial, compare a new session and an established one. Exercise
primary rejection, fallback, cancellation and resumed turns. Check the actual
provider at the transport boundary and verify that restoring the primary works.
Matching the requested model or reusing an agent with the same construction
signature is insufficient evidence.

### Repeat the offline checks

Use Python 3.11 or newer and a clean checkout of Hermes Agent at
`d8778557d325ba4ad5c7da02ec9717c7e7b72e66` for the last two commands.

```sh
python3 tests/test_state.py
python3 tests/test_turn_scope.py
python3 tools/rehearse_turn_scope.py
python3 tests/test_origin_112.py --hermes-root "$HERMES_SRC"
python3 tests/test_one_turn_runtime_112.py --hermes-root "$HERMES_SRC"
```

The rehearsal uses synthetic route labels and temporary state. The upstream tests
use stubbed provider resolution. A simulated Feishu source runs the pinned turn
runner up to agent construction. A manually injected override selects a different
provider for one admission. The next admission resolves the baseline again.
This stops before actual agent creation, caching or a provider call. It does not
connect the Feishu receipt to an override. The remaining sections preserve the
original design.

### Interpreting an empty G1 sample

Keep the deployment generation, engine and observation window fixed. Check that
the deployment can read the log directory and that the Feishu source is connected.
Count decisions and terminal outcomes separately. Compare with aggregate inbound
message counts for the same window without exporting message bodies or identifiers.
Classify each case conservatively.

- No inbound messages and no matching records leave collection untested.
- Inbound messages without decisions require checking origin eligibility, privacy
  exclusions, queue saturation and delivery. Inbound counts alone do not prove
  that a turn qualified.
- Decisions without matching outcomes leave attribution unknown. Deduplicate and
  match exact turn correlations locally. Keep missing cache fields distinct from
  a measured zero. Analyze separate generations and engines independently.

Use the [quality analysis](routing-quality-evaluation.md) and
[outcome checks](privacy-safe-outcome-signals.md) on the matching cohort. No
synthetic case, fixture approval or single successful request can satisfy G1.

## Original v0.21.5 design and eligibility precondition

Any future automatic behaviour inherits the eligibility gates the shadow observer already
applies, evaluated before a Routing Dossier is built:

| Gate | Condition | Authority |
|---|---|---|
| 1 | `platform` in `JEV_ALLOWED_PLATFORMS` | operator policy: which platforms may be observed |
| 2 | `turn_origin == "user"` | authoritative — this is the privacy boundary |

The router only observes human-origin turns. Internal, subagent, background and continuation turns are rejected before Routing Dossier construction.

Gate 1 alone is not a boundary: an auxiliary call, a subagent run or a background job can
inherit the platform label of the session that spawned it (a fork inherits `platform` from
the session that created it). Such a turn can therefore **never** be routed automatically,
and gate 2 is not a heuristic the auto release may relax — it is a precondition for a
decision being taken at all. `turn_origin` is a structural label supplied by the gateway
(`patches/hermes-v0.21.5-turn-origin.patch`); it is never inferred from message text, and
the label is evaluated before routing, not interpreted.

A turn whose provenance can no longer be established stays **fail-closed**: a missing,
empty or unrecognised `turn_origin` is rejected, never defaulted to `user`. The concrete
consequence of a bad integration is therefore *no routing*, not routing everything — if the
label disappears, the safe states are `off` and "rejected", and a missing label must never
be "fixed" by assuming a human.

Shadow routing logic remains plugin-based, while strict human-turn provenance requires a minimal Hermes v0.21.5 turn_origin integration patch.

Built and tested against Hermes Agent v0.21.5. Hermes Agent is a Nous Research project; this repository is an independent plugin project with no affiliation to it.

## Insertion point

The shadow plugin uses an observer hook that cannot change a request. Automatic
routing needs a different seam: a **session-scoped, turn-scoped model override**
applied before the first LLM call of a turn and restored afterwards.

```mermaid
flowchart LR
    A[turn start] --> B[JEV decision]
    B --> C[session-scoped one-turn<br/>model override]
    C --> D[full agent loop]
    D --> E[finally: restore the<br/>session runtime]
```

Why this shape:

- It is **session-scoped** by construction: the override is stored per session, so two
  concurrent sessions cannot observe each other's route.
- It is **turn-scoped**: the runtime is restored at the end of the turn, including on
  the error path, so no later turn inherits a route it did not ask for.
- It reuses the runtime-resolution path the gateway already uses for operator-driven
  model selection, which means credentials, base URL, capability flags and request
  overrides for the target provider are resolved by existing code rather than
  reimplemented next to a plugin.

Alternatives considered:

| Approach | Verdict |
|---|---|
| Observer hook (`pre_api_request`) | Cannot change the model — correct for shadow, insufficient for auto |
| Request-level middleware (mutate the outgoing call) | Same provider only; cannot switch provider identity |
| Execution-level middleware (wrap the provider call) | Would require re-implementing streaming, tool-call assembly, retry/rotation, error shapes and accounting — rejected as a correctness risk; this project accepts exactly one narrow, checked core seam (turn provenance) instead of a re-implemented provider stack |
| Turn-scoped session override (chosen) | One narrow core seam; all existing provider machinery is preserved |

## Concurrency requirements

Before auto mode may be enabled, the following must hold — and must be shown, not
assumed:

1. A switch is only ever issued for the session's own agent instance; no shared object
   is mutated. (Analysed: the gateway caches one agent per session.)
2. A session's turns cannot overlap. (Analysed: an in-flight marker prevents a second
   message from entering the same turn, and a per-session lease serialises keys that
   map to the same session.)
3. A switch is always restored on every exit path, including exceptions, cancellation
   and interruption.
4. A per-session switch generation token prevents a stale restore from undoing a
   newer turn's switch.
5. No switching from auxiliary calls, sub-agents or background jobs — enforced
   structurally by the eligibility precondition above (gate 2), not by convention: those
   turns are rejected before a dossier exists, so there is nothing for an auto switch to
   act on.
6. A breaker disables the router after N consecutive failures.

Item 3 is the residual risk in the current analysis and is exactly why the override is
applied by the turn orchestration layer — which owns the turn's `finally` — rather
than by a hook that does not.

**Outstanding before enablement:** an empirical concurrent test with two sessions
switching simultaneously. Until it exists, the status is "safe by construction,
unproven under load".

## Sticky routing and hysteresis

Switching a provider is not free. The cost has three components:

1. **Prompt cache miss.** A provider caches the conversation prefix. Switching
   providers invalidates the cache on *both* sides — the new provider must reprocess
   the prefix uncached, and the old provider's cache goes cold, so per-turn switching
   can cost more than the routing saves. The direction of this effect is the design
   concern; its magnitude is a **prior observation that current public telemetry does
   not represent**, so no quantity is claimed here: neither the shadow record nor the
   stream telemetry carries a conversation-context or prompt-cache size (see
   "Not yet measurable" below, and the limitations listed in
   `docs/g1-shadow-evidence-2026-10-06.md`). Collecting those two signals is a
   prerequisite for evaluating this rule, not an optional extra.
2. **Runtime reconstruction.** A model change rebuilds the provider client and
   re-resolves reasoning/compression configuration for the new model; the session's
   cached agent for the previous route is discarded.
3. **Reasoning-artifact mismatch.** Some providers emit reasoning artifacts that
   cannot be reconstructed or replayed on another provider. A thread carrying such
   artifacts must not be moved mid-flight.

Therefore the router must be *sticky*: it keeps the current route unless a switch is
clearly justified.

Proposed decision rule (informative, not implemented):

```text
switch only if ALL of:
  confidence            >= 0.75            (above the shadow threshold)
  probability margin    >= 0.30
  challenger wins       >= 2 consecutive turns
  cooldown              >= 5 turns or >= 10 minutes since the last switch
  context size          < 20k tokens       (do not move a long thread)
  history               contains no provider-specific reasoning artifacts
  task class changed    (e.g. routine -> coding/debugging/architecture)
otherwise: keep the current route
```

Per-session state needed by the rule: current route, previous route, turns since the
last switch, rolling confidence/margin, context size estimate, provider failure count
and the last decision source. All of it is session-local.

**Not yet measurable.** `context size` in the rule above means the agent's live
conversation context, and the current telemetry does **not** measure it:
`dossier_token_estimate` describes the routing input only

— the sanitised dossier, not the agent's context or the provider's prompt cache. Real
context/cache sizes, and therefore the true switching cost, are runtime signals that a
future auto release has to collect before this rule can be evaluated on real traffic.
Until they are collected, the rule stays a design sketch and auto stays off.

## Observability before autonomy

The same telemetry that shadow mode produces is what a decision rule must be
evaluated on: how often the challenger wins by a large margin, how correlated the
task class is with the JEV choice, how often confidence sits near the threshold, and
how expensive the switches would have been. `would_execute` already records what auto
mode *would* have done, so the rule can be evaluated offline against real turns before any
of them is switched. The evaluation sample is **human-origin turns only** — the eligibility
precondition above — so the rule is tuned on the same traffic class the boundary admits, and
auxiliary or background turns neither inflate it nor mask it. It is deliberately restricted
to the routes the deployment configured in `JEV_AVAILABLE_ROUTES` (empty by default):
assuming a provider exists is exactly how an unvalidated route reaches production.

## Rollout gates

| Gate | Condition |
|---|---|
| G0 (now) | Shadow only; decisions recorded, execution unchanged |
| G0b (every Hermes upgrade) | `python3 tools/check_turn_origin_patch.py --hermes-root <checkout>` exits `0` |
| G1 | Real-traffic sample of **human-origin** turns large enough to evaluate the rule; distributions published |
| G2 | Explicit approval flag set; breaker, lease and heartbeat verified |
| G3 | Empirical concurrency test passes; kill switch exercised under load |
| G4 | Auto enabled for a bounded window (`auto_until`) with a fresh heartbeat, and sticky routing active |

Failure to satisfy any gate keeps the router in shadow mode.

**Historical v0.21.5 gate status (2026-10-06).** G0 passes (shadow only) and G0b passes (the provenance drift
check exits `0`). G1 is **INSUFFICIENT**: a content-free snapshot of real human-origin
traffic is published in `docs/g1-shadow-evidence-2026-10-06.md`, but that sample cannot yet
evaluate the rule above — 7 sampled days with an uneven day distribution, no longitudinal
consecutive-turn analysis, no conversation-context or prompt-cache signal, and a
production deployment whose `would_execute` semantics differ from this repository's
(`docs/production-reconciliation.md`). G2, G3 and G4 are not started, and automatic
switching remains off.

**The drift check is part of the upgrade procedure, not an optional extra.** The
provenance label this design depends on comes from a Hermes integration patch, so the
procedure is: upgrade, re-apply `patches/hermes-v0.21.5-turn-origin.patch`, restart the
gateway, then run `tools/check_turn_origin_patch.py` (version target, patch markers, plugin
gates, offline fail-closed proof). Exit `3` means drift — a stale patch, a patched core file
replaced upstream, or a plugin that no longer fails closed — and the router must stay
fail-closed/off until the patch is re-applied and the check exits `0`. Because rejection is
the failure mode, an unpatched gateway routes nothing rather than routing everything; it must
never be repaired by defaulting a missing origin to `user`.
