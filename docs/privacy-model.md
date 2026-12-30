# Privacy model

## Threat model

The selected decision engine determines where data goes. TypeSafe JEV and
DeepSeek Flash receive redacted text and task features. A `local` engine sends
its input only to an existing OpenAI-compatible chat service on IPv4 loopback
(`http://127.0.0.1:<port>/v1`), without a proxy or remote API key. The `rules`
engine uses derived features within the process and makes no HTTP request.
The plugin does not install a local inference service.

Assumed adversaries/risks:

1. The routing service (or anything on its path) reading private content.
2. Credential material leaking into a third-party request or into local logs.
3. Long-term memory or conversation history being shipped off-host as a side effect
   of "smart routing".
4. A routing outage being mistaken for an agent outage.

## Human-turn provenance boundary

> The router only observes human-origin turns. Internal, subagent, background and
> continuation turns are rejected before Routing Dossier construction.

Every engine is subject to the same provenance check. Only a verified human
turn on an allow-listed platform can produce a recommendation. Internal
notifications, background reviews, continuations and subagent turns are
rejected before the dossier is built.

The boundary is two gates, **both evaluated before a Routing Dossier is built**:

| # | Gate | Condition | Question it answers |
|---|---|---|---|
| 1 | Platform allowlist | `platform` ∈ `JEV_ALLOWED_PLATFORMS` | which platforms may ever be observed |
| 2 | Turn provenance (authoritative) | `turn_origin == "user"` | whether *this* turn is a human turn |

Failing either gate returns immediately: the `redact → dossier.build → shadow.submit`
chain is never entered — no text is redacted, no dossier is built, nothing is queued — and
the routing service is never reached.

The default `JEV_ALLOWED_PLATFORMS` is empty. On Hermes v1.1.2, a verified
live Feishu `im.message.receive_v1` event from a human sender can qualify when
`feishu` is on the allowlist. CLI, replayed, batched and automated turns are
ineligible. The native integration reads only the current text from the
Feishu WebSocket SDK event, with matching sender, chat and message identifiers.
The accessor expires when the request hook returns. Quoted history, adapter
instructions, media, and unverified payloads are excluded. On Feishu, both
Flash and the loopback HTTP engine require this v1.1.2 accessor.

New shadow states written by tools/init_state.py pin the selected engine.
If the configured destination changes, the plugin resolves the mode to off.
An already issued HTTP request may finish after a stop. Pending items are
checked again before dispatch. The local endpoint must itself be trusted
to run offline if no outside processing is desired.

### Why the platform allowlist alone is not a privacy boundary

Gate 1 answers "which platform", not "who spoke". An internal notification, a
background-review fork, a compaction continuation or a subagent turn can carry the same
platform label as a human message, because a fork inherits `platform` from the session that
spawned it — a background review of a Feishu conversation reports `platform=feishu`.
In historical v0.21.5 shadow validation, internal-notification and background-review turns both arrived
with `platform=feishu` and were stopped only by gate 2. Allow-listing a platform without
gate 2 would have admitted internal turns of that platform.

### Where the provenance label comes from

`turn_origin` is supplied structurally by the Hermes core before assembling the request.
Use the [v1.1.2 patch](../patches/hermes-v1.1.2-turn-origin.patch) or the
[legacy v0.21.5 patch](../patches/hermes-v0.21.5-turn-origin.patch). Defined origins include

`user`, `internal_notification`, `compaction_continuation`, `background_review`, `subagent`,
`oneshot`, `cron`, `curator`, `api_server`, `unknown`.

Message text is **never** used to decide `user`. A missing, empty or unrecognised origin is
rejected — never defaulted to `user` (fail-closed). One consequence is deliberate: if the
integration is absent (after a Hermes upgrade, for instance), *every* turn lacks the label
and *every* turn is rejected, so routing goes quiet instead of reverting to unconditional
observation. `tools/check_turn_origin_patch.py` verifies the version target, the patch
markers and the plugin's two gates, and proves the behaviour offline; exit 3 means drift —
keep the router fail-closed/off until the patch is re-applied, and never "fix" a missing
label by treating it as `user`.

### Correction to the v0.1.x wording

The v0.1.x documentation described an unpatched core. The strict provenance
gate introduced in v0.2.0 relies on the matching Hermes core patch.

### Optional defense in depth

`JEV_INTERNAL_MARKERS` is an **optional** anomaly detector (`'||'`-separated). If a turn's
origin says `user` but its text carries a configured internal marker, the turn is skipped
and counted as `invariant_violation`. It can only withhold eligibility, never grant it, and
it is never the boundary.

## Data minimisation

An eligible human turn can cause at most one extra HTTP classification
request. Remote requests may incur charges. The HTTP input can include

- the current turn only, after deterministic redaction, capped at 1,200 characters;
- boolean requirement flags: tool use, shell, coding, debugging, research, long context;
- boolean risk flags: destructive action, production change, sensitive-content detected;
- runtime counters: previous failures, verification failed;
- the advertised route list.

The dossier excludes

- conversation history or the session transcript;
- long-term memory / memory documents;
- tool output or file contents;
- credentials, tokens, API keys, connection strings;
- hostnames, internal addresses, device identifiers;
- the system prompt.

The dossier builder does not even receive those inputs: it is called with the current
user message as its only content argument, so the guarantee is structural rather than
a matter of remembering to filter.

An admitted human turn is also the only kind of turn that reaches that call. The two
provenance gates are evaluated first (`docs/architecture.md`), so a rejected turn never has
a dossier built for it — there is nothing to filter.

## Deterministic redaction

Redaction runs locally, before the dossier leaves the process. It uses no model and no
network, so it never transmits data outside the process and cannot become a leak channel
itself.

**Scope of the guarantee.** Redaction is a finite, documented rule set applied to text —
it is **not** a confidentiality guarantee and **not** a DLP control. Anything outside
those patterns travels as part of the sanitised turn text. Treat it as strong hygiene plus
a structural reduction of what leaves the host, not as certification.

| Kind | Pattern (summary) | Replacement |
|---|---|---|
| `private_key` | PEM private key blocks | `[REDACTED_PRIVATE_KEY]` (and marked unsafe) |
| `api_key` | `sk-`/`tp-`/`pk-`/`rk-` prefixed keys, `apikey_…` | `[REDACTED_KEY]` |
| `bearer` | `Bearer <token>` | `Bearer [REDACTED]` |
| `kv_secret` | `api_key`, `token`, `password`, `secret`, `credential`, … `: value` | `<key>=[REDACTED]` (key name kept for context) |
| `email` | e-mail addresses | `[REDACTED_EMAIL]` |
| `ipv4` / `ipv6` | IP literals | `[REDACTED_IP]` |
| `ssh_target` | `user@host` | `[REDACTED_CREDENTIAL]` |
| `long_token` | opaque strings ≥ 40 chars | `[REDACTED_TOKEN]` |

Every redaction increments a hit counter; the count (not the content) is recorded in
telemetry, which gives an operational signal without storing the secret.

The count is exact, and that is asserted offline: a `key=value` secret that matched twice in
the same turn used to be double-counted, and the v0.1.1 hardening commit fixed it — one
secret counts as one hit, three as three, with the redacted text byte-identical. v0.2.0
keeps that behaviour, so `redaction_count` can be compared across releases.

## Privacy fallback

Recognised private-key material blocks the decision request. The plugin
writes a local record with
`route = LOCAL_PRIVACY_FALLBACK` and the reason, and the turn proceeds with the
gateway's configured model. Fail-closed on privacy, fail-open on availability: the
two policies are deliberately kept apart.

## Logging discipline

- Telemetry has a fixed, tested field allow-list; adding a field that could carry
  content fails the test suite.
- The selected cloud engine’s credential is used in its authorization header,
  outside the decision payload and local telemetry.
- Credentials are read from the environment or a local `.env` file; they are never
  written back, echoed, or included in error output.
- Accepted shadow records carry the turn's provenance labels (`platform`,
  `turn_origin`) as bounded enumeration values — never the text that was used to
  decide them.
- Decision telemetry records `decision_engine`, `decision_model` and `score_kind`.
  Flash and local scores are uncalibrated model self-scores. Rules scores are
  heuristic. Analyse these apart from JEV accuracy metrics.
- The repository ships synthetic examples only. No production telemetry, session
  database or log is part of this project.

### Rejection counters (content-free)

A rejected turn must leave a trace, otherwise a silent misconfiguration is
indistinguishable from a busy deployment. That trace may not contain content either: it is
a JSON counter file whose entries carry only `date`, `platform`, `turn_origin`, `reason`
and `count`. A synthetic example is `examples/skipped-turn-counters.example.json`.

Banned in that telemetry: prompt text, message bodies, Routing Dossiers, tool input or
output, memory, the system prompt, session/turn/message ids, and credentials. Two
properties enforce that structurally rather than by convention:

- the write path takes **no message argument at all**, so it cannot receive turn content;
- every label is normalised to a bounded `[a-z0-9_-]` token, and an unknown reason collapses
  to a closed-vocabulary category — no free-form string can reach the file even if a caller
  passes one.

Reason categories: `allowlist_empty`, `missing_platform`, `platform_not_allowed`,
`missing_origin`, `origin_not_user`, `invariant_violation`, `other`.

## What a remote decision service can infer

A remote engine receives the redacted text and task features described above.
The service can also infer the timing and frequency of requests and the shape
of the tasks it classifies. The two provenance gates determine whether a turn
can produce a request. Pattern-based redaction remains limited to recognised
patterns in eligible content.

Set collection to `off` before changing engines and restart the gateway before
resuming. An engine error never sends the input to a second engine. For
engine configuration and the stop switch, see the [README](../README.md).

## What is implemented, validated and planned

- **Introduced in v0.2.0**: the two-gate admission check evaluated before dossier
  construction; the structural `turn_origin` label, supplied by the minimal Hermes
  v0.21.5 integration patch; content-free rejection counters; a platform allowlist whose
  public default is empty; the optional invariant marker detector; and
  `tools/check_turn_origin_patch.py` for integration drift.
- **Validated offline**: `tests/test_turn_boundary.py` — 37 checks in groups A–G (dual gate
  matrix, fail-closed paths, per-turn counting, concurrency isolation, content-free
  telemetry, anomaly detector, provenance carried into the shadow record). The drift
  checker's behavioural proof is offline as well: missing/unknown/non-`user` origin → zero
  calls to the routing service; allow-listed human turn → exactly one.
- **Historical v0.21.5 shadow validation** (sanitised summary):
  human turn → 1 routing decision; subagent → 0; internal notification → 0; background
  review → 0; missing/unknown origin → 0; concurrent user/background isolation → PASS;
  content-free rejection telemetry → PASS. The measurements cover the legacy
  JEV shadow path.
- **Planned, not present here**: automatic model switching. It is not implemented in this
  release; a state file that records `auto` is downgraded to `shadow` and audited as
  `auto_not_implemented`. The provenance boundary changes nothing about that.

Nothing above is a guarantee about content that matches no redaction pattern, and none of it
makes redaction a DLP control.

## Limitations

- Pattern-based redaction cannot recognise an arbitrary secret that matches no
  pattern. Treat it as strong hygiene, not as certification.
- Redaction replaces rather than masks, so a decision may see `[REDACTED_IP]` where an
  address would have provided context; that is accepted deliberately.
- The truncation boundary is fixed (1200 characters); a long turn is summarised for
  routing purposes only by its first part.
- The provenance guarantee is only as strong as the integration it rests on: `turn_origin`
  is decided by the patched Hermes core, and the decision is fail-closed by design. If the
  integration is missing or drifts, the effect is inertness — every turn rejected, no
  routing at all — never an unguarded fallback. It also means no observation until the patch
  is re-applied.
- Remote HTTP engines receive the redacted current-turn fragment for eligible
  turns. Redaction cannot guarantee confidentiality.
