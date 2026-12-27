"""Compose gateway inventory, planning and transaction effects behind the public CLI.

`install` registers or refreshes the gateway service: it reads the runtime target from the install
record, writes the launch agent, launcher, `state.json` and the Codex provider blocks, starts the service, confirms
readiness and writes the record's `service` section. After that commit, the state folder's `backups/` keeps
the five newest registrations and the one the record names. It copies no module: the service runs from the
runtime the installer publishes. `launcher` gives an existing job its named executable without
rewriting the provider configuration. `detach` unregisters the service the record names. Registration
requires Python 3.14+ with compression.zstd; detachment runs on Python 3.11+. Both take the installer's
lock when no installer holds it.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import urllib.request
import uuid

import context_gateway_inventory as inventory
import context_gateway_plan as planning
import context_gateway_platform as platform
import installed_payload
import runtime_resolver
import service_exec_spec
import state_retention
# The tests read the provider rendering, the markers and the native modules through this module.
from context_gateway_model import (GatewayBlocked, GatewayFailure, GatewayServiceError, LABEL, Request, TABLE_BEGIN,  # noqa: F401
    TABLE_END, TOP_BEGIN, TOP_END)
from context_gateway_plan import render_provider, remove_provider  # noqa: F401
from context_gateway_transaction import execute
from installer.config import APPLY_UNSET, resolve_apply_changes
from hook_definitions import PROVIDER  # noqa: F401

_write = platform.write
_service_state = platform.service_state
_start_service = platform.start
_ready = platform.ready
_record = platform.record_service


def _stop_service(domain):
    return platform.stop(domain, state=_service_state)


def _effects(home):
    return platform.Platform(write=_write, state=_service_state, stop=_stop_service, start=_start_service, ready=_ready,
                             record=lambda section: _record(home, section))


def _require_gateway_runtime():
    if sys.version_info < (3, 14):
        raise RuntimeError('The optional context gateway requires Python 3.14+ with compression.zstd')
    try:
        from compression import zstd
        probe = b'Ghost-ALICE gateway request codec'
        if zstd.decompress(zstd.compress(probe)) != probe:
            raise ValueError('codec round-trip failed')
    except (ImportError, AttributeError, ValueError) as exc:
        raise RuntimeError('The optional context gateway requires a working Python 3.14 compression.zstd codec') from exc


def _read_record(home):
    try:
        return installed_payload.read(Path(home) / '.ghost-alice') or {}
    except installed_payload.RecordError as exc:
        raise GatewayBlocked('The install record cannot be read: ' + str(exc)) from exc


def _runtime_root(record):
    """The folder of the runtime `_shared` target the latest publish wrote: where the service's code is."""
    found = installed_payload.latest_target(record, kind='runtime', name='_shared')
    if found is None:
        raise GatewayBlocked('Install Core first: the install record has no runtime target for the gateway to run from')
    return Path(found[0]).parent


def install(codex_dir, ledger_root, state_dir, launch_agent, claude_dir=None, *, apply_changes=APPLY_UNSET, confirm=APPLY_UNSET):
    apply_changes = resolve_apply_changes(apply_changes, confirm, default=True)
    _require_gateway_runtime()
    supplied = [codex_dir, ledger_root, state_dir, launch_agent]
    if claude_dir is not None:
        supplied.append(claude_dir)
    if sys.platform != 'darwin' or any(not Path(p).is_absolute() for p in supplied):
        raise GatewayBlocked('macOS and explicit absolute installation coordinates are required')
    home = Path.home()
    io = _effects(home)
    with platform.operation_lock(home, apply_changes=apply_changes):
        record = _read_record(home)
        service = record.get('service') if isinstance(record.get('service'), dict) else None
        request = Request('install', home, sys.platform, _runtime_root(record), Path(codex_dir), Path(ledger_root),
            Path(state_dir), Path(launch_agent), Path(claude_dir) if claude_dir is not None else None)
        observed = inventory.installation(request, io)
        prior = planning.validate_install(request, observed, service)
        if prior is None:
            with socket.socket() as listener:
                listener.bind(('127.0.0.1', 0))
                port = listener.getsockname()[1]
            scope = uuid.uuid4().hex
        else:
            port, scope = prior['port'], prior['scope']
        now = datetime.now(timezone.utc)
        launch_interpreter = str(runtime_resolver.stable_launch_path(Path(sys.executable)))
        plan = planning.install_plan(request, observed, prior, service, port=port, scope=scope,
            interpreter=launch_interpreter, stamp=now.strftime('%Y%m%dT%H%M%S%fZ'), now=now.isoformat(),
            domain=platform.service_domain(request.platform))
        result = execute(plan, io, apply_changes=apply_changes)
        if result.get('status') == 'installed':
            _keep_recent_backups(home, request.state_dir / 'backups')
        return result


def _keep_recent_backups(home, backups):
    """After a committed registration, keep the five newest backups and never the one the install record names;
    without a readable record nothing is removed."""
    try:
        service = (installed_payload.read(Path(home) / '.ghost-alice') or {}).get('service') or {}
    except installed_payload.RecordError:
        return
    recorded = service.get('config_backup')
    state_retention.apply('gateway-config-backups', backups, protect=[recorded] if recorded else [])


def _verify_registered_launcher(observed, service, io):
    state = observed.file(service['state_path'])
    linked = io.snapshot(state.resolved) if state.kind == 'symlink' else None
    return planning.validate_launcher(observed, service, linked_state=linked)


def verify_registered_launcher(observed, service, io):
    """Check the command against the recorded bytes without granting permission to replace a link."""
    prior, _ = _verify_registered_launcher(observed, service, io)
    return prior


def verify_registered_interpreter(observed, service, io) -> runtime_resolver.PythonRuntimeBinding:
    """Re-verify the registered gateway interpreter's Python 3.14+ / compression.zstd / isolated
    execution capability before stopping a live service."""
    state = observed.file(service['state_path'])
    linked = io.snapshot(state.resolved) if state.kind == 'symlink' else None
    existing_exe = planning.registered_interpreter(observed, service, linked_state=linked)
    return _verify_gateway_interpreter(existing_exe, source_label='registered')


def _safe_resolve_executable(raw: str | Path | None) -> Path | None:
    if not raw:
        return None
    try:
        path = Path(raw)
        return path.resolve() if path.is_absolute() else None
    except OSError:
        return None


_PROCESS_EXECUTABLE = _safe_resolve_executable(sys.executable)


def _probe_gateway_interpreter(exe: str | Path, *, consumer: str = 'gateway'):
    """Probe `exe` for Gateway compatibility, verifying the running interpreter in-process without a subprocess."""
    candidate = Path(exe)
    try:
        resolved = candidate.resolve()
        current_targets = {item for item in (_PROCESS_EXECUTABLE, _safe_resolve_executable(sys.executable)) if item is not None}
        same_as_current = candidate.is_absolute() and resolved in current_targets
    except OSError:
        same_as_current = False
    if same_as_current:
        if os.name == 'posix' and not os.access(candidate, os.X_OK):
            return False, None, 'not_executable'
        version = (sys.version_info.major, sys.version_info.minor, sys.version_info.micro)
        try:
            _require_gateway_runtime()
        except RuntimeError as exc:
            return False, version, str(exc)
        return True, version, 'ok'
    return runtime_resolver.probe_python_capability(candidate, consumer=consumer)


def _verify_gateway_interpreter(candidate: str | Path, *, source_label: str) -> runtime_resolver.PythonRuntimeBinding:
    """Re-verify that `candidate` exists and passes Gateway's Python 3.14+ / compression.zstd / -I -B -X utf8 check."""
    binding = runtime_resolver.resolve_python_runtime(
        consumer='gateway',
        explicit_path=candidate,
        env={},
        probe_fn=_probe_gateway_interpreter,
        search_system_paths=False,
    )
    if binding.registered_status != 'valid' or binding.launch_path is None:
        raise GatewayBlocked(
            f'The {source_label} gateway Python runtime is unavailable or incompatible '
            f'({binding.registered_status}: {binding.detail})'
        )
    return binding


def install_launcher(*, apply_changes=False, runtime_root=None, interpreter=None):
    """Upgrade the recorded command. A Core publish only selects a gateway using its runtime."""
    if sys.platform != 'darwin':
        raise GatewayBlocked('The gateway launcher requires macOS')
    home = Path.home()
    io = _effects(home)
    with platform.operation_lock(home, apply_changes=apply_changes):
        service = _read_record(home).get('service')
        if runtime_root is not None and (not service or Path(service['runtime_root']) != runtime_root):
            return dict(status='not-applicable')
        if not service:
            raise GatewayBlocked('Register the gateway before updating its launcher')
        observed = inventory.registration(service, io, include_config=False)
        if runtime_root is not None and observed.file(service['state_path']).kind == 'symlink':
            prior, plist = _verify_registered_launcher(observed, service, io)
            parsed = service_exec_spec.parse_gateway_argv(plist['ProgramArguments'])
            current = ('launcher_digest' in prior and parsed is not None
                       and service_exec_spec.is_current_gateway_spec(parsed))
            return dict(status='unchanged' if current else 'linked-state', service=LABEL)
        prior, plist = planning.validate_launcher(observed, service)
        parsed = service_exec_spec.parse_gateway_argv(plist['ProgramArguments'])
        if (interpreter is None and 'launcher_digest' in prior and parsed is not None
                and service_exec_spec.is_current_gateway_spec(parsed)):
            planning.registered_interpreter(observed, service)
            return dict(status='unchanged', service=LABEL)
        if interpreter is not None:
            binding = _verify_gateway_interpreter(interpreter, source_label='selected')
        else:
            existing_exe = planning.registered_interpreter(observed, service)
            binding = _verify_gateway_interpreter(existing_exe, source_label='registered')
        target_interpreter = binding.launch_path
        plan = planning.launcher_plan(observed, service, domain=platform.service_domain(sys.platform),
                                      now=datetime.now(timezone.utc).isoformat(), interpreter=target_interpreter)
        if plan is None:
            return dict(status='unchanged', service=LABEL)
        return execute(plan, io, apply_changes=apply_changes)


def detach(*, apply_changes=APPLY_UNSET, confirm=APPLY_UNSET, home=None, io=None, host_platform=None):
    """Unregister the service the install record names; `missing` when it names none."""
    apply_changes = resolve_apply_changes(apply_changes, confirm, default=False)
    home = Path.home() if home is None else Path(home)
    io = _effects(home) if io is None else io
    host_platform = sys.platform if host_platform is None else host_platform
    with platform.operation_lock(home, apply_changes=apply_changes):
        record = _read_record(home)
        service = record.get('service')
        if not isinstance(service, dict):
            return dict(kind='context-gateway', action='missing', reason='gateway-not-registered')
        request = Request('detach', home, host_platform)
        observed = inventory.registration(service, io)
        plan = planning.detach_plan(request, observed, service, domain=platform.service_domain(request.platform))
        return execute(plan, io, apply_changes=apply_changes)


def _print_failure(exc):
    print(json.dumps(dict(status=exc.outcome, error_code=exc.code, phase=exc.phase, detail=str(exc))), file=sys.stderr)


def _print_blocked(exc):
    print(json.dumps(dict(status='blocked', error_code='GATEWAY_PRECONDITION', phase='preflight', detail=str(exc))),
          file=sys.stderr)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] in (['detach'], ['launcher']):
        launcher = argv[0] == 'launcher'
        parser = argparse.ArgumentParser(description='Name the existing gateway launch command' if launcher else
                                         'Unregister the gateway service the install record names')
        if not launcher:
            parser.add_argument('--user-home', type=Path)
        parser.add_argument('--apply', '--confirm', dest='apply_changes', action='store_true')
        args = parser.parse_args(argv[1:])
        kwargs = dict(apply_changes=args.apply_changes)
        if not launcher and args.user_home is not None:
            kwargs['home'] = args.user_home
        try:
            result = install_launcher(**kwargs) if launcher else detach(**kwargs)
        except (GatewayBlocked, GatewayServiceError, GatewayFailure) as exc:
            _print_failure(exc)
            return exc.exit_code
        except (ValueError, OSError, RuntimeError) as exc:
            _print_blocked(exc)
            return 2
        print(json.dumps(result))
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--codex-dir', required=True, type=Path)
    parser.add_argument('--claude-dir', type=Path)
    parser.add_argument('--ledger-root', required=True, type=Path)
    parser.add_argument('--state-dir', required=True, type=Path)
    parser.add_argument('--launch-agent', required=True, type=Path)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)
    try:
        result = install(args.codex_dir, args.ledger_root, args.state_dir, args.launch_agent,
            claude_dir=args.claude_dir, apply_changes=not args.dry_run)
    except (GatewayBlocked, GatewayServiceError, GatewayFailure) as exc:
        _print_failure(exc)
        return exc.exit_code
    except (ValueError, OSError, RuntimeError) as exc:
        _print_blocked(exc)
        return 2
    if result['status'] == 'dry-run':
        print(json.dumps(result))
    else:
        print(json.dumps(dict(status=result['status'], service=result['service'], listener_ready=result['listener_ready'])))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
