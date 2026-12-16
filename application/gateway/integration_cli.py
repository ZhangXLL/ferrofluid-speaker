"""I6 public configuration, package plans and owned offline lifecycle demos."""
import argparse
import json
from pathlib import Path
import tempfile

from .agent_adapter import AgentError
from .integration_config import (load_config, default_config, to_document,
    export_config, migrate_document)
from .integration_health import health
from .integration_lifecycle import COUNTERS, FixtureLifecycle, diagnostic_event
from .integration_package import (PackageError, build_package, verify_package,
    install_plan, activate_package, rollback_package)

ROOT = Path(__file__).resolve().parents[1]
SCENARIOS = ('normal', 'conflict', 'missing_agent', 'permission', 'upgrade_failure', 'cancel')


def main(argv=None):
    args = arguments(argv)
    try:
        result = execute(args)
    except AgentError as exc:
        result = dict(status='rejected', reason=exc.code, live_enabled=False, **COUNTERS)
    except (OSError, ValueError) as exc:
        reason = str(exc) if isinstance(exc, PackageError) else 'integration_operation_failed'
        result = dict(status='rejected', reason=reason, live_enabled=False, **COUNTERS)
    print(json.dumps(result, ensure_ascii=False))
    return 1 if result.get('status') == 'rejected' or result.get('passed') is False else 0


def arguments(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--check-config', metavar='JSON')
    action.add_argument('--status', action='store_true')
    action.add_argument('--window', action='store_true')
    action.add_argument('--connection-window', action='store_true')
    action.add_argument('--demo', action='store_true')
    action.add_argument('--export', metavar='NEW_JSON')
    action.add_argument('--migrate', metavar='OLD_JSON')
    action.add_argument('--build-package', metavar='EMPTY_DIR')
    action.add_argument('--verify-package', metavar='PACKAGE')
    action.add_argument('--install-plan', metavar='PACKAGE')
    action.add_argument('--activate-candidate', metavar='PACKAGE')
    action.add_argument('--rollback-candidate', action='store_true')
    parser.add_argument('--config', default=str(ROOT/'gateway/integration.config.example.json'))
    parser.add_argument('--output', help='New migrated public config path')
    parser.add_argument('--target', help='Explicit caller-owned candidate deployment directory')
    parser.add_argument('--scenario', choices=SCENARIOS, default='normal')
    args = parser.parse_args(argv)
    if (args.install_plan or args.activate_candidate or args.rollback_candidate) and not args.target:
        parser.error('--target is required for candidate deployment operations')
    if args.migrate and not args.output:
        parser.error('--output is required for migration')
    return args


def execute(args):
    if args.demo:
        return rehearse(args.scenario)
    if args.window:
        from .integration_ui import open_window
        return dict(status='window_closed', result=open_window(args.config), live_enabled=False, **COUNTERS)
    if args.connection_window:
        from .integration_ui import open_connection_window
        return dict(status='connection_window_closed',result=open_connection_window(),live_enabled=False,**COUNTERS)
    if args.build_package:
        return dict(status='package_built', package=build_package(ROOT,args.build_package), **COUNTERS)
    if args.verify_package:
        return dict(status='package_verified', package=verify_package(args.verify_package), **COUNTERS)
    if args.install_plan:
        return dict(install_plan(args.install_plan,args.target), **COUNTERS)
    if args.activate_candidate:
        return dict(activate_package(args.activate_candidate,args.target), **COUNTERS)
    if args.rollback_candidate:
        return dict(rollback_package(args.target), **COUNTERS)
    if args.migrate:
        from .agents.hermes import strict_json
        config = migrate_document(strict_json(Path(args.migrate).read_text(encoding='utf-8-sig')))
        write_new(args.output, to_document(config))
        return dict(status='configuration_migrated', live_enabled=False, **COUNTERS)
    config = load_config(args.check_config or args.config)
    if args.check_config:
        return dict(status='configuration_valid', schema=config.schema,
            agent=config.agent, profile=config.profile, live_enabled=False, **COUNTERS)
    if args.export:
        write_new(args.export, export_config(config))
        return dict(status='configuration_exported', references_exported=False, live_enabled=False, **COUNTERS)
    return dict(health(config,package_root=ROOT), **COUNTERS)


def write_new(path, document):
    with Path(path).open('x', encoding='utf-8') as stream:
        json.dump(document, stream, ensure_ascii=False, indent=2)
        stream.write('\n')


def rehearse(scenario):
    config = default_config()
    with tempfile.TemporaryDirectory(prefix='ff-i6-demo-') as temp:
        root = Path(temp)
        if scenario in ('normal','conflict','cancel'):
            lifecycle = FixtureLifecycle()
            try:
                started = lifecycle.start()
                middle = lifecycle.start() if scenario == 'conflict' else lifecycle.status()
            finally:
                stopped = lifecycle.stop()
            passed = started['status'] == 'fixture_ready' and stopped['exit_confirmed']
            if scenario == 'conflict':
                passed = passed and middle['status'] == 'fixture_already_running'
            details = dict(start=diagnostic_event('start',started),
                middle=diagnostic_event('status',middle), stop=diagnostic_event('stop',stopped))
        elif scenario == 'missing_agent':
            details = health(config, package_root=root)
            passed = details['status'] == 'blocked' and any(r['code']=='missing_agent' for r in details['reasons'])
        elif scenario == 'permission':
            document = to_document(config)
            document['permissions']['device_actions'] = True
            from .integration_config import parse_config
            try:
                parse_config(document)
            except AgentError as exc:
                details = dict(status='rejected', reason=exc.code)
                passed = True
            else:
                details, passed = dict(status='unexpected_admission'), False
        else:
            package = root/'package'
            build_package(ROOT,package)
            deployment = root/'deployment'
            first = activate_package(package,deployment)
            before = (deployment/'current.json').read_bytes()
            (package/'gateway/integration_health.py').write_text('invalid candidate',encoding='utf-8')
            try:
                activate_package(package,deployment)
            except PackageError as exc:
                details = dict(status='upgrade_rejected', reason=str(exc), original=first['package_id'])
                passed = (deployment/'current.json').read_bytes() == before
            else:
                details, passed = dict(status='unexpected_activation'),False
        return dict(mode='i6_owned_offline_demo', scenario=scenario, passed=passed,
            details=details, live_enabled=False, **COUNTERS)


if __name__ == '__main__':
    raise SystemExit(main())
