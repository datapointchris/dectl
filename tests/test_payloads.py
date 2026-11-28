import json

import typer

from dectl.commands.lambda_ import make_lambda_app
from dectl.main import DectlGroup
from tests.conftest import RefusalRunner
from tests.test_lambda import FakeLambda
from tests.test_lambda import make_config
from tests.test_lambda import patch_session

runner = RefusalRunner()


def test_a_named_payload_is_listed_edited_and_sent_by_run(monkeypatch, tmp_path):
    monkeypatch.setattr('dectl.config.CONFIG_PATH', tmp_path / 'config.yaml')
    editor = tmp_path / 'editor'
    editor.write_text('#!/bin/sh\nprintf \'{"days": 7}\\n\' > "$1"\n')
    editor.chmod(0o755)
    monkeypatch.delenv('VISUAL', raising=False)
    monkeypatch.setenv('EDITOR', str(editor))
    client = FakeLambda()
    patch_session(monkeypatch, client)
    config = make_config({'notifier': {'name': 'fn', 'source_dir': 'code'}})
    app = make_lambda_app('proj', config.pipelines['proj'], config)

    edited = runner.invoke(app, ['notifier', 'payloads', 'edit', 'nightly-backfill'])
    listed = runner.invoke(app, ['notifier', 'payloads', 'list', '--json'])
    sent = runner.invoke(app, ['notifier', 'run', '--payload-name', 'nightly-backfill'])

    held = tmp_path / 'payloads' / 'proj' / 'lambda' / 'notifier' / 'nightly-backfill.json'
    assert edited.exit_code == 0, edited.stderr
    assert json.loads(listed.stdout)['payloads'] == [{'name': 'nightly-backfill', 'path': str(held)}]
    assert sent.exit_code == 0, sent.stderr
    assert json.loads(client.invoke_kwargs['Payload']) == {'days': 7}


def test_an_editor_exiting_1_on_a_new_payload_leaves_no_payload_and_fails(monkeypatch, tmp_path):
    # An aborted edit, such as vim's :cq, once left {} behind under the name, and run sent it.
    monkeypatch.setattr('dectl.config.CONFIG_PATH', tmp_path / 'config.yaml')
    editor = tmp_path / 'editor'
    editor.write_text('#!/bin/sh\nexit 1\n')
    editor.chmod(0o755)
    monkeypatch.delenv('VISUAL', raising=False)
    monkeypatch.setenv('EDITOR', str(editor))
    config = make_config({'notifier': {'name': 'fn', 'source_dir': 'code'}})
    root = typer.Typer(cls=DectlGroup)
    root.callback()(lambda: None)
    root.add_typer(make_lambda_app('proj', config.pipelines['proj'], config), name='lambda')

    edited = runner.invoke(root, ['lambda', 'notifier', 'payloads', 'edit', 'nightly-backfill'])
    listed = runner.invoke(root, ['lambda', 'notifier', 'payloads', 'list', '--json'])

    assert edited.exit_code == 1
    assert json.loads(listed.stdout)['payloads'] == []


def test_run_refuses_a_payload_it_does_not_hold_or_a_second_body(monkeypatch, tmp_path):
    monkeypatch.setattr('dectl.config.CONFIG_PATH', tmp_path / 'config.yaml')
    held = tmp_path / 'payloads' / 'proj' / 'lambda' / 'notifier'
    held.mkdir(parents=True)
    (held / 'nightly-backfill.json').write_text('{}')
    client = FakeLambda()
    patch_session(monkeypatch, client)
    config = make_config({'notifier': {'name': 'fn', 'source_dir': 'code'}})
    # The root group is what turns a Refusal into an exit.
    root = typer.Typer(cls=DectlGroup)
    root.callback()(lambda: None)
    root.add_typer(make_lambda_app('proj', config.pipelines['proj'], config), name='lambda')

    missing = runner.invoke(root, ['lambda', 'notifier', 'run', '--payload-name', 'nightly'])
    both = runner.invoke(root, ['lambda', 'notifier', 'run', '--payload-name', 'nightly-backfill', '--payload-file', '-'], input='{}')

    assert missing.exit_code == 1
    assert 'the payloads held: nightly-backfill' in missing.stderr
    assert both.exit_code == 1
    assert client.invoke_kwargs == {}
