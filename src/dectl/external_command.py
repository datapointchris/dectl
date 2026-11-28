"""The one door to a program dectl starts on this machine.

Every subprocess goes through `run`, so a timeout, error translation or test stub attaches
here once rather than at each call site. The caller resolves the binary with `shutil.which`
first, so a missing program is refused with a message naming it before anything starts.
"""

import os
import shlex
import shutil
import subprocess

from dectl.output import Refusal


def run(argv: list[str], capture: bool = True) -> subprocess.CompletedProcess[str]:
    """Run `argv` and return what it did, never raising on a non-zero status.

    `capture=False` hands the program this terminal, as an editor needs. A captured run
    returns stdout and stderr as text, so the caller can report the program's own message."""
    return subprocess.run(argv, capture_output=capture, text=True, check=False)


def editor_argv() -> list[str]:
    """The reader's editor, $VISUAL then $EDITOR, as the argv a file's path follows.

    The variable may carry arguments (e.g. "code --wait", "emacsclient -nw"), so it is split and
    its binary resolved to a full path. That keeps the reader's whole intent, any --wait included,
    and satisfies bandit's partial-path check (B607) without a nosec."""
    editor = os.environ.get('VISUAL') or os.environ.get('EDITOR')
    if not editor:
        raise Refusal('no editor configured — set $VISUAL or $EDITOR')
    parts = shlex.split(editor)
    editor_bin = shutil.which(parts[0])
    if editor_bin is None:
        raise Refusal(f'editor not found on PATH: {parts[0]}')
    return [editor_bin, *parts[1:]]
