#!/usr/bin/env python3
"""Session-start and input hooks for the session-intent-analyzer ledger."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any


import ledger_access
import install_destination
from hook_input import parse_json_object, read_stdin_utf8
from session_identity import bound_session, is_exact

try:
    _LEDGER = ledger_access.load_ledger()
    build_input_observation = _LEDGER.build_input_observation
    record_turn = _LEDGER.record_turn
    stage_native_input = _LEDGER.stage_native_input
    resolve_session_id = _LEDGER.resolve_session_id
    session_paths = _LEDGER.session_paths
    _LEDGER_IMPORT_BROKEN = False
except ledger_access.LedgerUnavailable:
    # The sibling ledger is absent (skill uninstalled, mid-reinstall, or relocated): degrade as "unavailable".
    build_input_observation = None
    record_turn = None
    stage_native_input = None
    resolve_session_id = None
    session_paths = None
    _LEDGER_IMPORT_BROKEN = False
except Exception:
    # Present but broken at import (syntax error, a failing transitive dependency): degrade non-blockingly, flagged as broken so a real defect is not labelled "unavailable".
    build_input_observation = None
    record_turn = None
    stage_native_input = None
    resolve_session_id = None
    session_paths = None
    _LEDGER_IMPORT_BROKEN = True


LEDGER_UNAVAILABLE_DEGRADE = "The intake hook cannot load the ledger dependency, so Ghost-ALICE cannot record this input. The response model continues the work that the human user's instructions authorize without recording it and tells the human user once per session and cause that Ghost-ALICE is not recording inputs. It does not claim intake was recorded and does not substitute another ledger."
LEDGER_WRITE_FAILED_DEGRADE = "The intake hook could not write this input to the ledger, so Ghost-ALICE cannot record it. The response model continues the work that the human user's instructions authorize without recording it and tells the human user once per session and cause that Ghost-ALICE is not recording inputs. It does not claim persistence and does not use an old input binding."
LEDGER_BROKEN_DEGRADE = "The ledger module exists but the intake hook could not load it, so Ghost-ALICE cannot record this input. The response model continues the work that the human user's instructions authorize without recording it and tells the human user once per session and cause that Ghost-ALICE is not recording inputs. It does not claim intake was recorded and does not substitute another ledger."


def bound_session_identity(platform: str, payload: dict[str, Any],
                           env: dict[str, str] | None = None) -> str | None:
    """Exact host identity from the hook payload or environment, readable even when the ledger is broken."""
    if not is_exact(platform):
        return None
    return bound_session(platform, payload, os.environ if env is None else env)


def _hook_link_key(platform, payload):
    if platform != 'codex':
        return None
    import transcript_adapters
    return transcript_adapters.adapter(platform).hook_link_key(payload)


def _failure_entry(platform, payload, prompt):
    """Retain the digest if the adapter failed and let the hook report a reason if the digest is unavailable."""
    try:
        turn_id = _hook_link_key(platform, payload)
    except Exception:
        turn_id = None
    try:
        return ledger_access.unrecorded_input(prompt, turn_id=turn_id)
    except Exception:
        return None


def _write_degrade_marker(root: Path, platform: str, payload: dict[str, Any], reason: str, *,
                          prompt=None, entry=None) -> None:
    """Keep the original delivery key even if another hook has already removed it from the marker."""
    try:
        session = bound_session_identity(platform, payload)
        if session is None:
            return
        if entry is None and isinstance(prompt, str) and prompt:
            entry = _failure_entry(platform, payload, prompt)
        ledger_access.write_degrade_marker(root, platform, session, reason=reason, entry=entry)
    except Exception:
        # A failure to report the error must not stop the host.
        return


def read_payload() -> dict[str, Any]:
    try:
        return parse_json_object(read_stdin_utf8())
    except (OSError, json.JSONDecodeError):
        return {}


def first_text(*values: Any) -> str:
    for value in values:
        if value is None:
            continue
        if isinstance(value, str) and value:
            return value
        if isinstance(value, dict):
            nested = first_text(value.get("text"), value.get("content"), value.get("prompt"))
            if nested:
                return nested
        if isinstance(value, list):
            nested = first_text(*value)
            if nested:
                return nested
    return ""


def extract_prompt(payload: dict[str, Any]) -> str:
    message = payload.get("message")
    if isinstance(message, dict):
        message = message.get("content")
    return first_text(
        payload.get("prompt"),
        payload.get("user_prompt"),
        payload.get("userPrompt"),
        payload.get("input"),
        payload.get("text"),
        message,
        payload.get("content"),
    )


def native_context_capability(session_id: str, platform: str = 'codex') -> dict[str, str] | None:
    """Expose provider metadata, never permission or an adoption claim."""
    try:
        procedure = Path(__file__).resolve().with_name('context_lifecycle.md')
        if not procedure.is_file():
            return None
        if platform == 'claude':
            config = os.environ.get('GHOST_ALICE_CONTEXT_CONFIG')
            if not config or not Path(config).is_absolute():
                return None
            state = json.loads(Path(config).read_text())
            port, scope, home = state.get('port'), state.get('scope'), state.get('claude_dir')
            if (type(port) is not int or not 0 < port < 65536 or not isinstance(scope, str)
                    or not scope or not isinstance(home, str) or not Path(home).is_absolute()):
                return None
            headers = [line.partition(':') for line in os.environ.get('ANTHROPIC_CUSTOM_HEADERS', '').splitlines()]
            def values(name):
                return [value.strip() for key, separator, value in headers
                        if separator and key.strip().casefold() == name.casefold()]
            if (os.environ.get('ANTHROPIC_BASE_URL') != f'http://127.0.0.1:{port}/anthropic'
                    or values('X-Ghost-Context-Scope') != [scope]
                    or values('X-Ghost-Context-Session') != [session_id]):
                return None
            return dict(native_provider='anthropic-subscription-gateway', procedure=str(procedure), native_dir=home)
        if platform != 'codex':
            return None
        from native_transcript import codex_home, codex_transcript_path
        from hook_definitions import PROVIDER
        home = codex_home(os.environ)
        path = codex_transcript_path(home, session_id, model_provider=PROVIDER)
        if path is None:
            return None
        return {'native_provider': PROVIDER, 'procedure': str(procedure), 'native_dir': str(home)}
    except (ImportError, OSError, ValueError, TypeError, AttributeError):
        pass
    return None


SESSION_RECEIPT_KEY = "session-start-receipt"
INPUT_ID_LINE_KEY = "ghostAliceInputIdLine"


def _receipt_block(receipt: dict[str, Any]) -> str:
    return (
        "\n[session-intent-receipt]\n"
        + json.dumps(receipt, ensure_ascii=True, separators=(",", ":"))
        + "\n[/session-intent-receipt]\n"
    )


def _session_coordinates(paths: dict[str, Path]) -> dict[str, str]:
    state_path = Path(paths["state"]).resolve()
    return {
        "ledger_root": str(state_path.parents[2]),
        "platform": state_path.parents[1].name,
        "session_id": state_path.parent.name,
        "state_path": str(state_path),
    }


def observation_receipt(paths: dict[str, Path], observation: dict[str, Any]) -> str:
    """Expose the identity of the input recorded by this hook invocation."""
    receipt = {
        "schema_version": "session-intent-observation-receipt.v1",
        "intake_status": "observed",
        **_session_coordinates(paths),
        "input_event_id": observation["input_event_id"],
    }
    capability = native_context_capability(receipt['session_id'], receipt['platform'])
    if capability is not None:
        receipt['context_selection'] = capability
    return _receipt_block(receipt)


def session_receipt(paths: dict[str, Path]) -> str:
    """Fixed coordinates of this session; the input identity stays in the ledger."""
    receipt = {"schema_version": "session-intent-session-receipt.v1", **_session_coordinates(paths)}
    capability = native_context_capability(receipt['session_id'], receipt['platform'])
    if capability is not None:
        receipt['context_selection'] = capability
    return _receipt_block(receipt)


def input_receipt(root: Path, platform: str, session_id: str, paths: dict[str, Path],
                  observation: dict[str, Any]) -> str:
    """Add nothing while the session holds the current receipt; send a changed one once.

    The record rules are in session-intent-analyzer/references/ledger-schema.md#session-metadata-from-the-hooks.
    """
    ledger_access.require_writable_root(root)
    receipt = session_receipt(paths)
    try:
        from session_check_cache import delivered, record_delivery
        if delivered(root, platform, session_id, SESSION_RECEIPT_KEY, receipt):
            return ""
        if record_delivery(root, platform, session_id, SESSION_RECEIPT_KEY, receipt, create=False):
            return receipt
    except (ImportError, OSError, ValueError, TypeError):
        pass
    return observation_receipt(paths, observation)


def session_start(args: argparse.Namespace, payload: dict[str, Any], ledger_root: Path) -> str:
    try:
        ledger_access.require_writable_root(ledger_root)
        session_id = resolve_session_id(root=ledger_root, platform=args.platform, payload=payload,
                                        env=os.environ, for_write=True)
        message = session_receipt(session_paths(ledger_root, args.platform, session_id))
    except (TypeError, ValueError, OSError):
        return json.dumps({"continue": True})
    try:
        from session_check_cache import record_delivery
        record_delivery(ledger_root, args.platform, session_id, SESSION_RECEIPT_KEY, message, create=True)
    except (ImportError, OSError, ValueError, TypeError):
        pass
    return render_payload(args.format, message, ledger_root, routine=True, event="SessionStart")


def render_payload(output_format: str, message: str, ledger_root: Path, *, routine: bool = False,
                   event: str = "UserPromptSubmit", input_id_line: str | None = None) -> str:
    if output_format == "json":
        body: dict[str, object] = {"continue": True}
        if input_id_line is not None:
            body[INPUT_ID_LINE_KEY] = input_id_line
        if message.strip():
            # systemMessage is a host UI warning, not the model context channel.
            body["systemMessage"] = message
            body["hookSpecificOutput"] = {"hookEventName": event, "additionalContext": message}
        if routine:
            # A recorded observation is routine.
            body["ghostAliceSurface"] = "routine"
        return json.dumps(body, ensure_ascii=False)
    if not message.strip():
        return ""
    return "\n".join([
        f"Internal instruction: {message}",
        "For the human user: Session intent tracking keeps the text of each input it records in the intent ledger.",
        f"Tech: Configured ledger root: {ledger_root}.",
        "",
    ])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Record session intent guard hook event.")
    parser.add_argument("--platform", default="codex")
    parser.add_argument("--context", default="prompt_submit", choices=["prompt_submit", "session_start"])
    parser.add_argument("--format", choices=["text", "json"], default="text")
    parser.add_argument("--root", default=str(install_destination.default_ledger_root()), help="session intent ledger root")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    message = ""

    payload = read_payload()
    ledger_root = Path(args.root).expanduser()
    if args.context == "session_start":
        if callable(resolve_session_id) and callable(session_paths):
            sys.stdout.write(session_start(args, payload, ledger_root) + "\n")
        else:
            sys.stdout.write(json.dumps({"continue": True}) + "\n")
        return 0
    prompt = None
    transcript_boundary = None
    entry = None
    try:
        prompt = extract_prompt(payload)
        if prompt and args.platform == 'claude':
            try:
                import native_transcript
                import transcript_adapters
                path = transcript_adapters.adapter('claude').hook_transcript_path(payload)
                transcript_boundary = native_transcript.capture_append_boundary(path)
            except Exception:
                # A missing transcript cannot prevent the hook from recording the prompt.
                pass
        ledger_available = all(
            callable(func)
            for func in (resolve_session_id, build_input_observation, record_turn)
        )
        if not ledger_available:
            # An absent and a broken ledger both remain non-blocking (rc 0). A BROKEN ledger also leaves a durable degrade marker that records the unobserved input; an ABSENT ledger is the documented baseline and stays marker-free.
            if _LEDGER_IMPORT_BROKEN:
                _write_degrade_marker(ledger_root, args.platform, payload, "ledger-broken", prompt=prompt)
            message = message + " " + (
                LEDGER_BROKEN_DEGRADE if _LEDGER_IMPORT_BROKEN else LEDGER_UNAVAILABLE_DEGRADE
            )
        else:
            session_id = resolve_session_id(
                root=ledger_root,
                platform=args.platform,
                payload=payload,
                env=os.environ,
                for_write=True,
            )
            if prompt:
                observation = build_input_observation(platform=args.platform, session_id=session_id, raw_input=prompt)
                link_key = _hook_link_key(args.platform, payload)
                entry = ledger_access.unrecorded_input(
                    prompt, input_event_id=observation['input_event_id'], turn_id=link_key)
                owner = (ledger_root, args.platform, session_id)
                try:
                    ledger_access.write_degrade_marker(*owner, entry=entry)
                except Exception:
                    # A marker failure must not prevent the ledger from recording the input.
                    pass
                unrecorded_inputs = ledger_access.unrecorded_inputs(*owner)
                if args.platform == 'claude':
                    paths = stage_native_input(root=ledger_root, platform=args.platform, session_id=session_id,
                        raw_input=prompt, prompt_id=payload.get('prompt_id'), observation=observation,
                        transcript_boundary=transcript_boundary, transport_observation_id=entry['transport_observation_id'])
                else:
                    paths = record_turn(
                        root=ledger_root, platform=args.platform, session_id=session_id, raw_input=prompt,
                        intent_delta=None, recording_path="hook", observation=observation, link_key=link_key,
                        unrecorded_inputs=unrecorded_inputs,
                    )
                keys = {ledger_access.unrecorded_input_key(item) for item in unrecorded_inputs}
                keys.add(ledger_access.unrecorded_input_key(entry))
                try:
                    ledger_access.clear_unrecorded_inputs(*owner, keys)
                except Exception:
                    # Cleanup cannot undo a committed input. A later hook can clear the remaining deliveries.
                    pass
                message = input_receipt(*owner, paths, observation)
                if args.platform == 'claude':
                    try:
                        import transcript_adapters
                        line = transcript_adapters.adapter('claude').input_id_line(observation['input_event_id'])
                    except Exception:
                        # A failed host annotation cannot undo the committed observation.
                        line = None
                    output = render_payload(args.format, message, ledger_root, routine=True, input_id_line=line)
                else:
                    output = render_payload(args.format, message, ledger_root, routine=True)
                sys.stdout.write(output + ('\n' if args.format == 'json' else ''))
                return 0
    except Exception:
        _write_degrade_marker(ledger_root, args.platform, payload, "ledger-write-failed", prompt=prompt, entry=entry)
        message = LEDGER_WRITE_FAILED_DEGRADE

    sys.stdout.write(render_payload(args.format, message, ledger_root))
    if args.format == "json":
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
