#!/usr/bin/env python3
"""Offline regression tests for the Hermes Agent v1.1.2 turn-origin patch.

Run ``python tests/test_origin_112.py --hermes-root PATH_TO_CLEAN_V1.1.2``.
Only the affected source files are copied. The test applies the patch to that copy,
then executes the changed admission, dispatch and hook code with external dependencies
stubbed. The router's actual origin gate runs with dossier and network submission mocked.
"""

import argparse
import ast
import asyncio
import json
from contextlib import ExitStack, nullcontext, suppress
from contextvars import ContextVar, copy_context
from functools import partial
from importlib.util import module_from_spec, spec_from_file_location
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Lock
from types import ModuleType, SimpleNamespace
from typing import Any
import unittest
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
PATCH = ROOT / "patches/hermes-v1.1.2-turn-origin.patch"
FILES = (
    "agent/conversation_loop.py", "agent/turn_api_request.py", "agent/turn_origin.py",
    "gateway/run_turn_runner.py", "gateway/session_authority.py", "hermes_cli/oneshot.py",
)
HERMES_ROOT = None

AUTHORED = "What does this mean?"
MODEL_INPUT = (
    '[Replying to: "fixture prior message"]\n\n'
    "[System note: fixture local instructions]\n\n"
    "fixture plugin rewrite"
)
SDK_EVENT_MODULE = "lark_oapi.api.im.v1.model.p2_im_message_receive_v1"


class P2ImMessageReceiveV1(SimpleNamespace):
    """Offline stand-in for the SDK type that the Feishu WebSocket dispatcher instantiates."""


def load_function(path, name, *, owner=None, **dependencies):
    """Execute the selected upstream function without booting the Hermes gateway."""
    tree = ast.parse(path.read_bytes(), filename=str(path))
    if owner is not None:
        tree = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == owner)
    function = next(node for node in tree.body if getattr(node, "name", None) == name)
    scope = {"Any": Any, **dependencies}
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(path), "exec"), scope)
    return scope[name]


def event(*, sender_type="user", event_type="im.message.receive_v1", is_bot=False,
          body=None, raw_type="text", raw_class=P2ImMessageReceiveV1):
    if body is None:
        body = json.dumps({"text": AUTHORED})
    source = SimpleNamespace(
        platform=SimpleNamespace(value="feishu"), profile="", chat_id="oc_fixture",
        thread_id=None, user_id="ou_fixture", is_bot=is_bot,
    )
    return SimpleNamespace(
        source=source, message_id="om_fixture", internal=False, inherit_channel_pin=False,
        voice_consult=False, allow_gateway_control=True, turn_origin=lambda: None, _admission_raw=None,
        message_type=SimpleNamespace(value="text"), media_urls=[],
        raw_message=raw_class(
            header=SimpleNamespace(event_type=event_type),
            event=SimpleNamespace(
                sender=SimpleNamespace(sender_type=sender_type, sender_id=SimpleNamespace(open_id=source.user_id)),
                message=SimpleNamespace(chat_id=source.chat_id, message_id="om_fixture",
                                        message_type=raw_type, content=body),
            ),
        ),
    )


def agent(**overrides):
    return SimpleNamespace(**({
        "_oneshot_session": False, "platform": "feishu", "session_id": "test-session",
        "model": "stub-model", "provider": "stub-provider", "base_url": "", "api_mode": "",
        "max_tokens": 100, "tools": [], "_api_request_payload_for_hook": lambda kwargs: {},
    } | overrides))


class Origin112Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if HERMES_ROOT is None:
            raise unittest.SkipTest("set --hermes-root to a clean v1.1.2 checkout")
        if (HERMES_ROOT / "agent/turn_origin.py").exists():
            raise ValueError("The Hermes source already contains the origin patch.")
        work = Path(cls.enterClassContext(TemporaryDirectory(prefix="hermes-origin-112-")))
        cls.stock = work / "stock"
        cls.candidate = work / "candidate"
        for relative in FILES:
            if relative == "agent/turn_origin.py":
                continue
            for target in (cls.stock, cls.candidate):
                dest = target / relative
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(HERMES_ROOT / relative, dest)
        for options in (("--check",), ()):
            subprocess.run(["git", "apply", *options, str(PATCH)], cwd=cls.candidate, check=True)
        for relative in FILES:
            src = cls.candidate / relative
            compile(src.read_bytes(), str(src), "exec")

    def setUp(self):
        self.context = self.enterContext(ExitStack())
        self.context.enter_context(patch.dict(sys.modules))
        for name in ("agent", "approval", "gateway", "hermes_cli", "session_rules"):
            self.module(name, __path__=[])
        for package in ("lark_oapi", "lark_oapi.api", "lark_oapi.api.im",
                        "lark_oapi.api.im.v1", "lark_oapi.api.im.v1.model"):
            self.module(package, __path__=[])
        self.module(SDK_EVENT_MODULE, P2ImMessageReceiveV1=P2ImMessageReceiveV1)
        self.module("agent.oneshot_footprint", agent_is_oneshot=lambda owner: owner._oneshot_session)
        self.compaction = self.module(
            "session_rules.turns", is_compaction_summary_message=Mock(return_value=False),
            is_compression_continuation_marker=Mock(return_value=False),
        )
        self.module(
            "session_rules.display_kinds", MACHINERY_DISPLAY_KINDS={"internal_notification"},
            PRODUCER_NOTICE_DISPLAY_KINDS={"producer_notice"},
        )
        spec = spec_from_file_location("agent.turn_origin", self.candidate / "agent/turn_origin.py")
        self.origin = module_from_spec(spec)
        sys.modules[spec.name] = self.origin
        sys.modules["agent"].turn_origin = self.origin
        spec.loader.exec_module(self.origin)
        self.module("hermes_cli.oneshot", stamp_oneshot_origin=load_function(
            self.candidate / "hermes_cli/oneshot.py", "stamp_oneshot_origin"))
        self.aux = Mock(return_value=False)
        self.module("agent.auxiliary_hooks", begin_loop_aux_attempt=self.aux)
        self.module("agent.conversation_loop", _system_prompt_for_hooks=lambda *_: "")
        self.invoke_hook = Mock()
        self.module("hermes_cli.lifecycle", has_hook=lambda _: True, invoke_hook=self.invoke_hook)

    def module(self, name, **attributes):
        module = ModuleType(name)
        vars(module).update(attributes)
        sys.modules[name] = module
        parent, _, child = name.rpartition(".")
        if parent:
            setattr(sys.modules[parent], child, module)
        return module

    def hint(self, platform_event, **overrides):
        fields = dict(inbound_message_id="om_fixture", display_kind=None, scheduled_heartbeat=False)
        return self.origin.gateway_hint(platform_event, **(fields | overrides))

    def hook(self, owner, *, stock=False):
        source = (self.stock if stock else self.candidate) / "agent/turn_api_request.py"
        emit = load_function(source, "_fire_pre_api_request_hook", request_tools=lambda _, tools: tools)
        emit(owner, {"messages": [{"role": "system", "content": "fixture system JEV must ignore"}]}, [], [],
             messages=[{"role": "tool", "content": "fixture tool result"}], original_user_message=MODEL_INPUT,
             approx_tokens=4,
             total_chars=22, retry_count=0, api_call_count=1, api_request_id="fixture-api",
             api_start_time=0, effective_task_id="fixture-task", turn_id=None)

    def test_compatibility_check_rejects_unpatched_drift_and_wrong_revision(self):
        stamp = {"baseVersion": "1.1.2", "commit": "d8778557d325ba4ad5c7da02ec9717c7e7b72e66"}
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "candidate"
            shutil.copytree(self.candidate, root)
            version = root / "install-stamp.json"
            (root / "pyproject.toml").write_text('[project]\nversion = "1.0.6"\n')

            def check(expected):
                result = subprocess.run([sys.executable, "-B", str(ROOT / "tools/check_turn_origin_patch.py"),
                                         "--hermes-root", str(root)], capture_output=True, text=True)
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)

            check(3)
            version.write_text(json.dumps(stamp | {"commit": "other"}))
            check(3)
            version.write_text(json.dumps(stamp))
            check(0)
            authority = root / "gateway/session_authority.py"
            lines = authority.read_text(encoding="utf-8").splitlines(keepends=True)
            n = next(n for n, line in enumerate(lines) if "feishu_receipt = " in line)
            lines[n-1], lines[n] = lines[n], lines[n-1]
            authority.write_text("".join(lines), encoding="utf-8")
            check(3)
            shutil.copyfile(self.stock / "gateway/session_authority.py", authority)
            check(3)

    def test_router_only_submits_for_proven_patched_hook(self):
        self.context.enter_context(patch.dict(os.environ, {"JEV_ROUTER_ROOT": str(ROOT)}))
        self.context.enter_context(patch.object(sys, "path", [str(ROOT), *sys.path]))
        import plugin
        from router import config, dossier, outcome, shadow, skip_telemetry

        with (
            patch.object(plugin, "_resolve_mode", return_value="shadow"),
            patch.object(config, "allowed_platforms", return_value=("feishu",)),
            patch.object(config, "internal_markers", return_value=()),
            patch.object(dossier, "build", return_value=({"fixture": True}, {})) as build,
            patch.object(outcome, "start"),
            patch.object(outcome, "observe_request"),
            patch.object(shadow, "submit") as submit,
            patch.object(skip_telemetry, "bump") as bump,
        ):
            owner = agent()
            self.invoke_hook.side_effect = lambda name, **payload: plugin._on_pre_api_request(**payload)
            self.hook(owner, stock=True)
            self.assertNotIn("turn_origin", self.invoke_hook.call_args.kwargs)
            self.hook(owner)
            self.assertEqual(self.invoke_hook.call_args.kwargs["turn_origin"], "unknown")
            # A human label without verified text never falls back to a composite prompt.
            plugin._on_pre_api_request(platform="feishu", turn_origin="user", user_message=MODEL_INPUT)
            proof = self.hint(event())
            with self.origin.bind_gateway_hint(owner, proof), self.origin.turn_origin(owner):
                with patch.object(self.origin, "verified_feishu_text", None):
                    self.hook(owner)
            build.assert_not_called()
            submit.assert_not_called()
            self.assertEqual([call.args[-1] for call in bump.call_args_list], ["missing_origin", "origin_not_user"])
            with self.origin.bind_gateway_hint(owner, proof), self.origin.turn_origin(owner):
                self.hook(owner)
            self.assertEqual(self.invoke_hook.call_args.kwargs["user_message"], MODEL_INPUT)
            self.assertNotIn(AUTHORED, self.invoke_hook.call_args.kwargs.values())
            build.assert_called_once_with(AUTHORED)
            submit.assert_called_once()
            self.assertEqual(submit.call_args.kwargs["turn_origin"], "user")

    def test_live_gateway_dispatch_binds_the_actual_hook(self):
        owner = agent()
        platform_event = event()
        turn_event = ContextVar("fixture_turn_event", default=platform_event)
        self.module("gateway.session_context", _SESSION_TURN_EVENT=turn_event)
        self.module("gateway.run", _wrap_current_message_with_observed_context=lambda msg, _: msg)
        gate = self.module("approval.gate", _lock=Lock(), _gateway_notify_cbs={},
                           register_gateway_notify=Mock(), unregister_gateway_notify=Mock())
        self.module("approval.clarify_gateway", clear_session=Mock())
        self.module("approval.context", set_current_session_key=Mock(), reset_current_session_key=Mock())
        self.module("gateway.run_turn_runner_approval_transport", approval_transport=lambda _: object())
        self.module("gateway.session_api_turn", api_execution=ContextVar("fixture_api_execution", default=None))
        self.module("gateway.session_results", execution_result=ContextVar("fixture_execution_result", default=None))
        self.module("agent.notification_presentation", notification_turn=lambda *a, **kw: nullcontext())
        self.module("gateway.response_filters", silence_allowed=lambda *_: False)
        self.module("agent.anthropic_credentials", capture_claude_code_refusal=lambda: nullcontext(lambda: False))
        self.module("gateway.hud_tab_turn", hud_tab_result=lambda *_: None)

        def run(message, **kwargs):
            with self.origin.turn_origin(owner, user_message=message):
                self.hook(owner)
            return {"result": "fixture"}

        owner.run_conversation = run
        ctx = SimpleNamespace(
            session_key="fixture-key", session_id="fixture-session", source=platform_event.source,
            title_user_message=None, persist_user_display_metadata=None, persist_user_display_kind=None,
            inbound_message_id="om_fixture", mute_notification_reply=False, reply_expected=True,
            scheduled_heartbeat=False,
        )
        runner = SimpleNamespace(
            _ctx=ctx, _native_image_run_message=lambda: "Synthetic fixture text", _opening_prelude=lambda *_: None,
        )
        dispatch = load_function(
            self.candidate / "gateway/run_turn_runner.py", "_run_conversation_with_approval", owner="TurnRunner",
            _reply_context_model_message=lambda msg, reply, persisted: (msg, persisted),
            _accepts_keyword=lambda *_: False, _apply_claude_code_refusal_if_applicable=Mock(),
            turn_abandoned=lambda _: False, Platform=SimpleNamespace(LOCAL=object()), suppress=suppress,
        )
        verified = []
        copied_context = []

        def observe(*args, **kwargs):
            verified.append(self.origin.verified_feishu_text())
            copied_context.append(copy_context())

        self.invoke_hook.side_effect = observe
        for inbound_id, expected in (("om_fixture", "user"), ("om_other", "unknown")):
            with self.subTest(inbound_id=inbound_id):
                ctx.inbound_message_id = inbound_id
                self.assertEqual(dispatch(runner, owner, [], None, None, None), {"result": "fixture"})
                self.assertEqual(self.invoke_hook.call_args.args, ("pre_api_request",))
                self.assertEqual(self.invoke_hook.call_args.kwargs["turn_origin"], expected)
                self.assertEqual(self.origin.current(owner), "unknown")
        self.assertEqual(gate.register_gateway_notify.call_count, 2)
        self.assertEqual(verified, [AUTHORED, None])
        for context in copied_context:
            self.assertIsNone(context.run(self.origin.verified_feishu_text))

    def test_unproven_bot_and_synthetic_feishu_are_rejected(self):
        for platform_event in (
            None, event(sender_type="bot"), event(sender_type="app"), event(sender_type=""),
            event(is_bot=True), event(event_type="im.message.reaction.created_v1"),
            event(event_type="card.action.trigger"), event(raw_class=SimpleNamespace),
            event(raw_type="file"), event(raw_type="post"),
            event(body='{"text":""}'), event(body='{"text":"   "}'), event(body='{"text":"@_user_1"}'),
            event(body='{"text":["not a string"]}'), event(body='{"text":"ok","attachment":"fixture"}'),
            event(body='{"text":"first","text":"second"}'), event(body='[["text","fixture"]]'),
            event(body='{corrupt content'),
        ):
            with self.subTest(event=platform_event):
                self.assertEqual(self.hint(platform_event), "unknown")
        platform_event = event()
        platform_event.allow_gateway_control = False
        self.assertEqual(self.hint(platform_event), "unknown")
        platform_event = event()
        platform_event.raw_message.event.sender.sender_id.open_id = "ou_different"
        self.assertEqual(self.hint(platform_event), "unknown")
        self.assertEqual(self.hint(event(), inbound_message_id="om_other"), "unknown")
        for field, value in (("media_urls", ["fixture"]), ("media_types", ["text/plain"]),
                             ("media_text_inlined", [True]), ("media_filenames", ["fixture.txt"]),
                             ("user_id", ""), ("message_type", SimpleNamespace(value="command"))):
            with self.subTest(field=field):
                platform_event = event()
                setattr(platform_event, field, value)
                self.assertEqual(self.hint(platform_event), "unknown")

    def test_automatic_work_and_compaction_override_origin(self):
        for field in ("internal", "inherit_channel_pin", "voice_consult"):
            with self.subTest(field=field):
                platform_event = event()
                setattr(platform_event, field, True)
                self.assertEqual(self.hint(platform_event), "internal_notification")
        platform_event = event()
        platform_event.turn_origin = lambda: "delegation_result"
        self.assertEqual(self.hint(platform_event), "internal_notification")
        self.assertEqual(self.hint(event(), scheduled_heartbeat=True), "internal_notification")
        self.assertEqual(self.hint(event(), display_kind="producer_notice"), "internal_notification")
        self.assertEqual(self.hint(event(), display_kind="unrecognized_kind"), "unknown")
        for overrides, expected in (
            ({"platform": "cron"}, "cron"), ({"platform": "subagent"}, "subagent"),
            ({"platform": "curator"}, "curator"), ({"platform": "api_server"}, "api_server"),
            ({"_turn_origin": "background_review"}, "background_review"),
            ({"_turn_origin": "plugin_fork:fixture"}, "unknown"),
            ({"_turn_origin": "user"}, "unknown"), ({"_oneshot_session": True}, "oneshot"),
        ):
            with self.subTest(agent=overrides):
                owner = agent(**overrides)
                with self.origin.bind_gateway_hint(owner, self.hint(event())), self.origin.turn_origin(owner) as origin:
                    self.assertEqual(origin, expected)
        owner = agent()
        self.compaction.is_compression_continuation_marker.return_value = True
        with self.origin.bind_gateway_hint(owner, self.hint(event())), self.origin.turn_origin(owner) as origin:
            self.assertEqual(origin, "compaction_continuation")

    def test_hints_are_one_shot_and_bound_to_the_exact_agent(self):
        owner, other = agent(), agent()
        with self.origin.bind_gateway_hint(owner, self.hint(event())):
            with self.origin.turn_origin(other) as label:
                self.assertEqual(label, "unknown")
            with self.origin.turn_origin(owner) as label:
                self.assertEqual(label, "unknown")
        with self.origin.bind_gateway_hint(owner, self.hint(event())):
            with self.assertRaisesRegex(RuntimeError, "simulated cancellation"):
                with self.origin.turn_origin(owner):
                    self.assertEqual(self.origin.current(owner), "user")
                    self.assertEqual(self.origin.current(other), "unknown")
                    self.assertIsNone(self.origin.verified_feishu_text())
                    with self.origin.request_hook(other):
                        self.assertIsNone(self.origin.verified_feishu_text())
                    with self.origin.request_hook(owner):
                        self.assertEqual(self.origin.verified_feishu_text(), AUTHORED)
                    raise RuntimeError("simulated cancellation")
            with self.origin.turn_origin(owner) as following:
                self.assertEqual(following, "unknown")
        self.assertEqual(self.origin.current(owner), "unknown")
        with self.origin.bind_gateway_hint(owner, "user"), self.origin.turn_origin(owner) as unproven:
            self.assertEqual(unproven, "unknown")

    def test_plugin_fork_keeps_the_upstream_auxiliary_hook_boundary(self):
        owner = agent()
        self.aux.return_value = True
        with self.origin.bind_gateway_hint(owner, self.hint(event())), self.origin.turn_origin(owner):
            self.hook(owner)
        self.aux.assert_called_once()
        self.invoke_hook.assert_not_called()

    def test_native_admission_passes_only_live_receipts_and_preserves_existing_raw_lane(self):
        platform_event = event()
        ref = SimpleNamespace(session_id="fixture-session")
        payload = {"native_text_v1": {"event": {"message_id": platform_event.message_id}}}
        rewrite = Mock(return_value=None)
        self.module("gateway.session_envelope", prepare_native=AsyncMock(return_value=payload),
                    restore_native_source=lambda _: platform_event.source)
        self.module("gateway.session_moa_turn", stamp_moa_turn=Mock())
        self.module("gateway.session_retry_admission", take=rewrite)
        private = Mock(return_value=False)
        self.module("gateway.session_private_reply", asked_privately=private)
        self.module("gateway.session_ingress_media", _lease_scope=ContextVar("test_lease", default=None))

        async def write(_owner, action, **callbacks):
            # Execute the function bound for the write, through the same keyword arguments.
            return await action()

        adapter_slot = Mock(return_value=object())
        owner = SimpleNamespace(
            runner=SimpleNamespace(_adapter_for_source=adapter_slot), _require_admission_open=Mock(),
            _publish_route=lambda source, *ignored: ref, _reserve_route=AsyncMock(return_value=()),
            _admit_native_write=AsyncMock(side_effect=lambda **fields: fields),
        )
        admit = load_function(self.candidate / "gateway/session_authority.py", "_admit_native",
                              owner="SessionAuthority", tracked_write=write, partial=partial,
                              authority_persistence=lambda _: None, native_write_started=ContextVar("test_write"))

        receipt = asyncio.run(admit(owner, platform_event))
        self.assertIsInstance(receipt["owner_raw"], self.origin.FeishuReceipt)
        self.assertIs(receipt["raw"], platform_event.raw_message)
        self.assertNotIn("owner_raw", receipt["payload"]["native_text_v1"])

        rewrite.return_value = object()
        self.assertIsNone(asyncio.run(admit(owner, platform_event))["owner_raw"])
        rewrite.return_value = None
        private.return_value = True
        self.assertIsNone(asyncio.run(admit(owner, platform_event))["owner_raw"])

        class RawLaneAdapter:
            def claim_admission_turn(self):
                pass

        adapter_slot.return_value = RawLaneAdapter()
        self.assertIs(asyncio.run(admit(owner, platform_event))["owner_raw"], platform_event.raw_message)

    def test_claimed_batches_resumes_and_restart_replay_cannot_take_live_proof(self):
        original = event()
        proof = self.origin.feishu_admission_receipt(original)
        restored = event()
        restored.raw_message = None

        async def execute(owner, _ref, _live, row, **kwargs):
            # The durable row may be claimed before its process-local receipt is published.
            restored._admission_raw = owner.late_receipt
            target = agent()
            with self.origin.bind_gateway_hint(target, self.hint(restored)), self.origin.turn_origin(target):
                with self.origin.request_hook(target):
                    return self.origin.verified_feishu_text()

        self.module("gateway.session_settlement_recovery", run_claimed_admission=execute)
        claim = load_function(self.candidate / "gateway/session_authority.py", "_run_claimed",
                              owner="SessionAuthority")
        owner = SimpleNamespace()
        for raw, batch, resume, result in (
            (proof, (), None, AUTHORED), (proof, ("fixture-sibling",), None, None),
            (proof, (), {"restart": True}, None), (None, (), None, None),
        ):
            with self.subTest(batch=batch, resume=resume, result=result):
                owner.late_receipt = raw
                row = {"admission_id": "fixture-claim", "batch_ids": batch}
                self.assertEqual(asyncio.run(claim(owner, None, None, row, resume=resume)), result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--hermes-root", type=Path, required=True, help="clean Hermes Agent v1.1.2 source directory")
    options, unittest_args = parser.parse_known_args()
    HERMES_ROOT = options.hermes_root.resolve()
    unittest.main(argv=[sys.argv[0], *unittest_args])
