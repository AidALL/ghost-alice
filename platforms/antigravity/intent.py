"""Map verified Antigravity user steps to the Core installed beside this hook."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from uuid import UUID


PLATFORM = "antigravity"
APPS = ("antigravity", "antigravity-ide", "antigravity-cli")


def _user_text(row: dict, expected: str | None = None) -> str | None:
    """Preserve the exact user text, excluding the host's metadata."""
    content = row.get("content")
    if (row.get("source") != "USER_EXPLICIT" or row.get("status") != "DONE"
            or row.get("truncated_fields") or not isinstance(content, str) or not content.strip()):
        return None
    if not content.startswith("<USER_REQUEST>"):
        return content
    if expected is None:
        # Recover an earlier prompt only when its boundary is unambiguous.
        if content.count("\n</USER_REQUEST>") != 1:
            return None
        expected = content.removeprefix("<USER_REQUEST>\n").partition("\n</USER_REQUEST>")[0]
    wrapper = "<USER_REQUEST>\n" + expected + "\n</USER_REQUEST>"
    if content == wrapper or content.startswith(wrapper + "\n<ADDITIONAL_METADATA>"):
        return expected
    return None


def _transcript(path: Path, prompt: str, stopped: bool) -> tuple[int, list[tuple[int, str, int, str]]] | None:
    """A new user step or Stop closes a turn. Only its terminal row can supply a reply."""
    from source_reference import io_path

    latest = None
    candidate = None
    completed = []
    previous = -1
    with io_path(path).open("rb") as stream:
        for line in stream:
            if not line.endswith(b"\n"):
                return None
            row = json.loads(line)
            if not isinstance(row, dict):
                return None
            step = row.get("step_index")
            if type(step) is not int or step <= previous:
                return None
            previous = step
            if row.get("type") == "USER_INPUT":
                if latest and candidate and _user_text(row) and (text := _user_text(latest)):
                    completed.append((latest["step_index"], text, *candidate))
                latest = row
            candidate = None
            body = row.get("content")
            if (row.get("type") == "PLANNER_RESPONSE" and row.get("source") == "MODEL"
                    and row.get("status") == "DONE" and not row.get("truncated_fields")
                    and not row.get("tool_calls") and isinstance(body, str) and body.strip()):
                candidate = (step, body)
    if not latest or _user_text(latest, prompt) != prompt:
        return None
    if stopped and candidate:
        completed.append((latest["step_index"], prompt, *candidate))
    return latest["step_index"], completed


def _workspace_matches(payload: dict, project: Path | None) -> bool:
    paths = payload.get("workspacePaths")
    if not isinstance(paths, list):
        return False
    if not paths:
        return project is None and payload.get("cwd") == ""
    # A global hook need not access any workspace, even to resolve its path.
    if not all(isinstance(p, str) and "\0" not in p and Path(p).is_absolute() for p in paths):
        return False
    return project is None or any(Path(p).resolve() == project for p in paths)


def _transcript_path(path: object, sid: str) -> Path | None:
    import install_destination

    if not isinstance(path, str):
        return None
    transcript = Path(path)
    home = install_destination.home_directory().resolve() / ".gemini"
    logs = Path("brain") / sid / ".system_generated/logs"
    # Follow only the file named by the host. Never substitute its sibling.
    if (not any(transcript == home / app / logs / name for app in APPS
                for name in ("transcript.jsonl", "transcript_full.jsonl"))
            or transcript.resolve() != transcript):
        return None
    return transcript


def receive(payload: dict, project: Path | None) -> str:
    import ledger_access
    import session_intent_analyzer_hook as hook

    event = payload.get("hookEventName")
    sid = payload.get("conversationId")
    stopped = event == "Stop"
    if stopped and (payload.get("terminationReason") not in (None, "NO_TOOL_CALL")
                    or payload.get("fullyIdle", True) is not True):
        return ""
    # Only legacy project hooks accept a missing root ID before Stop.
    root_id = payload.get("rootConversationId", sid if project is not None and not stopped else None)
    if event not in ("SessionStart", "PreInvocation", "Stop") or not isinstance(sid, str) or root_id != sid:
        return ""
    try:
        if str(UUID(sid)) != sid:
            return ""
    except ValueError:
        return ""
    if not _workspace_matches(payload, project):
        return ""
    ledger = ledger_access.load_ledger()
    root = ledger.default_root()
    if not root.is_absolute():
        return ""
    if event == "SessionStart":
        # The first receipt can precede the transcript. Reject a conflicting locator.
        if (project is None and "transcriptPath" in payload
                and _transcript_path(payload["transcriptPath"], sid) is None):
            return ""
        args = argparse.Namespace(platform=PLATFORM, format="json")
        result = json.loads(hook.session_start(args, {"session_id": sid}, root))
        return result.get("hookSpecificOutput", {}).get("additionalContext", "")

    prompt = payload.get("lastUserInput")
    transcript = _transcript_path(payload.get("transcriptPath"), sid)
    if not isinstance(prompt, str) or not prompt.strip() or transcript is None:
        return ""
    result = _transcript(transcript, prompt, stopped)
    if result is None:
        return ""
    step, completed = result
    if stopped and not completed:
        return ""
    coords = dict(root=root, platform=PLATFORM, session_id=sid)
    prefix = "antigravity:user:"
    with ledger.storage_transaction(root) as connection:
        if not stopped:
            # Serialize the identity check and intake. Repeated invocations are inert.
            events = ledger.read_session_events(**coords, transaction=connection)
            for item in reversed(events):
                if item["event"] == "input-observed":
                    key = item.get("link_key", "")
                    if not key.startswith(prefix) or int(key[len(prefix):]) >= step:
                        return ""
                    break
        for user_step, text, reply_step, body in completed:
            ledger.record_host_reply(**coords, transaction=connection, link_key=prefix + str(user_step),
                                     prompt=text, turn_id=str(user_step),
                                     response_id="antigravity:reply:" + str(reply_step), text=body)
        if stopped:
            return ""
        observation = ledger.build_input_observation(platform=PLATFORM, session_id=sid, raw_input=prompt)
        ledger.record_turn(**coords, transaction=connection, raw_input=prompt, recording_path="hook",
                           observation=observation, link_key=prefix + str(step))
    return hook.input_receipt(**coords, observation=observation)


def main() -> None:
    folder = Path(__file__).resolve().parent
    sys.path.insert(0, str(folder.parent / "skills/_shared"))
    result = {}
    try:
        payload = json.load(sys.stdin.buffer)
        args = sys.argv[1:]
        if isinstance(payload, dict) and args in ([], ["--global"]):
            project = None if args else folder.parent.parent
            message = receive(payload, project)
            if message:
                result["injectSteps"] = [{"systemMessage": {"systemMessage": message}}]
    except Exception as error:
        # Neither expose the payload in a traceback nor interrupt the host.
        print("Ghost-ALICE intent hook:", type(error).__name__, file=sys.stderr)
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()
