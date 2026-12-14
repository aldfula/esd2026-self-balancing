#!/usr/bin/env python3
"""Kiro hooks adapter. Never stage, commit, push, or read credentials.

Mirrors the Codex workflow hook using the shared core, adapted to Kiro's
contract: on SessionStart / UserPromptSubmit, stdout (exit 0) is injected
into the agent context verbatim (no JSON wrapper). So when prompt recording
is enabled, this stays silent to avoid polluting the context. Failures exit
non-zero and report on stderr, never on stdout.

Shared logic lives in ../../.codex/hooks/_workflow_core.py so the Codex and
Kiro hooks cannot drift apart.
"""
import json
import os
from pathlib import Path
import subprocess
import sys

_CORE_DIR = Path(__file__).resolve().parent.parent.parent / '.codex' / 'hooks'
sys.path.insert(0, str(_CORE_DIR))
from _workflow_core import (  # noqa: E402
    WorkflowError, append_event, enabled, inspect, private_dir, resolve_root,
)

# Kiro trigger names; accept V3 PascalCase and the camelCase aliases.
_START = {'SessionStart', 'agentSpawn'}
_PROMPT = {'UserPromptSubmit', 'userPromptSubmit'}


def normalize(event):
    """Return a core-shaped event dict from Kiro's stdin payload.

    Kiro documents hook_event_name, cwd, session_id for certain. The prompt
    and session-start source keys are not fully documented, so read them
    defensively and fall back to the USER_PROMPT env var for the prompt.
    """
    name = event.get('hook_event_name')
    if name in _START:
        canonical = 'SessionStart'
    elif name in _PROMPT:
        canonical = 'UserPromptSubmit'
    else:
        raise WorkflowError('Unsupported hook event.')
    out = {
        'hook_event_name': canonical,
        'session_id': event.get('session_id', ''),
        'cwd': event.get('cwd') or os.getcwd(),
    }
    if canonical == 'UserPromptSubmit':
        prompt = event.get('prompt')
        if not isinstance(prompt, str):
            prompt = os.environ.get('USER_PROMPT')
        if isinstance(prompt, str):
            out['prompt'] = prompt
        turn = event.get('turn_id')
        if isinstance(turn, str):
            out['turn_id'] = turn
    else:
        # Map any Kiro-provided source hint; default to 'startup' so a fresh
        # session still pulls (the core restricts pull to startup/resume).
        source = event.get('source')
        out['source'] = source if source in {'startup', 'resume', 'clear', 'compact', 'fork'} else 'startup'
    return out


def main():
    raw = sys.stdin.read()
    event = json.loads(raw) if raw.strip() else {}
    if not isinstance(event, dict):
        raise WorkflowError('Hook input must be an object.')
    # If stdin lacks the event name, fall back to the env var Kiro may set.
    if 'hook_event_name' not in event:
        env_name = os.environ.get('KIRO_HOOK_TRIGGER') or os.environ.get('HOOK_EVENT_NAME')
        if env_name:
            event['hook_event_name'] = env_name
    core_event = normalize(event)
    root = resolve_root(core_event['cwd'])

    if core_event['hook_event_name'] == 'SessionStart':
        import fcntl
        fd = os.open(private_dir(root) / 'start.lock', os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w') as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            context = inspect(root, core_event)
        status = append_event(root, core_event)
        # Session start always injects the reminder + log status into context.
        sys.stdout.write(context + '\n' + status + '\n')
    else:
        status = append_event(root, core_event)
        # When recording is enabled the status is an operational note, not
        # context the agent should act on; stay silent so stdout (= context)
        # is not polluted. When recording is disabled, surface the note.
        if not enabled(root, 'codexWorkflow.recordPrompts'):
            sys.stdout.write(status + '\n')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, WorkflowError):
        # Report on stderr only: stdout would be injected into agent context.
        sys.stderr.write('Workflow hook failed. Do not assume synchronization or prompt capture succeeded; inspect locally and record the coverage gap.\n')
        sys.exit(1)
