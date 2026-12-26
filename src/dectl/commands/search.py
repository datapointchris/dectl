from collections.abc import Callable
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING
from typing import Any
from typing import NamedTuple

import typer
from rich.table import Table

from dectl.output import console
from dectl.output import emit_json
from dectl.output import error
from dectl.output import info
from dectl.output import literal_markup

if TYPE_CHECKING:
    import boto3

# One row per resource, its name first. The name is what the keyword is matched against.
Row = list[str]


def s3_buckets(client: Any) -> Iterator[Row]:
    for bucket in client.list_buckets().get('Buckets', []):
        yield [bucket['Name']]


def lambda_functions(client: Any) -> Iterator[Row]:
    for page in client.get_paginator('list_functions').paginate():
        for fn in page.get('Functions', []):
            yield [fn['FunctionName'], fn.get('Runtime', ''), fn.get('LastModified', '')]


def lambda_layers(client: Any) -> Iterator[Row]:
    for page in client.get_paginator('list_layers').paginate():
        for layer in page.get('Layers', []):
            yield [layer['LayerName'], str(layer.get('LatestMatchingVersion', {}).get('Version', ''))]


def glue_jobs(client: Any) -> Iterator[Row]:
    for page in client.get_paginator('list_jobs').paginate():
        for name in page.get('JobNames', []):
            yield [name]


def state_machines(client: Any) -> Iterator[Row]:
    for page in client.get_paginator('list_state_machines').paginate():
        for machine in page.get('stateMachines', []):
            yield [machine['name'], machine.get('status', '')]


def iam_roles(client: Any) -> Iterator[Row]:
    for page in client.get_paginator('list_roles').paginate():
        for role in page.get('Roles', []):
            yield [role['RoleName']]


def iam_policies(client: Any) -> Iterator[Row]:
    for page in client.get_paginator('list_policies').paginate(Scope='Local'):
        for policy in page.get('Policies', []):
            yield [policy['PolicyName']]


def secrets(client: Any) -> Iterator[Row]:
    for page in client.get_paginator('list_secrets').paginate():
        for secret in page.get('SecretList', []):
            yield [secret['Name']]


class Searcher(NamedTuple):
    """One service `dectl search` scans: the client it lists names with, and how."""

    service: str
    # S3 and IAM list from a global endpoint, so their clients take no region.
    regional: bool
    scan: Callable[[Any], Iterator[Row]]

    def client(self, session: 'boto3.Session', region: str) -> Any:
        return session.client(self.service, region_name=region) if self.regional else session.client(self.service)


# The services `dectl search` scans, in the order it prints them. The search command's help and
# the scan both read this, so a service added here is searched and documented at once.
SEARCHERS: dict[str, Searcher] = {
    's3': Searcher('s3', False, s3_buckets),
    'lambda': Searcher('lambda', True, lambda_functions),
    'lambda-layers': Searcher('lambda', True, lambda_layers),
    'glue': Searcher('glue', True, glue_jobs),
    'stepfunctions': Searcher('stepfunctions', True, state_machines),
    'iam-roles': Searcher('iam', False, iam_roles),
    'iam-policies': Searcher('iam', False, iam_policies),
    'secrets': Searcher('secretsmanager', True, secrets),
}


class ServiceScan(NamedTuple):
    """What one service's scan found: its matching rows, or why it could not be read."""

    rows: list[Row]
    # None when the service was read to its last page. A failed scan matched nothing it can vouch
    # for, so its reason is kept apart from the rows rather than standing in for one.
    unreadable: str | None = None


def search_service(client: Any, keyword: str, service: str) -> ServiceScan:
    needle = keyword.lower()
    try:
        return ServiceScan([row for row in SEARCHERS[service].scan(client) if needle in row[0].lower()])
    except Exception as e:
        return ServiceScan([], str(e))


def run_search(session: 'boto3.Session', keyword: str, region: str, as_json: bool = False) -> None:
    """Scan every service at once, print the matches in `SEARCHERS` order, and exit 1 if any scan failed.

    The scans share nothing, so the search waits on its slowest service rather than on all of
    them in turn. Every client is built here first, one after another, because a boto3 session
    is not safe to use from several threads and a client is."""
    clients = {service: searcher.client(session, region) for service, searcher in SEARCHERS.items()}
    with ThreadPoolExecutor(max_workers=len(SEARCHERS)) as pool:
        futures = {service: pool.submit(search_service, clients[service], keyword, service) for service in SEARCHERS}
    scans = {service: future.result() for service, future in futures.items()}
    matches = {service: scan.rows for service, scan in scans.items() if scan.rows}
    unreadable = {service: scan.unreadable for service, scan in scans.items() if scan.unreadable is not None}

    if as_json:
        emit_json({'keyword': keyword, 'region': region, 'matches': matches, 'unreadable': unreadable})
    else:
        read = [service for service in SEARCHERS if service not in unreadable]
        if not matches and read:
            regional = ', '.join(service for service in read if SEARCHERS[service].regional)
            everywhere = ', '.join(service for service in read if not SEARCHERS[service].regional)
            info(f'no name contains "{literal_markup(keyword)}" in {region} ({regional}) or in any region ({everywhere})')

        for service, rows in matches.items():
            table = Table(title=service, show_header=False, title_style='bold cyan')
            for row in rows:
                table.add_row(*row)
            console.print(table)
            console.print()

    for service, reason in unreadable.items():
        error(f'{service} could not be read, so it was not searched: {literal_markup(reason)}')
    if unreadable:
        raise typer.Exit(1)
