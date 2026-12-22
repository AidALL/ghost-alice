"""Map verified Antigravity user steps to the project copy of Core."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from uuid import UUID


PLATFORM = "antigravity"
APPS = ("antigravity", "antigravity-ide", "antigravity-cli")


def current_step(path: Path, prompt: str) -> int | None:
    """An invocation is not an input. Match only the most recent complete explicit step."""
    from source_reference import io_path

    latest = None
    with io_path(path).open("rb") as stream:
        for line in stream:
            if not line.endswith(b"\n"):
                return None
            row = json.loads(line)
            if not isinstance(row, dict):
                return None
            if row.get("type") == "USER_INPUT":
                latest = row
    if (not latest or latest.get("source") != "USER_EXPLICIT" or latest.get("status") != "DONE"
            or latest.get("truncated_fields")):
        return None
    step, content = latest.get("step_index"), latest.get("content")
    if type(step) is not int or step < 0 or not isinstance(content, str):
        return None
    # Compare the complete envelope without stripping user whitespace or copying host metadata.
    wrapper = "<USER_REQUEST>\n" + prompt + "\n</USER_REQUEST>"
    if content == prompt and not content.startswith("<USER_REQUEST>"):
        return step
    if content == wrapper or content.startswith(wrapper + "\n<ADDITIONAL_METADATA>"):
        return step
    return None


def receive(payload: dict, project: Path) -> str:
    import install_destination
    import ledger_access
    import session_intent_analyzer_hook as hook

    event = payload.get("hookEventName")
    sid = payload.get("conversationId")
    workspaces = payload.get("workspacePaths")
    if (event not in ("SessionStart", "PreInvocation") or not isinstance(sid, str)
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
    step = current_step(transcript, prompt)
    if step is None:
        return ""
    coords = dict(root=root, platform=PLATFORM, session_id=sid)
    prefix = "antigravity:user:"
    with ledger.storage_transaction(root) as connection:
        # Serialize the identity check and intake. Replays, retries and stale steps are inert.
        events = ledger.read_session_events(**coords, transaction=connection)
        for item in reversed(events):
            if item["event"] == "input-observed":
                key = item.get("link_key", "")
                if not key.startswith(prefix) or int(key[len(prefix):]) >= step:
                    return ""
                break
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
