"""The one door to a program dectl starts on this machine.

Every subprocess goes through `run`, and a program that takes this process's place goes
through `replace_process`. So a timeout, error translation or test stub attaches here once
rather than at each call site. The caller resolves the binary with `shutil.which` first, so a
missing program is refused with a message naming it before anything starts.
"""

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import NoReturn

from dectl.output import Refusal


def run(argv: list[str], capture: bool = True) -> subprocess.CompletedProcess[str]:
    """Run `argv` and return what it did, never raising on a non-zero status.

    `capture=False` hands the program this terminal, as an editor needs. A captured run
    returns stdout and stderr as text, so the caller can report the program's own message."""
    return subprocess.run(argv, capture_output=capture, text=True, check=False)


def replace_process(argv: list[str]) -> NoReturn:
    """Replace this process with `argv`, whose first element is the program's full path.

    stdout and stderr are flushed first, because exec discards whatever Python still buffers."""
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(argv[0], argv)


def editor_argv() -> list[str]:
    """The reader's editor, $VISUAL then $EDITOR then vi, as the argv a file's path follows.

    A variable holding only whitespace counts as unset, as an empty one does, so the split below
    always has a program to resolve. The variable may carry arguments (e.g. "code --wait",
    "emacsclient -nw"), so it is split without a shell and its binary resolved to a full path.
    That keeps the reader's whole intent, any --wait included, and satisfies bandit's
    partial-path check (B607) without a nosec."""
    named = (os.environ.get(variable, '').strip() for variable in ('VISUAL', 'EDITOR'))
    editor = next((value for value in named if value), 'vi')
    parts = shlex.split(editor)
    editor_bin = shutil.which(parts[0])
    if editor_bin is None:
        raise Refusal(f'editor not found on PATH: {parts[0]}')
    return [editor_bin, *parts[1:]]


def edit_file(editor: list[str], path: Path, *, seeded: str | None = None) -> bool:
    """Hand `path` to the editor, and say whether the file is still there afterwards.

    `seeded` is the text written to a new `path` just before the handover. When the editor
    saves nothing over it, the file is removed again, so an aborted edit leaves no new file. A save
    counts when the file's time or its text moved, because a fast save can share the seed's
    timestamp. An editor that exits non-zero is refused with its status."""
    before = path.stat().st_mtime_ns
    done = run([*editor, str(path)], capture=False)
    untouched = path.exists() and path.stat().st_mtime_ns == before and path.read_text() == seeded
    if seeded is not None and untouched:
        path.unlink()
    if done.returncode != 0:
        left = f'{path} was removed, because this edit created it' if not path.exists() else f'{path} holds what the editor left'
        raise Refusal(f'the editor exited {done.returncode}, so the edit may not have been saved', left)
    return path.exists()
