import time
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Annotated
from typing import NamedTuple

import typer
from rich.table import Table
from rich.text import Text

from dectl.config import DectlConfig
from dectl.config import GlueJobConfig
from dectl.config import PipelineConfig
from dectl.config import pipeline_value_faults
from dectl.config import resolve_from_root
from dectl.env import render_env_model
from dectl.env import substitute_env
from dectl.logs import PYTHON_SHELL_LOG_GROUPS
from dectl.logs import SPARK_LOG_GROUPS
from dectl.logs import GlueLogGroups
from dectl.logs import tail_glue_run
from dectl.output import console
from dectl.output import emit_document
from dectl.output import error
from dectl.output import fits_terminal
from dectl.output import format_time
from dectl.output import info
from dectl.output import literal_markup
from dectl.output import success
from dectl.prompt import confirm_or_exit
from dectl.run_outcome import run_fields
from dectl.session import make_session
from dectl.values import join_key
from dectl.values import join_uri
from dectl.values import refuse_unusable_values

if TYPE_CHECKING:
    import boto3

RUN_STATE_COLORS = {'SUCCEEDED': 'green', 'FAILED': 'red', 'STOPPED': 'red', 'TIMEOUT': 'red', 'RUNNING': 'cyan'}

TERMINAL_RUN_STATES = frozenset({'SUCCEEDED', 'FAILED', 'STOPPED', 'TIMEOUT', 'ERROR'})
FAILED_RUN_STATES = TERMINAL_RUN_STATES - {'SUCCEEDED'}

# Read-only outputs of GetJob that UpdateJob rejects. AllocatedCapacity is a deprecated
# server-derived mirror of MaxCapacity that conflicts with WorkerType if echoed back.
READ_ONLY_KEYS = ('Name', 'CreatedOn', 'LastModifiedOn', 'ProfileName', 'AllocatedCapacity')


def editable_definition(job: dict) -> dict:
    """A GetJob definition without the keys UpdateJob rejects. A shallow copy: nested dicts are the caller's."""
    return {key: value for key, value in job.items() if key not in READ_ONLY_KEYS}


def script_uri(glue_job: GlueJobConfig, script: str) -> str:
    """Where one script of a rendered job lands.

    The job's three operands handed to `join_uri` as they are. Every one of them arrives
    substituted, because the job did — so this renders nothing, and a caller holding a raw job
    gets raw operands rather than a mix. `ScriptLocation`, `--extra-py-files` and the upload
    all reach the destination through here, which is what stops any two of them naming
    different objects."""
    return join_uri(glue_job.script_bucket, glue_job.script_prefix, script)


class ResolvedScript(NamedTuple):
    """One script of a job, as the deploy needs it: the S3-side name and the file on disk.

    `name` is substituted, because every other consumer of a script name is — `declared_paths`
    substitutes, and the verb holds a `render_env_model`'d job whose `scripts` are rendered
    already. A pair carrying the raw string beside the resolved path is two renderings of one
    file, and nothing at a call site can see which it is holding."""

    name: str
    path: Path


def configured_uris(glue_job: GlueJobConfig) -> str:
    """Where this job's scripts are destined, spelled exactly as the config spells them.

    `{env}` is deliberately left standing. This feeds the per-alias help panel, which is a
    `help=` argument evaluated while the command tree is built — before `--env` is parsed — so
    substituting would print the default environment's name under `--env prod`, which is a
    confident wrong answer where the template is an obviously unresolved one."""
    return ' · '.join(join_uri(glue_job.script_bucket, glue_job.script_prefix, script) for script in glue_job.scripts)


def resolve_scripts(pipeline_name: str, pipeline: PipelineConfig, alias: str) -> list[ResolvedScript]:
    """Every script of one job as a substituted name and a file on disk, or exit naming what is wrong.

    Run before anything is uploaded and before the definition diff, so `deploy` and `plan`
    refuse the same configs. A `plan` that could not see a missing script would report a clean
    definition on a config whose real deploy exits, which is the one question `plan` is run to
    answer.

    The faults come from `pipeline_value_faults`, scoped by argument, so this door and `config
    validate` report one failure the same way rather than each describing it its own. Scoping
    by argument rather than by filtering the result is what keeps the root fault: a checkout
    that is not there explains every missing script under it, and ten lines naming ten files
    name the cause in none of them."""
    refuse_unusable_values(
        pipeline_value_faults(pipeline_name, pipeline, on_disk=True, resource=GlueJobConfig.RESOURCE, alias=alias),
        exit_code=1,
    )
    job = pipeline.glue_jobs[alias]
    # One substitution, at the boundary: the name and the path are the same rendering of
    # one script, so nothing downstream can hold two spellings of it.
    names = [substitute_env(script) for script in job.scripts]
    return [ResolvedScript(name, resolve_from_root(pipeline, name)) for name in names]


class JobUpdate(NamedTuple):
    """The definition to send, and the keys dropped from it that are not changes.

    Glue derives `MaxCapacity` from `WorkerType` and `NumberOfWorkers`, returns it from GetJob,
    and rejects an UpdateJob carrying both. Dropping it is therefore forced by the API rather
    than asked for by anyone, and a forced drop is not a change: shown as one it is a row that
    reappears on the next GetJob, so a worker-based job would prompt on every deploy forever and
    never reach the unchanged-definition steady state the diff exists to produce.

    A key displaced from a job that was *not* already worker-sized is a different thing and is
    deliberately absent from here. There the DPU value is the job's real size, the config is
    replacing it, and that is a change worth seeing before it is applied.

    What decides between the two is the live job, never the config. A config naming the worker
    sizing a job already has has asked for nothing.

    `before` is the live definition the update was built from and the diff was shown against.
    `apply_glue_job_update` reads the job again and sends nothing unless it still matches."""

    definition: dict
    derived: frozenset[str]
    before: dict


DEFINITION_FIELDS = GlueJobConfig.DEFINITION_FIELDS
NESTED_DEFINITION_FIELDS = GlueJobConfig.NESTED_DEFINITION_FIELDS

WORKER_KEYS = ('WorkerType', 'NumberOfWorkers')
# Glue's own name for a Spark job. The one command type that takes the worker pair, and the one
# `MaxCapacity` cannot size on a runtime Glue still offers.
SPARK_COMMAND = 'glueetl'


def refuse_sizing_the_job_type_cannot_take(existing: dict, glue_job: GlueJobConfig) -> None:
    """Refuse a sizing model the live job's type will not accept, before anything is uploaded.

    Both directions reach `UpdateJob` as the same failure — a rejection naming neither the job
    nor the config key, arriving after the confirmation and any new script's upload. The config grammar does not
    force either refusal, which is worth stating because it looks like it does: naming
    `max_capacity` is exactly as expressive as naming `worker_type`, and the symmetric
    implementation would pop `WORKER_KEYS` the way `build_job_update` already pops `MaxCapacity`.
    What forbids them is Glue.

    A worker-sized job cannot be re-sized by DPU, because a runtime that still accepts
    `MaxCapacity` on Spark hands the job a `WorkerType` anyway — only a job created without a
    `GlueVersion` at all is DPU-sized, and that is not a state an update can return one to.

    A Python shell job cannot take workers at all; the pair belongs to `glueetl`."""
    if glue_job.max_capacity is not None:
        live_worker_keys = [key for key in WORKER_KEYS if key in existing]
        if live_worker_keys:
            error(
                f'{glue_job.name} is sized by {" and ".join(live_worker_keys)} in Glue, which no longer accepts '
                'max_capacity. Set worker_type and number_of_workers instead, or drop max_capacity to leave the '
                'size alone.'
            )
            raise typer.Exit(1)

    wants_workers = glue_job.worker_type is not None or glue_job.number_of_workers is not None
    command_name = existing.get('Command', {}).get('Name')
    if wants_workers and command_name and command_name != SPARK_COMMAND:
        error(
            f'{glue_job.name} is a {command_name} job in Glue, which sizes by max_capacity rather than workers. '
            'Remove worker_type and number_of_workers, or set max_capacity (0.0625 or 1).'
        )
        raise typer.Exit(1)


def build_job_update(existing: dict, glue_job: GlueJobConfig) -> JobUpdate:
    """Reconstruct the full job definition with dectl's managed fields applied.

    UpdateJob replaces the whole definition rather than patching it, so this starts from the
    existing definition and overrides only what dectl manages. Otherwise every deploy silently
    resets omitted fields (Timeout, GlueVersion, WorkerType, MaxRetries, ...) to their defaults.

    Copy `Command` and `ExecutionProperty` before writing into them. `editable_definition` is a
    shallow copy, so every nested dict in it is the caller's own object, and writing through
    one edits the before-image that `job_definition_changes` diffs against. The diff then
    compares that object with itself and reports no change — so a definition whose only
    difference is inside a nested dict is read as converged, `UpdateJob` is skipped, and the
    scripts land at a location the live job is not pointing at."""
    refuse_sizing_the_job_type_cannot_take(existing, glue_job)
    job_update = editable_definition(existing)

    for config_field, definition_key in DEFINITION_FIELDS.items():
        configured = getattr(glue_job, config_field)
        if configured is not None:
            job_update[definition_key] = configured

    job_update['Role'] = glue_job.role

    # Unconditional, and the reason `Command` is not left to the loop below: a job is defined by
    # its ScriptLocation, so pointing at the uploaded script is the one thing a deploy always does.
    command = dict(job_update.get('Command', {}))
    command['ScriptLocation'] = script_uri(glue_job, glue_job.scripts[0])
    job_update['Command'] = command

    for config_field, (section, definition_key) in NESTED_DEFINITION_FIELDS.items():
        configured = getattr(glue_job, config_field)
        if configured is not None:
            merged = dict(job_update.get(section, {}))
            merged[definition_key] = configured
            job_update[section] = merged

    # Read off the merged update rather than off `existing`, so a job being migrated to worker
    # sizing drops the DPU value it is replacing. Reading the live definition instead would send
    # both models, and Glue would refuse the deploy.
    worker_based = any(key in job_update for key in WORKER_KEYS)
    # Read off `existing`, and the opposite end from the line above. Which MaxCapacity Glue
    # derived is a fact about the live job, so asking the config gets it wrong — `JobUpdate`
    # carries what each answer costs.
    live_worker_based = any(key in existing for key in WORKER_KEYS)
    derived = set()
    if worker_based and 'MaxCapacity' in job_update:
        job_update.pop('MaxCapacity')
        if live_worker_based:
            derived.add('MaxCapacity')

    if glue_job.connections is None:
        connections = list(existing.get('Connections', {}).get('Connections', []))
    else:
        connections = list(glue_job.connections)
    # Glue rejects UpdateJob when Connections is present but its list is empty, so only
    # include it when the job actually has connections.
    if connections:
        job_update['Connections'] = {'Connections': connections}
    else:
        job_update.pop('Connections', None)

    # Merge onto the existing default arguments so args set outside dectl (--TempDir,
    # --additional-python-modules, ...) survive the deploy instead of being wiped.
    default_args = dict(existing.get('DefaultArguments', {}))
    default_args['--JOB_NAME'] = glue_job.name
    if len(glue_job.scripts) > 1:
        default_args['--extra-py-files'] = ','.join(script_uri(glue_job, s) for s in glue_job.scripts[1:])
    for key, value in glue_job.arguments.items():
        arg_key = key if key.startswith('--') else f'--{key}'
        default_args[arg_key] = value
    job_update['DefaultArguments'] = default_args

    return JobUpdate(job_update, frozenset(derived), existing)


def render_value(value) -> str:
    return '(unset)' if value is None else str(value)


def diff_mappings(existing: dict, updated: dict) -> dict:
    keys = sorted(set(existing) | set(updated))
    return {key: (existing.get(key), updated.get(key)) for key in keys if existing.get(key) != updated.get(key)}


def job_definition_changes(existing: dict, update: JobUpdate) -> list[tuple[str, str, str]]:
    """Field-level diff of what UpdateJob would change, for review before it is applied.

    Any dict value is expanded one level, whichever it is: whole-dict before/after blobs are
    unreadable, and the interesting change is almost always a single key.

    Two things are absent from the update without being changes, and they are absent for the
    same reason: UpdateJob rejects them. `READ_ONLY_KEYS` covers the ones that are always
    rejected, and `update.derived` covers the ones rejected only in the shape at hand —
    `JobUpdate` carries why. A key reported from either set is a row nothing can ever clear."""
    job_update = update.definition
    changes = []
    for key, new_value in job_update.items():
        old_value = existing.get(key)
        if old_value == new_value:
            continue
        if isinstance(new_value, dict) and (old_value is None or isinstance(old_value, dict)):
            for sub_key, (old_sub, new_sub) in diff_mappings(old_value or {}, new_value).items():
                changes.append((f'{key}.{sub_key}', render_value(old_sub), render_value(new_sub)))
        else:
            changes.append((key, render_value(old_value), render_value(new_value)))

    # Keys dectl drops (a detached connection, a MaxCapacity the config replaced) are absent
    # from job_update, so the loop above cannot see them — removals matter as much as changes.
    for key, old_value in existing.items():
        if key not in job_update and key not in READ_ONLY_KEYS and key not in update.derived:
            changes.append((key, render_value(old_value), '(removed)'))

    return sorted(changes)


def render_job_changes(job_name: str, changes: list[tuple[str, str, str]]) -> None:
    table = Table(title=f'{job_name} job definition changes')
    # Folded rather than cut, because the prompt after this table asks about every value in it.
    table.add_column('field', overflow='fold')
    table.add_column('current', style='red', overflow='fold')
    table.add_column('after deploy', style='green', overflow='fold')
    for field, old_value, new_value in changes:
        table.add_row(literal_markup(field), literal_markup(old_value), literal_markup(new_value))
    console.print(table)


def diff_glue_job_update(session: 'boto3.Session', glue_job: GlueJobConfig) -> JobUpdate | None:
    """Build the definition update and print what it changes, or None when nothing dectl manages differs.

    Reads the live job and writes nothing. Callers run `resolve_scripts` first, so a rehearsal
    refuses every config a deploy refuses."""
    glue = session.client('glue')
    existing = glue.get_job(JobName=glue_job.name)['Job']
    update = build_job_update(existing, glue_job)

    changes = job_definition_changes(existing, update)
    if not changes:
        info(f'{glue_job.name}: job definition unchanged')
        return None

    render_job_changes(glue_job.name, changes)
    return update


def confirm_glue_job_update(session: 'boto3.Session', glue_job: GlueJobConfig, assume_yes: bool = False) -> JobUpdate | None:
    """Everything about a definition update that can refuse: build it, show it, confirm it.

    Terraform owns these jobs once a pipeline is established, so an UpdateJob that silently
    rewrites Role/Connections/DefaultArguments is how dectl's config drifts from the real
    definition. When nothing dectl manages differs, None comes back and the caller skips the
    call entirely — the steady state is then a pure code push with no drift surface at all.

    Everything that can refuse lives here rather than beside the apply, so a caller gets the
    refusals out of the way before it writes anything. `build_job_update` exits on a sizing
    model Glue would reject, and the confirmation can be declined; either landing after a
    script upload leaves ScriptLocation pointing at code the user was then told not to deploy."""
    job_update = diff_glue_job_update(session, glue_job)
    if job_update is not None and not assume_yes:
        confirm_or_exit('apply these job definition changes?')
    return job_update


def apply_glue_job_update(session: 'boto3.Session', glue_job: GlueJobConfig, update: JobUpdate) -> None:
    """Send the update, unless the job changed in Glue since the read it was built from.

    UpdateJob replaces the whole definition and takes no revision, so an update built from a read
    taken before the prompt would silently revert whatever another writer, such as Terraform, set
    while the diff was being read. Reading again here narrows that to one round trip, which is as
    far as Glue lets a caller narrow it. `READ_ONLY_KEYS` are left out of the comparison, because a
    write that changed nothing else moves `LastModifiedOn` and leaves the update still correct."""
    glue = session.client('glue')
    current = editable_definition(glue.get_job(JobName=glue_job.name)['Job'])
    confirmed = editable_definition(update.before)
    if current != confirmed:
        changed = sorted(key for key in current.keys() | confirmed.keys() if current.get(key) != confirmed.get(key))
        error(
            f'{glue_job.name} changed in Glue after dectl read it ({", ".join(changed)}), and the definition '
            'shown would revert that, so it was not sent. Run deploy again to see the diff against the job as it is now.'
        )
        raise typer.Exit(1)
    glue.update_job(JobName=glue_job.name, JobUpdate=update.definition)
    success(f'updated job {glue_job.name}')


def scripts_the_job_reads(definition: dict) -> frozenset[str]:
    """The S3 URIs a job definition runs: its `ScriptLocation` and each of its `--extra-py-files`."""
    extra = definition.get('DefaultArguments', {}).get('--extra-py-files', '')
    return frozenset([definition.get('Command', {}).get('ScriptLocation', ''), *extra.split(',')]) - {''}


def upload_scripts_and_update_job(
    session: 'boto3.Session', glue_job: GlueJobConfig, sources: list[ResolvedScript], update: JobUpdate | None
) -> None:
    """Upload each resolved script under the key its config string spells, and send `update` if there is one.

    No object the live job reads is overwritten until UpdateJob has accepted the update, so a
    refused update leaves the job on the scripts it ran before rather than pairing them with the
    old definition. A script at a key the live job does not read goes up first, because nothing
    runs it yet and the update may name it. The keys stay the ones the config spells rather than
    one per deploy, because Terraform's `script_location` names them too. So a run starting after
    UpdateJob and before the last overwrite can still pair the new definition with an old script.

    Every path is checked before the first byte goes anywhere: a partial upload leaves the job's
    scripts split across two revisions, and the run that follows mixes them. The caller normally
    checked them too, and repeating it here is what keeps that promise a property of this
    function rather than of whoever calls it.

    The set uploaded has to be the set the definition names, and taking `sources` from the
    caller makes that breakable: a set omitting `scripts[0]` whose every path exists uploads
    cleanly while `build_job_update` emits a `ScriptLocation` nothing wrote, which is what
    `script_uri` exists to prevent.

    `glue_job` arrives rendered and nothing here renders it again. Both sides of the comparison
    are then one substitution deep — `ResolvedScript.name` and the job's own `scripts` — and
    the destination is the one `build_job_update` names. Rendering here as well was live: an
    environment whose own name carries the token wrote the object under a twice-substituted
    bucket while `ScriptLocation` named the once-substituted one, and a script name carrying
    the token failed the comparison below against itself."""
    named = {source.name for source in sources}
    defined = set(glue_job.scripts)
    if named != defined:
        error(f'{glue_job.name}: asked to upload {sorted(named)}, but the job definition names {sorted(defined)}')
        raise typer.Exit(1)

    missing = [source.path for source in sources if not source.path.is_file()]
    if missing:
        # Not the shared diagnosis, and deliberately worded so it does not read as one: the
        # caller already reported every unusable path by its config key, so reaching here means
        # a file that was present when the deploy started is not present now.
        for path in missing:
            error(f'script disappeared after the deploy checked it: {path}')
        raise typer.Exit(1)

    # Imported here rather than at the top, as every door's client is: the session is open, so
    # boto3 is loaded already. upload_file wraps S3's refusal in this, which is no ClientError, so
    # the root group would end it in a traceback.
    # 372ms → 272ms on `dectl --help`, 2026-12-03
    from boto3.exceptions import S3UploadFailedError

    s3 = session.client('s3')

    def upload(batch: list[ResolvedScript], state_if_refused: str) -> None:
        for source in batch:
            # The key through `join_key` and the report through `script_uri`, so this call and
            # `ScriptLocation` agree by construction. Joining the prefix here by hand would make
            # them two renderings of one key, and the object then lands where the job definition
            # does not name.
            try:
                s3.upload_file(
                    Filename=str(source.path),
                    Bucket=glue_job.script_bucket,
                    Key=join_key(glue_job.script_prefix, source.name),
                )
            except S3UploadFailedError as exc:
                error(str(exc))
                error(state_if_refused)
                raise typer.Exit(1) from exc
            success(f'uploaded {source.path} -> {script_uri(glue_job, source.name)}')

    if update is None:
        upload(sources, f'Any script uploaded above is already what {glue_job.name} runs.')
        return
    read_now = scripts_the_job_reads(update.before)
    upload(
        [source for source in sources if script_uri(glue_job, source.name) not in read_now],
        f'Nothing {glue_job.name} runs was changed, and its definition was not updated.',
    )
    apply_glue_job_update(session, glue_job, update)
    upload(
        [source for source in sources if script_uri(glue_job, source.name) in read_now],
        f'The job definition was already updated, so {glue_job.name} runs it with the scripts it ran before until a deploy uploads them.',
    )


# How far before a run's recorded start to begin scanning for its log events. Glue's StartedOn
# comes from the control plane while the events are stamped by the worker, so they are close but
# not ordered; a few minutes of slack costs nothing against a window this narrow.
LOG_START_SLACK_MS = 5 * 60 * 1000

# The log groups each job type's runs write to, by the job's Command.Name.
RUN_LOG_GROUPS = {
    'pythonshell': PYTHON_SHELL_LOG_GROUPS,
    SPARK_COMMAND: SPARK_LOG_GROUPS,
    'gluestreaming': SPARK_LOG_GROUPS,
}


def run_log_groups(glue_client, job_name: str) -> GlueLogGroups:
    """The log groups the live job's type writes its runs to, read from the job's definition."""
    command_name = glue_client.get_job(JobName=job_name)['Job'].get('Command', {}).get('Name', '')
    groups = RUN_LOG_GROUPS.get(command_name)
    if groups is None:
        error(
            f'{job_name} is a {command_name or "typeless"} job in Glue, and dectl reads the logs of {", ".join(RUN_LOG_GROUPS)} jobs only'
        )
        raise typer.Exit(1)
    return groups


class GlueRunWatcher:
    """Polls one run's state so a tail knows when to stop, and remembers the state it stopped on.

    The tailer cannot ask Glue anything itself — it only holds a logs client — so it takes this
    as a predicate. Keeping the last observed state here is what lets the caller exit non-zero on
    a failed run without a second get_job_run after the fact."""

    def __init__(self, glue_client, job_name: str, run_id: str) -> None:
        self.glue_client = glue_client
        self.job_name = job_name
        self.run_id = run_id
        self.state = ''

    def finished(self) -> bool:
        self.state = self.glue_client.get_job_run(JobName=self.job_name, RunId=self.run_id)['JobRun']['JobRunState']
        return self.state in TERMINAL_RUN_STATES


def run_log_start(glue_client, job_name: str, run_id: str) -> int:
    """Epoch-ms lower bound for a run's log events, from the run's own StartedOn.

    Without this the tailer scans a group shared by every Glue job in the account from the start
    of its retention, which is minutes of paging before anything prints. A run that has not
    started yet has no StartedOn, so fall back to now — it has certainly written nothing earlier."""
    run = glue_client.get_job_run(JobName=job_name, RunId=run_id)['JobRun']
    started = run.get('StartedOn')
    epoch_ms = int(started.timestamp() * 1000) if started is not None else int(time.time() * 1000)
    return epoch_ms - LOG_START_SLACK_MS


def follow_glue_run(session: 'boto3.Session', glue_job: GlueJobConfig, run_id: str) -> None:
    """Tail a run to completion and exit non-zero if it did not succeed.

    Tailing starts immediately rather than waiting for the run to reach RUNNING: the log groups
    are polled by run-id prefix, so an unstarted run simply returns nothing until it has written
    something, and the first line lands the moment it exists instead of one status poll later."""
    glue = session.client('glue')
    watcher = GlueRunWatcher(glue, glue_job.name, run_id)
    groups = run_log_groups(glue, glue_job.name)
    started_at = run_log_start(glue, glue_job.name, run_id)
    tail_glue_run(session.client('logs'), run_id, started_at, groups, follow=True, run_finished=watcher.finished)

    if watcher.state in FAILED_RUN_STATES:
        error(f'run {run_id} finished {watcher.state}')
        raise typer.Exit(1)
    success(f'run {run_id} {watcher.state}')


def start_glue_run(session: 'boto3.Session', glue_job: GlueJobConfig, follow: bool) -> None:
    """Start a Glue job run. With follow, tail its logs until the run reaches a terminal state;
    otherwise just print the run id and return (the default — streaming is an explicit opt-in)."""
    glue = session.client('glue')
    resp = glue.start_job_run(JobName=glue_job.name)
    run_id = resp['JobRunId']
    info(f'started job run: {run_id}')

    if follow:
        follow_glue_run(session, glue_job, run_id)


def render_runs_table(alias: str, job_runs: list[dict]) -> None:
    """Runs newest first, each with its whole id, because `logs` takes nothing shorter.

    A Glue run id is 67 characters, so beside its state and times it fits only a wide terminal.
    Anywhere narrower it goes on a line of its own under the row, never cut or split by a column,
    so it still copies as one word."""
    rows = [
        (run.get('Id', ''), run.get('JobRunState', ''), format_time(run.get('StartedOn')), format_time(run.get('CompletedOn')))
        for run in job_runs
    ]
    table = Table(title=f'{alias} runs')
    for heading in ('run id', 'status', 'started', 'ended'):
        table.add_column(heading, no_wrap=True)
    for run_id, state, started, ended in rows:
        table.add_row(run_id, Text(state, style=RUN_STATE_COLORS.get(state, 'white')), started, ended)
    if fits_terminal(table):
        console.print(table)
        return

    state_width = max(len('status'), *(len(state) for _, state, _, _ in rows))
    time_width = max(len('started'), *(len(started) for _, _, started, _ in rows))
    console.print(Text(f'{alias} runs', style='italic'))
    console.print(Text(f'{"status":{state_width}}  {"started":{time_width}}  ended', style='bold'))
    for run_id, state, started, ended in rows:
        styled_state = Text(state.ljust(state_width), style=RUN_STATE_COLORS.get(state, 'white'))
        console.print(Text.assemble(styled_state, f'  {started:{time_width}}  {ended}'))
        console.print(Text(f'  {run_id}'), soft_wrap=True)


def make_glue_job_app(
    pipeline_name: str, alias: str, job_config: GlueJobConfig, pipeline: PipelineConfig, config: DectlConfig
) -> typer.Typer:
    """Build the per-job sub-app: `dectl PIPELINE glue <alias> <verb>`.

    Verbs close over this job's config and resolve {env} at call time (never at import), so the
    active --env is respected. The sub-app help doubles as an info panel for the job.

    The panel is a third renderer of the destination the other two agree on, so it goes through
    `join_uri` like they do. It shows the config as written, `{env}` and all, and names the
    command that resolves it — the panel is built before `--env` is parsed, so a resolved name
    here would be the default environment's under any other."""
    destinations = configured_uris(job_config) or 'no scripts configured'
    job_app = typer.Typer(
        no_args_is_help=True,
        help=(
            f'Glue job **{alias}** → {job_config.name}\n\n'
            f'Scripts upload to: {destinations}\n\n'
            f'As configured. Run "dectl {pipeline_name} list" for the active environment.'
        ),
    )

    def resolved() -> GlueJobConfig:
        return render_env_model(job_config)

    @job_app.command(epilog=f'Example:\n\ndectl {pipeline_name} glue {alias} plan  # what deploy would change in the job, before it asks')
    def plan() -> None:
        """Show what deploy would change in the job definition, uploading and writing nothing.

        It refuses every config deploy refuses, so a clean plan is a deploy that will run."""

        job = resolved()
        resolve_scripts(pipeline_name, pipeline, alias)
        diff_glue_job_update(make_session(config), job)

    @job_app.command(
        epilog=(
            'Examples:\n\n'
            f'dectl {pipeline_name} glue {alias} deploy  # upload scripts, confirm any definition changes\n\n'
            f'dectl {pipeline_name} glue {alias} deploy --yes  # no prompt, for the pre-Terraform loop'
        ),
    )
    def deploy(
        yes: Annotated[bool, typer.Option('--yes', '-y', help='Apply job definition changes without confirming.')] = False,
    ) -> None:
        """Upload the job's scripts to S3 and point the Glue job at them (does not run it).

        Changes to the job definition itself — every field the config names — are shown
        and confirmed before they are applied, since Terraform owns those once a pipeline is
        established. When nothing differs, the definition is left untouched. `plan` shows the
        same changes and writes nothing."""

        job = resolved()
        # Resolve and check before anything reaches AWS, so plan refuses what deploy refuses.
        sources = resolve_scripts(pipeline_name, pipeline, alias)
        session = make_session(config)
        update = confirm_glue_job_update(session, job, assume_yes=yes)
        upload_scripts_and_update_job(session, job, sources, update)

    @job_app.command(epilog=f'Example:\n\ndectl {pipeline_name} glue {alias} run --follow  # start a run and tail it until it ends')
    def run(
        follow: Annotated[bool, typer.Option('--follow', '-f', help="Tail the run's logs until it finishes.")] = False,
    ) -> None:
        """Start the Glue job. Prints the run id; add --follow to stream its output and error logs."""

        start_glue_run(make_session(config), resolved(), follow=follow)

    @job_app.command(
        epilog=(
            'Examples:\n\n'
            f'dectl {pipeline_name} glue {alias} logs  # show the most recent run\n\n'
            f'dectl {pipeline_name} glue {alias} logs jr_abc123 --follow  # tail a specific run'
        ),
    )
    def logs(
        run_id: Annotated[str | None, typer.Argument(help='Run ID to show. Defaults to the most recent run.')] = None,
        follow: Annotated[bool, typer.Option('--follow', '-f', help='Keep tailing while the run is still going.')] = False,
    ) -> None:
        """Show CloudWatch output and error logs for a Glue job run (defaults to the latest run)."""

        job = resolved()
        session = make_session(config)

        if not run_id:
            glue = session.client('glue')
            resp = glue.get_job_runs(JobName=job.name, MaxResults=1)
            recent = resp.get('JobRuns', [])
            if not recent:
                error('no recent job runs found')
                raise typer.Exit(1)
            run_id = recent[0]['Id']
            info(f'using most recent run: {run_id}')

        if follow:
            follow_glue_run(session, job, run_id)
        else:
            glue = session.client('glue')
            groups = run_log_groups(glue, job.name)
            started_at = run_log_start(glue, job.name, run_id)
            tail_glue_run(session.client('logs'), run_id, started_at, groups, follow=False)

    @job_app.command(
        epilog=f'Example:\n\ndectl {pipeline_name} glue {alias} runs --limit 5  # the last five runs, to find one to read with logs'
    )
    def runs(
        limit: Annotated[int, typer.Option('--limit', '-n', min=0, help='Number of runs to show.')] = 10,
        as_json: Annotated[bool, typer.Option('--json', help='Emit machine-readable JSON to stdout.')] = False,
    ) -> None:
        """List recent runs of this Glue job with their state and timing."""

        job = resolved()
        glue = make_session(config).client('glue')
        # Glue rejects MaxResults=0, so a zero row count is answered here rather than sent.
        job_runs = [] if limit == 0 else glue.get_job_runs(JobName=job.name, MaxResults=limit).get('JobRuns', [])

        if as_json:
            emit_document(
                'glue-runs',
                {
                    'runs': [
                        {
                            'id': r.get('Id'),
                            'status': r.get('JobRunState'),
                            **run_fields(r.get('JobRunState'), finished=TERMINAL_RUN_STATES, failed=FAILED_RUN_STATES),
                            'started': r.get('StartedOn'),
                            'ended': r.get('CompletedOn'),
                        }
                        for r in job_runs
                    ]
                },
            )
            return

        if not job_runs:
            info('no runs found')
            return
        render_runs_table(alias, job_runs)

    return job_app


def make_glue_app(pipeline_name: str, pipeline: PipelineConfig, config: DectlConfig) -> typer.Typer:
    glue_jobs = pipeline.glue_jobs
    alias_list = ', '.join(glue_jobs.keys()) or '(none configured)'

    glue_app = typer.Typer(
        no_args_is_help=True,
        help=f'Glue jobs in **{pipeline_name}** — pick a job, then a verb.\n\nJobs: {alias_list}',
    )
    for alias, job_config in glue_jobs.items():
        glue_app.add_typer(
            make_glue_job_app(pipeline_name, alias, job_config, pipeline, config),
            name=alias,
            rich_help_panel='Jobs',
        )
    return glue_app
