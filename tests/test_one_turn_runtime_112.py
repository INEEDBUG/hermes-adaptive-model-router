#!/usr/bin/env python3
"""Exercise the stock Hermes Agent v1.1.2 one-turn route without running Hermes.

Use --hermes-root for a clean upstream checkout or --archive for the source tarball.
The test parses and executes selected upstream definitions in memory.
"""

import argparse
import ast
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path, PurePosixPath
import sys
import tarfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch


CLI_TURN = "gateway/session_cli_turn.py"
TURN_RUNNER = "gateway/run_turn_runner.py"
SOURCE_PATHS = (CLI_TURN, TURN_RUNNER)
SOURCES = None


def read_sources(hermes_root, archive):
    if hermes_root is not None:
        return {name: (hermes_root / name).read_bytes() for name in SOURCE_PATHS}
    found = {}
    with tarfile.open(archive, "r|*") as stream:
        for entry in stream:
            parts = PurePosixPath(entry.name).parts
            if not entry.isfile() or len(parts) not in (2, 3):
                continue
            name = "/".join(parts[-2:])
            if name in SOURCE_PATHS:
                if name in found or entry.size > 512 * 1024:
                    raise ValueError(f"duplicate or oversized source member: {name}")
                with stream.extractfile(entry) as source:
                    found[name] = source.read()
                if len(found) == len(SOURCE_PATHS):
                    break
    if missing := set(SOURCE_PATHS) - found.keys():
        raise ValueError(f"archive is missing upstream sources: {', '.join(sorted(missing))}")
    return found


def parse_upstream(name):
    return ast.parse(SOURCES[name], filename=name)


def load_route_functions():
    wanted = {"cli_turn_scope", "_executing", "cli_turn", "one_turn_runtime", "one_turn_route",
              "turn_selects_route", "one_turn_reasoning"}
    definitions = [node for node in parse_upstream(CLI_TURN).body
                   if isinstance(node, ast.FunctionDef) and node.name in wanted]
    if {node.name for node in definitions} != wanted:
        raise ValueError("the expected Hermes v1.1.2 one-turn functions were not found")
    scope = {"contextmanager": contextmanager, "_cli_turn": ContextVar("test_cli_turn", default=None)}
    exec(compile(ast.Module(body=definitions, type_ignores=[]), CLI_TURN, "exec"), scope)
    return SimpleNamespace(**scope)


def module(name, **attributes):
    result = ModuleType(name)
    result.__dict__.update(attributes)
    return result


def runtime():
    return {
        "provider": "fixture-primary",
        "requested_provider": "fixture-primary",
        "base_url": "https://primary.invalid/v1",
        "api_key": "fixture-primary-credential",
        "api_mode": "chat_completions",
        "credential_pool": {"source": "fixture-primary"},
        "command": "fixture-primary-launcher",
        "args": ["fixture-primary-launcher-argument"],
        "request_overrides": {"fixture_primary_setting": True},
        "capabilities": {"fixture_primary_capability": True},
    }


def switched(**changes):
    return SimpleNamespace(**({
        "success": True,
        "target_provider": "fixture-selected",
        "new_model": "fixture-selected-model",
        "base_url": "https://selected.invalid/v1",
        "api_key": "fixture-selected-credential",
        "api_mode": "anthropic_messages",
        "request_overrides": {"fixture_selected_setting": True},
        "runtime_capabilities": {"fixture_selected_capability": True},
        "alias_endpoint_applied": False,
    } | changes))


class OneTurnRuntime112Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if SOURCES is None:
            raise unittest.SkipTest("set --hermes-root or --archive to Hermes Agent v1.1.2 source")

    def setUp(self):
        self.routes = load_route_functions()
        self.switch_model = Mock(return_value=switched())
        self.compatible_custom_providers = Mock(return_value=[{"name": "fixture-selected"}])
        self.turn = SimpleNamespace(_ctx=SimpleNamespace(inbound_message_id="fixture-current-turn",
                                    user_config={"providers": [{"name": "fixture-selected"}]}), _runner=object())
        self.modules = {
            "hermes_cli": module("hermes_cli", __path__=[]),
            "hermes_cli.config": module("hermes_cli.config",
                                        get_compatible_custom_providers=self.compatible_custom_providers),
            "hermes_cli.model_switch": module("hermes_cli.model_switch", switch_model=self.switch_model,
                                             model_derived_api_mode=Mock(return_value=None)),
            "hermes_cli.models": module("hermes_cli.models", normalize_opencode_base_url=Mock(),
                                       opencode_provider_family=Mock(return_value=None)),
            "gateway": module("gateway", __path__=[]),
            "gateway.session_authorities": module("gateway.session_authorities", active_authority=Mock()),
        }
        self.enterContext(patch.dict(sys.modules, self.modules))

    def test_cross_provider_uses_complete_target_route(self):
        base = runtime()
        before = deepcopy(base)
        override = {"model": "fixture-selected-model", "provider": "fixture-selected"}
        model, selected = self.routes.one_turn_runtime(override, "fixture-primary-model", base, {})
        self.assertEqual(model, "fixture-selected-model")
        self.assertEqual(selected, {
            "provider": "fixture-selected",
            "requested_provider": "fixture-selected",
            "base_url": "https://selected.invalid/v1",
            "api_key": "fixture-selected-credential",
            "api_mode": "anthropic_messages",
            "credential_pool": None,
            "command": None,
            "args": [],
            "request_overrides": {"fixture_selected_setting": True},
            "capabilities": {"fixture_selected_capability": True},
        })
        self.assertIsNot(selected["request_overrides"], self.switch_model.return_value.request_overrides)
        self.assertEqual(base, before)
        self.switch_model.assert_called_once_with(
            raw_input="fixture-selected-model", current_provider="fixture-primary",
            current_model="fixture-primary-model", current_base_url="https://primary.invalid/v1",
            current_api_key="fixture-primary-credential", is_global=False,
            explicit_provider="fixture-selected", user_providers=None,
            custom_providers=[{"name": "fixture-selected"}],
        )

    def test_missing_target_overrides_clears_primary_only_settings(self):
        self.switch_model.return_value = switched(request_overrides=None, runtime_capabilities=None)
        _, selected = self.routes.one_turn_runtime({"model": "fixture-model"}, "fixture-primary-model",
                                                  runtime(), {})
        self.assertEqual(selected["request_overrides"], {})
        self.assertEqual(selected["capabilities"], {})

    def test_cross_provider_inherits_primary_max_tokens(self):
        """Document a v1.1.2 carry-over risk without validating the cap for the target."""
        base = {**runtime(), "max_tokens": 321}
        model, selected = self.routes.one_turn_runtime(
            {"model": "fixture-selected-model", "provider": "fixture-selected"},
            "fixture-primary-model", base, {},
        )
        self.assertEqual((model, selected["provider"]), ("fixture-selected-model", "fixture-selected"))
        self.assertEqual(selected["max_tokens"], 321)
        self.assertIsNot(selected, base)

    def test_same_provider_keeps_session_endpoint_and_pool(self):
        self.switch_model.return_value = switched(target_provider="fixture-primary")
        base = runtime()
        model, selected = self.routes.one_turn_runtime(
            {"model": "fixture-selected-model", "provider": "fixture-primary"},
            "fixture-primary-model", base, {},
        )
        self.assertEqual(model, "fixture-selected-model")
        self.assertIsNot(selected, base)
        self.assertEqual(selected, base)
        self.assertIs(selected["credential_pool"], base["credential_pool"])

    def test_explicit_alias_endpoint_does_not_keep_same_provider_credentials(self):
        self.switch_model.return_value = switched(target_provider="fixture-primary", alias_endpoint_applied=True)
        _, selected = self.routes.one_turn_runtime(
            {"model": "fixture-alias"}, "fixture-primary-model", runtime(), {},
        )
        self.assertEqual(selected["base_url"], "https://selected.invalid/v1")
        self.assertEqual(selected["api_key"], "fixture-selected-credential")
        self.assertIsNone(selected["credential_pool"])

    def test_route_is_bound_to_the_current_admission(self):
        base = runtime()
        self.assertEqual(self.routes.one_turn_route(self.turn, None, "fixture-primary-model", base),
                         ("fixture-primary-model", base))
        with self.routes.cli_turn_scope("fixture-current-turn", {
            "model_override": {"model": "fixture-selected-model", "provider": "fixture-selected"},
        }):
            model, selected = self.routes.one_turn_route(self.turn, None, "fixture-primary-model", base)
            self.assertEqual((model, selected["provider"]), ("fixture-selected-model", "fixture-selected"))
            followup = SimpleNamespace(_ctx=SimpleNamespace(inbound_message_id="fixture-followup"))
            model, selected = self.routes.one_turn_route(followup, None, "fixture-primary-model", base)
            self.assertEqual(model, "fixture-primary-model")
            self.assertIs(selected, base)
        model, selected = self.routes.one_turn_route(self.turn, None, "fixture-primary-model", base)
        self.assertEqual(model, "fixture-primary-model")
        self.assertIs(selected, base)
        with self.routes.cli_turn_scope("fixture-current-turn", {}):
            self.assertIs(self.routes.one_turn_route(self.turn, None, model, base)[1], base)
        self.switch_model.assert_called_once()

    def test_interleaved_admissions_isolate_routes_and_restore_after_cancellation(self):
        base = runtime()
        before = deepcopy(base)
        first = self.turn
        second = SimpleNamespace(_ctx=SimpleNamespace(inbound_message_id="fixture-other-turn",
                                 user_config={}), _runner=object())
        self.switch_model.side_effect = lambda **kwargs: switched(
            target_provider=kwargs["explicit_provider"], new_model=kwargs["raw_input"],
        )

        def route(turn):
            return self.routes.one_turn_route(turn, None, "fixture-primary-model", base)

        def assert_base(turn):
            model, selected = route(turn)
            self.assertEqual(model, "fixture-primary-model")
            self.assertIs(selected, base)

        async def exercise():
            first_ready, second_ready = asyncio.Event(), asyncio.Event()
            finish = asyncio.Event()

            async def run(turn, other, ready, suffix):
                admission_id = turn._ctx.inbound_message_id
                override = {"model": f"fixture-model-{suffix}", "provider": f"fixture-provider-{suffix}"}
                try:
                    with self.routes.cli_turn_scope(admission_id, {"model_override": override}):
                        ready.set()
                        model, selected = route(turn)
                        self.assertEqual((model, selected["provider"]), (override["model"], override["provider"]))
                        assert_base(other)
                        await finish.wait()
                        model, selected = route(turn)
                        self.assertEqual((model, selected["provider"]), (override["model"], override["provider"]))
                        assert_base(other)
                finally:
                    # Check from within this task. The parent's ContextVar is independent.
                    assert_base(turn)
                    assert_base(other)

            cancelled = asyncio.create_task(run(first, second, first_ready, "first"))
            completed = asyncio.create_task(run(second, first, second_ready, "second"))
            try:
                await asyncio.wait_for(asyncio.gather(first_ready.wait(), second_ready.wait()), timeout=5)
                cancelled.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await cancelled
                self.assertFalse(completed.done())
                finish.set()
                await completed
            finally:
                for task in (cancelled, completed):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(cancelled, completed, return_exceptions=True)

            assert_base(first)
            assert_base(second)

        asyncio.run(exercise())
        self.assertEqual(base, before)
        self.assertCountEqual(
            [call.kwargs["explicit_provider"] for call in self.switch_model.call_args_list],
            ["fixture-provider-first", "fixture-provider-second", "fixture-provider-second"],
        )

    def test_resolution_failure_leaves_input_and_next_turn_unchanged(self):
        self.switch_model.return_value = SimpleNamespace(success=False, error_message="fixture resolution failure")
        base = runtime()
        before = deepcopy(base)
        with self.assertRaisesRegex(RuntimeError, "fixture resolution failure"):
            with self.routes.cli_turn_scope("fixture-current-turn", {
                "model_override": {"model": "fixture-unavailable-model", "provider": "fixture-selected"},
            }):
                self.routes.one_turn_route(self.turn, None, "fixture-primary-model", base)
        self.assertEqual(base, before)
        model, selected = self.routes.one_turn_route(self.turn, None, "fixture-primary-model", base)
        self.assertEqual(model, "fixture-primary-model")
        self.assertIs(selected, base)
        self.switch_model.assert_called_once()

    def test_gateway_calls_one_turn_route_before_agent_construction(self):
        class AgentConstructionReached(Exception):
            """Stop before creating an agent or reaching any provider."""

        # Use the complete upstream method. The fake scope below injects test
        # data directly and does not exercise Feishu admission or authorization.
        owner = next(node for node in parse_upstream(TURN_RUNNER).body
                     if isinstance(node, ast.ClassDef) and node.name == "TurnRunner")
        method = next(node for node in owner.body
                      if isinstance(node, ast.FunctionDef) and node.name == "_run_sync_scoped")
        scope = {"Platform": SimpleNamespace(LOCAL=object()), "logger": Mock(),
                 "time": SimpleNamespace(monotonic=lambda: 0.0)}
        exec(compile(ast.Module(body=[method], type_ignores=[]), TURN_RUNNER, "exec"), scope)
        run = scope["_run_sync_scoped"]

        imports = {
            "agent": module("agent", __path__=[]),
            "agent.primary_auth_fallback": module(
                "agent.primary_auth_fallback", take_pending_fallback=lambda: (None, None),
                take_pending_primary_auth_failure=lambda: None, route_snapshot=dict,
                failure_for_route=lambda failure, *_: failure, fallback_for_route=lambda pending, *_: pending,
            ),
            "gateway.run": module(
                "gateway.run", _current_max_iterations=lambda: 8, _normalize_empty_agent_response=Mock(),
                _reload_runtime_env_preserving_config_authority=Mock(), _sanitize_gateway_final_response=Mock(),
            ),
            "gateway.session_policy": module("gateway.session_policy", policy_for_source=lambda *_: None),
            "gateway.hosted_room_execution_policy": module(
                "gateway.hosted_room_execution_policy", current_room_execution_policy=lambda: None,
            ),
            "gateway.session_worker_construct": module("gateway.session_worker_construct", session_routing=Mock()),
            "gateway.session_api_turn": module(
                "gateway.session_api_turn", api_execution=ContextVar("fixture_api_execution", default=None),
                prepare_api_runtime=lambda model, runtime: (model, runtime),
            ),
            "gateway.session_cli_turn": module(
                "gateway.session_cli_turn", one_turn_route=self.routes.one_turn_route,
                turn_selects_route=self.routes.turn_selects_route, one_turn_reasoning=self.routes.one_turn_reasoning,
            ),
        }
        self.enterContext(patch.dict(sys.modules, imports))

        base = runtime()
        before = deepcopy(base)
        turn = self.turn
        turn._ctx.source = SimpleNamespace(platform=SimpleNamespace(value="feishu"))
        turn._ctx.session_key = "fixture-feishu-session"
        turn._ctx.message = "fixture Feishu message"
        turn._runner = SimpleNamespace(
            _resolve_session_agent_runtime=Mock(return_value=("fixture-primary-model", base)),
            _provider_routing={},
            _resolve_session_reasoning_config=Mock(return_value=None),
            _resolve_session_service_tier=Mock(return_value=None),
            _resolve_turn_agent_config=lambda message, model, runtime, *, tier: (model, runtime),
        )
        turn._combined_ephemeral_prompt = lambda: ""
        turn._setup_stream_consumer = Mock(return_value=(None, None, None, False))
        turn._resolve_turn_agent = Mock(side_effect=AgentConstructionReached)

        def route_sent_to_agent():
            with self.assertRaises(AgentConstructionReached):
                run(turn)
            (model, selected), platform = turn._resolve_turn_agent.call_args.args[:2]
            self.assertEqual(platform, "feishu")
            return model, selected

        model, selected = route_sent_to_agent()
        self.assertEqual(model, "fixture-primary-model")
        self.assertIs(selected, base)
        self.switch_model.assert_not_called()

        with self.routes.cli_turn_scope(turn._ctx.inbound_message_id, {
            "model_override": {"model": "fixture-selected-model", "provider": "fixture-selected"},
        }):
            model, selected = route_sent_to_agent()
            self.assertEqual((model, selected["provider"]), ("fixture-selected-model", "fixture-selected"))
            self.assertIsNot(selected, base)

        turn._ctx.inbound_message_id = "fixture-next-feishu-turn"
        model, selected = route_sent_to_agent()
        self.assertEqual(model, "fixture-primary-model")
        self.assertIs(selected, base)
        self.assertEqual(base, before)
        self.assertEqual(turn._resolve_turn_agent.call_count, 3)
        self.switch_model.assert_called_once()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--hermes-root", type=Path, help="clean Hermes Agent v1.1.2 source directory")
    source.add_argument("--archive", type=Path, help="Hermes Agent v1.1.2 source tarball")
    args, remainder = parser.parse_known_args()
    SOURCES = read_sources(args.hermes_root, args.archive)
    unittest.main(argv=[sys.argv[0], *remainder])
