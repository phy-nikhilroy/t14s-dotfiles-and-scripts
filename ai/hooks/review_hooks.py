#!/usr/bin/env python3
"""Claude Code hooks that enforce the incremental review rule in ~/dotfiles/ai/review-docs.md.

Usage (registered in ~/.claude/settings.json):
    review_hooks.py session-start   SessionStart: report reviews still marked "in progress"
    review_hooks.py stop            Stop: ask for a review update when a turn changed files
                                    but touched nothing in .review-logs/

Reads the hook payload as JSON on stdin and writes hook JSON on stdout. Standard library only.
"""

import json
import os
import re
import sys
from pathlib import Path

HOME = Path.home()
STATUS_RE = re.compile(r"^\*\*Status: in progress\.\*\*.*$", re.MULTILINE)
FILE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
# Paths whose changes are not project work: Claude's own config and memory, temporary files.
EXEMPT_PREFIXES = (str(HOME / ".claude") + os.sep, "/tmp/")
# Bash commands that change project state. A heuristic: the guard's message lets Claude judge.
BASH_WORK_RE = re.compile(
    r"\bgit\s+(commit|push|merge|rebase|tag|mv|rm|apply)\b"
    r"|\bsed\s+-i\b|(^|[;&|]\s*)(mv|rm|cp|ln|mkdir|tee|touch)\s"
    r"|open\([^)]*['\"][wa]['\"]"
)


def review_dirs(cwd: str) -> list[Path]:
    """Every .review-logs/ from cwd up to, but not including, the home directory."""
    found = []
    path = Path(cwd).resolve()
    while path != HOME and path != path.parent:
        candidate = path / ".review-logs"
        if candidate.is_dir():
            found.append(candidate)
        path = path.parent
    return found


def in_progress_reviews(cwd: str) -> list[tuple[Path, str]]:
    """Reviews whose status line, within the first 15 lines, says in progress."""
    result = []
    for directory in review_dirs(cwd):
        for review in sorted(directory.glob("*.md")):
            try:
                head = "".join(review.open(encoding="utf-8").readlines()[:15])
            except OSError:
                continue
            match = STATUS_RE.search(head)
            if match:
                result.append((review, match.group(0)))
    return result


def session_start(payload: dict) -> dict | None:
    reviews = in_progress_reviews(payload.get("cwd") or os.getcwd())
    if not reviews:
        return None
    listing = "\n".join(f"- {path}: {status}" for path, status in reviews)
    if payload.get("source") in ("resume", "compact"):
        guidance = (
            "These may belong to the work this session is continuing. Read the relevant one "
            "and keep it current per ~/dotfiles/ai/review-docs.md section 3."
        )
    else:
        guidance = (
            "A previous session may have ended before finishing. If the user's request "
            "continues that work, read the review and continue the same file: update its "
            "status line, and record the interruption as an incident if it was not finished "
            "deliberately. If the request is unrelated, start a new review for the new work "
            "and mention that the older review is still marked in progress."
        )
    names = ", ".join(path.name for path, _ in reviews)
    return {
        "systemMessage": f"Unfinished review(s) in progress: {names}",
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": (
                f"Unfinished review documents (Status: in progress):\n{listing}\n\n{guidance}"
            ),
        },
    }


def is_human_prompt(entry: dict) -> bool:
    if entry.get("type") != "user" or entry.get("isMeta") or entry.get("isSidechain"):
        return False
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, list):
        return not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    return isinstance(content, str)


def current_turn_tool_uses(transcript: str) -> list[dict]:
    """tool_use blocks the main agent issued since the last human prompt."""
    uses: list[dict] = []
    with open(transcript, encoding="utf-8") as handle:
        for line in handle:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if is_human_prompt(entry):
                uses = []
            elif entry.get("type") == "assistant" and not entry.get("isSidechain"):
                content = (entry.get("message") or {}).get("content")
                if isinstance(content, list):
                    uses.extend(b for b in content if isinstance(b, dict) and b.get("type") == "tool_use")
    return uses


def stop(payload: dict) -> dict | None:
    if payload.get("stop_hook_active"):
        return None  # Already continued once for a stop hook; never loop.
    transcript = payload.get("transcript_path")
    if not transcript or not os.path.isfile(transcript):
        return None
    work, review_touched = [], False
    for use in current_turn_tool_uses(transcript):
        name, tool_input = use.get("name"), use.get("input") or {}
        if name in FILE_TOOLS:
            target = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
            if "/.review-logs/" in target:
                review_touched = True
            elif target and not target.startswith(EXEMPT_PREFIXES):
                work.append(target)
        elif name == "Bash":
            command = str(tool_input.get("command") or "")
            if ".review-logs" in command:
                review_touched = True
            elif BASH_WORK_RE.search(command):
                work.append("Bash: " + command.strip().splitlines()[0][:80])
    if not work or review_touched:
        return None
    examples = "\n".join(f"- {item}" for item in work[:5])
    more = f"\n- ... and {len(work) - 5} more" if len(work) > 5 else ""
    return {
        "decision": "block",
        "reason": (
            "Review guard: this turn changed project files but created or updated nothing in "
            f".review-logs/:\n{examples}{more}\n\n"
            "Per ~/dotfiles/ai/review-docs.md section 3, update the review for this stretch of "
            "work now (its status line and the section for what just happened), or create its "
            "skeleton if none exists. If no review is needed (a question, read-only work, or a "
            "change outside any project), say so in one line and stop."
        ),
        "systemMessage": "Review guard: asked Claude to update the review before stopping.",
    }


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in ("session-start", "stop"):
        print(__doc__, file=sys.stderr)
        return 1  # Not 2: exit code 2 is a blocking error for hooks.
    payload = json.load(sys.stdin)
    result = session_start(payload) if sys.argv[1] == "session-start" else stop(payload)
    if result:
        json.dump(result, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
