import functools
import ipaddress
import os
from collections.abc import Mapping
from pathlib import Path
from pathlib import PurePosixPath
from typing import Annotated
from typing import Any
from typing import ClassVar
from typing import NamedTuple
from typing import get_args
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel
from pydantic import BeforeValidator
from pydantic import ConfigDict
from pydantic import Field
from pydantic import ModelWrapValidatorHandler
from pydantic import PrivateAttr
from pydantic import ValidationError
from pydantic import field_validator
from pydantic import model_validator
from pydantic_core import ErrorDetails
from pydantic_core import InitErrorDetails
from pydantic_core import PydanticCustomError

from dectl.asl import template_text
from dectl.env import DEFAULT_ENV
from dectl.env import substitute_env
from dectl.output import error
from dectl.output import stderr_console
from dectl.values import EDIT_CONFIG
from dectl.values import ConfigFault
from dectl.values import DeclaredKey
from dectl.values import DeclaredName
from dectl.values import DeclaredPath
from dectl.values import DeclaresValues
from dectl.values import PathKind
from dectl.values import UnusableValue
from dectl.values import ValueSite
from dectl.values import Written
from dectl.values import bucket_fault
from dectl.values import expand_home
from dectl.values import home_fault
from dectl.values import key_fault
from dectl.values import leaves_root
from dectl.values import normalized
from dectl.values import path_fault
from dectl.values import root_fault
from dectl.variables import expand_variables
from dectl.variables import file_and_key

# libyaml's loader where PyYAML was built with it, as its wheels are. It parses a pipeline file
# about eight times faster than the pure-Python one, and root help and `list` parse every file.
SafeLoader = yaml.CSafeLoader if yaml.__with_libyaml__ else yaml.SafeLoader


def config_home() -> Path:
    override = os.environ.get('XDG_CONFIG_HOME')
    return Path(override).expanduser() if override else Path.home() / '.config'


# `$XDG_CONFIG_HOME/dectl/config.yaml`, falling back to `~/.config` when the variable is unset.
# `config_home()` reads the environment at import, so a process that exports the variable after
# importing dectl keeps the path it started with. Everything else is found beside it, from
# `CONFIG_PATH.parent` at the call, so a test pointing `CONFIG_PATH` elsewhere moves all of it.
CONFIG_DIR = config_home() / 'dectl'
CONFIG_PATH = CONFIG_DIR / 'config.yaml'
PIPELINE_SUFFIX = '.yaml'
# A file in pipelines/ with one of these, in any case, is meant as a pipeline. Anything else is skipped.
MISNAMED_PIPELINE_SUFFIXES = frozenset({'.yaml', '.yml'})
# The root's own commands, which hide a pipeline of the same name. A test holds this equal to the tree.
GLOBAL_COMMAND_NAMES = frozenset({'config', 'env', 'list', 'reference', 'search', 'tui', 'update'})

TEMPLATE_CONFIG = """\
# Each pipeline is its own file beside this one, pipelines/<name>.yaml, and the file's name is
# the pipeline's. `dectl config edit NAME` opens one, creating it if it is not there.
#
# Substituted as {name} into every string in this file and in every pipeline file when they
# load. A pipeline's own `variables` block adds to these for that pipeline alone, and cannot
# redefine one of them. A variable sees the ones defined above it, so one can be built from
# another. `env` is never a variable: {env} is replaced at each command, from --env, DECTL_ENV
# or `environment` below.
#
# Quote a value that starts with `{`. YAML reads a leading brace as an inline mapping, so
# `x: {company}-raw` does not parse and `x: {env}` parses as a mapping. A brace later in the
# value, as in the ARNs below, needs no quotes. Quote an account id as well, because YAML reads
# an unquoted 0123 as an octal number. A {name} naming no variable is refused; a literal one,
# for a job or a Jenkinsfile to fill, is written doubled, as `{{date}}` is in
# pipelines/example-pipeline.yaml.
variables:
  account: "123456789012"
  region: us-east-2
  company: my
  lambda_arn_prefix: arn:aws:lambda:{region}:{account}:function
  glue_role: arn:aws:iam::{account}:role/{company}-{env}-glue-role

defaults:
  account_id: "{account}"
  region: "{region}"
  # Default environment when neither --env nor DECTL_ENV is given. The {env} token in any
  # name below is replaced with the active environment (dev/staging/prod/...).
  environment: dev
  # The environments the board's E key offers, which `dectl env --json` prints. Left out, E
  # takes an environment typed on one line. When given, it holds `environment` above.
  environments: [dev, prod]
  aws_profile: ""

# The Jenkins dectl reaches for `jenkins`. Both this block and a pipeline file's own `jenkins`
# have to be present for the command to appear at all, because the whole tree is assembled from
# what the config declares.
jenkins:
  url: https://jenkins.example.com
  # These two only: written as ${NAME} they are read from that environment variable, which keeps
  # the credential out of the file. Every other value in this config is used exactly as written.
  user: ${JENKINS_USER}
  token: ${JENKINS_API_TOKEN}
  # An http:// url is refused unless its host is this machine, because the user and token would
  # cross the network in cleartext. True sends them anyway, for a Jenkins that serves only HTTP.
  send_token_over_plain_http: false
"""

# Each one is `pipelines/<name>.yaml` beside config.yaml, and the file's name is the pipeline's.
TEMPLATE_PIPELINES = {
    'example-pipeline': """\
# The directory the relative paths below resolve from — every glue `scripts` entry, lambda
# `source_dir` and step function `definition_file` — so a deploy reaches the same files from
# any directory. Absolute or ~-rooted; a relative value is rejected.
#
# Left out, those paths resolve from the directory dectl is run in, so a deploy has to be run
# from the checkout. Set it and `config validate` checks the directory and every path
# resolving from it, which is why the example below stays commented.
# resolve_paths_from: ~/code/example-pipeline
# This pipeline's own, beside those in config.yaml.
variables:
  raw_bucket: "{company}-{env}-raw-data-bucket"
  curated_bucket: "{company}-{env}-curated-data-bucket"
glue_jobs:
  source-copy:
    name: "{company}-{env}-source-copy-job"
    script_bucket: "{company}-script-bucket"
    # The two halves of each script's S3 key, joined as written. Neither resolves against
    # resolve_paths_from — a prefix names nothing on disk, and a script's key comes from
    # this string rather than from where the file was found. Both are plain relative
    # segments: no leading ~ or /, no . or .. segment, no // and no trailing /.
    script_prefix: scripts
    scripts:
      - my-source-copy.py
    role: "{glue_role}"
    # Authoritative: a connection dropped from this list is detached on the next deploy.
    # Omit the key entirely to leave the job's connections alone.
    connections:
      - "{company}-{env}-vpc-connection"
    # A Glue job sizes one of two ways and dectl refuses a config naming both. A Python
    # shell job takes max_capacity, which is 0.0625 (1 GB) or 1 (16 GB). A Spark job takes
    # the worker pair below instead.
    max_capacity: 1
    arguments:
      SOURCE_BUCKET: "{raw_bucket}"
      SOURCE_PREFIX: incoming
      TARGET_BUCKET: "{curated_bucket}"
      # The job fills {date} itself, so it reaches Glue with single braces.
      OUTPUT_PATTERN: out/{{date}}/
  # A second job, sized the other way, and naming every optional key so each one is here to
  # copy. A real config names only the fields it wants dectl to decide; `dectl PIPELINE list`
  # prints which those are.
  conform:
    name: "{company}-{env}-conform-job"
    script_bucket: "{company}-script-bucket"
    scripts:
      - conform.py
      - lib/shared.py            # every script after the first becomes --extra-py-files
    role: "{glue_role}"
    # Spark sizing. Glue takes the two together, so dectl refuses one without the other.
    worker_type: G.1X
    number_of_workers: 4
    glue_version: "5.0"
    python_version: "3"
    # Glue counts this in minutes.
    timeout_minutes: 60
    # Zero is the one worth setting by hand: a job at three retries takes three runs to
    # report a failure, which is three tracebacks to read instead of one.
    max_retries: 0
    max_concurrent_runs: 1
    # STANDARD or FLEX. FLEX runs on spare capacity for less money and starts when it
    # starts, which is the trade an iteration loop usually wants and a schedule does not.
    execution_class: FLEX
lambdas:
  my-function:
    name: "{company}-{env}-lambda-function"
    source_dir: modules/lambda/my_function/code
    live_alias: live
  my-workflow:
    name: "{company}-{env}-durable-workflow"
    source_dir: modules/lambda/my_workflow/code
    live_alias: live
    # Adds the durable execution verbs (executions, history) and qualifies every invoke,
    # which Lambda requires for durable functions.
    durable: true
step_functions:
  my-flow:
    name: "{company}-{env}-state-machine"
    log_group: /aws/vendedlogs/states/{company}-{env}-state-machine
    # The definition Terraform renders with templatefile(). Setting it adds `plan` and
    # `deploy`, which render the file the same way and replace only the definition: the role
    # and logging stay as Terraform set them.
    #
    # The file is read the way templatefile() reads it, and only ${ and %{ mean anything.
    # A JSONata {% ... %} expression needs nothing, and a ${name} inside one is substituted
    # like any other. A ${ or %{ the definition itself has to hold, such as JSONata's
    # `$orders.${ customer: $sum(total) }`, is written $${ or %%{ in the file. Any other
    # ${...}, and every %{...} directive, is refused rather than rendered.
    definition_file: modules/step_functions/my_flow.asl.json
    # One entry per ${name} in that file. {env} and the variables above are substituted
    # here, never in the file. A number or boolean is written into the definition the way
    # Terraform writes it, 2.0 as 2 and true as true, so either can stand outside a JSON
    # string or inside a JSONata expression.
    definition_substitutions:
      process_function_arn: "{lambda_arn_prefix}:{company}-{env}-lambda-function"
      raw_bucket: "{raw_bucket}"
      copy_job_name: "{company}-{env}-source-copy-job"
      copy_timeout_seconds: 3600
      min_orders: 1
      load_enabled: true
      # A whole JSONata expression as the value. It lands inside a JSON string in the
      # definition, so its string literals take single quotes and the YAML value takes
      # double. {raw_bucket} inside it is a variable like any other. JSONata's own braces
      # always hold more than a name, as {'stage': ...} does, so no variable matches them.
      landing_key: "{% 's3://{raw_bucket}/incoming/' & $states.input.date & '.json' %}"
      loaded_output: "{% $merge([$states.input, {'stage': 'loaded'}]) %}"
    # The alias `deploy --publish` moves to the version it publishes. Leave it out and
    # --publish still publishes a version, moving nothing.
    live_alias: live
  # With no definition_file there is no plan or deploy: run, runs and logs only.
  reporting-history-only:
    name: "{company}-{env}-reporting-machine"
buckets:
  raw: "{raw_bucket}"
  curated: "{curated_bucket}"
iceberg_tables:
  # Glue Data Catalog database + table. dectl reads the table's own metadata file, so the
  # only requirement is that the table is registered in Glue with table_type ICEBERG.
  events:
    database: "{company}-{env}-catalog"
    table: events
monitor:
  lambdas:
    - my-function
  step_functions:
    - my-flow
# Which Jenkins job `dectl example-pipeline jenkins` builds. Every build posts `parameters`.
# Each action is a verb posting its own on top, so `jenkins plan` here sends ACTION=dry_run.
# Needs the `jenkins` block in config.yaml as well; either one missing and the command is not built.
jenkins:
  job_path: data-engineering/example-pipeline-deploy
  parameters:
    ENVIRONMENT: "{env}"
  actions:
    apply:
      ACTION: deploy
    plan:
      ACTION: dry_run
""",
    'buckets-only': """\
# A pipeline holding only buckets gets an `s3` command and nothing else, because each
# pipeline's commands are built from what it declares. Its variables are its own, and
# example-pipeline's `raw_bucket` is out of reach here.
variables:
  landing: "{company}-{env}-landing"
buckets:
  landing: "{landing}"
  archive: "{landing}-archive"
""",
}

# What `config edit NAME` writes for a pipeline that has no file yet.
PIPELINE_STUB = """\
# Each block names one resource type, as `dectl config example` shows. The file's name is the
# pipeline's, and `dectl {name}` appears once a block below names a resource.
buckets: {{}}
"""


class StrictModel(BaseModel):
    # Reject unknown keys everywhere so a typo (`step_function:` for `step_functions:`) is a
    # loud error via `config validate` rather than a silently ignored field. `loaded_config`
    # returns the resulting ValidationError rather than raising it, so a bad config never bricks the CLI.
    model_config = ConfigDict(extra='forbid')


class ResourceModel(StrictModel, DeclaresValues):
    """One resource a pipeline holds, and which of its fields dectl resolves locally.

    `RESOURCE` and the three field declarations come from `DeclaresValues`, in `values.py`, so
    `env` can read them without importing this module.

    Every mechanism reading them walks `declaring_members`, which yields the pipeline and its
    resources alike. A field declared to some declarations and not the others is checked one way
    and not another, or excluded from the env-effect guard and never checked, and all of those
    read as success. `test_every_string_field_is_classified` is what makes a new field a
    decision."""


class Defaults(StrictModel):
    account_id: str
    region: str = 'us-east-2'
    environment: str = DEFAULT_ENV
    # The environments a reader switches between, in the order offered. None declares no list.
    environments: list[str] | None = None
    aws_profile: str = ''

    @model_validator(mode='after')
    def default_environment_is_listed(self) -> 'Defaults':
        # A list leaving out the default would offer no way back to it.
        if self.environments is not None and self.environment not in self.environments:
            raise ValueError(f'environments {self.environments} leaves out environment {self.environment!r}')
        return self


def is_loopback_host(host: str) -> bool:
    """Whether a URL's host names this machine, so a request to it never crosses a network."""
    if host == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class JenkinsConfig(StrictModel):
    url: str
    user: str
    token: str
    # Every request carries the user and token as basic auth, so a plain http:// url sends them in
    # cleartext. A stock Jenkins serves plain HTTP, and this key is how its user accepts that.
    send_token_over_plain_http: bool = False

    @model_validator(mode='after')
    def token_travels_encrypted(self) -> 'JenkinsConfig':
        parts = urlsplit(self.url)
        if parts.scheme == 'https' or self.send_token_over_plain_http or is_loopback_host(parts.hostname or ''):
            return self
        raise ValueError(
            f'url {self.url} is not https, so the Jenkins user and token would cross the network in cleartext; '
            'use an https url, or set send_token_over_plain_http: true under jenkins to send them anyway'
        )


# The jenkins app's own commands, which an action of the same name would collide with. A test
# holds this equal to the tree.
JENKINS_READ_VERBS = frozenset({'status', 'logs'})
# The s3 app's set-level commands, which a bucket alias of the same name would collide with. A
# test holds this equal to the tree.
S3_SET_VERBS = frozenset({'export'})


class JenkinsJobConfig(StrictModel):
    # The word the CLI and `list` give this block, as a resource model's `RESOURCE` is. It is no
    # `ResourceModel`, because it names no path, key or bucket for `values.py` to check.
    RESOURCE: ClassVar[str] = 'jenkins'

    job_path: str
    parameters: dict[str, str] = {}
    # Each key is a verb on `dectl PIPELINE jenkins`, posting `parameters` with its own on top.
    actions: dict[str, dict[str, str]] = {}

    @field_validator('actions')
    @classmethod
    def refuse_actions_named_like_a_read(cls, actions: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
        """An action named `status` or `logs` would share that command's name, and only one survives."""
        taken = sorted(set(actions) & JENKINS_READ_VERBS)
        if taken:
            raise ValueError(f'{", ".join(taken)} already names a jenkins command; give the action another name')
        return actions


class GlueJobConfig(ResourceModel):
    RESOURCE: ClassVar[str] = 'glue'
    PATH_FIELDS: ClassVar[Mapping[str, PathKind]] = {'scripts': PathKind.FILE}
    # Both operands of the concatenation `join_key` performs. Checking only the one a bug was
    # found in leaves every shape it refuses passing silently in the other.
    KEY_FIELDS: ClassVar[frozenset[str]] = frozenset({'script_prefix', 'scripts'})
    # The third operand `join_uri` joins, and the one with no local meaning at all.
    BUCKET_FIELDS: ClassVar[frozenset[str]] = frozenset({'script_bucket'})

    # Config field -> the `UpdateJob` key it writes, for the fields landing at the definition's
    # top level and for the ones Glue files inside a sub-structure. Declared on the model beside
    # the three above, so the deploy that writes them and the renderers that report them read one
    # source. A field merged by hand instead of declared here is outside every enumeration of the
    # managed surface, which includes the guards asserting each one is driven by a test.
    #
    # These are the *optional* half. `role` and `scripts` are required and written on every
    # deploy, and `connections` and `arguments` are written from fields with defaults, so none of
    # the four is a question about what the config named.
    DEFINITION_FIELDS: ClassVar[Mapping[str, str]] = {
        'max_capacity': 'MaxCapacity',
        'worker_type': 'WorkerType',
        'number_of_workers': 'NumberOfWorkers',
        'glue_version': 'GlueVersion',
        'timeout_minutes': 'Timeout',
        'max_retries': 'MaxRetries',
        'execution_class': 'ExecutionClass',
    }
    NESTED_DEFINITION_FIELDS: ClassVar[Mapping[str, tuple[str, str]]] = {
        'python_version': ('Command', 'PythonVersion'),
        'max_concurrent_runs': ('ExecutionProperty', 'MaxConcurrentRuns'),
    }

    name: str
    script_bucket: str
    script_prefix: str = 'scripts'
    scripts: list[str]
    role: str
    # Authoritative when set, so a connection removed here is detached from the job. None means
    # "dectl does not manage connections" and leaves whatever the job already has — a merge
    # instead would make a stale entry here immortal, silently reattaching a renamed connection
    # on every deploy.
    connections: list[str] | None = None
    arguments: dict[str, str] = {}
    # Python shell jobs accept 0.0625 (1 GB) or 1 (16 GB); Spark jobs use WorkerType instead.
    max_capacity: float | None = None
    # The two halves of Spark sizing. Glue takes them together or not at all, so a job naming one
    # and not the other is refused below rather than at UpdateJob, which a deploy reaches only after its prompt.
    worker_type: str | None = None
    number_of_workers: int | None = Field(default=None, ge=1)
    # Left as plain strings because AWS owns both vocabularies and adds to them. An enum here
    # would be this release's snapshot of the list, and a version dectl has not heard of is one
    # it would refuse rather than pass through.
    glue_version: str | None = None
    python_version: str | None = None
    # Glue's Timeout is minutes. The name says so because a duration whose unit lives in the
    # docs is one a writer guesses, and a wrong guess there is silent.
    timeout_minutes: int | None = Field(default=None, ge=1)
    # Zero is the value worth having: a failing job left at the Glue default runs three times
    # before it reports, which is three tracebacks to read instead of one.
    max_retries: int | None = Field(default=None, ge=0)
    max_concurrent_runs: int | None = Field(default=None, ge=1)
    execution_class: str | None = None

    @model_validator(mode='after')
    def sizing_is_one_model_or_the_other(self) -> 'GlueJobConfig':
        """Refuse a job sizing itself both ways, and refuse half a worker pair.

        Glue rejects both of these itself, and its message names neither the job nor the config
        key — the caller gets "Please do not set Max Capacity if using Worker Type and Number Of
        Workers" with nothing saying which of several jobs produced it. It also arrives from
        UpdateJob, which the deploy runs after its prompt and after uploading any script the live
        job does not read yet, so the answer is late as well as unattributed.

        This is a fact about the config alone. It needs no AWS call, no environment and no
        filesystem, which is what makes it a field validator rather than a `config validate`
        fault — the distinction `key_fault` draws in `values.py`."""
        worker_fields = {'worker_type': self.worker_type, 'number_of_workers': self.number_of_workers}
        named = sorted(key for key, value in worker_fields.items() if value is not None)
        if named and self.max_capacity is not None:
            raise ValueError(
                f'{self.name} sets max_capacity and {", ".join(named)}; a Glue job sizes by one model or the other. '
                'Python shell jobs take max_capacity (0.0625 or 1); Spark jobs take worker_type with number_of_workers.'
            )
        if len(named) == 1:
            missing = next(key for key in worker_fields if key not in named)
            raise ValueError(f'{self.name} sets {named[0]} without {missing}; Glue takes the two together or neither.')
        return self


class LambdaConfig(ResourceModel):
    RESOURCE: ClassVar[str] = 'lambda'
    PATH_FIELDS: ClassVar[Mapping[str, PathKind]] = {'source_dir': PathKind.NON_EMPTY_DIRECTORY}

    name: str
    # Zipped whole and uploaded as bytes, with no key derived from it, so unlike a glue script
    # this may sit outside the pipeline's root as an absolute path.
    source_dir: str
    # The AWS Lambda alias (e.g. "live") that `deploy --publish` repoints to the new version.
    # Named live_alias, not alias, to avoid colliding with the CLI "alias" (the config key you type).
    live_alias: str | None = None
    # A durable function keeps a checkpointed execution log of its own, so it gets the extra
    # execution verbs (`executions`, `history`) and its invocations are qualified — Lambda rejects
    # an unqualified invoke of a durable function outright. Flagged in config rather than probed
    # from AWS so the command surface is assembled from config alone, like every other resource.
    durable: bool = False


class StepFunctionConfig(ResourceModel):
    RESOURCE: ClassVar[str] = 'sfn'
    PATH_FIELDS: ClassVar[Mapping[str, PathKind]] = {'definition_file': PathKind.FILE}

    name: str
    # CloudWatch log group the state machine logs to. Required only to include this state
    # machine in `monitor`; `sfn logs` reads the execution history API and needs no log group.
    log_group: str = ''
    # The ASL file Terraform renders with templatefile(), and the one field `deploy` needs, so
    # setting it is what adds the verb. Sent as the definition with no key derived from it, so
    # like a lambda source_dir it may sit outside the pipeline's root.
    definition_file: str | None = None
    # Template variable -> value, one per ${name} in definition_file. CloudFormation and SAM give
    # this map the same name, for the same ${name} syntax. A number or boolean is held as the text
    # Terraform renders for it, because a placeholder outside a JSON string takes one.
    definition_substitutions: dict[str, Annotated[str, BeforeValidator(template_text)]] = {}
    # The state machine alias `deploy --publish` moves to the version it publishes. Named as the
    # lambda one is, and for the same reason: "alias" is already the config key you type.
    live_alias: str | None = None


class IcebergTableConfig(ResourceModel):
    RESOURCE: ClassVar[str] = 'iceberg'

    # An Iceberg table is addressed by the Glue Data Catalog pair that owns it. dectl reads its
    # state from the table's own metadata file, whose S3 location Glue stores on the table.
    database: str
    table: str


class MonitorConfig(ResourceModel):
    RESOURCE: ClassVar[str] = 'monitor'

    # Explicit selection of which resources `monitor` tails, by alias. Kept as its own block so
    # the monitored pipeline view is defined in one scannable place rather than inferred.
    lambdas: list[str] = []
    step_functions: list[str] = []

    def selected_aliases(self) -> list[str]:
        """Every alias this block selects, of every kind, in the order the kinds are declared."""
        return [*self.lambdas, *self.step_functions]


class PipelineConfig(ResourceModel):
    # The pipeline is not a resource held by alias, so it has no `RESOURCE` of its own — the
    # word below is what names it in an error and in `validate --json`.
    RESOURCE: ClassVar[str] = 'pipeline'
    PATH_FIELDS: ClassVar[Mapping[str, PathKind]] = {'resolve_paths_from': PathKind.DIRECTORY}
    # `buckets` is alias -> real bucket name, so each entry is a name to check and the alias is
    # what names it back to the reader.
    BUCKET_FIELDS: ClassVar[frozenset[str]] = frozenset({'buckets'})
    # `buckets` sits on the pipeline and holds no model of its own, but `s3` is the word the
    # CLI, `list` and `config show` give that collection, so it is the word its rows carry and
    # the word a caller scopes a door by.
    FIELD_RESOURCE: ClassVar[Mapping[str, str]] = {'buckets': 's3'}

    # Directory holding this pipeline's code. Every relative path in the block below — a lambda's
    # source_dir, a glue job's scripts, a state machine's definition_file — resolves against it,
    # so a deploy targets the same files from any working directory. Left unset they resolve
    # against the process's working directory, so a config that names none has to be run from
    # the pipeline's checkout.
    resolve_paths_from: str | None = None
    # Substituted as {name} into this pipeline's strings at load, by `variables.expand_variables`.
    variables: dict[str, str] = {}
    # Location within this pipeline -> (value after variables, what the file wrote), for each
    # string a variable changed. Set by `DectlConfig`, read by `written_for`.
    _writings: dict[tuple[str | int, ...], tuple[str, Written]] = PrivateAttr(default_factory=dict)
    glue_jobs: dict[str, GlueJobConfig] = {}
    lambdas: dict[str, LambdaConfig] = {}
    step_functions: dict[str, StepFunctionConfig] = {}
    # alias -> real S3 bucket name. The alias is what you reference on the CLI and what dectl
    # uses to build the exported shell variable / mount path (pipeline_alias).
    buckets: dict[str, str] = {}
    iceberg_tables: dict[str, IcebergTableConfig] = {}
    monitor: MonitorConfig = MonitorConfig()
    jenkins: JenkinsJobConfig | None = None

    @field_validator('buckets')
    @classmethod
    def refuse_aliases_named_like_a_set_verb(cls, buckets: dict[str, str]) -> dict[str, str]:
        """An alias named `export` would share that command's name under `s3`, and only one survives."""
        taken = sorted(set(buckets) & S3_SET_VERBS)
        if taken:
            raise ValueError(f'{", ".join(taken)} already names an s3 command; give the bucket another alias')
        return buckets


class DectlConfig(StrictModel):
    # Substituted as {name} into every string of every file at load, by `variables.expand_variables`.
    variables: dict[str, str] = {}
    defaults: Defaults
    jenkins: JenkinsConfig | None = None
    # Read from `pipelines/<name>.yaml`, never from config.yaml: `read_config_files` builds it.
    pipelines: dict[str, PipelineConfig]

    @model_validator(mode='wrap')
    @classmethod
    def substitute_variables(cls, raw: Any, handler: ModelWrapValidatorHandler['DectlConfig']) -> 'DectlConfig':
        """The config with its variables substituted.

        A key the schema refuses is reported alone when variables also failed. A `variables`
        block under the wrong key, or a pipeline file still wrapped in its name, defines
        nothing, so every reference to it reads as undefined and hides the one line to fix."""
        expansion = expand_variables(raw)
        if expansion.faults:
            try:
                handler(expansion.config)
            except ValidationError as schema:
                refused = [unknown_key(err) for err in schema.errors() if err['type'] == 'extra_forbidden']
                if refused:
                    raise ValidationError.from_exception_data(cls.__name__, refused) from None
            raise ValidationError.from_exception_data(cls.__name__, expansion.faults)
        config = handler(expansion.config)
        for name, pipeline in config.pipelines.items():
            pipeline._writings = expansion.writings.get(name, {})
        return config


def site_of(pipeline: PipelineConfig, location: tuple[str | int, ...]) -> tuple[str, str, str] | None:
    """The (resource, alias, field) a location within the pipeline is reported under, as `ValueSite` spells it."""
    head = str(location[0])
    if head in PipelineConfig.FIELD_RESOURCE:
        alias = str(location[1]) if len(location) > 1 else ''
        return PipelineConfig.site_resource(head), alias, head
    held = getattr(pipeline, head, None)
    if not isinstance(held, (ResourceModel, dict)):
        return PipelineConfig.RESOURCE, '', head
    if isinstance(held, ResourceModel) and len(location) > 1:
        return type(held).site_resource(str(location[1])), '', str(location[1])
    member = held.get(location[1]) if isinstance(held, dict) and len(location) > 2 else None
    if isinstance(member, ResourceModel):
        return type(member).site_resource(str(location[2])), str(location[1]), str(location[2])
    return None


def written_for(pipeline: PipelineConfig, site: ValueSite, configured: str) -> Written | None:
    """What the file wrote for this resolved value at this site, where a config variable changed it."""
    for location, (value, written) in pipeline._writings.items():
        if site_of(pipeline, location) == tuple(site) and substitute_env(value) == configured:
            return written
    return None


# The resource is `pipeline` because the key belongs to the pipeline block rather than to any
# resource in it, and the alias is empty for the same reason — so `label` is the config key on
# its own, which is what a reader typed and what they can grep the file for.
ROOT_SITE = ValueSite('pipeline', '', 'resolve_paths_from')


def pipeline_root(pipeline: PipelineConfig) -> Path:
    """The directory this pipeline's relative paths resolve against.

    `{env}` is substituted here, so a root under a per-environment directory joins a substituted
    `source_dir` without half of the result staying literal.

    Total, and it never exits. An unresolvable `~user` comes back as the literal string and is
    reported by `pipeline_value_faults` as `unresolvable_home`, because a refusal raised from
    here runs beneath a command that has already committed to emitting a document, and that
    leaves `validate --json` with an exit writing zero bytes."""
    if not pipeline.resolve_paths_from:
        return Path.cwd()
    declared = substitute_env(pipeline.resolve_paths_from)
    # A relative root is joined onto the working directory, which is where it actually lands.
    # `root_fault` refuses one and every deploy door reports it, but `config show` and
    # `list --json` render this without asking — and a relative path printed as a resolved one
    # is the confident wrong answer that command exists to prevent.
    #
    # A `~`-rooted value that expands to nothing is left as written. It was never relative, so
    # joining it onto the working directory would invent a directory nobody named; it is
    # reported as `unresolvable_home` and the reader needs to see what they typed.
    if declared.startswith('~'):
        return expand_home(declared)
    return Path.cwd() / expand_home(declared)


def resolve_from_root(pipeline: PipelineConfig, substituted_path: str) -> Path:
    """One of a pipeline's paths, as an absolute path, from a value already substituted.

    The `{env}` token is replaced by the caller, not here. Substituting in both places is a
    double substitution, and it agrees with a single one for every environment name that does
    not itself contain the token — so it is correct by a property of the value rather than by
    anything the code holds, and the two doors resolve different directories where it does not.
    `declared_paths` substitutes for the walk and both renderers; the deploy verbs substitute
    the field they read. The root's own token is resolved by `pipeline_root`.

    An entry that is already absolute is returned unchanged, which is what `Path.__truediv__`
    does with an absolute right-hand side. A `source_dir` may therefore sit outside the root. A
    glue `scripts` entry may not — `key_fault` refuses that, and `pipeline_value_faults` runs it
    from `config validate` and from the deploy, because the S3 key is built from the configured
    string rather than from the resolved path."""
    # Normalized, so what comes back is where the value lands rather than how it was written.
    # `modules/../code` names the same directory as `code`, and an unnormalized join asks the
    # filesystem about a `modules/` that need not exist — reporting the path absent when the
    # directory it names is right there.
    return normalized(pipeline_root(pipeline) / expand_home(substituted_path))


def as_values(configured: str | list[str]) -> list[str]:
    """A declared field's values, whether it holds one or a list of them."""
    return configured if isinstance(configured, list) else [configured]


def as_aliased_values(configured: str | list[str] | dict[str, str]) -> list[tuple[str, str]]:
    """A declared field's values paired with the alias that names each, where it has one.

    `buckets` is a mapping and every other declared field is a string or a list of them, so a
    bucket row can carry `s3/raw` while a `script_bucket` row carries the job's own alias."""
    if isinstance(configured, dict):
        return list(configured.items())
    return [('', value) for value in as_values(configured)]


def declared_resource_names() -> set[str]:
    """Every resource word a row can carry, read off the models rather than off one config.

    A fact about what dectl declares, not about what a file holds — so `glue` is a scope a
    caller may name whether or not the pipeline in front of it holds a job. Derived from the
    same `RESOURCE` and `FIELD_RESOURCE` the rows are labeled from, so a new kind joins this
    vocabulary by existing rather than by being listed here."""
    names = {PipelineConfig.RESOURCE, *PipelineConfig.FIELD_RESOURCE.values()}
    for field in PipelineConfig.model_fields.values():
        for annotation in [field.annotation, *get_args(field.annotation)]:
            if isinstance(annotation, type) and issubclass(annotation, DeclaresValues):
                names.add(annotation.RESOURCE)
                names.update(annotation.FIELD_RESOURCE.values())
    return names


def resource_members(pipeline: PipelineConfig) -> list[tuple[str, str, ResourceModel]]:
    """Each (collection, alias, resource) the pipeline holds, walked off the model.

    A resource kind added to `PipelineConfig` is enumerated here without this being edited, so
    the enumerations below cannot be missing one. A resource held by alias contributes its
    alias; one held as a bare field — `monitor` is the shape — contributes an empty alias, and
    a walk requiring a `dict` leaves any declaration on such a field inert, with nothing going red.

    `buckets` is a plain `dict[str, str]` and holds no model, so it is not reached here. The
    pipeline itself declares it, and `declaring_members` is what puts the pipeline in the
    walk beside its resources."""
    found = []
    for collection, value in pipeline:
        if isinstance(value, ResourceModel):
            found.append((collection, '', value))
        elif isinstance(value, dict):
            found.extend((collection, alias, member) for alias, member in value.items() if isinstance(member, ResourceModel))
    return found


def declaring_members(pipeline: PipelineConfig) -> list[tuple[str, str, ResourceModel]]:
    """Every carrier of a declaration in this pipeline: the pipeline itself, then its resources.

    The one walk. `declared_paths`, `declared_keys`, `declared_names`, `declares_nothing` and
    the scope guard all read this, so a member shape reaches every consumer or none of them.
    Each consumer filters by the declaration it cares about and by nothing else.

    A consumer that traverses for itself reaches a narrower set, and every way of being wrong
    about it is silent: a declaration the walk does not yield is a value nothing checks, and
    nothing checked reports no fault."""
    return [('', '', pipeline), *resource_members(pipeline)]


def declared_values(pipeline: PipelineConfig, declaration: str) -> list[tuple[ValueSite, ResourceModel, str]]:
    """Each (site, owner, field) the named declaration reaches, in walk order.

    `declaration` is the attribute holding the field names — `PATH_FIELDS`, `KEY_FIELDS` or
    `BUCKET_FIELDS`. The field's own values are left to the caller, because a path wants one
    row per entry and a bucket wants the alias its mapping keys it by."""
    sites = []
    for _, alias, member in declaring_members(pipeline):
        owner = type(member)
        for field in sorted(getattr(owner, declaration)):
            sites.append((ValueSite(owner.site_resource(field), alias, field), member, field))
    return sites


def declared_paths(pipeline: PipelineConfig) -> list[DeclaredPath]:
    """Every filesystem path this pipeline's config names, its own root included.

    The single enumeration of what is checked and resolved. `pipeline_value_faults` checks what
    it returns, `resolved_paths` resolves it for both renderers, and `aws_names_only` excludes
    it from the env-effect guard. Built from each model's `PATH_FIELDS`, so a path-bearing field
    is declared once beside the field itself rather than restated as a literal here.

    Values are substituted here rather than through `render_env_model`, which would also fire
    `warn_if_environment_had_no_effect` and put a warning in the middle of a validate run.

    An unwritten or empty value yields no row, because there is no path to check.
    `declares_nothing` is what reports it, and it reads the same walk, so the two cannot
    disagree about which fields exist."""
    paths = []
    for site, member, field in declared_values(pipeline, 'PATH_FIELDS'):
        configured = getattr(member, field)
        if configured is None:
            continue
        kind = type(member).PATH_FIELDS[field]
        for value in as_values(configured):
            if value:
                paths.append(DeclaredPath(site, substitute_env(value), kind))
    return paths


def declared_keys(pipeline: PipelineConfig) -> list[DeclaredKey]:
    """Every configured string a glue S3 key is built from.

    `join_key` joins two of them — the prefix and the script — so both are subject to the
    same spelling rules, and checking one operand and not the other leaves the second silent.
    A prefix names nothing on disk, so it is a key and not a path; a script is both, and
    appears here and in `declared_paths`."""
    keys = []
    for site, member, field in declared_values(pipeline, 'KEY_FIELDS'):
        for value in as_values(getattr(member, field)):
            keys.append(DeclaredKey(site, substitute_env(value)))
    return keys


def declared_names(pipeline: PipelineConfig) -> list[DeclaredName]:
    """Every configured string that has to name a real S3 bucket.

    `script_bucket` is the third operand `join_uri` joins, beside the prefix and the script that
    `declared_keys` covers. Each `buckets` entry is the same kind of value reached through a
    different verb — `s3 export`, `s3 ALIAS mount`, `s3 ALIAS uri` — and neither is a path, so
    neither resolves against anything.

    A field holding a mapping names its own aliases — `buckets` is `raw`, `staged` and the rest
    — and those win over the owner's alias, which for the pipeline is empty. `s3` as the
    resource comes from `FIELD_RESOURCE` rather than from a literal here, so the scope guard
    reads the same word these rows carry."""
    names = []
    for site, member, field in declared_values(pipeline, 'BUCKET_FIELDS'):
        for alias, value in as_aliased_values(getattr(member, field)):
            named = site._replace(alias=alias) if alias else site
            names.append(DeclaredName(named, substitute_env(value)))
    return names


def declares_nothing(pipeline: PipelineConfig) -> list[ValueSite]:
    """Every site whose declared path field holds nothing to check.

    A field declared in `PATH_FIELDS` and holding no value yields no `DeclaredPath`, so every
    check driven by that enumeration has nothing to look at. For a glue job that is the whole
    of its `ScriptLocation`, which `build_job_update` takes from `scripts[0]` — an empty list
    passes the schema and the deploy reaches the index.

    An empty *string* is the same absence and is worse resolved than reported. `Path('')` is
    `.`, which `/` drops, so an empty `source_dir` resolves to the anchor and the deploy ships
    whatever sits there as that function's code. A glue script is caught by `key_fault` on its
    way to an S3 key; `source_dir` is the declared path with no key behind it, so nothing else
    covers it.

    What is refused is the absence, not the reach. `source_dir: "."` resolves to the same
    directory and is accepted, because a writer who typed a dot said which directory they meant
    and a writer who left the key blank named none — the same line `None` sits on below. So the
    reach is not the reason: a repo whose root is one function's code is an ordinary config, and
    `deployable_files` drops `.git` and `__pycache__` from either spelling.

    Both are reported at the site rather than at the join, so `config validate` and the deploy
    say the same sentence and neither has to resolve a value to know it is absent.

    `None` is not empty, it is unwritten: an optional declared field such as
    `resolve_paths_from` says the key was left out, and leaving it out is the documented way to
    keep the earlier behavior. Only a key the writer put there and left blank is a fault.

    A field is reported only when *no* value in it is usable. A blank entry beside a real one is
    a different fault with a different remedy — delete the line, rather than name something to
    deploy — and it already has one, because an empty string is not a clean S3 key. Reporting
    the field as naming nothing while it names a script that exists says something untrue, and
    sends the reader to a command that shows them the surviving script."""
    empty = []
    for site, member, field in declared_values(pipeline, 'PATH_FIELDS'):
        configured = getattr(member, field)
        if configured is None:
            continue
        if not any(as_values(configured)):
            empty.append(site)
    return empty


def pipeline_value_faults(
    pipeline_name: str,
    pipeline: PipelineConfig,
    *,
    on_disk: bool,
    resource: str = '',
    alias: str = '',
) -> list[UnusableValue]:
    """Every declared path, key and bucket name of one pipeline that cannot be used, and why.

    Every door calls this — `config validate` over the whole config, a glue deploy over one job,
    a lambda deploy over one function — so a reader gets the same diagnosis whichever one they
    came in by. The scope is an argument, because the root row explains every row beneath it
    and a caller filtering the result afterwards drops exactly that one.

    The phases run in this order, and the order is load-bearing:

        1. the root's own spelling      returns alone; every path below it resolves through it
        2. declares_nothing             a field naming nothing, before anything reads its values
        3. key and bucket spelling      machine-independent, so they run whatever `on_disk` says
        4. leaving the anchor           reads `refused_values`; needs a root, so it is gated
        5. the root on disk             returns alone; an absent root explains every row beneath
        6. every other path on disk     reads `refused_values`; skipped when `on_disk` is false

    Two of them return rather than append, because a fault that explains every row beneath it is
    the only useful thing to say. Two read `refused_values`, so a value already refused for how
    it is written is not also reported as missing. Three ignore nothing and honor the scope; the
    root-on-disk phase honors no scope, because a caller asking about one job still cannot
    deploy it. A new fault class has to pick its point, and whether it reads `refused_values`.

    `on_disk` says whether this machine's files are part of the question, and it is required
    rather than defaulted because both answers are live and neither is the safe one. How a key
    is written is a property of the config and is answerable anywhere, so it is checked either
    way; whether a file is present is a property of this machine and is only meaningful once a
    root says where to look."""

    # A scope naming nothing returns no faults, and every door reads no faults as a clean
    # config and proceeds to deploy. Three spellings for one concept live in this module —
    # `GlueJobConfig.RESOURCE` is `glue`, its collection is `glue_jobs` — so `resource` is
    # checked against the declared set rather than trusted, and an alias against the pipeline's.
    #
    # The resource vocabulary comes from the models and the alias set from this pipeline's rows,
    # because the two questions differ. `glue` is a word a caller may name whether or not this
    # pipeline holds a job — reading it off the emitted rows makes a valid scope raise on a
    # pipeline declaring none of that kind. An alias is only ever this pipeline's.
    #
    # Both include `FIELD_RESOURCE`: a `buckets` row is labeled `s3` and its owner is the
    # pipeline, so a set walking members alone refuses the one word its own output uses.
    sites = [*(path.site for path in declared_paths(pipeline)), *(key.site for key in declared_keys(pipeline))]
    sites.extend(name.site for name in declared_names(pipeline))
    sites.extend(declares_nothing(pipeline))
    known_resources = declared_resource_names()
    if resource and resource not in known_resources:
        raise ValueError(f'no resource named {resource!r}; the declared resources are {sorted(known_resources)}')
    known_aliases = {site.alias for site in sites if site.alias}
    if alias and alias not in known_aliases:
        raise ValueError(f'no alias named {alias!r} in pipeline {pipeline_name!r}; declared: {sorted(known_aliases)}')

    def in_scope(site: ValueSite) -> bool:
        return (not resource or site.resource == resource) and (not alias or site.alias == alias)

    def row(site: ValueSite, path: Path | None, fault: ConfigFault, configured: str) -> UnusableValue:
        return UnusableValue(pipeline_name, site, path, fault, configured, written_for(pipeline, site, configured))

    def refused_values(found: list[UnusableValue]) -> set[tuple[ValueSite, str]]:
        """Which (site, value) pairs already carry a fault, so nothing reports one twice.

        Read at each point a new fault class is about to be added, because what counts as
        already-refused grows as the run goes on. Spelled inline at each of those points the
        reads look independent, and a fault class added between two of them produces a
        duplicate row rather than an error."""
        return {(problem.site, problem.configured) for problem in found}

    # Machine-independent, so these run whatever `on_disk` says and whatever the root turns out
    # to be. Gated on the root, declaring one on a box that never holds the checkout would
    # report less than declaring none.
    problems: list[UnusableValue] = []

    # First, because a root that is not rooted resolves against the working directory and every
    # path under it lands somewhere this cannot predict. Reported rather than raised at load, for
    # the reason `key_fault` gives.
    if pipeline.resolve_paths_from is not None:
        fault = root_fault(pipeline.resolve_paths_from)
        if fault:
            return [row(ROOT_SITE, None, fault, pipeline.resolve_paths_from)]

    nothing = declares_nothing(pipeline)
    problems += [row(site, None, ConfigFault.DECLARES_NOTHING, '') for site in nothing if in_scope(site)]

    # An empty value that is also a key operand is reported once, as the absence it is. Saying
    # both that it declares nothing and that it is not a clean key answers a question nobody
    # asked, and the spelling row is the one without the remedy in it. A `script_prefix` is a
    # key and not a path, so nothing above covers it and an empty one still reports here.
    declared_empty = set(nothing)
    for key in declared_keys(pipeline):
        if not key.value and key.site in declared_empty:
            continue
        fault = key_fault(key.value)
        if fault and in_scope(key.site):
            problems.append(row(key.site, None, fault, key.value))
    for name in declared_names(pipeline):
        fault = bucket_fault(name.value)
        if fault and in_scope(name.site):
            problems.append(row(name.site, None, fault, name.value))

    # Every value anchored to the root is checked for leaving it, not only the ones a key check
    # reaches for another reason. A lambda `source_dir` of `..` resolves to the parent of the
    # declared root, and the deploy uploads what it finds there — `.git` and a sibling checkout
    # included. An absolute or `~`-rooted value is exempt: it resolves to itself, so it never
    # claimed the anchor, and `source_dir` is documented as allowed to sit anywhere.
    #
    # Only where an anchor is declared. Without one the root is the working directory, a
    # relative `../shared/code` is an ordinary path that `zip_lambda` has always followed, and
    # refusing it fails a config that deploys. `key_fault` is untouched by that gate — an S3 key
    # is machine-independent and is checked whether or not this pipeline names a root.
    if pipeline.resolve_paths_from:
        already = refused_values(problems)
        root = pipeline_root(pipeline)
        for declared in declared_paths(pipeline):
            anchored = not declared.value.startswith('~') and not PurePosixPath(declared.value).is_absolute()
            if not anchored or not in_scope(declared.site):
                continue
            landed = resolve_from_root(pipeline, declared.value)
            if not leaves_root(root, landed) or (declared.site, declared.value) in already:
                continue
            # Carrying where it lands, because that is the answer: a reader who cannot see the
            # directory outside the root cannot tell a typo from a deliberate `..`.
            problems.append(row(declared.site, landed, ConfigFault.ESCAPES_ROOT, declared.value))
    if not on_disk:
        return problems

    # An absent root is the cause of every *file* fault beneath it, so nothing beneath it is
    # reported. A job with ten scripts otherwise prints ten lines that each name a file, and the
    # answer — that the checkout is not there — is in none of them. Never filtered by scope
    # either: a caller asking about one job still cannot deploy it, and this is why.
    for declared in declared_paths(pipeline):
        if declared.site != ROOT_SITE:
            continue
        root = pipeline_root(pipeline)
        # Asked before `path_fault`, and reported with no path, as the leaf rows report it. A
        # `~` naming nobody resolves to nothing at either site, and one row publishing the
        # literal string in the `path` key gives a `--json` consumer branching on `path is None`
        # two answers to one `fault` value. The written form is what the reader needs anyway:
        # the missing slash is the finding, and `shown` reaches it through `about_spelling`.
        if fault := home_fault(declared.value):
            return [*problems, row(ROOT_SITE, None, fault, declared.value)]
        if fault := path_fault(root, declared.expects):
            return [*problems, row(ROOT_SITE, root, fault, declared.value)]

    # A value whose spelling is already refused is not also reported as missing. Resolution
    # would place `./copy.py` somewhere real and `jobs//copy.py` somewhere else, and a second
    # row about the wrong question buries the one that has the remedy in it. Keyed on the value
    # as well as the site, so one bad script does not silence the check on its siblings.
    refused = refused_values(problems)
    for declared in declared_paths(pipeline):
        if declared.site == ROOT_SITE or not in_scope(declared.site) or (declared.site, declared.value) in refused:
            continue
        if fault := home_fault(declared.value):
            problems.append(row(declared.site, None, fault, declared.value))
            continue
        resolved = resolve_from_root(pipeline, declared.value)
        if fault := path_fault(resolved, declared.expects):
            problems.append(row(declared.site, resolved, fault, declared.value))
    return problems


def config_value_faults(config: DectlConfig) -> list[UnusableValue]:
    """Every declared path, key and bucket name in the config that cannot be used.

    A pipeline naming no root is still checked for how its keys are written, which is
    answerable on any machine. Its files are not: they resolve against whatever directory dectl
    is run from, so their absence right here says nothing about whether a deploy run from the
    checkout would find them, and reporting it would fail `validate` on a config that is
    correct.

    Checking the root directory alone would answer half the question. A root that exists and
    holds none of the source the pipeline names is present and useless, and the deploy is where
    that surfaces otherwise."""
    problems = []
    for name, pipeline in config.pipelines.items():
        problems.extend(pipeline_value_faults(name, pipeline, on_disk=bool(pipeline.resolve_paths_from)))
    return problems


def pipelines_with_files_not_checked(config: DectlConfig) -> list[str]:
    """Each pipeline that names files and no root, so `config_value_faults` never looks for them."""
    return [name for name, pipeline in config.pipelines.items() if not pipeline.resolve_paths_from and declared_paths(pipeline)]


def pipelines_dir() -> Path:
    return CONFIG_PATH.parent / 'pipelines'


def read_yaml(path: Path) -> Any:
    # The open file rather than its text, so a YAML error's position names the file.
    with path.open('rb') as handle:
        return yaml.load(handle, Loader=SafeLoader)


def unknown_key(err: ErrorDetails) -> InitErrorDetails:
    return InitErrorDetails(type='extra_forbidden', loc=err['loc'], input=err['input'])


def keys_taken_at(parent: tuple[str | int, ...]) -> tuple[str, ...]:
    """The keys the top of config.yaml or of a pipeline file takes, and none for any deeper level.

    Those two levels decide what a `variables` block reaches, so a block misplaced there is the
    mistake a reader needs the whole list to see."""
    if parent == ():
        return tuple(key for key in DectlConfig.model_fields if key != 'pipelines')
    if len(parent) == 2 and parent[0] == 'pipelines':
        return tuple(PipelineConfig.model_fields)
    return ()


def pipelines_fault(kind: str, message: str, value: Any) -> InitErrorDetails:
    return InitErrorDetails(type=PydanticCustomError(kind, message), loc=('pipelines',), input=value)


def pipeline_name_fault(name: str) -> str | None:
    """Why `name` cannot be a pipeline, which would otherwise be dropped or hidden with nothing said."""
    if PurePosixPath(name).suffix.lower() in MISNAMED_PIPELINE_SUFFIXES:
        return f'{name!r} names a file; a pipeline is named by its file pipelines/<name>{PIPELINE_SUFFIX}, without the suffix'
    if name in GLOBAL_COMMAND_NAMES:
        return f"{name!r} is dectl's own {name} command, which a pipeline of that name would hide; rename it"
    return None


# The pipeline files a read takes: these names, or every file in pipelines/ when None.
type PipelineScope = tuple[str, ...] | None


def pipeline_paths(scope: PipelineScope) -> list[Path]:
    """The entries of pipelines/ a read of `scope` looks at.

    A named pipeline costs one lookup. Where its file is absent, the entries sharing its stem are
    looked at instead, so one saved as `sales.yml` is refused under the name it was meant to have
    rather than reported as an unknown command."""
    directory = pipelines_dir()
    if not directory.is_dir():
        return []
    if scope is None:
        return sorted(directory.iterdir())
    paths: list[Path] = []
    for name in scope:
        # A name holding a separator would reach outside the directory.
        if PurePosixPath(name).name != name:
            continue
        path = directory / f'{name}{PIPELINE_SUFFIX}'
        if path.exists():
            paths.append(path)
        else:
            paths += [directory / entry for entry in sorted(os.listdir(directory)) if entry.rpartition('.')[0] == name]
    return paths


def pipeline_file_stems() -> list[str]:
    """The name each pipeline-looking file in pipelines/ would take, read from the listing alone."""
    directory = pipelines_dir()
    if not directory.is_dir():
        return []
    stem_and_suffix = (entry.rpartition('.') for entry in os.listdir(directory) if not entry.startswith('.'))
    return sorted({stem for stem, dot, suffix in stem_and_suffix if dot and f'.{suffix.lower()}' in MISNAMED_PIPELINE_SUFFIXES})


def read_config_files(scope: PipelineScope = None) -> Any:
    """config.yaml, with each pipeline file `scope` names held under `pipelines` as `<name>`.

    None reads every file in pipelines/, for the commands that list every pipeline. A command
    naming one pipeline reads that file alone, so a sibling that does not load leaves it working
    and its start does not grow with the number of files.

    What looks like a misnamed pipeline is refused, because a pipeline saved as `sales.yml`, or
    one named `search` that dectl's own `search` hides, would leave the tree with nothing said.
    Everything else is skipped: an editor's backup or swap file is no pipeline, and refusing
    one would take every pipeline down with it."""
    raw = read_yaml(CONFIG_PATH)
    if not isinstance(raw, dict):
        return raw
    faults = []
    if 'pipelines' in raw:
        held = raw['pipelines']
        message = f'config.yaml cannot hold pipelines; each one is its own file, pipelines/<name>{PIPELINE_SUFFIX}'
        faults.append(pipelines_fault('pipelines_in_config', message, list(held) if isinstance(held, dict) else held))
    pipelines = {}
    for path in pipeline_paths(scope):
        if path.name.startswith('.') or path.suffix.lower() not in MISNAMED_PIPELINE_SUFFIXES:
            continue
        if path.suffix != PIPELINE_SUFFIX or not path.is_file():
            message = f'{path.name} is not a pipeline file; a pipeline is pipelines/<name>{PIPELINE_SUFFIX}'
            faults.append(pipelines_fault('not_a_pipeline_file', message, path.name))
        elif fault := pipeline_name_fault(path.stem):
            faults.append(pipelines_fault('reserved_pipeline_name', f'{path.name}: {fault}', path.name))
        else:
            pipelines[path.stem] = read_yaml(path)
    if faults:
        raise ValidationError.from_exception_data('DectlConfig', faults)
    return {**raw, 'pipelines': pipelines}


def load_config(scope: PipelineScope = None) -> DectlConfig | None:
    """The config holding the pipelines `scope` names, or every one when None.

    A pipeline loads alone because nothing in it reads a sibling: no validator compares two
    pipelines, and a pipeline's variables come from config.yaml and its own block."""
    if not CONFIG_PATH.exists():
        return None
    return DectlConfig.model_validate(read_config_files(scope))


# The two ways a config that exists still fails to load: YAML that will not parse, and YAML that
# does not match the models. Declared once because every caller catches them together — a reader
# hitting either one needs the same answer, and `except Exception` would swallow real bugs.
CONFIG_LOAD_ERRORS = (yaml.YAMLError, ValidationError)


class LoadedConfig(NamedTuple):
    """What a read of the config directory came to. Both None means there is no config.yaml."""

    config: DectlConfig | None
    error: yaml.YAMLError | ValidationError | None


@functools.cache
def loaded_config_at(path: Path, scope: PipelineScope) -> LoadedConfig:
    try:
        return LoadedConfig(load_config(scope), None)
    except CONFIG_LOAD_ERRORS as exc:
        return LoadedConfig(None, exc)


def loaded_config(scope: PipelineScope = None) -> LoadedConfig:
    """The config holding `scope`'s pipelines that this process runs with, read the first time it is asked for.

    `()` is config.yaml alone, which main.py reads at import for the root options' defaults.
    Root help reads every file, and so do `list`, `config show` and `config validate`, which
    share that one read. It is keyed on CONFIG_PATH, which tests point at a temporary
    directory. `load_config` reads the files every time it is called."""
    return loaded_config_at(CONFIG_PATH, scope)


# A rejected value is shown so the reader can see which key the location names, but a `missing`
# error's input is the whole parent object and a large pipeline block would bury the message.
MAX_INPUT_CHARS = 160


def config_error_outcome(exc: yaml.YAMLError | ValidationError) -> str:
    """Which of the two load failures this is, as `validate --json` publishes it.

    The same discriminator the headline reads, so the machine reader and the human reader are
    told apart the same way. Folding both into one outcome leaves the `--json` caller — the one
    who cannot see the stderr sentence — unable to tell a file YAML could not parse from one
    that parsed and named the wrong keys, and those have different fixes."""
    return 'invalid_yaml' if isinstance(exc, yaml.YAMLError) else 'invalid_schema'


def config_error_headline(exc: yaml.YAMLError | ValidationError) -> str:
    """The one-line summary: which directory, and which of the two failures it hit. Each detail line names its file."""
    kind = 'is not valid YAML' if isinstance(exc, yaml.YAMLError) else 'does not match the expected schema'
    return f'config in {CONFIG_PATH.parent} {kind}:'


def describe_config_error(exc: yaml.YAMLError | ValidationError) -> list[str]:
    """The failure as indented detail lines: where it is, what is wrong, and what was rejected.

    The rejected value is carried because it is what identifies the offending key when the
    location alone is ambiguous — `pipelines/p.yaml step_function` names a plausible spelling, and
    the value is the block the reader has to go and find. Pydantic's error code and docs URL
    are dropped, since both restate the message in the line above them.
    """
    if isinstance(exc, ValidationError):
        lines = []
        for err in exc.errors():
            location = file_and_key(tuple(err['loc']))
            rejected = repr(err['input'])
            if len(rejected) > MAX_INPUT_CHARS:
                rejected = f'{rejected[:MAX_INPUT_CHARS]}…'
            message = err['msg']
            if err['type'] == 'extra_forbidden' and (taken := keys_taken_at(tuple(err['loc'][:-1]))):
                message = f'not a key this file takes at its top level, which are {", ".join(taken)}'
            lines.append(f'  {location}: {message}')
            lines.append(f'    got: {rejected}')
        return lines
    return [f'  {line}' for line in str(exc).splitlines()]


def report_config_error(exc: yaml.YAMLError | ValidationError) -> None:
    """Print the whole diagnostic, headline through fix hint.

    One renderer for every caller, because the question is the same from `config validate`,
    `config show`, `list`, `search`, an unknown pipeline name, and bare `dectl`. A site that
    answers it its own way answers it worse: the reader reaches for whichever command they
    happened to think of, and the useful one is not knowable from outside.

    Every line goes to stderr: the detail is not the answer to a read, and `config show --json`
    has to stay parseable on the path where it fails. The details print with markup disabled
    because a rejected list value renders as `['a']`, which rich would eat as a style tag.
    """
    error(config_error_headline(exc))
    for line in describe_config_error(exc):
        stderr_console.print(line, markup=False)
    # The headline already named the config directory, and repeating a long path here wraps across two
    # lines on a narrow terminal, which breaks it mid-token for anyone copying it.
    stderr_console.print(EDIT_CONFIG)


def template_files() -> dict[str, str]:
    """Every file of the example config, by its path within the config directory."""
    pipelines = {f'pipelines/{name}{PIPELINE_SUFFIX}': text for name, text in TEMPLATE_PIPELINES.items()}
    return {'config.yaml': TEMPLATE_CONFIG, **pipelines}


def init_config() -> Path:
    """Write the example config. A pipeline file already there is left as it is."""
    pipelines_dir().mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(TEMPLATE_CONFIG)
    for name, text in TEMPLATE_PIPELINES.items():
        path = pipelines_dir() / f'{name}{PIPELINE_SUFFIX}'
        if not path.exists():
            path.write_text(text)
    return CONFIG_PATH
