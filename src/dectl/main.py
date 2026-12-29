import importlib.metadata
import json
import os
import shlex
import shutil
import sys
from collections.abc import Callable
from collections.abc import Iterable
from difflib import get_close_matches
from typing import TYPE_CHECKING
from typing import Annotated
from typing import Any
from typing import Literal
from typing import NoReturn

import typer
from botocore.exceptions import BotoCoreError
from botocore.exceptions import ClientError
from botocore.exceptions import NoCredentialsError
from typer.core import TyperGroup

from dectl import external_command
from dectl.commands.config_cmd import config_app
from dectl.commands.jenkins import JenkinsError
from dectl.commands.monitor import run_monitor
from dectl.commands.search import SEARCHERS
from dectl.commands.search import run_search
from dectl.config import CONFIG_PATH
from dectl.config import DectlConfig
from dectl.config import Defaults
from dectl.config import PipelineConfig
from dectl.config import PipelineScope
from dectl.config import loaded_config
from dectl.config import pipeline_file_stems
from dectl.config import report_config_error
from dectl.env import DEFAULT_ENV
from dectl.env import active_environment
from dectl.env import set_active_environment
from dectl.output import Refusal
from dectl.output import console
from dectl.output import emit_document
from dectl.output import error
from dectl.output import info
from dectl.output import literal_markup
from dectl.output import stderr_console
from dectl.pipeline_view import pipeline_to_dict
from dectl.pipeline_view import render_pipeline
from dectl.prompt import interactivity
from dectl.prompt import set_no_input
from dectl.resource_kinds import RESOURCE_KINDS
from dectl.resource_kinds import attached_kinds
from dectl.session import installed_version
from dectl.session import make_session

if TYPE_CHECKING:
    import pyselfupdate

# Help is markdown, so a paragraph reflows to the terminal and a literal bracket stays on screen.
# Typer hands the mode down from the app a tree is built from. The root and each pipeline build
# their own, so each names it.
HELP_MARKUP: Literal['markdown'] = 'markdown'


def require_config(scope: PipelineScope) -> DectlConfig:
    """The config holding `scope`'s pipelines, refusing with the reason there is none, and never the wrong one.

    No config covers two states that need opposite answers — no config file, and a config that
    failed to load. Naming the second as the first sends the reader to `config init`, which
    refuses because the file it would write is already there. So the failure is consulted
    first. `loaded_config` returns it rather than raising, because a failure raised at import
    would take down every command, including the `config validate` that explains it."""
    config, failure = loaded_config(scope)
    if failure is not None:
        report_config_error(failure)
        raise typer.Exit(1)
    if config is None:
        error(f'no config found at {CONFIG_PATH} — run "dectl config init" first')
        raise typer.Exit(1)
    return config


def credentials_source() -> str:
    """Where dectl looked for AWS credentials, which botocore's own sentence leaves out."""
    config = loaded_config(()).config
    profile = config.defaults.aws_profile if config else ''
    if profile:
        return f'defaults.aws_profile names the profile {profile!r}, which holds none. "dectl config edit" changes it.'
    return 'defaults.aws_profile is unset, so only the default AWS credential chain was tried. "dectl config edit" sets it.'


class DectlGroup(TyperGroup):
    """The root group: the global commands, and a `PipelineGroup` for each pipeline asked for.

    A command naming a pipeline attaches it from config.yaml and that pipeline's file alone, so
    it reads no sibling and a sibling that does not load leaves it working. Root help and
    completion list every pipeline, so they read every file. It also decides how a failure no
    command handled reaches the reader."""

    def __init__(self, **attrs: Any) -> None:
        super().__init__(**attrs)
        self.every_pipeline_attached = False
        self.typed: list[str] = []
        self.command_at = 0

    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:
        """Keep the words typed and where the command starts in them, which a refusal below quotes back."""
        self.typed = list(args)
        after_command = super().parse_args(ctx, args)
        self.command_at = len(self.typed) - len(after_command) - 1
        return after_command

    def attach(self, name: str, pipeline: PipelineConfig, config: DectlConfig) -> None:
        # A pipeline configuring no resource has no commands, so it is never attached.
        if name not in self.commands and configured_commands(pipeline, config):
            self.add_command(PipelineGroup(name, pipeline, config))

    def attach_every_pipeline(self) -> None:
        config = None if self.every_pipeline_attached else loaded_config().config
        self.every_pipeline_attached = True
        if config is not None:
            for name, pipeline in config.pipelines.items():
                self.attach(name, pipeline, config)

    # `Any` because typer vendors click privately as `typer._click`, and those are the types
    # this signature has to match. `click` itself is not a dectl dependency and would be the
    # wrong hierarchy anyway; `typer.Context` is a subclass of the vendored one, so naming it
    # here narrows a parameter the base widens.
    def get_command(self, ctx: Any, cmd_name: str) -> Any:
        """The command named, attaching the pipeline of that name from its own file when no global command takes it.

        A config that does not load is reported here, where the reader typed a pipeline's name.
        Click could only call the name unknown, which sends the reader after a typo in a command
        they have run for months."""
        command = super().get_command(ctx, cmd_name)
        if command is None:
            config = require_config((cmd_name,))
            if (pipeline := config.pipelines.get(cmd_name)) is not None:
                self.attach(cmd_name, pipeline, config)
            command = super().get_command(ctx, cmd_name)
        return command

    def list_commands(self, ctx: Any) -> list[str]:
        self.attach_every_pipeline()
        return super().list_commands(ctx)

    def resolve_command(self, ctx: Any, args: list[str]) -> Any:
        """Refuse a name no command or pipeline answers, suggesting the close ones among both.

        Typer suggests from the commands attached so far, which hold no pipeline but the ones
        asked for. The pipeline names come from the directory listing, so a typo reads no file.

        A word that is a command under a pipeline is no typo. It gets the pipelines that have it,
        which only their files say."""
        name = args[0] if args else ''
        if name and not name.startswith('-') and not ctx.resilient_parsing and self.get_command(ctx, name) is None:
            if name in PIPELINE_COMMAND_WORDS:
                commands = [f'dectl {pipeline} {name}' for pipeline in pipelines_with_command(name)] or [f'dectl PIPELINE {name}']
                ctx.fail('\n  '.join([f'No such command {name!r}. The pipeline it belongs to comes first:', *commands]))
            matches = get_close_matches(name, list(dict.fromkeys([*self.commands, *pipeline_file_stems()])))
            suggestion = f' Did you mean {", ".join(map(repr, matches))}?' if matches else ''
            ctx.fail(f'No such command {name!r}.{suggestion}')
        return super().resolve_command(ctx, args)

    def format_help(self, ctx: Any, formatter: Any) -> None:
        self.attach_every_pipeline()
        self.epilog = root_examples({name: group.pipeline for name, group in self.commands.items() if isinstance(group, PipelineGroup)})
        super().format_help(ctx, formatter)

    def invoke(self, ctx: Any) -> Any:
        """End on the remote's own sentence where AWS or Jenkins refused and no command said more.

        botocore's message names the operation, the error code and the resource, which is all a
        traceback through botocore's frames would add. Missing credentials name none of those, so
        the profile dectl used follows them. A `JenkinsError` names the request, and
        the status or transport failure it met. A command that knows what a refusal means
        catches it first and says that instead.

        A `Refusal` from a domain module carries its own lines, already written for the reader,
        and says whether the handle was ambiguous. This is the one place that prints them and
        turns them into an exit code.

        A root option typed after the command is refused there as unknown, though the root's help
        lists it. That refusal gets the command line with the option where dectl takes it."""
        try:
            return super().invoke(ctx)
        except Refusal as exc:
            for line in exc.lines:
                error(line)
            raise typer.Exit(2 if exc.ambiguous else 1) from exc
        except (BotoCoreError, ClientError, JenkinsError) as exc:
            error(literal_markup(exc))
            if isinstance(exc, NoCredentialsError):
                error(literal_markup(credentials_source()))
            raise typer.Exit(1) from exc
        except Exception as exc:
            # Only an unknown-option refusal carries both, and typer keeps its class private.
            option = getattr(exc, 'option_name', None)
            if option and hasattr(exc, 'possibilities') and (command := self.command_with_root_option_first(option)):
                refusal: Any = exc
                refusal.message = f'{option} is an option of dectl itself, so it goes before the command:\n  {command}'
                refusal.possibilities = None
            raise

    def command_with_root_option_first(self, option: str) -> str | None:
        """The command line as typed, with a root option moved ahead of the command, or None for any other option."""
        declared = next((param for param in self.params if option in param.opts), None)
        if declared is None:
            return None
        root, command = self.typed[: self.command_at], self.typed[self.command_at :]
        at = next(i for i, word in enumerate(command) if word.partition('=')[0] == option)
        takes_next_word = command[at] == option and not getattr(declared, 'is_flag', False)
        end = at + (2 if takes_next_word else 1)
        moved = command[at:end] if end <= len(command) else [option, option.lstrip('-').upper()]
        return shlex.join(['dectl', *root, *moved, *command[:at], *command[end:]])


# no_args_is_help is intentionally omitted: it would short-circuit to help before the callback
# runs, so the callback (invoke_without_command) prints the env banner then the help itself.
app = typer.Typer(name='dectl', cls=DectlGroup, invoke_without_command=True, rich_markup_mode=HELP_MARKUP)
app.add_typer(config_app, name='config', rich_help_panel='Global commands')


def print_environment_banner() -> None:
    info(f'environment: [bold]{active_environment.name}[/bold]  (from {active_environment.source})')


# The board is a Go program of its own, found on PATH as git finds `git-<name>`. It reads and acts
# only through this CLI's verbs, so every AWS call stays here.
BOARD_PROGRAM = 'dectl-tui'
BOARD_INSTALL = 'go install github.com/datapointchris/dectl/tui/cmd/dectl-tui@latest'
BOARD_RELEASES = 'https://github.com/datapointchris/dectl/releases'
BOARD_INSTALL_HINT = (
    f'{BOARD_PROGRAM}, the board bare dectl opens, is not on PATH: {BOARD_INSTALL}, or take it from a tui/v release at {BOARD_RELEASES}'
)


def on_a_terminal() -> bool:
    """Whether a person holds the keyboard and reads the screen, which the board needs."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def own_program() -> str:
    """This dectl's executable, so the board runs it rather than another dectl earlier on PATH."""
    invoked = sys.argv[0]
    return os.path.abspath(invoked) if os.sep in invoked else shutil.which(invoked) or invoked


def open_board(board: str, args: list[str]) -> NoReturn:
    """Replace this process with the board, handing it this dectl, the root's --env and --no-input.

    Only a flag passes as --env. DECTL_ENV stays in the environment the board inherits, and the
    board reads it as dectl does, so every row's source still says DECTL_ENV. A config default
    passes nothing, so the board's commands resolve it as this one did. Passed as --env, a default
    would make every child warn that it changed nothing. The board draws a failed read from that
    same stderr."""
    flag = ['--env', active_environment.name] if active_environment.source == '--env' else []
    no_input = ['--no-input'] if interactivity.no_input else []
    external_command.replace_process([board, '--dectl', own_program(), *flag, *no_input, *args])


# Click's ParameterSource enum names -> how a user would refer to that source.
ENV_SOURCE_LABELS = {'COMMANDLINE': '--env', 'ENVIRONMENT': 'DECTL_ENV'}


def resolve_env_source(ctx: typer.Context) -> str:
    source = ctx.get_parameter_source('env')
    source_name = source.name if source is not None else 'DEFAULT'
    # A DEFAULT source means the option default fired — and that default is sourced from the
    # config's `environment` field (falling back to DEFAULT_ENV only when there is no config at all).
    return ENV_SOURCE_LABELS.get(source_name, 'config' if SETTINGS else 'default')


# config.yaml alone, read at import because the root options' defaults come from it.
SETTINGS = loaded_config(()).config
DEFAULT_ENVIRONMENT = SETTINGS.defaults.environment if SETTINGS else DEFAULT_ENV


def pipeline_summary(pipeline: PipelineConfig, config: DectlConfig) -> str:
    """Each resource the pipeline has a command for, with its aliases, as the root help lists it."""
    resources = [kind.summary(pipeline) for kind in attached_kinds(pipeline, config)]
    return ' · '.join(resources) if resources else 'none configured'


# Every command a pipeline's config can give it. `list` is missing because the root has one too.
PIPELINE_COMMAND_WORDS = (*(kind.word for kind in RESOURCE_KINDS), 'monitor')


def configured_commands(pipeline: PipelineConfig, config: DectlConfig) -> list[str]:
    """The `PIPELINE_COMMAND_WORDS` this pipeline has. One that has none is never attached."""
    words = [kind.word for kind in attached_kinds(pipeline, config)]
    return [*words, 'monitor'] if pipeline.monitor.selected_aliases() else words


def pipelines_with_command(word: str) -> list[str]:
    """Each pipeline whose config gives it this command, or none where a file does not load."""
    config = loaded_config().config
    return [name for name, pipeline in config.pipelines.items() if word in configured_commands(pipeline, config)] if config else []


def make_pipeline_app(name: str, pipeline: PipelineConfig, config: DectlConfig) -> typer.Typer:
    """The tree under one pipeline's name: a sub-app per configured resource, then `list` and `monitor`."""
    pipeline_app = typer.Typer(rich_markup_mode=HELP_MARKUP)
    for kind in attached_kinds(pipeline, config):
        pipeline_app.add_typer(kind.make_app(name, pipeline, config), name=kind.word, rich_help_panel=kind.panel)

    @pipeline_app.command('list', rich_help_panel='Pipeline')
    def list_resources(
        as_json: Annotated[bool, typer.Option('--json', help='Emit machine-readable JSON to stdout.')] = False,
    ) -> None:
        """Show every resource this pipeline configures, with the real name behind each."""
        if as_json:
            emit_document('list', pipeline_to_dict(name, pipeline, config))
        else:
            render_pipeline(name, pipeline)

    if pipeline.monitor.selected_aliases():

        @pipeline_app.command('monitor', rich_help_panel='Pipeline')
        def monitor_pipeline() -> None:
            """Tail every configured monitor source for this pipeline as one interleaved stream."""
            run_monitor(pipeline, config)

    return pipeline_app


class PipelineGroup(TyperGroup):
    """One pipeline's command group, whose tree is built the first time a command under it is asked for.

    Root help and shell completion read a pipeline's name, help and panel and nothing below them,
    so a run builds the tree of the one pipeline it names. Building every pipeline's tree on every
    run made each command's start grow with the number of pipeline files."""

    def __init__(self, name: str, pipeline: PipelineConfig, config: DectlConfig) -> None:
        super().__init__(
            name=name,
            help=f'**{name}** pipeline — {pipeline_summary(pipeline, config)}',
            no_args_is_help=True,
            rich_markup_mode=HELP_MARKUP,
            rich_help_panel='Pipelines',
        )
        self.pipeline_name = name
        self.pipeline = pipeline
        self.config = config
        self.built = False

    def build(self) -> None:
        if not self.built:
            tree = typer.main.get_group(make_pipeline_app(self.pipeline_name, self.pipeline, self.config))
            self.commands.update(tree.commands)
            self.built = True

    def list_commands(self, ctx: Any) -> list[str]:
        self.build()
        return super().list_commands(ctx)

    def get_command(self, ctx: Any, cmd_name: str) -> Any:
        self.build()
        return super().get_command(ctx, cmd_name)


def first_alias(pipelines: dict[str, PipelineConfig], aliases: Callable[[PipelineConfig], Iterable[str]]) -> tuple[str, str] | None:
    """The first pipeline, in config order, where `aliases` names an alias, with that alias."""
    for name, pipeline in pipelines.items():
        for alias in aliases(pipeline):
            return name, alias
    return None


def root_examples(pipelines: dict[str, PipelineConfig]) -> str:
    """The root screen's examples, spelled with the attached pipelines' own names so each runs as typed."""
    if not pipelines:
        return (
            'Examples:\n\n'
            'dectl config init  # write a starting config that shows every option\n\n'
            'dectl reference  # the full command grammar'
        )
    lines = [f'dectl {next(iter(pipelines))} list  # the aliases this pipeline takes, and the AWS names behind them']
    job = first_alias(pipelines, lambda pipeline: pipeline.glue_jobs)
    if job:
        lines.append(f'dectl {job[0]} glue {job[1]} deploy  # upload the script, confirming any change to the job first')
        lines.append(f'dectl {job[0]} glue {job[1]} run --follow  # start the job and tail it until it ends')
    function = first_alias(pipelines, lambda pipeline: [alias for alias, fn in pipeline.lambdas.items() if fn.live_alias])
    if function:
        lines.append(f'dectl {function[0]} lambda {function[1]} deploy --publish  # deploy, then move the live alias')
    monitored = next((name for name, pipeline in pipelines.items() if pipeline.monitor.selected_aliases()), None)
    if monitored:
        lines.append(f'dectl {monitored} monitor  # tail every monitored resource as one stream')
    return 'Examples:\n\n' + '\n\n'.join(lines)


# The option-syntax brackets ([--follow], [OPTIONS], ...) would be parsed as rich style tags, so
# these lines are printed with markup disabled; section headers get their style via a style arg.
REFERENCE_INSTANCE_VERBS = [
    'glue    ALIAS  plan · deploy [--yes] · run [--follow] · logs [RUN_ID] [--follow] · runs [--limit N] [--json]',
    'lambda  ALIAS  deploy [--publish] · run [--payload-name NAME|--payload-file F|-] [--json] · logs [--follow]',
    '               payloads list [--json] · payloads edit NAME   (bare payloads lists them)',
    'sfn     ALIAS  run [--payload-name NAME|--payload-file F|-] [--follow] · logs [ARN] [--follow] · runs [--limit N] [--json]',
    '               payloads list [--json] · payloads edit NAME   (bare payloads lists them)',
    '               plan [--publish] · deploy [--publish]   (a machine configured with definition_file)',
    's3      ALIAS  mount · unmount · uri',
    'iceberg ALIAS  snapshots [--limit N] [--json] · history [--limit N] [--json]',
    '               files [SNAPSHOT] [--limit N] [--json] · branches [--limit N] [--json]',
    '               diff [BASE] [TARGET] [--json]',
]
# A lambda flagged `durable` swaps run/logs for the execution-scoped set: its unit of work is the
# durable execution, which spans many invocations, so invocation-shaped verbs answer nothing.
REFERENCE_DURABLE_VERBS = [
    'lambda  ALIAS  deploy [--publish]',
    '               run [--payload-name NAME|--payload-file F|-] [--async] [--name N] [--follow] [--json]',
    '               executions [--status S] [--limit N] [--qualifier Q] [--all-versions] [--json]',
    '               history [EXECUTION] [--follow] [--no-data] [--json]',
    '               logs [EXECUTION] [--follow] [--all] [--context]',
    '               payloads list [--json] · payloads edit NAME',
]
REFERENCE_SET_VERBS = [
    's3 export [--prefix STR]',
    'jenkins ACTION [--follow] · status [BUILD] [--json] · logs [BUILD] [--follow]',
    "        (ACTION: a key of the job's actions in config)",
    '        (BUILD: the number an action printed, or the most recent build)',
    'list [--json] · monitor',
]
REFERENCE_GLOBAL = [
    'reference · env [--json] · list [--json] · search KEYWORD [--json] · update [--check]',
    'tui [--view TAB] [--once|--json]   (bare dectl on a terminal opens it)',
    'config  init · show [--json] · path · example · edit [PIPELINE] · validate [--json]',
]


@app.command(
    rich_help_panel='Global commands',
    epilog='Example:\n\ndectl reference  # every resource and verb, readable before any config exists',
)
def reference() -> None:
    """Print the full command grammar, independent of the local config.

    Every resource and its universal verbs, plus the one rule (aliased = one thing,
    unaliased = the whole set). Learn the shape on a fresh machine before authoring config.
    """
    console.print('dectl command grammar', style='bold')
    console.print('  dectl [--env ENV] PIPELINE RESOURCE ALIAS VERB [OPTIONS]   — the verb comes last', markup=False)
    console.print('  One rule: acting on one thing takes an alias; the whole set takes none.', markup=False)
    console.print()
    console.print('Instance verbs  (dectl PIPELINE RESOURCE ALIAS VERB)', style='bold cyan')
    for line in REFERENCE_INSTANCE_VERBS:
        console.print(f'  {line}', markup=False)
    console.print()
    console.print('Durable lambda verbs  (a lambda configured durable: true)', style='bold cyan')
    for line in REFERENCE_DURABLE_VERBS:
        console.print(f'  {line}', markup=False)
    console.print()
    console.print('Set / pipeline verbs  (no alias)', style='bold magenta')
    for line in REFERENCE_SET_VERBS:
        console.print(f'  {line}', markup=False)
    console.print()
    console.print('Global', style='bold')
    for line in REFERENCE_GLOBAL:
        console.print(f'  {line}', markup=False)
    console.print()

    config, failure = loaded_config()
    if config:
        configured = [
            kind.word for kind in RESOURCE_KINDS if any(kind.attached(pipeline, config) for pipeline in config.pipelines.values())
        ]
        info(f'Configured on this machine: {", ".join(configured) or "(none)"}')
    elif failure:
        info('The config on this machine does not load — run "dectl config validate" to see why.')
    else:
        info('No config on this machine yet — run "dectl config init".')


def update_config() -> 'pyselfupdate.Config':
    """What `update` installs and what the root callback's daily check compares against.

    One source, so the notice cannot name a release the update command would not install. No
    token is configured because pyselfupdate authenticates itself, running `gh auth token` when a
    request is about to be made. `$GITHUB_TOKEN_COMMAND` redirects that or empties it, and it is
    the user's lever rather than ours.

    pyselfupdate is imported here rather than at the top, so `--help`, `--version` and shell
    completion, which never reach the callback, do not load it."""
    # 313ms → 272ms on `dectl --help`, 2026-12-03
    import pyselfupdate

    return pyselfupdate.Config(tool='dectl', owner='datapointchris')


def installed_commit() -> str | None:
    """The git commit dectl was installed from, when it was installed from a ref.

    uv records the resolved commit in `direct_url.json` for any git install, a pinned
    tag included. A wheel from an index carries no such file and gets None, and an
    install from a local checkout gets None because its file names no commit."""
    try:
        text = importlib.metadata.distribution('dectl').read_text('direct_url.json')
    except importlib.metadata.PackageNotFoundError:
        return None
    if not text:
        return None
    return json.loads(text).get('vcs_info', {}).get('commit_id')


def version_callback(asked: bool) -> None:
    """`dectl --version`, in the one line every CLI here answers it with.

    Eager, so it answers before the root callback resolves an environment or a
    config — a tool that cannot say what it is because its config is unreadable
    is the case this is most often reached for."""
    if not asked:
        return
    version = installed_version()
    commit = installed_commit()
    print(f'dectl {version}{f" @ {commit[:8]}" if commit else ""}')
    raise typer.Exit()


@app.command(
    rich_help_panel='Global commands',
    epilog=(
        'Examples:\n\n'
        'dectl update  # install the latest release\n\n'
        'dectl update --check  # say whether a newer release exists, installing nothing'
    ),
)
def update(
    check_only: Annotated[bool, typer.Option('--check', help='Report whether an update is available without installing it')] = False,
) -> None:
    """Update dectl to the latest published GitHub release."""
    # 318ms → 272ms on `dectl --help`, 2026-12-03
    from pyselfupdate.typercmd import run_update

    run_update(update_config(), check_only=check_only)


@app.command(
    'tui',
    rich_help_panel='Global commands',
    epilog=(
        'Examples:\n\n'
        'dectl tui  # the board: a row per resource, and a key per verb on it\n\n'
        'dectl --env prod tui --view resources  # open on the resources tab, reading prod\n\n'
        'COLUMNS=160 LINES=40 dectl tui --view resources --once  # print one frame\n\n'
        'dectl tui --view resources --json  # the snapshot that frame is drawn from'
    ),
)
def open_tui(
    view: Annotated[str | None, typer.Option('--view', help='Open on this tab: pipelines or resources.')] = None,
    once: Annotated[bool, typer.Option('--once', help='Print one frame of the tab at COLUMNS by LINES, then exit.')] = False,
    as_json: Annotated[bool, typer.Option('--json', help="Print the tab's snapshot as JSON.")] = False,
) -> None:
    """Open the board: each pipeline's resources, with a key per verb on the row under the cursor.

    The board is dectl-tui, a program of its own found on PATH. It reads every row through this
    CLI's --json verbs and acts through its other verbs, so every rule stays in the CLI.
    """
    board = shutil.which(BOARD_PROGRAM)
    if board is None:
        raise Refusal(BOARD_INSTALL_HINT)
    args = [*(['--view', view] if view else []), *(['--once'] if once else []), *(['--json'] if as_json else [])]
    open_board(board, args)


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    env: Annotated[
        str,
        typer.Option(
            '--env',
            envvar='DECTL_ENV',
            # The default is read from the config when the tree is built, so a static
            # `[default: ...]` would name the wrong environment under DECTL_ENV.
            show_default=False,
            help=(
                'Environment substituted for {env} in resource names. Priority: --env > DECTL_ENV > config > dev. '
                '"dectl env" prints the active one and where it came from.'
            ),
        ),
    ] = DEFAULT_ENVIRONMENT,
    no_input: Annotated[
        bool,
        typer.Option('--no-input', help='Never prompt; fail naming the flag that would have answered.'),
    ] = False,
    version: Annotated[
        bool | None,
        typer.Option('--version', callback=version_callback, is_eager=True, help='Show the installed version and exit.'),
    ] = None,
) -> None:
    """**dectl** — data engineering control for AWS pipelines.

    Bare **dectl** opens **dectl tui**, the board, on a terminal, and prints this help anywhere else.

    Commands follow the shape: **dectl [--env ENV] PIPELINE RESOURCE ALIAS VERB [OPTIONS]** — the
    verb comes last, so a deploy → run → logs loop on one resource changes only the final word.

    **One rule: aliased vs. set.** Acting on one thing takes an alias
    (**glue JOB run**, **s3 BUCKET mount**); acting on the whole set takes none
    (**s3 export**, **jenkins status**, **list**, **monitor**).

    Start with **dectl PIPELINE list**. It maps each alias, the short config key the commands
    take, to the AWS name it acts on. Any partial command run bare shows what comes next, and
    **dectl reference** prints the whole grammar.

    Tail one resource with its **logs** verb. Reach for **dectl PIPELINE monitor** when a
    run crosses resources, such as a state machine starting a Lambda: it merges them into one stream.
    **dectl search** finds an AWS name your config does not hold.

    Config names carry an **{env}** placeholder; **--env prod** (or **DECTL_ENV=prod**)
    substitutes it, so one config drives every environment.
    """
    set_active_environment(env, resolve_env_source(ctx))
    set_no_input(no_input)
    # Never raises and never prints an error; the notice is deferred to exit so it lands after the
    # command's own output. `dectl update` is the only place an update failure is reported, and is
    # skipped here because it is about to do the thing the notice would suggest.
    if ctx.invoked_subcommand != 'update':
        # 313ms → 272ms on `dectl --help`, 2026-12-03
        from pyselfupdate import notify

        notify(update_config())
    if ctx.invoked_subcommand is None:
        board = shutil.which(BOARD_PROGRAM)
        if board and on_a_terminal():
            open_board(board, [])
        print_environment_banner()
        if (failure := loaded_config().error) is not None:
            report_config_error(failure)
            stderr_console.print('pipeline commands are absent from the help below until it loads')
        print(ctx.get_help())
        if board is None and on_a_terminal():
            stderr_console.print(BOARD_INSTALL_HINT, markup=False, soft_wrap=True)


@app.command(
    rich_help_panel='Global commands',
    # Built from the scan's own table, so the help names exactly the services searched.
    help=(
        f'Search AWS by keyword across {", ".join(SEARCHERS)}.\n\n'
        'Scans each of those services in your default region and prints one table per service '
        'where a name contains the keyword. Useful for finding the real AWS name behind a config '
        'alias, or checking whether a resource exists.\n\n'
        'When a service cannot be read, such as one your credentials may not list, the search '
        'names it on stderr, lists it under `unreadable` in --json, and exits 1.'
    ),
    epilog=(
        'Examples:\n\n'
        'dectl search sales  # every AWS name containing "sales", one table per service\n\n'
        'dectl search sales --json  # the same matches as JSON, for a script'
    ),
)
def search(
    keyword: Annotated[str, typer.Argument(help='Case-insensitive substring to match against resource names')],
    as_json: Annotated[bool, typer.Option('--json', help='Emit machine-readable JSON to stdout.')] = False,
) -> None:
    config = require_config(())
    session = make_session(config)
    run_search(session, keyword, config.defaults.region, as_json=as_json)


@app.command(
    'env',
    rich_help_panel='Global commands',
    epilog=(
        'Examples:\n\n'
        'dectl env  # the environment substituted for {env}, and where it was set\n\n'
        'dectl --env prod env  # confirm --env prod takes effect before running against it\n\n'
        'dectl env --json  # the environment with account_id, region and aws_profile'
    ),
)
def show_env(
    as_json: Annotated[bool, typer.Option('--json', help='Emit machine-readable JSON to stdout.')] = False,
) -> None:
    """Show the active environment and where it was resolved from.

    The environment is what every command substitutes for {env}. --json adds the
    config's other defaults as the file writes them: account_id, region and aws_profile. No
    other machine-readable output carries them, and `aws_profile` decides which AWS account a
    deploy reaches.
    """
    if not as_json:
        print_environment_banner()
        return

    # Every field of `Defaults` beside the environment, derived from the model so a field added
    # to it reaches this without an edit. The environment is the resolved one rather than the
    # file's, and its source is the fact only this document carries. The file's own is
    # `default_environment`, so a reader under --env can tell it is away from the default.
    config = require_config(())
    resolved = {field: getattr(config.defaults, field) for field in Defaults.model_fields if field != 'environment'}
    emit_document(
        'env',
        {
            'environment': active_environment.name,
            'source': active_environment.source,
            'default_environment': config.defaults.environment,
            **resolved,
        },
    )


@app.command(
    'list',
    rich_help_panel='Global commands',
    epilog=(
        'Examples:\n\n'
        'dectl list  # every pipeline, with each alias and the AWS name behind it\n\n'
        'dectl list --json  # the same pipelines as JSON, for a script'
    ),
)
def list_all(
    as_json: Annotated[bool, typer.Option('--json', help='Emit machine-readable JSON to stdout.')] = False,
) -> None:
    """List every pipeline with each resource it configures and the real name behind it."""
    config = require_config(None)

    if as_json:
        emit_document('list', {'pipelines': [pipeline_to_dict(name, p, config) for name, p in config.pipelines.items()]})
        return
    for name, p in config.pipelines.items():
        render_pipeline(name, p)
