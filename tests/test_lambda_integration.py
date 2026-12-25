"""Live AWS tests for the Lambda verbs.

Opt-in: `uv run pytest --run-integration`. Each test creates a throwaway function with a published
version 1 and a `live` alias, drives dectl's verbs against it, and deletes it. The few invocations
cost a fraction of a cent.

The credentials need the Lambda actions and `iam:PassRole` on the role `DECTL_IT_LAMBDA_ROLE_ARN`
names, or `iam:CreateRole` when it names none, because the fixture then makes its own.
"""

import contextlib
import io
import json
import time
import uuid
import zipfile
from types import SimpleNamespace

import botocore.exceptions
import pytest

from dectl.commands.lambda_ import make_lambda_app
from dectl.config import DectlConfig
from tests.conftest import RefusalRunner

pytestmark = pytest.mark.integration

runner = RefusalRunner()

PLAIN_HANDLER = 'def handler(event, context):\n    return {returns!r}\n'
# The python3.13 runtime carries the durable execution SDK, so the archive holds the handler alone.
DURABLE_HANDLER = (
    'from aws_durable_execution_sdk_python import durable_execution\n\n\n'
    '@durable_execution\ndef handler(event, context):\n    return {returns!r}\n'
)
DURABLE_CONFIG = {'DurableConfig': {'ExecutionTimeout': 60, 'RetentionPeriodInDays': 1}}


def archive(source: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as zipped:
        zipped.writestr('handler.py', source)
    return buffer.getvalue()


@contextlib.contextmanager
def live_function(session, role_arn: str, source: str, **create_kwargs):
    """A function with a published version 1 and a `live` alias on it, deleted whatever the test does.

    Lambda refuses a role it cannot assume yet with InvalidParameterValueException, and a new
    role takes seconds to propagate, so creation retries that case for up to 90 seconds."""
    client = session.client('lambda')
    logs = session.client('logs')
    name = f'dectl-it-{uuid.uuid4().hex[:8]}'
    deadline = time.time() + 90
    while True:
        try:
            client.create_function(
                FunctionName=name,
                Runtime='python3.13',
                Role=role_arn,
                Handler='handler.handler',
                Code={'ZipFile': archive(source)},
                Timeout=30,
                **create_kwargs,
            )
            break
        except botocore.exceptions.ClientError as exc:
            if exc.response['Error']['Code'] == 'InvalidParameterValueException' and time.time() < deadline:
                time.sleep(5)
                continue
            raise
    try:
        client.get_waiter('function_active_v2').wait(FunctionName=name)
        client.create_alias(FunctionName=name, Name='live', FunctionVersion=client.publish_version(FunctionName=name)['Version'])
        yield name
    finally:
        client.delete_function(FunctionName=name)
        # A supplied role that may write logs leaves the group behind, and Lambda creates it again
        # for an invocation still delivering, so it goes after the function.
        with contextlib.suppress(logs.exceptions.ResourceNotFoundException):
            logs.delete_log_group(logGroupName=f'/aws/lambda/{name}')


def write_handler(root, source: str) -> None:
    (root / 'code').mkdir(exist_ok=True)
    (root / 'code' / 'handler.py').write_text(source)


def lambda_app(session, monkeypatch, root, name: str, *, durable: bool = False):
    """The `lambda` app for one function aliased `fn`, deploying `root/code`, through `session`."""
    config = DectlConfig.model_validate(
        {
            'defaults': {'account_id': '1'},
            'pipelines': {
                'proj': {
                    'resolve_paths_from': str(root),
                    'lambdas': {'fn': {'name': name, 'source_dir': 'code', 'live_alias': 'live', 'durable': durable}},
                }
            },
        }
    )
    monkeypatch.setattr('dectl.commands.lambda_.make_session', lambda _config: session)
    return make_lambda_app('proj', config.pipelines['proj'], config)


def executions_once_settled(app) -> list[dict]:
    """`executions --json`, read again until it lists a row and no row is RUNNING.

    The listing lags the synchronous invoke that ran the execution. Measured on 2026-12-25 in
    us-east-2: RUNNING for 0.7 seconds after the invoke returned, while GetDurableExecution read
    SUCCEEDED at once."""
    deadline = time.time() + 30
    while True:
        listed = runner.invoke(app, ['fn', 'executions', '--json'])
        assert listed.exit_code == 0, listed.stderr
        rows = json.loads(listed.stdout)['executions']
        if (rows and all(row['status'] != 'RUNNING' for row in rows)) or time.time() > deadline:
            return rows
        time.sleep(1)


class OtherDeployDuringTheWait:
    """The real Lambda client, with a second deploy uploading its code while dectl waits on its own."""

    def __init__(self, client, other_code: bytes) -> None:
        self.client = client
        self.other_code = other_code

    def __getattr__(self, name):
        return getattr(self.client, name)

    def get_waiter(self, name):
        waiter = self.client.get_waiter(name)

        def wait(**kwargs):
            # Lambda refuses a second update while the first is in progress, so the other
            # deploy lands after dectl's settles and before dectl publishes.
            waiter.wait(**kwargs)
            self.client.update_function_code(FunctionName=kwargs['FunctionName'], ZipFile=self.other_code)
            waiter.wait(**kwargs)

        return SimpleNamespace(wait=wait)


def test_publish_moves_the_alias_to_the_uploaded_code_and_refuses_code_another_deploy_replaced(
    session, lambda_role_arn, tmp_path, monkeypatch
):
    """Only Lambda says whether the hash `UpdateFunctionCode` returns still matches after the
    waiter, and which error a hash another deploy replaced is refused with."""
    client = session.client('lambda')

    with live_function(session, lambda_role_arn, PLAIN_HANDLER.format(returns='first')) as name:
        write_handler(tmp_path, PLAIN_HANDLER.format(returns='deployed'))
        app = lambda_app(session, monkeypatch, tmp_path, name)

        published = runner.invoke(app, ['fn', 'deploy', '--publish'])

        assert published.exit_code == 0, published.stderr
        live_version = client.get_alias(FunctionName=name, Name='live')['FunctionVersion']
        assert live_version != '1'
        latest = client.get_function_configuration(FunctionName=name)['CodeSha256']
        assert client.get_function_configuration(FunctionName=name, Qualifier=live_version)['CodeSha256'] == latest

        write_handler(tmp_path, PLAIN_HANDLER.format(returns='mine'))
        racing = SimpleNamespace(
            client=lambda service, **_kwargs: OtherDeployDuringTheWait(client, archive(PLAIN_HANDLER.format(returns='theirs')))
        )
        monkeypatch.setattr('dectl.commands.lambda_.make_session', lambda _config: racing)

        refused = runner.invoke(app, ['fn', 'deploy', '--publish'])

        assert refused.exit_code == 1
        assert 'no version was published' in ' '.join(refused.stderr.split())
        assert client.get_alias(FunctionName=name, Name='live')['FunctionVersion'] == live_version


def test_run_invokes_the_code_a_deploy_left_on_latest_while_the_alias_stays(session, lambda_role_arn, tmp_path, monkeypatch):
    """Only Lambda says that an unqualified invoke, through a client that never retries, runs
    the code a deploy without --publish uploaded."""
    client = session.client('lambda')

    with live_function(session, lambda_role_arn, PLAIN_HANDLER.format(returns='first')) as name:
        write_handler(tmp_path, PLAIN_HANDLER.format(returns='deployed'))
        app = lambda_app(session, monkeypatch, tmp_path, name)

        deployed = runner.invoke(app, ['fn', 'deploy'])
        assert deployed.exit_code == 0, deployed.stderr
        # A deploy without --publish returns once Lambda takes the code, and an invoke before the
        # update settles still runs the code it replaced.
        client.get_waiter('function_updated_v2').wait(FunctionName=name)

        ran = runner.invoke(app, ['fn', 'run', '--json'])

        assert ran.exit_code == 0, ran.stderr
        assert json.loads(ran.stdout) == 'deployed'
        assert client.get_alias(FunctionName=name, Name='live')['FunctionVersion'] == '1'


def test_a_durable_run_is_listed_on_its_version_and_its_history_is_found_after_the_next_publish(
    session, lambda_role_arn, tmp_path, monkeypatch
):
    """Only Lambda says which version an execution started through the alias records, and
    whether a run from before the next publish is still reachable by its name, by a tail of it,
    and as the newest run."""
    client = session.client('lambda')
    execution_name = f'it-{uuid.uuid4().hex[:8]}'

    with live_function(session, lambda_role_arn, DURABLE_HANDLER.format(returns='first'), **DURABLE_CONFIG) as name:
        write_handler(tmp_path, DURABLE_HANDLER.format(returns='done'))
        app = lambda_app(session, monkeypatch, tmp_path, name, durable=True)

        published = runner.invoke(app, ['fn', 'deploy', '--publish'])
        assert published.exit_code == 0, published.stderr
        assert client.get_alias(FunctionName=name, Name='live')['FunctionVersion'] == '2'

        started = runner.invoke(app, ['fn', 'run', '--name', execution_name])

        assert started.exit_code == 0, started.stderr
        assert json.loads(started.stdout.splitlines()[-1]) == 'done'

        [execution] = executions_once_settled(app)

        assert (execution['name'], execution['status'], execution['version']) == (execution_name, 'SUCCEEDED', '2')
        assert f'durable execution: {execution["arn"]}' in ' '.join(started.stdout.split())

        before = runner.invoke(app, ['fn', 'history', execution_name, '--json'])
        assert before.exit_code == 0, before.stderr
        assert json.loads(before.stdout)

        write_handler(tmp_path, DURABLE_HANDLER.format(returns='next'))
        republished = runner.invoke(app, ['fn', 'deploy', '--publish'])
        assert republished.exit_code == 0, republished.stderr
        assert client.get_alias(FunctionName=name, Name='live')['FunctionVersion'] == '3'

        # The live version now holds no execution, so each read has to reach version 2.
        everywhere = runner.invoke(app, ['fn', 'executions', '--all-versions', '--json'])
        assert everywhere.exit_code == 0, everywhere.stderr
        assert [row['arn'] for row in json.loads(everywhere.stdout)['executions']] == [execution['arn']]

        for handle in ([execution_name], [execution_name[-6:]], []):
            after = runner.invoke(app, ['fn', 'history', *handle, '--json'])

            assert after.exit_code == 0, after.stderr
            assert json.loads(after.stdout) == json.loads(before.stdout)
            assert 'found under version 2' in after.stderr
