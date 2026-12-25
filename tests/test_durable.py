import datetime as dt

import pytest
from botocore.exceptions import ClientError

from dectl.durable import fetch_history
from dectl.durable import format_duration
from dectl.durable import listing_qualifier
from dectl.durable import render_durable_event
from dectl.durable import render_execution_header
from dectl.durable import resolve_execution
from dectl.durable import sweep_executions
from dectl.durable import tail_durable_history
from dectl.durable import version_of
from dectl.output import Refusal
from dectl.output import console
from tests.conftest import history_page

STARTED = dt.datetime(2026, 7, 30, 12)


class FakeLambdaClient:
    """Lambda stand-in for the durable execution APIs.

    Executions are keyed by the version in their ARN, matching the service: a qualified list call
    filters to that one version, which is what makes an alias unusable there, and an unqualified
    one spans every version. A name filter beside a qualifier is refused."""

    def __init__(
        self,
        executions: list[dict] | None = None,
        history: list[dict] | None = None,
        history_page_size: int = 1000,
        aliases: dict[str, str] | None = None,
        versions: list[str] | None = None,
    ) -> None:
        self.executions = executions or []
        self.history = history or []
        self.history_page_size = history_page_size
        self.aliases = aliases or {}
        self.versions = versions or ['$LATEST', '1']
        self.list_calls: list[dict] = []
        self.get_calls: list[dict] = []
        self.history_calls: list[dict] = []

    def get_alias(self, FunctionName, Name) -> dict:
        if Name not in self.aliases:
            raise ClientError({'Error': {'Code': 'ResourceNotFoundException', 'Message': 'no alias'}}, 'GetAlias')
        return {'FunctionVersion': self.aliases[Name]}

    def list_versions_by_function(self, **kwargs) -> dict:
        return {'Versions': [{'Version': version} for version in self.versions]}

    def list_durable_executions_by_function(self, **kwargs) -> dict:
        self.list_calls.append(kwargs)
        qualifier = kwargs.get('Qualifier')
        if qualifier is not None and kwargs.get('DurableExecutionName'):
            raise ClientError(
                {
                    'Error': {
                        'Code': 'InvalidParameterValueException',
                        'Message': 'Cannot filter by DurableExecutionName when both FunctionName and Qualifier are provided',
                    }
                },
                'ListDurableExecutionsByFunction',
            )
        if qualifier is not None and not (qualifier.startswith('$LATEST') or qualifier.isdigit()):
            raise ClientError(
                {'Error': {'Code': 'InvalidParameterValueException', 'Message': 'cannot filter durable executions by alias'}},
                'ListDurableExecutionsByFunction',
            )
        matches = [e for e in self.executions if qualifier is None or version_of(e) == qualifier]
        if kwargs.get('DurableExecutionName'):
            matches = [e for e in matches if e['DurableExecutionName'] == kwargs['DurableExecutionName']]
        # The service narrows on Statuses too. Ignoring it here made a listing's scope
        # unexpressible, which is what hid a resolver reading one listing and consuming another.
        if kwargs.get('Statuses'):
            matches = [e for e in matches if e.get('Status') in kwargs['Statuses']]
        return {'DurableExecutions': matches[: kwargs.get('MaxItems', 100)]}

    def get_durable_execution(self, **kwargs) -> dict:
        self.get_calls.append(kwargs)
        for execution in self.executions:
            if execution['DurableExecutionArn'] == kwargs['DurableExecutionArn']:
                return execution
        return {'DurableExecutionArn': kwargs['DurableExecutionArn'], 'Status': 'SUCCEEDED'}

    def get_durable_execution_history(self, **kwargs) -> dict:
        """One execution's history, served the way GetDurableExecutionHistory does."""
        self.history_calls.append(kwargs)
        page, marker = history_page(
            self.history,
            reverse=kwargs.get('ReverseOrder', False),
            asked=kwargs.get('MaxItems'),
            largest=self.history_page_size,
            token=kwargs.get('Marker'),
        )
        return {'Events': page} | ({'NextMarker': marker} if marker else {})


def execution(name: str, status: str = 'SUCCEEDED', ended: dt.datetime | None = None, version: str = '7', started=STARTED) -> dict:
    return {
        'DurableExecutionArn': f'arn:aws:lambda:us-east-2:1:function:fn:{version}/durable-execution/{name}/x',
        'DurableExecutionName': name,
        'Status': status,
        'StartTimestamp': started,
        'EndTimestamp': ended,
    }


def capture_durable_event(event: dict) -> str:
    with console.capture() as capture:
        render_durable_event(event)
    return capture.get()


def test_listing_qualifier_exits_when_the_alias_does_not_exist():
    client = FakeLambdaClient(aliases={})

    with pytest.raises(Refusal):
        listing_qualifier(client, 'fn', 'live')


def test_sweep_merges_versions_newest_execution_first():
    # After a deploy --publish the alias points at a new version, leaving the previous run's
    # executions under the old one; a sweep is what finds them again.
    client = FakeLambdaClient(
        [
            execution('old-run', version='6', started=dt.datetime(2026, 7, 30, 10)),
            execution('new-run', started=dt.datetime(2026, 7, 30, 12)),
        ],
        versions=['$LATEST', '6', '7'],
    )

    found, scanned = sweep_executions(client, 'fn', limit=10)

    assert [e['DurableExecutionName'] for e in found] == ['new-run', 'old-run']
    assert scanned == ['7', '6', '$LATEST']


def test_resolve_execution_defaults_to_the_most_recent():
    client = FakeLambdaClient([execution('order-9'), execution('order-8')], aliases={'live': '7'})

    found = resolve_execution(client, 'fn', '7')

    assert found['DurableExecutionName'] == 'order-9'
    assert client.list_calls[0]['MaxItems'] == 1
    assert client.list_calls[0]['Qualifier'] == '7'


def test_resolve_execution_finds_a_name_on_an_older_version():
    # The name came from the console; which version ran it is not something you can be expected
    # to know, and after a deploy it is no longer the one the alias points at.
    client = FakeLambdaClient([execution('order-8', version='6')], versions=['$LATEST', '6', '7'])

    found = resolve_execution(client, 'fn', '7', 'order-8')

    assert found['DurableExecutionName'] == 'order-8'


def test_resolve_execution_uses_an_arn_directly():
    client = FakeLambdaClient([execution('order-9')])
    arn = execution('order-9')['DurableExecutionArn']

    found = resolve_execution(client, 'fn', '7', arn)

    assert found['DurableExecutionName'] == 'order-9'
    # An ARN identifies the execution outright, so there is nothing to search for.
    assert client.list_calls == []


def test_resolve_execution_exits_when_nothing_matches():
    client = FakeLambdaClient([])

    with pytest.raises(Refusal) as raised:
        resolve_execution(client, 'fn', '7', 'no-such-run')

    assert not raised.value.ambiguous


def test_format_duration_covers_a_suspended_workflow():
    # Elapsed time spans durable waits, so it runs from seconds to months. Days are their own
    # unit for that reason: a wait of a quarter reported in hours is a number nobody can read.
    assert format_duration(STARTED, STARTED + dt.timedelta(seconds=4.2)) == '4.2s'
    assert format_duration(STARTED, STARTED + dt.timedelta(minutes=3, seconds=7)) == '3m07s'
    assert format_duration(STARTED, STARTED + dt.timedelta(hours=5, minutes=5)) == '5h05m'
    assert format_duration(STARTED, STARTED + dt.timedelta(hours=26, minutes=5)) == '1d02h'
    assert format_duration(STARTED, STARTED + dt.timedelta(days=91)) == '91d00h'
    assert format_duration(STARTED, None) == ''


def test_render_durable_event_expands_a_step_failure():
    event = {
        'EventType': 'StepFailed',
        'EventTimestamp': STARTED,
        'Name': 'charge-card',
        'StepFailedDetails': {
            'Error': {
                'Payload': {
                    'ErrorType': 'ValueError',
                    'ErrorMessage': 'card declined',
                    'StackTrace': ['  File "handler.py", line 12', '    raise ValueError'],
                }
            },
            'RetryDetails': {'CurrentAttempt': 3},
        },
    }
    output = capture_durable_event(event)

    assert 'ValueError' in output
    assert 'card declined' in output
    assert 'handler.py' in output
    assert 'attempt' in output


def test_render_execution_header_surfaces_the_failure_reason():
    # GetDurableExecution returns Error unwrapped, unlike the history events' Payload envelope.
    failed = execution('order-9', status='FAILED', ended=STARTED + dt.timedelta(seconds=5))
    failed['Error'] = {'ErrorType': 'RuntimeError', 'ErrorMessage': 'step exhausted retries'}

    with console.capture() as capture:
        render_execution_header(failed)
    output = capture.get()

    assert 'FAILED' in output
    assert 'step exhausted retries' in output


def test_tail_durable_history_prints_a_growing_execution_once_in_order(monkeypatch):
    def event(number: int, kind: str) -> dict:
        return {'EventId': number, 'EventType': kind, 'EventTimestamp': STARTED}

    client = FakeLambdaClient(history=[event(1, 'ExecutionStarted'), event(2, 'StepStarted')], history_page_size=2)
    appended = [[event(3, 'StepSucceeded'), event(4, 'WaitStarted')], [event(5, 'ExecutionSucceeded')]]
    monkeypatch.setattr('dectl.durable.time.sleep', lambda _seconds: client.history.extend(appended.pop(0)))

    with console.capture() as capture:
        tail_durable_history(client, 'arn:exec', follow=True)

    printed = [line.split()[1] for line in capture.get().splitlines() if line and not line.startswith(' ')]
    assert printed == ['ExecutionStarted', 'StepStarted', 'StepSucceeded', 'WaitStarted', 'ExecutionSucceeded']
    # Each poll reads back only to the newest event it has shown, and stops at the terminal one.
    assert len(client.history_calls) == 4
    # `history --json` reads forward across every page.
    assert [found['EventId'] for found in fetch_history(client, 'arn:exec')] == [1, 2, 3, 4, 5]


def test_resolve_execution_takes_a_unique_tail_of_the_name():
    # Lambda names an unnamed execution with a UUID; its tail is the only part anyone retypes.
    client = FakeLambdaClient(
        [execution('090c4189-b18b-4296-9d0c-cfd01dc3a122'), execution('7f2a9c31-4d5e-4a1b-9c8d-2e3f4a5b6c7d')],
        versions=['$LATEST', '7'],
    )

    found = resolve_execution(client, 'fn', '7', 'cfd01dc3a122')

    assert found['DurableExecutionName'] == '090c4189-b18b-4296-9d0c-cfd01dc3a122'


def test_resolve_execution_prefers_a_whole_name_over_a_tail_of_another():
    # 'run-7' is both a name and the tail of 'nightly-run-7'. The exact name wins itself.
    client = FakeLambdaClient([execution('nightly-run-7'), execution('run-7')], versions=['$LATEST', '7'])

    found = resolve_execution(client, 'fn', '7', 'run-7')

    assert found['DurableExecutionName'] == 'run-7'


def test_an_ambiguous_tail_is_a_usage_error_naming_the_candidates():
    # Picking the newest would resolve silently to something the caller did not name.
    client = FakeLambdaClient([execution('batch-alpha-99'), execution('batch-beta-99')], versions=['$LATEST', '7'])

    with pytest.raises(Refusal) as raised:
        resolve_execution(client, 'fn', '7', '99')

    assert raised.value.ambiguous
    listed = '\n'.join(raised.value.lines)
    assert 'batch-alpha-99' in listed
    assert 'batch-beta-99' in listed
