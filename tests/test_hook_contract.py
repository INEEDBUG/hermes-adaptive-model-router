#!/usr/bin/env python3
"""Offline suite: the deployment hook-contract gate (v0.3.0).

Run from the repository root::

    python3 tests/test_hook_contract.py
    python3 tests/test_hook_contract.py --hermes-root PATH_TO_CLEAN_V1.1.2

The suite builds a *fixture* Hermes source tree, so it proves the gate's behaviour hermetically
(and works on a CI runner that has no Hermes checkout). A clean v1.1.2 checkout supplied by
the caller is tested in a temporary copy before and after applying the repository patch.
CI pins that checkout to a commit. The fixture suite also checks two possible drifts:
a manifest that no longer matches ``register(ctx)``, and a version bump on one side only.

The gate is a source-compatibility gate, never a runtime validation: the suite asserts that it
reports ``LIVE_REQUEST = NO`` and ``CREDENTIALS_USED = NO`` and that it never touches a deployment
path.
"""
import argparse
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
TOOL = ROOT / 'tools' / 'check_outcome_hook_contract.py'
PINNED_112_FILES = (
    'agent/api_request_hooks.py', 'agent/conversation_loop.py', 'agent/turn_api_request.py',
    'agent/turn_finalizer.py', 'agent/turn_response_intake.py', 'agent/turn_observer_lifecycle.py',
    'gateway/run_agent_cache.py', 'gateway/run_turn_runner.py', 'gateway/session_authority.py',
    'hermes_cli/oneshot.py', 'hermes_cli/plugins.py',
)

REQUIRED_HOOKS = ('pre_api_request', 'post_api_request', 'api_request_error', 'post_llm_call',
                  'agent_loop_stopped', 'on_session_end')
LOAD_BEARING = {
    'pre_api_request': ('turn_id', 'api_request_id', 'api_call_count', 'retry_count', 'platform',
                        'turn_origin', 'model'),
    'post_api_request': ('turn_id', 'api_request_id', 'api_call_count', 'usage', 'finish_reason',
                         'api_duration', 'model'),
    'api_request_error': ('turn_id', 'api_request_id', 'api_call_count', 'retry_count',
                          'status_code', 'api_duration'),
    'post_llm_call': ('turn_id', 'model', 'platform'),
    'agent_loop_stopped': ('session_key',),
    'on_session_end': ('turn_id', 'interrupted', 'completed', 'failed'),
}

R = []
FAILS = []


def chk(name, cond, extra=''):
    R.append((name, bool(cond), extra))
    if not cond:
        FAILS.append(name)


def run_checker(hermes_root, *extra):
    return subprocess.run([sys.executable, '-X', 'utf8', '-B', str(TOOL), '--hermes-root',
                           str(hermes_root), '--repo-root', str(ROOT), *extra],
                          capture_output=True, text=True, encoding='utf-8')


def fire_site(hook, fields, indent='    '):
    body = ',\n'.join(f'{indent * 4}{f}={f}' for f in fields)
    return (f'{indent}from hermes_cli.lifecycle import invoke_hook as _invoke_hook\n'
            f'{indent}_invoke_hook(\n{indent * 2}"{hook}",\n{body},\n{indent})\n')


def build_fixture_tree(base: pathlib.Path, *, exact_stop=False, drop_fields=(), drop_hooks=(),
                       split_terminal=False, omit_registry_hook=False) -> pathlib.Path:
    """A minimal Hermes-shaped source tree carrying every fire site the gate requires."""
    (base / 'agent').mkdir(parents=True, exist_ok=True)
    (base / 'gateway').mkdir(parents=True, exist_ok=True)
    files = {
        'agent/turn_api_request.py': ['pre_api_request'],
        'agent/turn_response_intake.py': ['post_api_request'],
        'agent/api_request_hooks.py': ['api_request_error'],
        'agent/turn_finalizer.py': ['post_llm_call'],
        'gateway/run_agent_cache.py': ['agent_loop_stopped'],
    }
    if exact_stop:
        (base / 'agent' / 'turn_origin.py').write_text('def feishu_admission_receipt(event): pass\n')
        files['agent/turn_finalizer.py'].append('on_session_end')
    for rel, hooks in files.items():
        parts = []
        for hook in hooks:
            if hook in drop_hooks:
                continue
            fields = [f for f in LOAD_BEARING[hook] if f not in drop_fields]
            if hook == 'on_session_end' and split_terminal:
                parts.extend((fire_site(hook, fields[:2]), fire_site(hook, fields[2:])))
            else:
                parts.append(fire_site(hook, fields))
        (base / rel).write_text('def _fire(agent):\n' + ''.join(parts))
    # The dispatcher's own hook registry, so a missing hook is distinguishable from a missing file.
    (base / 'hermes_cli').mkdir(parents=True, exist_ok=True)
    declared = [h for h in REQUIRED_HOOKS if h != 'on_session_end' or not omit_registry_hook]
    (base / 'hermes_cli' / 'plugins.py').write_text(
        'VALID_HOOKS = {\n' + ''.join(f'    "{h}",\n' for h in declared) + '}\n')
    return base


def check_clean_tree(upstream: pathlib.Path, source: pathlib.Path):
    clean = not (upstream / 'agent/turn_origin.py').exists() and all(
        (upstream / name).is_file() for name in PINNED_112_FILES)
    chk('D0 all hook sources present and no existing origin patch', clean)
    if not clean:
        return
    for relative in PINNED_112_FILES:
        destination = source / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(upstream / relative, destination)
    old = run_checker(source)
    chk('D1 the unpatched source fails closed on turn_origin',
        old.returncode == 3 and json.loads(old.stdout)['MISSING_LOAD_BEARING_FIELDS']
        == [{'hook': 'pre_api_request', 'fields': ['turn_origin'], 'critical': ['turn_origin']}])

    turn_origin_patch = ROOT / 'patches' / 'hermes-v1.1.2-turn-origin.patch'
    for options in (['--check'], []):
        applied = subprocess.run(['git', 'apply', *options, str(turn_origin_patch)], cwd=source,
                                 capture_output=True, text=True)
        if applied.returncode:
            chk('D2 the repository patch applies cleanly to the pinned source', False, applied.stderr)
            return
    chk('D2 the repository patch applies cleanly to the pinned source', True)
    current = run_checker(source)
    chk('D3 the patched pinned source passes the turn-id terminal contract', current.returncode == 0)
    if current.returncode == 0:
        result = json.loads(current.stdout)
        terminal = result['HOOKS']['on_session_end']
        chk('D4 the real finalizer supplies all four terminal fields together',
            result['INTERRUPTION_CONTRACT'] == 'TURN_ID' and result['UPSTREAM_SESSION_END_DECLARED']
            and 'agent/turn_finalizer.py' in terminal['COMPLETE_FIRE_SITE_FILES']
            and set(terminal['REQUIRED_PRESENT']) == set(LOAD_BEARING['on_session_end']))
        chk('D5 the real response and error fire sites remain load-bearing',
            result['HOOKS']['post_api_request']['FILES'] == ['agent/turn_response_intake.py']
            and result['HOOKS']['api_request_error']['FILES'] == ['agent/api_request_hooks.py'])


def run_tests(tmp, upstream):

    # ---------------- A: a complete tree passes ----------------
    tree = build_fixture_tree(tmp / 'good')
    proc = run_checker(tree)
    chk('A0 the gate passes on a complete tree', proc.returncode == 0, proc.stderr[-300:])
    out = json.loads(proc.stdout) if proc.returncode == 0 else {}
    chk('A1 the gate declares what it is', out.get('MODE') == 'SOURCE_COMPATIBILITY_GATE'
        and out.get('LIVE_REQUEST') == 'NO' and out.get('CREDENTIALS_USED') == 'NO'
        and out.get('DEPLOYMENT_PATHS_TOUCHED') == 'NO'
        and 'NOT_RUNTIME_VALIDATION' in out, json.dumps(
            {k: out.get(k) for k in ('MODE', 'LIVE_REQUEST', 'CREDENTIALS_USED')}))
    chk('A2 every required hook is found and carries its load-bearing fields',
        out.get('REQUIRED_HOOKS_PRESENT') == 'YES' and out.get('LOAD_BEARING_FIELDS_PRESENT') == 'YES'
        and all(v['RESULT'] == 'PASS' for v in (out.get('HOOKS') or {}).values() if v['SOURCE_REQUIRED']),
        json.dumps(out.get('MISSING_LOAD_BEARING_FIELDS')))
    chk('A3 required and optional fields are distinguished',
        all('REQUIRED_FIELDS' in v and 'OPTIONAL_MISSING' in v
            for v in (out.get('HOOKS') or {}).values()))
    chk('A4 the content-bearing keys each handler must ignore are declared',
        (out.get('HOOKS') or {}).get('post_api_request', {}).get('CONTENT_BEARING_KEYS_TO_IGNORE')
        == ['response', 'assistant_message'])

    # ---------------- B: fail closed ----------------
    proc = run_checker(build_fixture_tree(tmp / 'no-origin', drop_fields=('turn_origin',)))
    chk('B1 a missing load-bearing field fails the gate', proc.returncode == 3, str(proc.returncode))
    b = json.loads(proc.stdout)
    chk('B2 the failing field is named', any(m['hook'] == 'pre_api_request'
                                            and 'turn_origin' in m['fields']
                                            for m in b['MISSING_LOAD_BEARING_FIELDS']),
        json.dumps(b['MISSING_LOAD_BEARING_FIELDS']))
    chk('B3 turn_origin is flagged as critical, not merely required',
        any('turn_origin' in m['critical'] for m in b['MISSING_LOAD_BEARING_FIELDS']),
        json.dumps(b['MISSING_LOAD_BEARING_FIELDS']))
    proc = run_checker(build_fixture_tree(tmp / 'no-retry', drop_fields=('retry_count',)))
    chk('B4 dropping retry_count fails too (attempt identity would collapse)', proc.returncode == 3)
    chk('B5 both affected hooks are reported',
        {m['hook'] for m in json.loads(proc.stdout)['MISSING_LOAD_BEARING_FIELDS']}
        == {'pre_api_request', 'api_request_error'},
        json.dumps(json.loads(proc.stdout)['MISSING_LOAD_BEARING_FIELDS']))
    proc = run_checker(build_fixture_tree(tmp / 'no-hook', drop_hooks=('agent_loop_stopped',)))
    chk('B6 a missing hook fails the gate', proc.returncode == 3)
    b7 = json.loads(proc.stdout)
    chk('B7 the missing hook is named, and any field report stays attributed to it',
        b7['MISSING_HOOKS'] == ['agent_loop_stopped']
        and {m['hook'] for m in b7['MISSING_LOAD_BEARING_FIELDS']} <= {'agent_loop_stopped'}
        and b7['HOOKS']['pre_api_request']['RESULT'] == 'PASS',
        json.dumps({'missing_hooks': b7['MISSING_HOOKS'],
                    'field_reports': [m['hook'] for m in b7['MISSING_LOAD_BEARING_FIELDS']]}))
    proc = run_checker(build_fixture_tree(tmp / 'no-session-key', drop_fields=('session_key',)))
    chk('B8 a legacy interruption hook without a session key fails',
        proc.returncode == 3 and any(item['hook'] == 'agent_loop_stopped'
                                    and 'session_key' in item['fields']
                                    for item in json.loads(proc.stdout)['MISSING_LOAD_BEARING_FIELDS']))
    proc = subprocess.run([sys.executable, str(TOOL), '--hermes-root', str(tmp / 'does-not-exist'),
                           '--repo-root', str(ROOT)], capture_output=True, text=True)
    chk('B9 an absent source tree is an error, never a pass', proc.returncode == 2, str(proc.returncode))

    # ---------------- C: gate selection and exact terminal status ----------------
    chk('C0 old source keeps the session-key contract without a new terminal payload',
        out.get('INTERRUPTION_CONTRACT') == 'LEGACY_SESSION_KEY'
        and out.get('HOOKS', {}).get('on_session_end', {}).get('RESULT') == 'NOT_REQUIRED')
    modern = run_checker(build_fixture_tree(tmp / 'modern', exact_stop=True,
                                            drop_hooks=('agent_loop_stopped',)))
    modern_report = json.loads(modern.stdout)
    chk('C0a patched 1.1.2 requires the exact-turn hook instead of the legacy stop',
        modern.returncode == 0 and modern_report['INTERRUPTION_CONTRACT'] == 'TURN_ID'
        and modern_report['UPSTREAM_SESSION_END_DECLARED'] is True
        and modern_report['HOOKS']['agent_loop_stopped']['RESULT'] == 'NOT_REQUIRED')
    for label, options in (
        ('missing', {'drop_hooks': ('on_session_end',)}),
        ('split', {'split_terminal': True}),
        ('unregistered-upstream', {'omit_registry_hook': True}),
    ):
        check = run_checker(build_fixture_tree(tmp / label, exact_stop=True, **options))
        chk(f'C0b {label} modern terminal contract fails closed', check.returncode == 3)

    # Manifest vs register(), and version consistency.
    manifest = re.findall(r'^\s*-\s*([a-z_]+)\s*$',
                          (ROOT / 'plugin' / 'plugin.yaml').read_text(), flags=re.M)
    registered = re.findall(r"register_hook\(\s*'([a-z_]+)'", (ROOT / 'plugin' / '__init__.py').read_text())
    chk('C1 the manifest declares exactly the six hooks',
        sorted(manifest) == sorted(REQUIRED_HOOKS), json.dumps(manifest))
    chk('C2 register() registers exactly the manifest set',
        sorted(set(registered)) == sorted(set(manifest)),
        json.dumps({'registered': sorted(set(registered)), 'manifest': sorted(manifest)}))
    chk('C3 no hook is registered twice',
        len(registered) == len(set(registered)), json.dumps(registered))
    proc = run_checker(tree)
    c = json.loads(proc.stdout)
    chk('C4 the gate reports the manifest/registration agreement',
        c['MANIFEST_HOOKS_MATCH_REGISTERED'] == 'YES'
        and c['REQUIRED_HOOKS_UNREGISTERED'] == []
        and c['REQUIRED_HOOKS_UNDECLARED_IN_MANIFEST'] == [], json.dumps(c['REGISTERED_HOOKS']))
    sys.path.insert(0, str(ROOT))
    import router
    manifest_version = re.search(r'^version:\s*"?([^"\s]+)"?',
                                 (ROOT / 'plugin' / 'plugin.yaml').read_text(), flags=re.M).group(1)
    chk('C5 the plugin manifest and the router package agree on one version',
        manifest_version == router.__version__,
        json.dumps({'plugin.yaml': manifest_version, 'router': router.__version__}))
    chk('C6 the gate reports version consistency rather than leaving it implicit',
        c['VERSION_CONSISTENCY'] == 'PASS', json.dumps(c['VERSIONS_OF_RECORD']))
    # The repository does tag releases (v0.1.0 .. v0.2.0), so the assertion is not "no tags exist" —
    # that would be false wherever tags were fetched. What must hold is that this round invented no
    # release: the current version is untagged and HEAD carries no tag.
    tags = subprocess.run(['git', 'tag', '--list'], cwd=ROOT, capture_output=True, text=True).stdout
    pointed = subprocess.run(['git', 'tag', '--points-at', 'HEAD'], cwd=ROOT, capture_output=True,
                             text=True).stdout.strip()
    chk('C7 the current version is deliberately untagged and HEAD carries no release tag',
        f'v{router.__version__}' not in tags.split() and pointed == '',
        json.dumps({'tags': tags.split(), 'pointed_at_head': pointed}))

    if upstream is not None:
        check_clean_tree(upstream, tmp / 'fixed-hermes-112')
    elif pathlib.Path('/opt/hermes').is_dir():
        installed = run_checker(pathlib.Path('/opt/hermes'))
        chk('D0 installed Hermes source passes the contract', installed.returncode == 0)
        if installed.returncode == 0:
            d = json.loads(installed.stdout)
            chk('D1 all required installed hooks have fire sites',
                all(d['HOOKS'][key]['FIRE_SITE_COUNT'] >= 1 for key in d['REQUIRED_HOOKS']))
            chk('D2 installed source has the expected API hooks',
                d['HOOKS']['pre_api_request']['FILES'] == ['agent/turn_api_request.py']
                and d['HOOKS']['post_api_request']['FILES'] == ['agent/turn_response_intake.py']
                and d['HOOKS']['api_request_error']['FILES'] == ['agent/api_request_hooks.py'])
    else:
        print('No Hermes source supplied or installed. Running fixture checks only.')

    print('=' * 74)
    print('deployment hook-contract gate — results')
    print('=' * 74)
    for name, ok, extra in R:
        print(f'  [{"PASS" if ok else "FAIL"}] {name}' + (f'  <- {extra}' if extra and not ok else ''))
    print(f'\n{len(R) - len(FAILS)}/{len(R)} passed')
    if FAILS:
        print('FAILED: ' + ', '.join(FAILS))
    return 1 if FAILS else 0


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--hermes-root', type=pathlib.Path)
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix='jev-hook-contract-') as scratch:
        return run_tests(pathlib.Path(scratch), args.hermes_root)


if __name__ == '__main__':
    raise SystemExit(main())
