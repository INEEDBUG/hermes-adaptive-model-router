#!/usr/bin/env python3
"""Check the Hermes turn_origin integration this repository depends on.

    python3 tools/check_turn_origin_patch.py --hermes-root /path/to/hermes

Checks, in order:

1. identify the target from the inspected tree, never the checker's Python environment;
2. check the corresponding core integration (all patched hunks for 1.1.2);
3. the plugin still requires ``platform in JEV_ALLOWED_PLATFORMS`` **and**
   ``turn_origin == 'user'``;
4. behaviour, offline: a payload with no ``turn_origin``, and a payload whose origin is not
   ``user``, must both produce **zero** calls to the routing service, while an allow-listed
   human turn still produces exactly one.

Exit codes: ``0`` integration intact · ``3`` drift detected (stale patch, patched core gone,
or the plugin no longer fails closed).

On drift the router must stay fail-closed/off: the plugin already rejects any turn without a
``turn_origin`` label, so a Hermes upgrade that drops this integration cannot silently restore
unconditional routing — keep the plugin disabled (or the mode at ``off``) until the patch is
re-applied, and never "fix" it by defaulting a missing origin to ``user``.

Read-only: nothing here writes to the Hermes tree; the behavioural check uses a temporary
directory and stubs, so no routing service is contacted and no gateway is touched.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import importlib.util
import json
import os
import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
V112_COMMIT = 'd8778557d325ba4ad5c7da02ec9717c7e7b72e66'
PATCHES = {version: ROOT / 'patches' / f'hermes-v{version}-turn-origin.patch'
           for version in ('0.21.5', '1.1.2')}

# (relative path, marker introduced by the patch)
LEGACY_MARKERS = (
    ('agent/turn_origin.py', 'def current(agent)'),
    ('agent/turn_origin.py', 'ORIGINS = ('),
    ('agent/conversation_loop.py', 'turn_origin'),
    ('agent/turn_api_request.py', 'turn_origin=_turn_origin.current(agent)'),
    ('gateway/run_turn_runner.py', '_turn_origin_hint'),
    ('hermes_cli/oneshot.py', '_turn_origin.stamp('),
)
PLUGIN_MARKERS = (
    ("kwargs.get('turn_origin')", 'reads the provenance label from the payload'),
    ("origin != config._HUMAN_ORIGIN", "requires turn_origin == 'user'"),
    ('allowed_platforms()', 'applies the platform allowlist'),
    ('skip_telemetry.bump', 'counts rejections content-free'),
)

problems: list[str] = []
notes: list[str] = []


def tree_version(root: pathlib.Path) -> str | None:
    # v1.1.2 still ships pyproject.toml and dist-info reporting 1.0.6.
    stamp = root / 'install-stamp.json'
    if stamp.is_file():
        data = json.loads(stamp.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            return None
        if data.get('baseVersion') == '1.1.2' and data.get('commit') == V112_COMMIT:
            return '1.1.2'
        return '0.21.5' if data.get('baseVersion') == '0.21.5' else None
    if (root / '.git').exists():
        rev = subprocess.run(['git', 'rev-parse', '--verify', 'HEAD'], cwd=root,
                             capture_output=True, text=True, timeout=10)
        if rev.returncode == 0 and rev.stdout.strip() == V112_COMMIT:
            return '1.1.2'
    project = root / 'pyproject.toml'
    if project.is_file():
        import tomllib
        if tomllib.loads(project.read_text(encoding='utf-8')).get('project', {}).get('version') == '0.21.5':
            return '0.21.5'
    return None


def check_112_hunks(root: pathlib.Path, patch: pathlib.Path) -> None:
    """Check the patched side including context and order. No git executable needed on Docker."""
    sections = re.split(r'^diff --git .*$', patch.read_text(encoding='utf-8'), flags=re.M)[1:]
    paths = set()
    for section in sections:
        name = re.search(r'^\+\+\+ b/([a-z_]+/[a-z_]+\.py)$', section, flags=re.M)
        hunks = re.split(r'^@@ .*$', section, flags=re.M)[1:]
        if not name or not hunks:
            problems.append('invalid or incomplete v1.1.2 patch')
            continue
        rel = name.group(1)
        paths.add(rel)
        text = (root / rel).read_text(encoding='utf-8')
        start = 0
        for i, hunk in enumerate(hunks, 1):
            expected = '\n'.join(line[1:] for line in hunk.splitlines()[1:] if not line.startswith('-'))
            idx = text.find(expected, start)
            if not expected or idx < 0:
                problems.append(f'{rel}: patched hunk {i} absent or modified')
            start = idx + len(expected)
    if paths != {rel for rel, _ in LEGACY_MARKERS} | {'gateway/session_authority.py'}:
        problems.append('incomplete v1.1.2 patch file set')


def check_core(hermes_root: pathlib.Path) -> None:
    version = tree_version(hermes_root)
    if version not in PATCHES:
        problems.append('unknown or unsupported Hermes revision; expected v0.21.5 or pinned v1.1.2')
        return
    patch = PATCHES[version]
    notes.append(f'Hermes {version} / {patch.name}')
    if not patch.is_file():
        problems.append(f'missing patch {patch.name}')
        return
    if version == '1.1.2':
        check_112_hunks(hermes_root, patch)
        return
    for rel, marker in LEGACY_MARKERS:
        path = hermes_root / rel
        if not path.exists():
            problems.append(f'missing core file {rel}')
            continue
        if marker not in path.read_text(errors='replace'):
            problems.append(f'{rel}: marker {marker!r} absent (patch not applied, or drifted)')


def check_plugin() -> None:
    plugin = ROOT / 'plugin' / '__init__.py'
    if not plugin.exists():
        problems.append('plugin/__init__.py missing from this repository')
        return
    text = plugin.read_text(errors='replace')
    for marker, description in PLUGIN_MARKERS:
        if marker not in text:
            problems.append(f'plugin no longer {description} (marker {marker!r} absent)')


def check_behaviour() -> None:
    """Offline proof of the fail-closed contract, with the routing service replaced by a stub."""
    with tempfile.TemporaryDirectory(prefix='turn-origin-check-') as tmp:
        _probe(pathlib.Path(tmp))


def _probe(tmp):
    state_dir = tmp / 'state'
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / 'mode.json').write_text(json.dumps({'mode': 'shadow'}))
    os.environ.update({'JEV_LOG_DIR': str(tmp / 'logs'), 'JEV_STATE_DIR': str(state_dir),
                       'HERMES_HOME': str(tmp / 'home'), 'HERMES_ENV_PATH': str(tmp / 'home' / '.env'),
                       'JEV_ROUTER_ROOT': str(ROOT), 'JEV_SKIP_COUNTER_PATH': str(tmp / 'skips.json'),
                       'JEV_DECISION_ENGINE': 'jev',
                       'ROUTER_MODE': 'shadow', 'JEV_ALLOWED_PLATFORMS': 'feishu'})
    os.environ.pop('JEV_AUTO_APPROVED', None)
    sys.path.insert(0, str(ROOT))

    from router import config
    config._cache['at'] = 0
    config._cache['env'] = {}

    calls = {'dossier': 0, 'jev': 0}
    import router.dossier as dossier_mod
    import router.shadow as shadow_mod

    dossier_mod.build = lambda message: (calls.__setitem__('dossier', calls['dossier'] + 1) or
                                        ({'task': {}}, {'unsafe': False, 'hits': 0}))
    shadow_mod.submit = lambda *a, **k: (calls.__setitem__('jev', calls['jev'] + 1) or True)

    spec = importlib.util.spec_from_file_location('router_plugin_check', ROOT / 'plugin' / '__init__.py')
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)

    base = {'turn_id': 'check', 'api_call_count': 1, 'retry_count': 0,
            'user_message': 'synthetic check message', 'model': 'synthetic-model'}

    def probe(**overrides):
        calls['dossier'] = calls['jev'] = 0
        plugin._on_pre_api_request(**{**base, **overrides, 'turn_id': f"check-{overrides.get('turn_origin', 'none')}-{calls['jev']}"})
        return calls['dossier'], calls['jev']

    cases = [
        ({'platform': 'feishu'}, (0, 0), 'no turn_origin at all (integration absent)'),
        ({'platform': 'feishu', 'turn_origin': ''}, (0, 0), 'empty turn_origin'),
        ({'platform': 'feishu', 'turn_origin': 'unknown'}, (0, 0), 'unknown turn_origin'),
        ({'platform': 'feishu', 'turn_origin': 'background_review'}, (0, 0), 'background review fork'),
        ({'platform': 'feishu', 'turn_origin': 'internal_notification'}, (0, 0), 'internal notification'),
        ({'platform': 'subagent', 'turn_origin': 'subagent'}, (0, 0), 'subagent'),
        ({'platform': 'feishu', 'turn_origin': 'user'}, (1, 1), 'allow-listed human turn'),
    ]
    for overrides, expected, label in cases:
        got = probe(**overrides)
        if got != expected:
            problems.append(f'behaviour: {label} produced dossier/JEV {got}, expected {expected}')
    notes.append('behaviour: fail-closed for missing/unknown/non-user origins, one observation '
                 'for an allow-listed human turn')


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--hermes-root', default=os.environ.get('HERMES_ROOT') or str(pathlib.Path('~/hermes-agent').expanduser()),
                    help='path to the Hermes Agent checkout (default: $HERMES_ROOT or ~/hermes-agent)')
    args = ap.parse_args()
    hermes_root = pathlib.Path(args.hermes_root).expanduser()

    print('turn_origin integration check')
    print(f'  hermes root : {hermes_root}')
    if not hermes_root.exists():
        print('\n  RESULT: INCOMPLETE — the Hermes checkout was not found; pass --hermes-root, '
              'or set HERMES_ROOT.')
        print('  The router stays fail-closed while the integration cannot be verified.')
        return 3
    try:
        check_core(hermes_root)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        problems.append(f'cannot verify Hermes tree ({type(exc).__name__})')
    check_plugin()
    check_behaviour()

    for note in notes:
        print(f'  note        : {note}')
    if problems:
        print('\n  RESULT: DRIFT DETECTED')
        for problem in problems:
            print(f'    - {problem}')
        print('\n  Required action: keep the router fail-closed/off until this is resolved —\n'
              '  uninstall/disable the plugin (hermes config: plugins.enabled) or set the mode to\n'
              '  "off", apply the matching version-specific patch, restart the gateway, and\n'
              '  run this check again. A missing turn_origin must never be treated as "user".')
        return 3
    print('\n  RESULT: INTEGRATION INTACT (router may observe human turns only)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
