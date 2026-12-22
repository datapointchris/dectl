from pathlib import Path
from typing import Annotated
from typing import NoReturn

import typer
from rich.syntax import Syntax

from dectl import external_command
from dectl.config import CONFIG_PATH
from dectl.config import PIPELINE_STUB
from dectl.config import PIPELINE_SUFFIX
from dectl.config import Defaults
from dectl.config import config_error_outcome
from dectl.config import config_value_faults
from dectl.config import init_config
from dectl.config import loaded_config
from dectl.config import pipeline_name_fault
from dectl.config import pipelines_dir
from dectl.config import pipelines_with_files_not_checked
from dectl.config import report_config_error
from dectl.config import template_files
from dectl.env import describe_active_environment
from dectl.output import Refusal
from dectl.output import console
from dectl.output import emit_document
from dectl.output import emit_json
from dectl.output import error
from dectl.output import info
from dectl.output import literal_markup
from dectl.output import success
from dectl.pipeline_view import pipeline_to_dict
from dectl.pipeline_view import render_pipeline
from dectl.values import refuse_unusable_values

config_app = typer.Typer(
    no_args_is_help=True,
    help=f'Manage dectl configuration in {CONFIG_PATH.parent}: config.yaml, and `pipelines/<name>.yaml` for each pipeline.',
)

# What `config validate` exits for anything it found. The convention it follows reserves 1 for
# drift a tool's own `apply` clears without a person, and dectl ships no `apply` — every fault it
# reports is a config a person has to edit, whether the file was unreadable or merely names a
# directory that is not there. A scheduler holding that convention would read 1 as self-clearing
# and let a broken deploy config sit. 2 is not available, because Typer spends it on usage.
#
# `--json`'s `outcome` carries the finer split, which is where a caller that wants it should look:
# `no_config`, `invalid_yaml`, `invalid_schema` and `unusable_values` are four answers, and an
# exit code that tried to carry them would be inventing a vocabulary this one already has.
NEEDS_A_PERSON_EXIT = 3


@config_app.command(
    'init',
    epilog='Example:\n\ndectl config init — write config.yaml and example pipeline files to start from',
)
def config_init() -> None:
    """Write the starter config.yaml and its example pipeline files. Refuses when config.yaml exists."""
    if CONFIG_PATH.exists():
        error(f'config already exists at {CONFIG_PATH}')
        raise typer.Exit(1)
    init_config()
    success(f'created the starter config in {CONFIG_PATH.parent}: {", ".join(template_files())}')


@config_app.command(
    'show',
    epilog=(
        'Examples:\n\n'
        'dectl config show — the defaults in force and every pipeline with its aliases\n\n'
        'dectl config show --json — the pipelines as JSON, for a script'
    ),
)
def config_show(
    as_json: Annotated[bool, typer.Option('--json', help='Emit machine-readable JSON to stdout.')] = False,
) -> None:
    """Display the loaded pipelines and their resources (alias → AWS name)."""
    cfg, failure = loaded_config()
    if failure is not None:
        report_config_error(failure)
        raise typer.Exit(1) from failure
    if cfg is None:
        error(f'no config found at {CONFIG_PATH} — run "dectl config init" to create one')
        raise typer.Exit(1)

    if as_json:
        emit_document('list', {'pipelines': [pipeline_to_dict(name, p, cfg) for name, p in cfg.pipelines.items()]})
        return

    console.print(f'[bold]config:[/bold] {CONFIG_PATH.parent}')
    # Derived from the model rather than listed, so a field added to `Defaults` prints without
    # this being edited. `aws_profile` is the one that decides which AWS account every deploy
    # below reaches, and a reader could not see it resolved anywhere.
    #
    # `environment` is the exception and is the active one, not the file's. Every name printed
    # below is substituted for the active environment, so the file's value beside them says
    # `dev` under `--env prod` and four lines above `sales-prod-raw`.
    for field in Defaults.model_fields:
        if field == 'environment':
            console.print(f'  {field}: {describe_active_environment()}')
            continue
        console.print(f'  {field}: {getattr(cfg.defaults, field) or "(unset)"}')
    console.print()
    for name, pipeline in cfg.pipelines.items():
        render_pipeline(name, pipeline)


@config_app.command(
    'path',
    epilog=(
        'Examples:\n\n'
        'dectl config path — where dectl reads config.yaml, whether or not it exists\n\n'
        'cd "$(dirname "$(dectl config path)")" — move into the config directory'
    ),
)
def config_path() -> None:
    """Print the config file path (whether or not it exists)."""
    # Bare print (no rich markup/ANSI) so the output stays clean for shell substitution,
    # e.g. cd "$(dirname "$(dectl config path)")".
    print(CONFIG_PATH)


@config_app.command(
    'example',
    epilog='Example:\n\ndectl config example — every option, to read beside the file you are editing',
)
def config_example() -> None:
    """Print a full example config showing every available option.

    Meant for side-by-side reference: display it in one pane while editing the real
    config in another. Each file follows a `# <path>` line naming where it goes in the config
    directory. Syntax-highlighted when printed to a terminal, plain text when piped.
    """
    text = '\n'.join(f'# {relative}\n{contents}' for relative, contents in template_files().items())
    if console.is_terminal:
        console.print(Syntax(text, 'yaml', background_color='default', word_wrap=True))
    else:
        print(text, end='')


@config_app.command(
    'edit',
    epilog=(
        'Examples:\n\n'
        'dectl config edit — open config.yaml, writing the starter config first if none exists\n\n'
        'dectl config edit sales — open pipelines/sales.yaml, creating it if it is not there'
    ),
)
def config_edit(
    pipeline: Annotated[
        str | None, typer.Argument(help='Open pipelines/PIPELINE.yaml instead of config.yaml, creating it if it is not there.')
    ] = None,
) -> None:
    """Open config.yaml, or one pipeline's file, in your editor ($VISUAL, then $EDITOR).

    Seeds a starter config from the template first if none exists. The editor runs in the
    foreground, so a terminal editor (nvim, vim) blocks until you close it; a GUI editor
    returns immediately unless you configured it to wait (e.g. EDITOR="code --wait").
    """
    # The loader skips a name starting with `.`, and a path would write outside pipelines/.
    if pipeline is not None and (Path(pipeline).name != pipeline or pipeline.startswith('.')):
        error(f'{pipeline!r} cannot name a pipeline: it is the file pipelines/<name>{PIPELINE_SUFFIX}')
        raise typer.Exit(1)
    if pipeline is not None and (fault := pipeline_name_fault(pipeline)):
        error(fault)
        raise typer.Exit(1)

    try:
        editor = external_command.editor_argv()
    except Refusal as refused:
        for line in refused.lines:
            error(line)
        raise typer.Exit(1) from refused

    path, seeded = CONFIG_PATH, None
    if pipeline is None and not CONFIG_PATH.exists():
        init_config()
        info(f'no config found — created the starter config in {CONFIG_PATH.parent}')
    elif pipeline is not None:
        path = pipelines_dir() / f'{pipeline}{PIPELINE_SUFFIX}'
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            seeded = PIPELINE_STUB.format(name=pipeline)
            path.write_text(seeded)

    try:
        kept = external_command.edit_file(editor, path, seeded=seeded)
    except Refusal as refused:
        for line in refused.lines:
            error(line)
        raise typer.Exit(1) from refused
    if seeded is not None:
        info(f'created {path}' if kept else f'nothing was saved, so there is no pipeline {pipeline}')


@config_app.command(
    'validate',
    epilog=(
        'Examples:\n\n'
        'dectl config validate — check the config loads and every path and bucket it names is usable\n\n'
        'dectl config validate --json — the outcome and each unusable value, for a script'
    ),
)
def config_validate(
    as_json: Annotated[bool, typer.Option('--json', help='Emit the unusable values as machine-readable JSON to stdout.')] = False,
) -> None:
    """Check the config parses, matches the schema, and that what it names can be used.

    A pipeline that names `resolve_paths_from` is checked all the way down: the directory
    itself, every glue script, every lambda source_dir and every sfn definition_file. A
    pipeline that names none is still checked for how its S3 keys are spelled and whether its
    bucket names are ones S3 accepts, both answerable on any machine; its files are not, since
    they resolve from wherever you run dectl. The verdict names each pipeline whose files it
    did not check.

    --json emits an object carrying `outcome`, `unusable_values` and `files_not_checked`, the
    pipelines just described. The outcome separates a clean config from one that could not be
    read at all, which an empty list alone folds together — the detail of a load failure stays
    on stderr, where it has a renderer.

    0 is a clean config and 3 is everything else, because every fault this reports needs a
    person to edit the file — the convention reserves 1 for drift a tool's own `apply` clears,
    and dectl has no `apply`. Which kind of fault it was is `outcome`, not the exit code.
    """

    def refuse(outcome: str, message: str) -> NoReturn:
        """Report on stderr, keep stdout parseable, exit non-zero.

        The document carries the outcome beside the list. A bare `[]` reads the same whether the
        config was clean, unreadable, or absent — so a caller that has dropped the exit status is
        told nothing was wrong with a config that was never read. Every caller of this is a
        config that could not be read, which is the code a person has to act on.

        `NoReturn`, because every path through it raises: `-> None` reads as fall-through and
        invites a call site to guard against a return that cannot happen."""
        error(message)
        if as_json:
            emit_json({'outcome': outcome, 'unusable_values': [], 'files_not_checked': []})
        raise typer.Exit(NEEDS_A_PERSON_EXIT)

    config, failure = loaded_config()
    if failure is not None:
        report_config_error(failure)
        if as_json:
            emit_json({'outcome': config_error_outcome(failure), 'unusable_values': [], 'files_not_checked': []})
        raise typer.Exit(NEEDS_A_PERSON_EXIT) from failure
    if config is None:
        refuse('no_config', f'no config found at {CONFIG_PATH} — run "dectl config init" to create one')

    problems = config_value_faults(config)
    files_not_checked = pipelines_with_files_not_checked(config)
    if as_json:
        emit_json(
            {
                'outcome': 'unusable_values' if problems else 'valid',
                'unusable_values': [
                    {
                        'pipeline': p.pipeline,
                        'resource': p.site.resource,
                        'alias': p.site.alias,
                        'field': p.site.field,
                        'configured': p.configured,
                        'written': p.written.text if p.written else None,
                        'variables': list(p.written.variables) if p.written else [],
                        'path': str(p.path) if p.path is not None else None,
                        'fault': str(p.fault),
                    }
                    for p in problems
                ],
                'files_not_checked': files_not_checked,
            }
        )
        raise typer.Exit(NEEDS_A_PERSON_EXIT if problems else 0)

    if problems:
        error(f'config in {CONFIG_PATH.parent} matches the schema, but names values that cannot be used:')
        refuse_unusable_values(problems, exit_code=NEEDS_A_PERSON_EXIT)

    success(f'config in {CONFIG_PATH.parent} is valid')
    if files_not_checked:
        info(f'files not checked, because resolve_paths_from is not set: {literal_markup(", ".join(files_not_checked))}')
