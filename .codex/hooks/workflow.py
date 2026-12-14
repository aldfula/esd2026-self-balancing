#!/usr/bin/env python3
"""Codex hooks adapter. Never stage, commit, push, or read credentials.

Parses the Codex hook event from stdin and emits Codex's JSON response shape.
All client-agnostic logic lives in _workflow_core (shared with the Kiro hook).
"""
import fcntl
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _workflow_core import (  # noqa: E402
    WorkflowError, append_event, inspect, private_dir, resolve_root,
)


def main():
    event = json.load(sys.stdin)
    if not isinstance(event, dict):
        raise WorkflowError("Hook input must be an object.")
    name = event.get('hook_event_name')
    if name not in ('SessionStart', 'UserPromptSubmit'):
        raise WorkflowError('Unsupported hook event.')
    root = resolve_root(event['cwd'])
    # Lock only startup inspection/pull so concurrent starts do not mutate Git together.
    if name == 'SessionStart':
        fd = os.open(private_dir(root) / 'start.lock', os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w') as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            context = inspect(root, event)
        context += '\n' + append_event(root, event)
        print(json.dumps({'hookSpecificOutput': {'hookEventName': name, 'additionalContext': context}}))
    else:
        message = append_event(root, event)
        if not enabled_record(root):
            print(json.dumps({'systemMessage': message}))


def enabled_record(root):
    from _workflow_core import enabled
    return enabled(root, 'codexWorkflow.recordPrompts')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, WorkflowError):
        # Fail visibly without reflecting a prompt, URL, token, or exception payload.
        print(json.dumps({'systemMessage': 'Workflow hook failed. Do not assume synchronization or prompt capture succeeded; inspect locally and record the coverage gap.', 'continue': False, 'stopReason': 'Workflow inspection or recording failed.'}))
        sys.exit(1)
