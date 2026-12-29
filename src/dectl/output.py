import datetime as dt
import json
import re
import sys
from typing import Any

from rich.console import Console
from rich.console import RenderableType
from rich.markup import escape
from rich.table import Table
from rich.text import Text

console = Console()
# Everything that is not data goes here: warnings, and every message a command refuses with.
# stdout belongs to the answer, so a `--json` read piped into jq and an `s3 export` inside
# eval "$(...)" both stay parseable on the path where the command fails.
stderr_console = Console(stderr=True)

# OSC up to its BEL or ST, CSI to its final byte, any other ESC sequence, then each C0 or C1 byte
# but newline and tab. Rich drops only BEL, BS, VT, FF and CR, so a log line, build console or API
# message printed as it arrived could set the clipboard, retitle the window or hide the lines
# around it.
CONTROL_SEQUENCE = re.compile(
    r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|\x1b[ -/]*[0-~]|[\x00-\x08\x0b-\x1f\x7f-\x9f]'
)


def strip_control_sequences(text: str) -> str:
    """Text a command did not write, with nothing left in it that a terminal would act on."""
    return CONTROL_SEQUENCE.sub('', text)


def literal_markup(value: object) -> str:
    """Remote or stored text as Rich markup that prints it as plain characters."""
    return escape(strip_control_sequences(str(value)))


def json_text(value: object) -> str:
    """A value JSON has no type for, as text: a datetime as its UTC instant, anything else by str().

    A program reads `--json`, so an instant is ISO 8601 in UTC ending in Z, whatever zone the
    service handed over or this machine runs in."""
    if isinstance(value, dt.datetime):
        return value.astimezone(dt.UTC).isoformat().replace('+00:00', 'Z')
    return str(value)


def emit_json(data: Any) -> None:
    """Print data as JSON to stdout with a stable, machine-readable shape.

    Uses a bare print() rather than the rich console so no markup or ANSI escapes leak into
    output a script may pipe into jq. `json_text` writes datetimes and other non-JSON types
    as strings instead of raising."""
    print(json.dumps(data, indent=2, default=json_text))


# The schema_version of each document with a schema under `schemas/`, by the schema's name. A
# change an older reader would misread raises its number, here and in the schema's `const`.
SCHEMA_VERSIONS = {
    'env': 1,
    'list': 1,
    'glue-runs': 2,
    'sfn-runs': 2,
    'lambda-executions': 1,
    'iceberg-snapshots': 1,
    'iceberg-history': 1,
    'jenkins-status': 1,
    'payloads-list': 1,
}


def emit_document(schema: str, fields: dict[str, Any]) -> None:
    """Print a read whose shape is `schemas/<schema>.schema.json`, with its schema_version first.

    A collection is a field of the document rather than the document, so the version has a place."""
    emit_json({'schema_version': SCHEMA_VERSIONS[schema], **fields})


class Refusal(Exception):
    """A read that cannot answer, carrying the lines that say why.

    A domain module raises this rather than printing and exiting, so a caller can keep going,
    collect several, or write them into a `--json` document. The root group prints the lines to
    stderr and picks the exit code. `ambiguous` marks a handle that matched more than one thing,
    which is a usage error and exits 2 rather than 1."""

    def __init__(self, *lines: str, ambiguous: bool = False) -> None:
        super().__init__('\n'.join(lines))
        self.lines = lines
        self.ambiguous = ambiguous


def error(message: str) -> None:
    stderr_console.print(f'[red]{message}[/red]')


def success(message: str) -> None:
    console.print(f'[green]{message}[/green]')


def info(message: str) -> None:
    console.print(message)


def warn(message: str) -> None:
    stderr_console.print(f'[yellow]warning:[/yellow] {message}')


def displayed_width(cell: RenderableType) -> int:
    """The columns a table cell of text takes on screen, with its markup left out."""
    return (cell if isinstance(cell, Text) else Text.from_markup(str(cell))).cell_len


def fits_terminal(table: Table) -> bool:
    """Whether every row of the table prints whole on one line at the width the terminal reports.

    Rich measures one row holding the widest cell of each column, which is as wide as the whole
    table. Handed the table itself, it would lay out every cell here and again to print them. The
    table's cells are text, in rich's default box."""
    widest = Table()
    for column in table.columns:
        widest.add_column(column.header)
    widest.add_row(*(max(column.cells, key=displayed_width, default='') for column in table.columns))
    return console.measure(widest, options=console.options.update_width(sys.maxsize)).maximum <= console.width


def format_time(moment: dt.datetime | None) -> str:
    """An instant as a person reads it: to the second, in this machine's zone, naming that zone.

    One layout for every table and message that shows a time. `--json` carries the instant itself.
    The spaces let a narrow table wrap the cell between the date, the clock and the zone."""
    return f'{moment.astimezone():%Y-%m-%d %H:%M:%S %Z}' if moment else ''


def format_duration(start, end) -> str:
    """Elapsed wall-clock between two datetimes, in the largest unit that stays readable.

    One spelling for every resource that shows a duration. A durable execution's elapsed time
    includes every suspended wait and an Iceberg diff can span a single commit or a month, so
    the range runs from sub-second to weeks and no single unit covers it.

    Seconds are carried below a minute. Two commits a few seconds apart are the common case for
    a streaming table, and a formatter that floors to whole minutes reports them as no time at
    all rather than as a small number."""
    if start is None or end is None:
        return ''
    seconds = abs((end - start).total_seconds())
    if seconds < 60:
        return f'{seconds:.1f}s'
    whole = int(seconds)
    minutes, whole_seconds = divmod(whole, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f'{days}d{hours:02d}h'
    return f'{hours}h{minutes:02d}m' if hours else f'{minutes}m{whole_seconds:02d}s'
