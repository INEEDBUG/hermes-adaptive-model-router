# Hermes Adaptive Model Router

**English** · [简体中文](README.zh-CN.md)

**Compare model recommendations with what Hermes Agent actually runs.** A status check and a multi-file bug investigation may call for different models. In shadow mode the plugin records each recommendation while your configured model continues to answer.

![The active model receives the request. A separate redacted sample informs a recommendation without switching models.](docs/images/overview.svg)

Version-specific integration patches are available for **Hermes Agent v1.1.2** (`d8778557`) and legacy **v0.21.5**. Automatic model switching remains disabled.

> **Data sharing** · The setup below starts a fresh install with collection off. The public platform allowlist is empty. Enabling shadow collection sends a redacted, truncated fragment of each eligible message to **TypeSafe JEV**.

[Try offline](#try-offline) · [Enable shadow collection](#enable-shadow-collection) · [Production evidence](#production-evidence) · [Stop collection](#stop-collection)

| A turn reaches the gateway | What the plugin does |
| --- | --- |
| A person sends an eligible message on an allowed platform | Checks the turn’s origin and, if the turn passes the privacy checks, queues one routing observation. On v1.1.2 only verified live Feishu messages qualify. |
| A subagent, notification, background review, or continuation uses the same platform | Rejects the turn before constructing a dossier. Missing or unknown origins also fail this check. |
| JEV times out, returns an error, or the queue is full | Drops the decision or sample. The gateway continues executing the turn. |

## Try offline

Python 3.11 is the version used by CI. From a local checkout, run the standard-library tests below. They use no credentials, network access, or live Hermes installation.

```bash
git clone https://github.com/INEEDBUG/hermes-adaptive-model-router.git
cd hermes-adaptive-model-router

python3 tests/test_router.py
python3 tests/test_turn_boundary.py
python3 tests/test_state.py
```

To see what is recorded, open the [synthetic shadow record](examples/shadow-record.example.json) and [synthetic rejection counters](examples/skipped-turn-counters.example.json).

## Enable shadow collection

Keep collection off until the source check passes. Run these commands from the router repository root. For an existing deployment, see the [controlled convergence runbook](docs/controlled-production-convergence.md).

1. **Verify turn provenance.** For v1.1.2 (`d8778557`), use the [v1.1.2 patch](patches/hermes-v1.1.2-turn-origin.patch). If it is already applied, run only the final check.

   ```bash
   hermes_root=/path/to/hermes-agent
   patch_file="$PWD/patches/hermes-v1.1.2-turn-origin.patch"

   (cd "$hermes_root" && patch --dry-run --batch -N -p1) < "$patch_file" &&
   (cd "$hermes_root" && patch --batch -N -p1) < "$patch_file" &&
   python3 tools/check_turn_origin_patch.py --hermes-root "$hermes_root"
   ```

   The checker identifies v1.1.2 by the install stamp (`install-stamp.json`) or Git commit. The official tag’s `pyproject.toml` still reports `1.0.6`. Exit `0` confirms the source integration. On exit `3`, keep collection off and resolve the mismatch. Repeat the check after upgrading Hermes.

   The [v0.21.5 patch](patches/hermes-v0.21.5-turn-origin.patch) remains available for legacy installations. Its published diff omits the hunk header for the new `agent/turn_origin.py` file. Use the source checker to confirm a complete integration before enabling collection.

   On v1.1.2, only a verified live Feishu `im.message.receive_v1` event from a human sender can receive `turn_origin == "user"`. CLI, replayed, batched, and automated turns are rejected before any routing dossier is built.

2. **Install the plugin.** Set `HERMES_HOME` to the home used by the target gateway. Review the dry run before installing.

   ```bash
   export HERMES_HOME=/path/to/hermes-home

   ./tools/install_plugin.sh --hermes-home "$HERMES_HOME" --state-mode off --dry-run
   ./tools/install_plugin.sh --hermes-home "$HERMES_HOME" --state-mode off
   ```

   The [installer](tools/install_plugin.sh) copies the plugin, adds `JEV_ROUTER_ROOT` if missing, and uses the `hermes` CLI on `PATH` to merge `jev-shadow-router` into `plugins.enabled`. It backs up existing `.env` and `config.yaml` before changing them and stops if the relevant backup fails. The example passes `--state-mode off` explicitly because the installer otherwise initializes new state files in `shadow`. On reinstall, the installer preserves existing `mode.json` and `KILL` files byte-for-byte. Check the existing runtime mode before restarting.

3. **Configure and start shadow collection.** Follow the [config template](examples/config.example.env) for the target gateway’s environment or `.env`. Set `TYPESAFE_API_KEY` and list only verified routes in `JEV_AVAILABLE_ROUTES`. For v1.1.2, set `JEV_ALLOWED_PLATFORMS=feishu` if Feishu messages are approved for collection. [Check JEV access](#check-jev-access) while collection is off. Once the check passes, restart the gateway to load the plugin and configuration, then preview and enable shadow collection.

   ```bash
   python3 tools/init_state.py --dry-run
   python3 tools/init_state.py
   ```

   On v1.1.2, send a live Feishu message from a person and inspect the shadow telemetry under `$HERMES_HOME/logs/router` or your configured `JEV_LOG_DIR`. To summarize it, run `python3 tools/shadow_stats.py`.

### Check JEV access

Run `python3 tools/check_jev_access.py` to query TypeSafe’s model list. To test routing access as well, run `python3 tools/check_jev_access.py --synthetic`. This adds one fixed synthetic request and may use credits. You can run either check with real-message collection off.

If the check reports `http_403_organization_deactivated`, keep collection off. Retest routing access after TypeSafe restores the organization. Changing the model does not resolve this error. A shadow worker that receives this denial stops sending queued and future samples until the gateway restarts. It leaves the persisted collection setting unchanged.

### Runtime settings

The plugin reads `mode.json` in the state directory at runtime. A missing, unreadable, or invalid state file resolves to `off`. `ROUTER_MODE=shadow` is a library default and cannot start collection. For routing settings, environment values take precedence over `.env` and built-in defaults.

| Setting | Default | Use |
| --- | --- | --- |
| `JEV_ALLOWED_PLATFORMS` | Empty | Allowlist of messaging platforms. An empty list admits zero turns. |
| `JEV_AVAILABLE_ROUTES` | Empty | Routes verified for the deployment. Empty records `would_execute: null`. |
| `JEV_MODEL` | `jev-latest` | JEV model alias. |
| `JEV_MIN_CONFIDENCE` / `JEV_MIN_MARGIN` | `0.65` / `0.15` | Thresholds for the simulated recommendation, which favors the capable route when confidence or the probability margin is too low. |
| `JEV_TIMEOUT_SECONDS` | `3` | Timeout for the JEV request. |
| `JEV_INTERNAL_MARKERS` | Empty | Optional veto for messages that match configured anomaly markers. It cannot grant eligibility. |
| `JEV_STATE_DIR` / `JEV_LOG_DIR` | `$HERMES_HOME/jev_router/state` / `$HERMES_HOME/logs/router` | Runtime control files and telemetry, respectively. |

`init_state.py` writes `shadow` or `off` atomically. Auto intent in the state file can resolve only as far as shadow in the running plugin, even with `JEV_AUTO_APPROVED`, a valid lease, and a heartbeat. [State resolution](docs/shadow-mode.md) · [Auto-routing design](docs/auto-routing-design.md)

### Stop collection

At the default state path, create the `KILL` file for an effective stop on the next turn without restarting. If you set `JEV_STATE_DIR`, create the file there instead.

```bash
touch "$HERMES_HOME/jev_router/state/KILL"
```

The sentinel takes precedence over the state file and breaker. The initializer refuses to write while the sentinel is present. Resuming requires its deliberate removal. For a routine pause when the sentinel is absent, run `python3 tools/init_state.py --mode off`. [Failover and kill switch](docs/failover-and-kill-switch.md)

## What is sent and recorded

- **To TypeSafe JEV.** The sole admission hook, `pre_api_request`, checks the platform allowlist and requires `turn_origin == "user"`. On the first call of an eligible turn it builds a routing dossier from redacted, truncated message text, task and risk flags, and the configured routes. History, memory, tool output, and file contents are outside the dossier. Recognized private-key material triggers a local privacy fallback instead of transmission. Pattern-based redaction cannot guarantee confidentiality.
- **In local telemetry.** The bounded worker queue keeps the JEV call off the execution path. Shadow records contain route probabilities, timing, errors, task features, `actual_model`, and `would_execute`. Rejection counters carry only `date`, `platform`, `turn_origin`, `reason`, and `count`. Four outcome hooks record structural execution facts for turns already admitted by the routing hook. They cannot admit more turns or switch providers.
- **In aggregates.** [Shadow stats](tools/shadow_stats.py) reports route distributions, confidence, margin, latency, failures, and dossier-size buckets. A record counts as production traffic only when its session exists in the Hermes session database with a genuine messaging platform as the source. Manual tests, CLI one-shots, and fault injections are reported separately.

[Architecture](docs/architecture.md) · [Privacy model](docs/privacy-model.md) · [Outcome signals](docs/privacy-safe-outcome-signals.md) · [Security policy](SECURITY.md)

## Production evidence

The published observations below are historical v0.21.5 results.

| Check | Published result |
| --- | --- |
| Human-turn boundary | A live gateway recorded one observation for a human turn and zero for a subagent, internal notification, background review, or missing origin. [Shadow validation](docs/shadow-mode.md) |
| Provider integration | DeepSeek V4.1 Flash and MiMo V2.6 Pro were validated for text, reasoning, tools, multi-step loops, coding, and error paths. [Provider matrix](docs/provider-validation.md) |
| Fail-open behavior | Verified through injected failures and one observed real routing timeout. [Failover evidence](docs/failover-and-kill-switch.md) |
| Per-turn outcomes | On October 6, 2026, one natural human turn yielded one routing observation and one matching `turn-outcome-v1` record with `EXACT_PROSPECTIVE` linkage, using structural fields only. [Production closeout](docs/production-convergence-closeout-2026-10-06.md) |

The latest tagged release is [v0.2.0](https://github.com/INEEDBUG/hermes-adaptive-model-router/releases/tag/v0.2.0). `main` and the deployment documented on October 6 carry the untagged version **0.3.0**. The observed runtime was the public canonical shadow implementation at `922bd11aa3e019059acfc0195bf7dd1b24bc5e9c` (generation `canonical-922bd11`). The [earlier drift report](docs/production-reconciliation.md) describes the historical state.

**The sample is too small to estimate savings, speed or capacity.** Automatic provider switching requires further evidence and an empirical concurrency-isolation test. A future switching policy also needs actual conversation-context and prompt-cache signals. The current `dossier_token_estimate` measures the routing input, and a provider change can invalidate that provider’s prompt cache. [G1 shadow evidence](docs/g1-shadow-evidence-2026-10-06.md) · [Routing-quality evaluation](docs/routing-quality-evaluation.md) · [Roadmap issue](https://github.com/INEEDBUG/hermes-adaptive-model-router/issues/1)

## Development and validation

The [CI workflow](.github/workflows/ci.yml) runs offline suites, source-contract and deployment rehearsals, a state initializer dry run, and a secret scan of the tree and Git history. The secret scan exits `1` on findings and `3` if the scan is incomplete. Published counts include 39 offline router checks, 37 human-turn boundary checks, 26 kill-switch checks, 24 scanner-control checks, and 36 installer checks. The opt-in router suite reaches 46 checks with `RUN_LIVE_TESTS=1` and a configured credential. Credentials alone cannot trigger the live group.

Start with [the plugin hooks](plugin/__init__.py), [router configuration](router/config.py), and [synthetic examples](examples/config.example.env). The [deployment review](docs/deployment-review-2026-10-06.md) details the hook contract, rehearsals, and acceptance evidence.

## License and credits

[MIT](LICENSE). This is an independent integration for Hermes Agent by Nous Research. It is unaffiliated with Nous Research and contains no Hermes source tree.
