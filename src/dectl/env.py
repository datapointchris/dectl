import re
from typing import Any

import typer
from pydantic import BaseModel
from pydantic import ValidationError

from dectl.output import error
from dectl.output import stderr_console
from dectl.output import warn
from dectl.values import ENV_PLACEHOLDER
from dectl.values import DeclaresValues

# The environment when nothing names one. `Defaults.environment` and the root `--env` default
# read it, so it is written here alone.
DEFAULT_ENV = 'dev'


class ActiveEnvironment:
    """Holds the env resolved from --env / DECTL_ENV for one CLI invocation.

    Resource names in config carry an {env} placeholder (e.g. salesdata-{env}-ds-thing). The active
    env is substituted in at the point each command resolves its config, so one config drives
    dev/staging/prod by swapping a single token rather than duplicating every name per env.

    `source` records where the value came from (--env / DECTL_ENV / config / default) so the CLI
    can tell you not just which environment you are in but why."""

    def __init__(self) -> None:
        self.name = DEFAULT_ENV
        self.source = 'default'
        self.warned_about_missing_placeholder = False


active_environment = ActiveEnvironment()

# Sources that mean the user deliberately asked for an environment, so an env that changes nothing
# is a mistake worth reporting. A config default or the built-in DEFAULT_ENV carries no such intent.
EXPLICIT_ENV_SOURCES = frozenset({'--env', 'DECTL_ENV'})


def set_active_environment(name: str, source: str = 'default') -> None:
    active_environment.name = name
    active_environment.source = source
    active_environment.warned_about_missing_placeholder = False


def describe_active_environment() -> str:
    return f'{active_environment.name} (from {active_environment.source})'


def substitute_env(value: str) -> str:
    # Replace only the literal {env} token, leaving any other braces (JSON payloads, IAM policy
    # variables) untouched — which str.format would not.
    return value.replace(ENV_PLACEHOLDER, active_environment.name)


def generalize_env(value: str) -> str:
    """`substitute_env` reversed: the active env written back as {env} wherever it is a whole segment."""
    segment = rf'(?<![A-Za-z0-9]){re.escape(active_environment.name)}(?![A-Za-z0-9])'
    return re.sub(segment, ENV_PLACEHOLDER, value)


def render_value(value: Any) -> Any:
    if isinstance(value, str):
        return substitute_env(value)
    if isinstance(value, dict):
        return {key: render_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [render_value(item) for item in value]
    return value


def contains_env_placeholder(value: Any) -> bool:
    if isinstance(value, str):
        return ENV_PLACEHOLDER in value
    if isinstance(value, dict):
        return any(contains_env_placeholder(item) for item in value.values())
    if isinstance(value, list):
        return any(contains_env_placeholder(item) for item in value)
    return False


def warn_if_environment_had_no_effect(value: Any) -> None:
    """Report an explicitly-requested env that substitutes nothing.

    Substitution is a literal {env} replacement, so a resource whose config hardcodes its
    environment ignores --env / DECTL_ENV entirely and quietly acts on whatever env its names
    spell out. That failure is invisible — the command succeeds against the wrong environment —
    so say it out loud.

    Every path that resolves AWS names calls it, so `value` may be one resource, one bucket,
    every bucket, the monitored log groups or a whole pipeline. It warns once per invocation and
    the first call decides, so the sentence names the command's names rather than any one resource."""
    if active_environment.source not in EXPLICIT_ENV_SOURCES:
        return
    if contains_env_placeholder(value) or active_environment.warned_about_missing_placeholder:
        return
    active_environment.warned_about_missing_placeholder = True
    warn(
        f'{active_environment.source}={active_environment.name} changed nothing: none of the AWS names this '
        f'command resolves carries a {ENV_PLACEHOLDER} placeholder, so they are used exactly as written and the '
        'environment you asked for is ignored. Run "dectl PIPELINE list" to see the names being targeted.'
    )


def aws_names_of(model: BaseModel) -> dict[str, Any]:
    """A model's fields with its purely-local ones dropped, for the env-effect guard.

    `warn_if_environment_had_no_effect` asks whether `--env` changed an AWS name, and a `{env}`
    in a purely local path answers yes while naming nothing in AWS. `pipeline_view.aws_names_only`
    does the same for a whole pipeline; this is the per-resource half, and it is the one the
    deploy verbs go through.

    `local_only_fields` is the subtraction that matters: a glue `scripts` entry is a path *and*
    the second operand of the S3 key, so `--env` changing it changes the object written and the
    `ScriptLocation` naming it. Dropping every `PATH_FIELDS` member instead makes the guard say
    `--env` changed nothing about a job where it changes the file S3 holds."""
    if not isinstance(model, DeclaresValues):
        return model.model_dump()
    local = type(model).local_only_fields()
    return {field: value for field, value in model.model_dump().items() if field not in local}


def render_env_model[ModelT: BaseModel](model: ModelT) -> ModelT:
    """Return a copy of a config model with {env} substituted in every string field.

    The re-validation is what turns substituted data back into a model, so a config that loaded
    can still fail here. No shipped model can produce that failure today, and it is caught
    rather than left to escape because the alternative is a pydantic traceback and a docs URL
    naming the model rather than the key the reader typed.

    The construct that would make it reachable is a field validator, which `key_fault`'s
    docstring explains is deliberately absent — a spelling check written as one blanks
    the pipeline tree at load. So this arm is a backstop for a failure the design excludes, not
    a handler for one it expects, and a test builds a model carrying a validator to drive it."""
    data = model.model_dump()
    warn_if_environment_had_no_effect(aws_names_of(model))
    try:
        return type(model).model_validate(render_value(data))
    except ValidationError as exc:
        error(f"--env {active_environment.name} makes this resource's config invalid:")
        for err in exc.errors():
            location = '.'.join(str(part) for part in err['loc']) or '(root)'
            stderr_console.print(f'  {location}: {err["msg"]}', markup=False)
        stderr_console.print('run "dectl config show" to see the substituted values')
        raise typer.Exit(1) from exc
