"""The JSON a `lambda` or `sfn` run sends, from a file, stdin or a named payload.

A named payload is plain JSON at `payloads/<pipeline>/<kind>/<alias>/<name>.json` beside
config.yaml. It is shared across environments, so nothing in it is substituted: a JSON body is
full of braces, and `{env}` substitution would refuse ordinary payloads."""

import json
import sys
from pathlib import Path
from typing import NamedTuple

import typer

from dectl import config
from dectl.output import Refusal
from dectl.output import error

PAYLOAD_SUFFIX = '.json'


class NamedPayload(NamedTuple):
    name: str
    path: Path


def payloads_dir(pipeline: str, kind: str, alias: str) -> Path:
    """Where one resource's named payloads live, derived from `CONFIG_PATH` at the call so a test moving it moves this."""
    return config.CONFIG_PATH.parent / 'payloads' / pipeline / kind / alias


def payload_name_fault(name: str) -> str | None:
    """Why `name` cannot name a payload, or None. A path would read or write outside the resource's directory."""
    if not name or Path(name).name != name or name.startswith('.'):
        return f"{name!r} cannot name a payload: it is the file <name>{PAYLOAD_SUFFIX} in the resource's payloads directory"
    return None


def named_payloads(directory: Path) -> list[NamedPayload]:
    """Every payload in `directory`, by name. A directory not made yet holds none."""
    if not directory.is_dir():
        return []
    return [NamedPayload(path.stem, path) for path in sorted(directory.glob(f'*{PAYLOAD_SUFFIX}')) if not path.name.startswith('.')]


def read_named_payload(path: Path) -> str:
    """The named payload's text, refusing one that is not JSON, since a run would send it as written."""
    text = path.read_text()
    try:
        json.loads(text)
    except json.JSONDecodeError as fault:
        raise Refusal(f'{path} is not JSON: {fault}', f'"payloads edit {path.stem}" opens it') from fault
    return text


def payload_path(directory: Path, name: str) -> Path:
    """Where the payload `name` lives in `directory`, whether or not it is written yet."""
    return directory / f'{name}{PAYLOAD_SUFFIX}'


def named_payload_path(directory: Path, name: str) -> Path:
    """The file holding the payload `name`, refusing a name that is no file name or names no payload."""
    if fault := payload_name_fault(name):
        raise Refusal(fault)
    path = payload_path(directory, name)
    if not path.is_file():
        held = ', '.join(payload.name for payload in named_payloads(directory)) or 'none'
        raise Refusal(f'no payload named {name!r} in {directory}', f'the payloads held: {held}')
    return path


def read_payload(payload_file: str | None, payload_name: str | None = None, directory: Path | None = None) -> str:
    """Resolve a run/execution payload to a JSON string.

    `--payload-file PATH` reads the file; `--payload-file -` reads stdin (so a payload can be
    piped in without shell-quoting a large JSON blob); `--payload-name NAME` reads the named payload
    from `directory`; nothing given defaults to an empty object. Naming both is refused, because
    either one silently winning would send a body the reader did not pick."""
    if payload_file and payload_name:
        raise Refusal('--payload-name and --payload-file each name the body to send, so give one')
    if payload_name:
        if directory is None:
            raise Refusal('--payload-name needs a resource whose named payloads are known')
        return read_named_payload(named_payload_path(directory, payload_name))
    if not payload_file:
        return '{}'
    if payload_file == '-':
        return sys.stdin.read()
    path = Path(payload_file)
    if not path.exists():
        error(f'payload file not found: {payload_file}')
        raise typer.Exit(1)
    return path.read_text()
