"""Every `--json` document dectl-tui reads, held to the schema under `schemas/` that the board decodes against.

The board is a separate program reading these documents, so a key renamed here breaks it with no
Python test failing. Each schema refuses an unknown key, and the board's recordings under
`tui/testdata/recorded/<schema>/` are held to the same files, so the two sides agree on one contract."""

import json
import shutil
from collections.abc import Callable
from pathlib import Path

import httpx2
import jsonschema
import pytest

import dectl.main
from dectl.commands.glue import make_glue_app
from dectl.commands.jenkins import make_jenkins_app
from dectl.commands.lambda_ import make_lambda_app
from dectl.commands.stepfunctions import make_sfn_app
from tests.conftest import LAYERED_CONFIG
from tests.conftest import RefusalRunner
from tests.conftest import write_config_files
from tests.test_glue import FakeRunGlueClient
from tests.test_glue import FakeRunSession
from tests.test_glue import deploy_config
from tests.test_iceberg import four_commit_table
from tests.test_iceberg import make_app as make_iceberg_app
from tests.test_iceberg import rolled_back_table
from tests.test_jenkins import FakeJenkins
from tests.test_jenkins import jenkins_config
from tests.test_lambda import FakeDurableLambda
from tests.test_lambda import durable_app
from tests.test_lambda import make_config as lambda_config
from tests.test_lambda import patch_session
from tests.test_stepfunctions import MACHINE_ARN
from tests.test_stepfunctions import OLD_DEFINITION
from tests.test_stepfunctions import FakeSession
from tests.test_stepfunctions import FakeStepFunctions
from tests.test_stepfunctions import make_config as sfn_config

REPO = Path(__file__).parent.parent
SCHEMAS = REPO / 'schemas'
RECORDINGS = REPO / 'tui' / 'testdata' / 'recorded'

runner = RefusalRunner()


def schema(name: str) -> jsonschema.Draft7Validator:
    document = json.loads((SCHEMAS / f'{name}.schema.json').read_text())
    jsonschema.Draft7Validator.check_schema(document)
    return jsonschema.Draft7Validator(document)


def point_config_at(monkeypatch, config: Path) -> None:
    for module in ('dectl.config', 'dectl.commands.config_cmd'):
        monkeypatch.setattr(f'{module}.CONFIG_PATH', config)


def layered(monkeypatch, tmp_path) -> None:
    shutil.copytree(LAYERED_CONFIG.parent, tmp_path / 'dectl')
    point_config_at(monkeypatch, tmp_path / 'dectl' / 'config.yaml')


def read_env(monkeypatch, tmp_path):
    config = "defaults:\n  account_id: '123456789012'\n  environments: [dev, prod]\n"
    point_config_at(monkeypatch, write_config_files(tmp_path, config))
    return runner.invoke(dectl.main.app, ['--env', 'prod', 'env', '--json'])


def read_every_pipeline(monkeypatch, tmp_path):
    layered(monkeypatch, tmp_path)
    return runner.invoke(dectl.main.app, ['list', '--json'])


def read_one_pipeline(monkeypatch, tmp_path):
    layered(monkeypatch, tmp_path)
    return runner.invoke(dectl.main.app, ['sales', 'list', '--json'])


def read_glue_runs(monkeypatch, tmp_path):
    config = deploy_config(tmp_path)
    monkeypatch.setattr('dectl.commands.glue.make_session', lambda _config: FakeRunSession(FakeRunGlueClient([])))
    return runner.invoke(make_glue_app('proj', config.pipelines['proj'], config), ['copy', 'runs', '--json'])


def read_sfn_runs(monkeypatch, tmp_path):
    config = sfn_config({'flow': {'name': 'sales-{env}-flow'}})
    client = FakeStepFunctions(MACHINE_ARN, OLD_DEFINITION)
    monkeypatch.setattr('dectl.commands.stepfunctions.make_session', lambda _config: FakeSession(client))
    return runner.invoke(make_sfn_app('proj', config.pipelines['proj'], config), ['flow', 'runs', '--json'])


def read_lambda_executions(monkeypatch, tmp_path):
    patch_session(monkeypatch, FakeDurableLambda())
    return runner.invoke(durable_app(), ['workflow', 'executions', '--json'])


def read_iceberg_snapshots(monkeypatch, tmp_path):
    app, _, _ = make_iceberg_app(four_commit_table(), monkeypatch)
    return runner.invoke(app, ['events', 'snapshots', '--json'])


def read_iceberg_history(monkeypatch, tmp_path):
    app, _, _ = make_iceberg_app(rolled_back_table(), monkeypatch)
    return runner.invoke(app, ['events', 'history', '--json'])


def read_jenkins_status(monkeypatch, tmp_path):
    fake = FakeJenkins()
    client = httpx2.Client
    monkeypatch.setattr(httpx2, 'Client', lambda **kwargs: client(transport=httpx2.MockTransport(fake.handle), **kwargs))
    config = jenkins_config(actions={'apply': {'ACTION': 'deploy'}})
    return runner.invoke(make_jenkins_app('proj', config.pipelines['proj'], config), ['status', '--json'])


def read_payloads(monkeypatch, tmp_path):
    point_config_at(monkeypatch, tmp_path / 'config.yaml')
    held = tmp_path / 'payloads' / 'proj' / 'lambda' / 'notifier'
    held.mkdir(parents=True)
    (held / 'nightly-backfill.json').write_text('{"days": 7}\n')
    config = lambda_config({'notifier': {'name': 'fn', 'source_dir': 'code'}})
    return runner.invoke(make_lambda_app('proj', config.pipelines['proj'], config), ['notifier', 'payloads', 'list', '--json'])


READS: dict[str, tuple[str, Callable]] = {
    'env': ('env', read_env),
    'list-every-pipeline': ('list', read_every_pipeline),
    'list-one-pipeline': ('list', read_one_pipeline),
    'glue-runs': ('glue-runs', read_glue_runs),
    'sfn-runs': ('sfn-runs', read_sfn_runs),
    'lambda-executions': ('lambda-executions', read_lambda_executions),
    'iceberg-snapshots': ('iceberg-snapshots', read_iceberg_snapshots),
    'iceberg-history': ('iceberg-history', read_iceberg_history),
    'jenkins-status': ('jenkins-status', read_jenkins_status),
    'payloads-list': ('payloads-list', read_payloads),
}


@pytest.mark.parametrize('read', READS, ids=list(READS))
def test_every_read_the_board_reads_matches_its_schema(read, monkeypatch, tmp_path):
    name, run = READS[read]

    result = run(monkeypatch, tmp_path)

    # jenkins status exits 3 on a build that did not succeed, and still prints its document.
    assert result.exit_code in (0, 3), result.stderr
    document = json.loads(result.stdout)
    assert document, 'an empty document proves nothing about its rows'
    errors = [f'{list(error.absolute_path)}: {error.message}' for error in schema(name).iter_errors(document)]
    assert errors == []


def recordings() -> list[Path]:
    return sorted(RECORDINGS.glob('*/*.json'))


@pytest.mark.parametrize('recording', recordings(), ids=lambda path: f'{path.parent.name}/{path.name}')
def test_every_recording_the_board_decodes_matches_its_schema(recording):
    validator = schema(recording.parent.name)

    errors = [f'{list(error.absolute_path)}: {error.message}' for error in validator.iter_errors(json.loads(recording.read_text()))]

    assert errors == []


def test_every_schema_is_read_by_a_test_or_a_recording():
    # tui-snapshot is dectl-tui's own output, which the board's Go test validates as it prints it.
    covered = {name for name, _ in READS.values()} | {path.parent.name for path in recordings()} | {'tui-snapshot'}
    assert {path.name.removesuffix('.schema.json') for path in SCHEMAS.glob('*.schema.json')} <= covered
