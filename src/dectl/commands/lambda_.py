import json
import tempfile
import zipfile
from pathlib import Path
from typing import Annotated

import typer
from botocore.exceptions import ClientError
from botocore.exceptions import ConnectTimeoutError
from botocore.exceptions import EndpointConnectionError
from botocore.exceptions import ReadTimeoutError

from dectl.commands.payloads import make_payloads_app
from dectl.config import DectlConfig
from dectl.config import LambdaConfig
from dectl.config import PipelineConfig
from dectl.config import pipeline_value_faults
from dectl.config import resolve_from_root
from dectl.durable import EXECUTION_STATUSES
from dectl.durable import SUFFIX_SEARCH_LIMIT
from dectl.durable import epoch_millis
from dectl.durable import execution_to_dict
from dectl.durable import fetch_history
from dectl.durable import invoke_qualifier
from dectl.durable import list_executions
from dectl.durable import listing_qualifier
from dectl.durable import render_execution_header
from dectl.durable import render_executions_table
from dectl.durable import resolve_execution
from dectl.durable import tail_durable_history
from dectl.env import render_env_model
from dectl.env import substitute_env
from dectl.invoke import invoke_read_timeout
from dectl.invoke import issue_invoke
from dectl.invoke import make_invoke_client
from dectl.invoke import timed_out_message
from dectl.invoke import unreachable_message
from dectl.logs import DURABLE_OPERATION_ID_KEYS
from dectl.logs import tail_lambda_logs
from dectl.output import console
from dectl.output import emit_document
from dectl.output import emit_json
from dectl.output import error
from dectl.output import info
from dectl.output import success
from dectl.payloads import payloads_dir
from dectl.payloads import read_payload
from dectl.session import make_session
from dectl.values import FAULT_REPORTING
from dectl.values import SHOW_RESOLVED
from dectl.values import PathKind
from dectl.values import deployable_files
from dectl.values import path_fault
from dectl.values import refuse_unusable_values

# Widen the CloudWatch window around an execution's recorded start and end. The records are
# written by the function while the timestamps come from the control plane, so the two are close
# but not ordered; a minute either side costs nothing and never clips the first or last line.
LOG_WINDOW_BUFFER_MS = 60_000


def function_arn(config: DectlConfig, name: str) -> str:
    return f'arn:aws:lambda:{config.defaults.region}:{config.defaults.account_id}:function:{name}'


def zip_lambda(source: Path) -> Path:
    """Zip a source directory's files at the archive root, refusing to build an empty one.

    An archive with no entries is 22 bytes and perfectly valid, and `update_function_code`
    accepts it, so the function's code is replaced with nothing. A directory that exists and
    holds nothing reaches this on ordinary routes — an uninitialized submodule, or a source_dir
    naming a build directory before the build ran — so the count is what is checked, not the
    directory. `PathKind.NON_EMPTY_DIRECTORY` is that same question asked of the config, which
    is what stops `config validate` passing a directory this refuses.

    The check repeats what the caller already ran through `pipeline_value_faults`, and repeating
    it is what keeps the refusal a property of this function rather than of whoever calls it.
    The caller's message names the config key; this one names only the path, because at this
    altitude the config key is not known."""
    fault = path_fault(source, PathKind.NON_EMPTY_DIRECTORY)
    if fault:
        error(f'lambda source_dir {FAULT_REPORTING[fault].wording}: {source}')
        error(SHOW_RESOLVED)
        raise typer.Exit(1)

    files = deployable_files(source)
    zip_path = Path(tempfile.mkdtemp()) / 'lambda.zip'
    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
        for file in files:
            zf.write(file, file.relative_to(source))
    return zip_path


def report_invocation(response: dict, as_json: bool) -> None:
    """Print an invoke response, exiting non-zero when the function itself failed.

    A handled or unhandled exception in the function still returns HTTP 200 with the error in the
    payload; FunctionError is the only signal it failed. Surfacing it as a non-zero exit is what
    lets a script (or an LLM) tell a failed invocation from a successful one."""
    raw = response['Payload'].read()
    if not raw:
        return
    result = json.loads(raw)

    if response.get('FunctionError'):
        if as_json:
            emit_json(result)
        else:
            error(f'function returned an error ({response["FunctionError"]}):')
            console.print_json(json.dumps(result, indent=2))
        raise typer.Exit(1)

    if as_json:
        emit_json(result)
    else:
        console.print_json(json.dumps(result, indent=2))


def publish_uploaded_code(client, fn: LambdaConfig, code_sha256: str) -> str:
    """Publish a version holding the code this deploy uploaded, or exit saying another deploy replaced it.

    Unguarded, `PublishVersion` publishes whatever `$LATEST` holds, and the live alias then moves
    every trigger behind it to code nobody chose. `CodeSha256` is the guard rather than
    `RevisionId`, because the revision `UpdateFunctionCode` returns changes again when the update
    settles, so Lambda refuses it after the waiter with no other writer at all. A hash that no
    longer matches is an `InvalidParameterValueException` whose message names both hashes."""
    try:
        return client.publish_version(FunctionName=fn.name, CodeSha256=code_sha256)['Version']
    except ClientError as exc:
        refusal = exc.response.get('Error', {})
        if refusal.get('Code') != 'InvalidParameterValueException' or 'CodeSHA256' not in refusal.get('Message', ''):
            raise
    unmoved = f', and alias {fn.live_alias} was not moved' if fn.live_alias else ''
    error(
        f'{fn.name}: another deploy replaced the code this one uploaded before it could be published, '
        f"so no version was published{unmoved}. $LATEST now holds the other deploy's code."
    )
    raise typer.Exit(1)


def make_lambda_function_app(
    pipeline_name: str, alias: str, fn_config: LambdaConfig, pipeline: PipelineConfig, config: DectlConfig
) -> typer.Typer:
    """Build the per-function sub-app: `dectl PIPELINE lambda <alias> <verb>`.

    Verbs close over this function's config and resolve {env} at call time. A function flagged
    `durable` gets a different set of them — see add_durable_verbs — because its unit of work is
    the execution rather than the invocation."""
    kind = 'Durable function' if fn_config.durable else 'Lambda function'
    fn_app = typer.Typer(
        no_args_is_help=True,
        help=f'{kind} **{alias}** → {fn_config.name}',
    )

    def resolved() -> LambdaConfig:
        return render_env_model(fn_config)

    @fn_app.command(
        epilog=(
            'Examples:\n\n'
            f'dectl {pipeline_name} lambda {alias} deploy  # update $LATEST only (test with run)\n\n'
            f'dectl {pipeline_name} lambda {alias} deploy --publish  # publish a version and move the live alias'
        ),
    )
    def deploy(
        publish: Annotated[
            bool,
            typer.Option(
                '--publish',
                '-p',
                help='Publish an immutable version and move the configured live alias so alias/trigger invocations run it',
            ),
        ] = False,
    ) -> None:
        """Zip and deploy a Lambda function.

        Without --publish, only $LATEST is updated -- test it directly with
        `run`, which targets $LATEST. With --publish, a new immutable version is
        published and the function's configured live alias is repointed to it, so
        alias-following invocations (S3 triggers, durable functions) pick up the
        new code. Editing $LATEST alone never changes a published version, which
        is why an alias-triggered function keeps running old code.
        """

        # Before the refusal, because it is what raises the env-effect warning. A `--env` that
        # changed no AWS name is exactly what a reader needs to know about a deploy, and a
        # refusal that exits first means the one door acting on the wrong environment says
        # nothing about it. The glue door orders it the same way.
        fn = resolved()

        # Named the way `config validate` names it — which pipeline, which alias, which config
        # key — rather than as a bare path. `zip_lambda` refuses the same directory a moment
        # later and can only say the path, because the config key does not reach it.
        #
        # Ahead of the session, because building one reads the AWS profile and a missing profile
        # is reported by botocore as a traceback. The machine most likely to be missing the
        # checkout is the one most likely to be missing the profile, and the config fault is the
        # one this door can explain.
        refuse_unusable_values(
            pipeline_value_faults(pipeline_name, pipeline, on_disk=True, resource=LambdaConfig.RESOURCE, alias=alias),
            exit_code=1,
        )

        # Substituted once, here. `resolve_from_root` takes a value the caller has already
        # rendered, so the deploy resolves exactly the directory the walk checked.
        source = resolve_from_root(pipeline, substitute_env(fn_config.source_dir))

        session = make_session(config)
        client = session.client('lambda')
        zip_path = zip_lambda(source)
        info(f'zipped {source}')

        info(f'updating code for {fn.name}')
        with zip_path.open('rb') as f:
            uploaded = client.update_function_code(FunctionName=fn.name, ZipFile=f.read())['CodeSha256']
        zip_path.unlink()

        if not publish:
            success(f'deployed {fn.name} ($LATEST)')
            return

        info('waiting for code update to settle')
        client.get_waiter('function_updated_v2').wait(FunctionName=fn.name)

        version = publish_uploaded_code(client, fn, uploaded)
        info(f'published version {version}')

        if not fn.live_alias:
            success(f'deployed {fn.name} version {version} (no live_alias configured to move)')
            return

        client.update_alias(FunctionName=fn.name, Name=fn.live_alias, FunctionVersion=version)
        success(f'deployed {fn.name}: alias {fn.live_alias} -> version {version}')

    if fn_config.durable:
        add_durable_verbs(fn_app, pipeline_name, alias, config, resolved)
    else:
        add_standard_verbs(fn_app, pipeline_name, alias, config, resolved)
    fn_app.add_typer(make_payloads_app(pipeline_name, LambdaConfig.RESOURCE, alias), name='payloads')

    return fn_app


def add_standard_verbs(fn_app: typer.Typer, pipeline_name: str, alias: str, config: DectlConfig, resolved) -> None:
    """run and logs for an ordinary function, where one invocation is the whole unit of work."""

    @fn_app.command(
        epilog=(
            'Examples:\n\n'
            f'dectl {pipeline_name} lambda {alias} run  # invoke $LATEST with {{}} as the event\n\n'
            f'dectl {pipeline_name} lambda {alias} run --payload-name nightly-backfill  # invoke it with a saved payload\n\n'
            f'dectl {pipeline_name} lambda {alias} run --payload-file event.json  # invoke it with an event from a file\n\n'
            f'echo \'{{"key": "value"}}\' | dectl {pipeline_name} lambda {alias} run --payload-file -  # pipe the event in'
        ),
    )
    def run(
        payload_file: Annotated[
            str | None,
            typer.Option('--payload-file', help='JSON event: a file path, or - for stdin. Defaults to {}.'),
        ] = None,
        payload_name: Annotated[
            str | None,
            typer.Option('--payload-name', help='A named payload, as "payloads list" lists them. Not with --payload-file.'),
        ] = None,
        as_json: Annotated[bool, typer.Option('--json', help='Emit the response as machine-readable JSON to stdout.')] = False,
    ) -> None:
        """Invoke a Lambda function synchronously ($LATEST) and print the JSON response.

        This calls the unqualified function, so it runs the latest deployed code
        even if you have not published a version yet — ideal for the fast dev loop.
        The wait is the function's own Timeout plus a margin, and a call that does
        not answer within it is reported rather than retried.
        """

        fn = resolved()
        payload = read_payload(payload_file, payload_name, payloads_dir(pipeline_name, LambdaConfig.RESOURCE, alias))
        session = make_session(config)
        read_timeout = invoke_read_timeout(session.client('lambda'), fn)
        invoke_client = make_invoke_client(session, read_timeout)

        try:
            response = issue_invoke(invoke_client, FunctionName=fn.name, Payload=payload.encode())
        except ReadTimeoutError:
            error(timed_out_message(fn.name, read_timeout, run_async=False))
            error(f'see "dectl {pipeline_name} lambda {alias} logs"')
            raise typer.Exit(1) from None
        except (ConnectTimeoutError, EndpointConnectionError) as exc:
            error(unreachable_message(fn.name, exc))
            raise typer.Exit(1) from None

        report_invocation(response, as_json)

    @fn_app.command(epilog=f'Example:\n\ndectl {pipeline_name} lambda {alias} logs --follow  # tail the function while you invoke it')
    def logs(
        follow: Annotated[bool, typer.Option('--follow', '-f', help='Keep tailing new log events (Ctrl-C to stop).')] = False,
    ) -> None:
        """Show CloudWatch logs for a Lambda function's recent activity (add --follow to tail)."""

        fn = resolved()
        logs_client = make_session(config).client('logs')
        tail_lambda_logs(logs_client, fn.name, hide_keys=frozenset(), fold_scope_fields=False, follow=follow)


def add_durable_verbs(fn_app: typer.Typer, pipeline_name: str, alias: str, config: DectlConfig, resolved) -> None:
    """run, executions, history and logs for a durable function.

    These replace the ordinary run/logs rather than sitting beside them, because for a durable
    function neither of those questions has an invocation-shaped answer: one execution spans many
    invocations, so `executions` is what tells you whether the work succeeded, and `logs` is only
    legible once scoped to a single execution."""

    @fn_app.command(
        epilog=(
            'Examples:\n\n'
            f'dectl {pipeline_name} lambda {alias} run --payload-file event.json  # run one execution and wait for its result\n\n'
            f'dectl {pipeline_name} lambda {alias} run --async --name order-123  # start and return\n\n'
            f'dectl {pipeline_name} lambda {alias} run --async --follow  # start and watch the steps'
        ),
    )
    def run(
        payload_file: Annotated[
            str | None,
            typer.Option('--payload-file', help='JSON event: a file path, or - for stdin. Defaults to {}.'),
        ] = None,
        payload_name: Annotated[
            str | None,
            typer.Option('--payload-name', help='A named payload, as "payloads list" lists them. Not with --payload-file.'),
        ] = None,
        run_async: Annotated[
            bool,
            typer.Option('--async', help='Queue the event and return immediately, lifting the 15-minute synchronous cap.'),
        ] = False,
        name: Annotated[
            str | None,
            typer.Option('--name', help='Execution name. Re-running with the same name resumes rather than starting again.'),
        ] = None,
        follow: Annotated[bool, typer.Option('--follow', '-f', help="Tail the execution's step history until it finishes.")] = False,
        as_json: Annotated[bool, typer.Option('--json', help='Emit the response as machine-readable JSON to stdout.')] = False,
    ) -> None:
        """Start a durable execution and print its ARN.

        The invocation is qualified with the live alias when one is configured, falling back to
        $LATEST: Lambda rejects an unqualified invoke of a durable function, because an execution
        is pinned to the version it starts on so that a replay hours or days later runs the same
        code. Synchronous invocation waits for the whole execution and is capped at 15 minutes —
        use --async for anything longer. A wait that expires is reported rather than retried.
        """

        fn = resolved()
        payload = read_payload(payload_file, payload_name, payloads_dir(pipeline_name, LambdaConfig.RESOURCE, alias))
        session = make_session(config)
        client = session.client('lambda')
        # After run_async, never before it: an Event invoke waits on Lambda taking the event, which
        # is over in milliseconds and has nothing to do with how long the execution runs.
        read_timeout = invoke_read_timeout(client, fn, run_async=run_async)
        invoke_client = make_invoke_client(session, read_timeout)

        kwargs: dict = {'FunctionName': fn.name, 'Qualifier': invoke_qualifier(fn), 'Payload': payload.encode()}
        if run_async:
            kwargs['InvocationType'] = 'Event'
        if name:
            kwargs['DurableExecutionName'] = name

        try:
            resp = issue_invoke(invoke_client, **kwargs)
        except ReadTimeoutError:
            error(timed_out_message(fn.name, read_timeout, run_async=run_async))
            error(f'see "dectl {pipeline_name} lambda {alias} executions"')
            raise typer.Exit(1) from None
        except (ConnectTimeoutError, EndpointConnectionError) as exc:
            error(unreachable_message(fn.name, exc))
            raise typer.Exit(1) from None

        execution_arn = resp.get('DurableExecutionArn')
        # Suppressed under --json so the response payload stays the only thing on stdout, the
        # same reason warnings go to stderr elsewhere. The ARN is in `executions --json`.
        if not as_json:
            if execution_arn:
                info(f'durable execution: {execution_arn}')
            else:
                info(f'queued on {fn.name}:{invoke_qualifier(fn)} — see "{pipeline_name} lambda {alias} executions"')

        report_invocation(resp, as_json)

        if follow and execution_arn:
            tail_durable_history(client, execution_arn, follow=True)

    @fn_app.command(
        epilog=(
            'Examples:\n\n'
            f'dectl {pipeline_name} lambda {alias} executions  # the recent executions of the live version\n\n'
            f'dectl {pipeline_name} lambda {alias} executions --status FAILED --limit 20  # the last 20 that failed\n\n'
            f'dectl {pipeline_name} lambda {alias} executions --all-versions  # across every deploy'
        ),
    )
    def executions(
        status: Annotated[
            str | None,
            typer.Option('--status', help=f'Only executions in this state: {", ".join(EXECUTION_STATUSES)}.'),
        ] = None,
        limit: Annotated[
            int,
            typer.Option(
                '--limit',
                '-n',
                min=0,
                max=SUFFIX_SEARCH_LIMIT,
                help=f'Number of executions to show, at most {SUFFIX_SEARCH_LIMIT} — the window a name tail resolves within.',
            ),
        ] = 10,
        qualifier: Annotated[
            str | None,
            typer.Option('--qualifier', help='Version, $LATEST, or an alias to resolve. Defaults to the configured live alias.'),
        ] = None,
        all_versions: Annotated[
            bool,
            typer.Option('--all-versions', help='List executions from every version, not just the live one.'),
        ] = False,
        as_json: Annotated[bool, typer.Option('--json', help='Emit machine-readable JSON to stdout.')] = False,
    ) -> None:
        """List this function's durable executions with their status and elapsed time.

        Executions are keyed by the function *version* they ran on — Lambda resolves an alias to a
        version when the execution starts, so an alias cannot be listed directly and is resolved
        here to whatever version it currently points at. That means `deploy --publish` moves the
        listing to the new version and leaves earlier runs under the old one; `--all-versions`
        lists every version at once to find them.
        """

        fn = resolved()
        client = make_session(config).client('lambda')

        # Lambda rejects MaxItems=0, so a zero row count is answered here rather than sent.
        found: list[dict]
        if limit == 0:
            found, scope = [], qualifier or invoke_qualifier(fn)
        elif all_versions:
            found, scope = list_executions(client, fn.name, None, limit=limit, status=status), 'every version'
        else:
            asked = qualifier or invoke_qualifier(fn)
            version = listing_qualifier(client, fn.name, asked)
            found = list_executions(client, fn.name, version, limit=limit, status=status)
            scope = asked if asked == version else f'{asked} → version {version}'

        if as_json:
            emit_document('lambda-executions', {'executions': [execution_to_dict(execution) for execution in found]})
            return
        if not found:
            info(f'no durable executions for {fn.name} ({scope})')
            if not all_versions:
                info('add --all-versions to look across earlier deploys')
            return
        render_executions_table(alias, scope, found)

    @fn_app.command(
        epilog=(
            'Examples:\n\n'
            f'dectl {pipeline_name} lambda {alias} history  # the most recent execution\n\n'
            f'dectl {pipeline_name} lambda {alias} history order-123 --follow  # watch one execution step by step'
        ),
    )
    def history(
        execution: Annotated[
            str | None,
            typer.Argument(help='Execution name, a unique tail of one, or an ARN. Defaults to the most recent.'),
        ] = None,
        follow: Annotated[bool, typer.Option('--follow', '-f', help='Keep polling while the execution runs.')] = False,
        no_data: Annotated[
            bool,
            typer.Option('--no-data', help='Omit step results and callback payloads, for a workflow with large ones.'),
        ] = False,
        as_json: Annotated[bool, typer.Option('--json', help='Emit machine-readable JSON to stdout.')] = False,
    ) -> None:
        """Show one execution's steps, waits, retries and failures in order.

        This is the checkpoint log Lambda replays from, so it is the record of what the workflow
        actually did — which step failed, what it returned, how long a wait suspended for. The
        `logs` verb is the complement: what the function's own logger printed while doing it.
        """

        fn = resolved()
        client = make_session(config).client('lambda')
        live_version = listing_qualifier(client, fn.name, invoke_qualifier(fn))
        found = resolve_execution(client, fn.name, live_version, execution)

        if as_json:
            emit_json(fetch_history(client, found['DurableExecutionArn'], include_data=not no_data))
            return

        render_execution_header(found)
        # A finished execution has nothing further to poll for, so --follow on one would spin
        # forever rather than terminate on the event it is already showing.
        still_running = found.get('EndTimestamp') is None
        tail_durable_history(client, found['DurableExecutionArn'], follow=follow and still_running, include_data=not no_data)

    @fn_app.command(
        epilog=(
            'Examples:\n\n'
            f'dectl {pipeline_name} lambda {alias} logs  # logger output for the most recent execution\n\n'
            f'dectl {pipeline_name} lambda {alias} logs order-123  # logger output for one execution\n\n'
            f'dectl {pipeline_name} lambda {alias} logs --all  # the whole log group, unscoped'
        ),
    )
    def logs(
        execution: Annotated[
            str | None,
            typer.Argument(help='Execution name, a unique tail of one, or an ARN. Defaults to the most recent.'),
        ] = None,
        follow: Annotated[bool, typer.Option('--follow', '-f', help='Keep tailing while the execution runs.')] = False,
        every: Annotated[
            bool,
            typer.Option('--all', help='Tail the raw log group instead, across every execution.'),
        ] = False,
        context: Annotated[
            bool,
            typer.Option('--context', help='Keep every field the record carried, including the ones folded away by default.'),
        ] = False,
    ) -> None:
        """Show the function's own logger output for one durable execution.

        The SDK logger stamps the execution ARN onto every record, which is what the console's
        "Logger output" tab filters on and what this filters on too — so a log group carrying
        dozens of interleaved executions reads back as just this one. Platform START/END/REPORT
        lines carry no ARN and are excluded with everything else; the checkpointed step
        transitions are in `history`, not here.

        Those same stamped fields are identical on every line of a scoped tail, so they are
        folded away: the operation shows as a tag beside the level, and the rest is behind
        --context. `--all` keeps the execution ARN, since across executions it varies.
        """

        fn = resolved()
        session = make_session(config)
        logs_client = session.client('logs')

        # tail_lambda_logs adds the execution ARN when its filter pattern says the tail is scoped
        # to one execution and fold_scope_fields says folding was wanted; --context turns both the
        # field set and the folding off, so nothing here computes a scoped variant.
        hide_keys = frozenset() if context else DURABLE_OPERATION_ID_KEYS

        if every:
            tail_lambda_logs(logs_client, fn.name, hide_keys=hide_keys, fold_scope_fields=False, follow=follow)
            return

        lambda_client = session.client('lambda')
        live_version = listing_qualifier(lambda_client, fn.name, invoke_qualifier(fn))
        found = resolve_execution(lambda_client, fn.name, live_version, execution)
        render_execution_header(found)

        started = epoch_millis(found.get('StartTimestamp'))
        ended = epoch_millis(found.get('EndTimestamp'))
        tail_lambda_logs(
            logs_client,
            fn.name,
            follow=follow and ended is None,
            filter_pattern=f'"{found["DurableExecutionArn"]}"',
            start_time=started - LOG_WINDOW_BUFFER_MS if started else None,
            end_time=ended + LOG_WINDOW_BUFFER_MS if ended else None,
            hide_keys=hide_keys,
            fold_scope_fields=not context,
        )


def make_lambda_app(pipeline_name: str, pipeline: PipelineConfig, config: DectlConfig) -> typer.Typer:
    lambdas = pipeline.lambdas
    alias_list = ', '.join(lambdas.keys()) or '(none configured)'

    lambda_app = typer.Typer(
        no_args_is_help=True,
        help=f'Lambda functions in **{pipeline_name}** — pick a function, then a verb.\n\nFunctions: {alias_list}',
    )
    for alias, fn_config in lambdas.items():
        lambda_app.add_typer(
            make_lambda_function_app(pipeline_name, alias, fn_config, pipeline, config),
            name=alias,
            rich_help_panel='Functions',
        )
    return lambda_app
