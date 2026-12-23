import itertools
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import typer
from pydantic import ValidationError
from rich.text import Text
from typer.core import TyperGroup

import dectl.main
from dectl.commands.glue import make_glue_app
from dectl.commands.jenkins import make_jenkins_app
from dectl.commands.lambda_ import make_lambda_app
from dectl.commands.s3 import make_s3_app
from dectl.commands.stepfunctions import make_sfn_app
from dectl.config import GLOBAL_COMMAND_NAMES
from dectl.config import JENKINS_READ_VERBS
from dectl.config import S3_SET_VERBS
from dectl.config import DectlConfig
from dectl.config import Defaults
from dectl.main import app
from dectl.resource_kinds import RESOURCE_KINDS
from dectl.resource_kinds import attached_kinds
from tests.conftest import LAYERED_CONFIG
from tests.conftest import RefusalRunner
from tests.conftest import write_config_files

runner = RefusalRunner()


def dectl_with_config(config: Path, tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """The installed entry point in a fresh process, because main.py reads config.yaml at import for the root options' defaults."""
    home = tmp_path / 'xdg-config'
    (home / 'dectl').mkdir(parents=True, exist_ok=True)
    shutil.copy(config, home / 'dectl' / 'config.yaml')
    shutil.copytree(config.parent / 'pipelines', home / 'dectl' / 'pipelines', dirs_exist_ok=True)
    env = {key: value for key, value in os.environ.items() if key != 'DECTL_ENV'}
    env |= {'XDG_CONFIG_HOME': str(home)}
    entry_point = Path(sys.executable).parent / 'dectl'
    return subprocess.run([str(entry_point), *args], capture_output=True, text=True, env=env, cwd=config.parent, check=False)


def test_the_layered_config_resolves_a_pipeline_through_the_installed_entry_point(tmp_path):
    pipeline, dataset = 'finance', 'invoices'
    listed = dectl_with_config(LAYERED_CONFIG, tmp_path, '--env', 'prod', pipeline, 'list', '--json')
    assert listed.stderr == ''
    resolved = json.loads(listed.stdout)
    prefix = f'acme-prod-{pipeline}'
    assert resolved['s3'] == {'raw': {'bucket': f'{prefix}-raw'}, 'curated': {'bucket': f'{prefix}-curated'}}
    assert {alias: (fn['name'], fn['durable']) for alias, fn in resolved['lambda'].items()} == {
        'process': (f'{prefix}-process-{dataset}', False),
        'workflow': (f'{prefix}-workflow', True),
    }
    assert {alias: (job['name'], job['script_uris']) for alias, job in resolved['glue'].items()} == {
        'load': (f'{prefix}-load', [f's3://{prefix}-scripts/scripts/load.py']),
    }
    flow = resolved['sfn']['flow']
    assert (flow['name'], flow['log_group'], flow['live_alias']) == (f'{prefix}-flow', f'/aws/vendedlogs/states/{prefix}-flow', 'live')
    assert flow['definition_substitutions'] == {
        'process_arn': f'arn:aws:lambda:us-east-2:123456789012:function:{prefix}-process-{dataset}',
        'load_job': f'{prefix}-load',
        'load_timeout_seconds': '3600',
        'min_orders': '1',
        'load_enabled': 'true',
        'landing_key': f"{{% 's3://{prefix}-raw/{dataset}/incoming/' & $states.input.date & '.json' %}}",
        'loaded_output': "{% $merge([$states.input, {'stage': 'loaded'}]) %}",
    }
    assert resolved['iceberg']['events'] | {'paths': {}} == {'database': f'acme_prod_{pipeline}', 'table': dataset, 'paths': {}}
    assert resolved['jenkins'] == {'job_path': f'data-engineering/{pipeline}-deploy', 'actions': ['apply', 'plan']}
    assert resolved['monitor'] == {'lambdas': ['process', 'workflow'], 'step_functions': ['flow']}


def test_root_help_completion_and_suggestions_offer_every_pipeline(monkeypatch):
    # A pipeline's commands are built only when a command names it, and these three read the
    # pipeline names alone, so each could lose the pipelines without any command failing.
    monkeypatch.setattr('dectl.config.CONFIG_PATH', LAYERED_CONFIG)

    # Typer forces colour when CI variables such as GITHUB_ACTIONS are set, so read plain text.
    helped = Text.from_ansi(runner.invoke(app, ['--help']).stdout).plain
    completion = {'_DECTL_COMPLETE': 'complete_bash', 'COMP_WORDS': 'dectl ', 'COMP_CWORD': '1'}
    completed = runner.invoke(app, [], env=completion, prog_name='dectl')
    mistyped = Text.from_ansi(runner.invoke(app, ['salse', 'list']).stderr).plain

    assert [line.split()[1] for line in helped.splitlines() if 'pipeline —' in line] == ['finance', 'sales']
    assert {'finance', 'sales'} <= set(completed.stdout.split())
    assert "Did you mean 'sales'?" in mistyped


def test_the_reserved_pipeline_names_are_the_root_commands():
    # A root command missing from GLOBAL_COMMAND_NAMES lets a pipeline file take its name, and
    # the root command then hides that pipeline with no error.
    root = typer.main.get_command(app)

    assert isinstance(root, TyperGroup)
    assert set(root.commands) == GLOBAL_COMMAND_NAMES


def test_the_reserved_alias_and_action_names_are_each_apps_own_commands():
    # A command missing from its set lets a bucket alias or a jenkins action take its name, and
    # one of the two then hides the other with no error.
    config = DectlConfig.model_validate(
        {
            'defaults': {'account_id': '123456789012'},
            'pipelines': {'proj': {'buckets': {'raw': 'raw-bucket'}, 'jenkins': {'job_path': 'de/proj', 'actions': {'apply': {}}}}},
        }
    )
    pipeline = config.pipelines['proj']
    assert pipeline.jenkins is not None
    s3 = typer.main.get_command(make_s3_app('proj', pipeline, config))
    jenkins = typer.main.get_command(make_jenkins_app('proj', pipeline, config))

    assert isinstance(s3, TyperGroup)
    assert isinstance(jenkins, TyperGroup)
    assert set(s3.commands) - set(pipeline.buckets) == S3_SET_VERBS
    assert set(jenkins.commands) - set(pipeline.jenkins.actions) == JENKINS_READ_VERBS


def test_update_installs_the_published_release(monkeypatch):
    calls = []
    monkeypatch.setattr('pyselfupdate.typercmd.run_update', lambda config, **kwargs: calls.append((config, kwargs)))

    result = runner.invoke(app, ['update', '--check'])

    assert result.exit_code == 0
    config, kwargs = calls[0]
    assert (config.tool, config.owner) == ('dectl', 'datapointchris')
    assert kwargs == {'check_only': True}


@pytest.fixture
def invalid_config(monkeypatch, tmp_path):
    """A config directory whose one pipeline file does not match the schema."""
    config = write_config_files(tmp_path, "defaults:\n  account_id: '1'\npipelines:\n  p:\n    step_function: {}\n")
    monkeypatch.setattr('dectl.config.CONFIG_PATH', config)


@pytest.fixture
def reported_failures(monkeypatch) -> list[ValidationError]:
    """Each load failure a command hands to `report_config_error`, the one renderer of it."""
    failures: list[ValidationError] = []
    for module in ('dectl.main', 'dectl.commands.config_cmd'):
        monkeypatch.setattr(f'{module}.report_config_error', failures.append)
    return failures


def test_version_answers_a_config_that_does_not_load(invalid_config, monkeypatch):
    # The reason the option is eager. A tool that cannot say which build it is because its
    # config is unreadable is the case a version is most often asked for.
    monkeypatch.setattr(dectl.main.importlib.metadata, 'version', lambda _: '9.9.9')
    monkeypatch.setattr(dectl.main, 'installed_commit', lambda: None)

    result = runner.invoke(app, ['--version'])

    assert result.exit_code == 0
    assert result.stdout.splitlines() == ['dectl 9.9.9']


@pytest.mark.parametrize('argv', [['list'], ['p']], ids=['root-command', 'pipeline'])
def test_a_config_that_does_not_load_is_reported_as_that_failure(invalid_config, reported_failures, argv):
    # The config exists, so reporting it as missing would point the reader at `config init`, which
    # refuses. `p` is a command built from the file that does not load, so without this report
    # Click could only call the name unknown.
    result = runner.invoke(app, argv)

    assert result.exit_code == 1
    assert [error['loc'] for failure in reported_failures for error in failure.errors()] == [('pipelines', 'p', 'step_function')]


def test_a_sibling_pipeline_file_that_does_not_load_leaves_a_pipeline_working(monkeypatch, tmp_path, reported_failures):
    # A command naming a pipeline reads config.yaml and that pipeline's file alone. Root
    # commands read every file, so `config validate` still refuses a file saved as `.yml`.
    shutil.copytree(LAYERED_CONFIG.parent, tmp_path / 'dectl')
    pipelines = tmp_path / 'dectl' / 'pipelines'
    (pipelines / 'finance.yaml').write_text('step_function: {}\n')
    (pipelines / 'orders.yml').write_text('buckets: {}\n')
    for module in ('dectl.config', 'dectl.commands.config_cmd'):
        monkeypatch.setattr(f'{module}.CONFIG_PATH', tmp_path / 'dectl' / 'config.yaml')

    sales = runner.invoke(app, ['sales', 'list', '--json'])
    finance = runner.invoke(app, ['finance', 'list'])
    validated = runner.invoke(app, ['config', 'validate'])

    assert (sales.exit_code, finance.exit_code, validated.exit_code) == (0, 1, 3)
    assert json.loads(sales.stdout)['pipeline'] == 'sales'
    own_file, every_file = reported_failures
    assert [error['loc'] for error in own_file.errors()] == [('pipelines', 'finance', 'step_function')]
    assert [(error['type'], error['input']) for error in every_file.errors()] == [('not_a_pipeline_file', 'orders.yml')]


def test_env_json_carries_every_default_the_human_view_shows(monkeypatch, tmp_path):
    """`config show` prints four resolved defaults and no machine door carried any of them.

    `aws_profile` is the one that decides which AWS account a deploy reaches. Derived from
    `Defaults.model_fields`, so a field added to the model reaches this document without an
    edit — the same derivation the human rows use, which is what keeps the two level."""
    config = write_config_files(tmp_path, "defaults:\n  account_id: '123456789012'\n  aws_profile: data-eng\n")
    monkeypatch.setattr('dectl.config.CONFIG_PATH', config)

    result = runner.invoke(dectl.main.app, ['--env', 'prod', 'env', '--json'])

    assert result.exit_code == 0
    published = json.loads(result.stdout)
    assert published == {
        'schema_version': 1,
        'environment': 'prod',
        'source': '--env',
        'default_environment': 'dev',
        'account_id': '123456789012',
        'region': 'us-east-2',
        'environments': None,
        'aws_profile': 'data-eng',
    }
    assert set(Defaults.model_fields) - {'environment'} <= set(published)


def limit_params(command, path: tuple[str, ...] = ()) -> list[tuple[str, Any]]:
    """Every `--limit` in a command tree, with the path it sits on.

    Walked rather than listed, because a resource added with its own `--limit` is covered by
    nothing when the list is written by hand, and its absence reads exactly like conformance.
    Typed structurally because typer vendors click, so the parameter classes are not importable
    under a name this repo declares."""
    here = tuple(part for part in (*path, command.name) if part)
    found = [(' '.join(here), param) for param in command.params if '--limit' in getattr(param, 'opts', ())]
    for child in getattr(command, 'commands', {}).values():
        found.extend(limit_params(child, here))
    return found


def whole_tree():
    """The assembled surface for a pipeline declaring every resource and every config-chosen verb set."""
    config = DectlConfig.model_validate(
        {
            'defaults': {'account_id': '123456789012', 'region': 'us-east-2'},
            'pipelines': {
                'proj': {
                    'glue_jobs': {
                        'source-copy': {'name': 'copy-{env}', 'script_bucket': 'sales-scripts', 'scripts': ['jobs/copy.py'], 'role': 'r'}
                    },
                    'lambdas': {
                        'router': {'name': 'router-{env}', 'source_dir': 'code', 'durable': True},
                        'notify': {'name': 'notify-{env}', 'source_dir': 'code'},
                    },
                    'step_functions': {'flow': {'name': 'flow-{env}', 'definition_file': 'flow.asl.json'}},
                    'buckets': {'raw': 'raw-{env}'},
                    'iceberg_tables': {'events': {'database': 'lakehouse', 'table': 'events'}},
                }
            },
        }
    )
    pipeline = config.pipelines['proj']
    root = typer.Typer()
    for kind in attached_kinds(pipeline, config):
        root.add_typer(kind.make_app('proj', pipeline, config), name=kind.word)
    return typer.main.get_command(root)


def test_every_limit_in_the_binary_refuses_a_negative():
    """`--limit` is a row count on every resource, and a count has a floor.

    The parser is the only thing that refuses a negative: past it, -1 reaches a slice as
    `rows[:-1]` and an AWS call as a MaxResults nobody looked at, and both exit 0 carrying a
    plausible count."""
    found = limit_params(whole_tree())

    assert {path for path, _ in found} == {
        'glue source-copy runs',
        'lambda router executions',
        'sfn flow runs',
        'iceberg events snapshots',
        'iceberg events history',
        'iceberg events files',
        'iceberg events branches',
    }
    assert [path for path, param in found if getattr(param.type, 'min', None) != 0] == []


REFERENCE_GROUPS = {kind.word for kind in RESOURCE_KINDS} | {'config'}


def reference_grammar(lines: list[str]) -> dict[str, frozenset[str]]:
    """Each command a reference table names, as `GROUP VERB`, with the long options it lists.

    A line opening on a group carries it to its later segments and to the indented lines under
    it. `ALIAS` and bracketed arguments are placeholders, and a parenthesis is a note."""
    grammar: dict[str, frozenset[str]] = {}
    group = None
    for line in lines:
        if not line.startswith(' '):
            group = None
        for segment in re.sub(r'\(.*?\)', '', line).split('·'):
            words = [word for word in segment.split() if word != 'ALIAS' and not word.startswith('[')]
            if not words:
                continue
            if words[0] in REFERENCE_GROUPS and len(words) > 1:
                group = words.pop(0)
            # A verb is its leading lowercase words, so `payloads list` reads as one.
            verb = ' '.join(itertools.takewhile(str.islower, words)) or words[0]
            path = f'{group} {verb}' if group else verb
            grammar[path] = frozenset(re.findall(r'--[a-z][a-z-]*', segment))
    return grammar


def command_surface(command, path: tuple[str, ...] | None = None) -> dict[str, frozenset[str]]:
    """Each leaf command under a group, by its space-joined path below it, with the long options it takes."""
    here = () if path is None else (*path, command.name)
    children = getattr(command, 'commands', None)
    if children is None:
        opts = itertools.chain.from_iterable(getattr(param, 'opts', ()) for param in command.params)
        options = {opt for opt in opts if opt.startswith('--')}
        return {' '.join(here): frozenset(options - {'--help'})}
    surface: dict[str, frozenset[str]] = {}
    for child in children.values():
        surface |= command_surface(child, here)
    return surface


def verbs_under(surface: dict[str, frozenset[str]], prefix: str, renamed: str) -> dict[str, frozenset[str]]:
    """The commands under `prefix`, with `prefix` written as `renamed`."""
    return {
        f'{renamed} {path.removeprefix(prefix + " ")}'.strip(): options
        for path, options in surface.items()
        if path.startswith(prefix + ' ')
    }


def test_the_reference_grammar_lists_every_verb_and_option_the_tree_has():
    """`reference` is read before any config exists, so a verb or option it omits is one a new
    user never learns of, and one it invents fails on first use."""
    tree = command_surface(whole_tree())
    instance: dict[str, frozenset[str]] = {}
    for resource, alias in [('glue', 'source-copy'), ('lambda', 'notify'), ('sfn', 'flow'), ('s3', 'raw'), ('iceberg', 'events')]:
        instance |= verbs_under(tree, f'{resource} {alias}', resource)
    assert reference_grammar(dectl.main.REFERENCE_INSTANCE_VERBS) == instance
    assert reference_grammar(dectl.main.REFERENCE_DURABLE_VERBS) == verbs_under(tree, 'lambda router', 'lambda')
    listed = reference_grammar([*dectl.main.REFERENCE_INSTANCE_VERBS, *dectl.main.REFERENCE_SET_VERBS])
    assert {kind.word for kind in RESOURCE_KINDS} <= {path.split()[0] for path in listed}

    config = DectlConfig.model_validate(
        {'defaults': {'account_id': '123456789012'}, 'pipelines': {'proj': {'jenkins': {'job_path': 'de/proj', 'actions': {'apply': {}}}}}}
    )
    jenkins = command_surface(typer.main.get_command(make_jenkins_app('proj', config.pipelines['proj'], config)))
    jenkins = {path.replace('apply', 'ACTION'): options for path, options in jenkins.items()}
    set_verbs = {path: tree[path] for path in tree if path.split()[1] in S3_SET_VERBS}
    # `list` and `monitor` are attached per pipeline by make_pipeline_app, so no tree
    # built here holds them.
    listed_set_verbs = {
        path: options for path, options in reference_grammar(dectl.main.REFERENCE_SET_VERBS).items() if path not in {'list', 'monitor'}
    }
    assert listed_set_verbs == set_verbs | {f'jenkins {path}': options for path, options in jenkins.items()}

    assert reference_grammar(dectl.main.REFERENCE_GLOBAL) == command_surface(typer.main.get_command(app))


class RefusingClient:
    """An AWS client that fails any listing call, so reaching one is a test failure.

    Glue, Step Functions and Lambda all reject a zero row count as below their minimum, so a
    `--limit 0` that reaches them is a traceback rather than an empty answer."""

    def __getattr__(self, name: str):
        def refuse(*_args, **_kwargs):
            raise AssertionError(f'--limit 0 reached AWS via {name}')

        return refuse


def test_a_zero_limit_is_answered_without_reaching_aws(monkeypatch):
    """`--limit 0` is no rows on every resource, and the three paged ones never make the call."""
    config = DectlConfig.model_validate(
        {
            'defaults': {'account_id': '123456789012', 'region': 'us-east-2'},
            'pipelines': {
                'proj': {
                    'glue_jobs': {'source-copy': {'name': 'copy', 'script_bucket': 'b', 'scripts': ['s.py'], 'role': 'r'}},
                    'lambdas': {'router': {'name': 'router', 'source_dir': 'code', 'durable': True}},
                    'step_functions': {'flow': {'name': 'flow'}},
                }
            },
        }
    )
    pipeline = config.pipelines['proj']
    monkeypatch.setattr('dectl.commands.glue.make_session', lambda _config: RefusingSession())
    monkeypatch.setattr('dectl.commands.lambda_.make_session', lambda _config: RefusingSession())
    monkeypatch.setattr('dectl.commands.stepfunctions.make_session', lambda _config: RefusingSession())

    invocations = [
        (make_glue_app('proj', pipeline, config), ['source-copy', 'runs', '--limit', '0', '--json'], 'runs'),
        (make_sfn_app('proj', pipeline, config), ['flow', 'runs', '--limit', '0', '--json'], 'runs'),
        (make_lambda_app('proj', pipeline, config), ['router', 'executions', '--limit', '0', '--json'], 'executions'),
    ]
    for resource_app, argv, rows in invocations:
        result = runner.invoke(resource_app, argv)
        assert result.exit_code == 0, f'{argv}: {result.stdout}{result.exception}'
        assert json.loads(result.stdout)[rows] == [], argv


class RefusingSession:
    def client(self, _name: str) -> RefusingClient:
        return RefusingClient()


THIS_DECTL = '/opt/dectl/bin/dectl'


def place_board(monkeypatch, tmp_path, *, installed: bool, terminal: bool) -> list[tuple[list[str], str | None]]:
    """A dectl-tui on PATH when installed, and the argv and DECTL_ENV each exec into it would have run."""
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    if installed:
        board = bin_dir / 'dectl-tui'
        board.write_text('#!/bin/sh\n')
        board.chmod(0o755)
    monkeypatch.setenv('PATH', str(bin_dir))
    monkeypatch.delenv('DECTL_ENV', raising=False)
    monkeypatch.setattr('dectl.config.CONFIG_PATH', tmp_path / 'config.yaml')
    monkeypatch.setattr('dectl.main.on_a_terminal', lambda: terminal)
    monkeypatch.setattr('pyselfupdate.notify', lambda _config: None)
    monkeypatch.setattr('dectl.main.own_program', lambda: THIS_DECTL)
    execs: list[tuple[list[str], str | None]] = []

    def replace_process(argv: list[str]) -> None:
        execs.append((argv[1:], os.environ.get('DECTL_ENV')))
        raise SystemExit(0)

    monkeypatch.setattr('dectl.external_command.replace_process', replace_process)
    return execs


@pytest.mark.parametrize(
    ('argv', 'environ', 'handed', 'inherited'),
    [
        ([], {}, [], None),
        (['--env', 'prod'], {}, ['--env', 'prod'], None),
        ([], {'DECTL_ENV': 'prod'}, [], 'prod'),
        (['--no-input', 'tui', '--view', 'resources'], {}, ['--no-input', '--view', 'resources'], None),
    ],
    ids=['config-default', 'env-flag', 'DECTL_ENV', 'tui-no-input'],
)
def test_the_root_env_and_no_input_reach_the_board(monkeypatch, tmp_path, argv, environ, handed, inherited):
    # A config default passed as --env would make every child the board runs warn on its stderr.
    # DECTL_ENV stays a variable, so the board's rows still name it as the environment's source.
    execs = place_board(monkeypatch, tmp_path, installed=True, terminal=True)

    result = runner.invoke(app, argv, env=environ)

    assert result.exit_code == 0, result.stderr
    assert execs == [(['--dectl', THIS_DECTL, *handed], inherited)]


@pytest.mark.parametrize(
    ('installed', 'terminal', 'opens', 'hint'),
    [(True, True, True, False), (True, False, False, False), (False, True, False, True), (False, False, False, False)],
    ids=['terminal', 'piped', 'no-board', 'no-board-piped'],
)
def test_bare_dectl_opens_the_board_on_a_terminal_and_hints_at_installing_it_without(
    monkeypatch, tmp_path, installed, terminal, opens, hint
):
    execs = place_board(monkeypatch, tmp_path, installed=installed, terminal=terminal)

    result = runner.invoke(app, [])

    assert result.exit_code == 0
    assert execs == ([(['--dectl', THIS_DECTL], None)] if opens else [])
    assert (dectl.main.BOARD_INSTALL_HINT in result.stderr) is hint
