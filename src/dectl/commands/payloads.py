from typing import Annotated

import typer

from dectl import external_command
from dectl.output import Refusal
from dectl.output import emit_document
from dectl.output import info
from dectl.payloads import named_payloads
from dectl.payloads import payload_name_fault
from dectl.payloads import payload_path
from dectl.payloads import payloads_dir
from dectl.payloads import read_named_payload


def make_payloads_app(pipeline_name: str, kind: str, alias: str) -> typer.Typer:
    """`dectl PIPELINE KIND ALIAS payloads`: the named payloads `run --payload-name NAME` sends.

    Bare, it lists them, as `payloads list` does."""
    command = f'dectl {pipeline_name} {kind} {alias}'
    payloads_app = typer.Typer(
        invoke_without_command=True,
        help=f'The named payloads {alias} runs with. Bare, it lists them.',
    )

    def directory():
        return payloads_dir(pipeline_name, kind, alias)

    def print_list(as_json: bool) -> None:
        found = named_payloads(directory())
        if as_json:
            emit_document('payloads-list', {'payloads': [{'name': payload.name, 'path': str(payload.path)} for payload in found]})
            return
        if not found:
            info(f'no named payloads for {alias} in {directory()} — "{command} payloads edit NAME" writes one')
            return
        for payload in found:
            info(f'{payload.name}  {payload.path}')

    @payloads_app.callback()
    def bare(ctx: typer.Context) -> None:
        if ctx.invoked_subcommand is None:
            print_list(as_json=False)

    @payloads_app.command(
        'list',
        epilog=(
            'Examples:\n\n'
            f'{command} payloads list  # the payload names that run --payload-name takes\n\n'
            f'{command} payloads list --json  # each name with the file holding it, for a script'
        ),
    )
    def list_payloads(
        as_json: Annotated[bool, typer.Option('--json', help='Emit machine-readable JSON to stdout.')] = False,
    ) -> None:
        """List each named payload with the file holding it."""
        print_list(as_json)

    @payloads_app.command(
        'edit',
        epilog=f'Example:\n\n{command} payloads edit nightly-backfill  # write the body that run --payload-name nightly-backfill sends',
    )
    def edit(name: Annotated[str, typer.Argument(help='The payload to open, written as {} first where it is new.')]) -> None:
        """Open one named payload in your editor ($VISUAL, then $EDITOR, then vi), creating it as {} where it is missing.

        It is plain JSON, sent as written to every environment, so nothing in it is substituted."""
        if fault := payload_name_fault(name):
            raise Refusal(fault)
        editor = external_command.editor_argv()
        path = payload_path(directory(), name)
        seeded = None
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            seeded = '{}\n'
            path.write_text(seeded)
        if not external_command.edit_file(editor, path, seeded=seeded):
            info(f'nothing was saved, so there is no payload {name}')
            return
        read_named_payload(path)
        info(f'{"created" if seeded is not None else "saved"} {path}')

    return payloads_app
