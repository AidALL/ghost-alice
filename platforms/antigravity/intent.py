"""Map verified Antigravity user steps to the project copy of Core."""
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


def receive(payload: dict, project: Path) -> str:
    import install_destination
    import ledger_access
    import session_intent_analyzer_hook as hook

    event = payload.get("hookEventName")
    sid = payload.get("conversationId")
    workspaces = payload.get("workspacePaths")
    stopped = event == "Stop"
    if stopped and (payload.get("rootConversationId") != sid
                    or payload.get("terminationReason") not in (None, "NO_TOOL_CALL")
                    or payload.get("fullyIdle", True) is not True):
        return ""
    if (event not in ("SessionStart", "PreInvocation", "Stop") or not isinstance(sid, str)
            or payload.get("rootConversationId", sid) != sid or str(UUID(sid)) != sid
            or not isinstance(workspaces, list)
            or not any(isinstance(p, str) and Path(p).is_absolute() and Path(p).resolve() == project
                       for p in workspaces)):
        return ""
    ledger = ledger_access.load_ledger()
    root = ledger.default_root()
    if not root.is_absolute():
        return ""
    if event == "SessionStart":
        args = argparse.Namespace(platform=PLATFORM, format="json")
        result = json.loads(hook.session_start(args, {"session_id": sid}, root))
        return result.get("hookSpecificOutput", {}).get("additionalContext", "")

    prompt = payload.get("lastUserInput")
    path = payload.get("transcriptPath")
    if not isinstance(prompt, str) or not prompt.strip() or not isinstance(path, str):
        return ""
    transcript = Path(path)
    home = install_destination.home_directory().resolve() / ".gemini"
    logs = Path("brain") / sid / ".system_generated/logs"
    # Follow only the file named by the host. Never substitute its sibling.
    if (not any(transcript == home / app / logs / name for app in APPS
                for name in ("transcript.jsonl", "transcript_full.jsonl"))
            or transcript.resolve() != transcript):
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
        if isinstance(payload, dict):
            message = receive(payload, folder.parent.parent)
            if message:
                result["injectSteps"] = [{"systemMessage": {"systemMessage": message}}]
    except Exception as error:
        # Neither expose the payload in a traceback nor interrupt the host.
        print("Ghost-ALICE intent hook:", type(error).__name__, file=sys.stderr)
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()
