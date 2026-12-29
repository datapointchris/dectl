import os
import re
import time
from typing import TYPE_CHECKING
from typing import Annotated
from typing import Any

import typer

from dectl.config import DectlConfig
from dectl.config import JenkinsJobConfig
from dectl.config import PipelineConfig
from dectl.env import render_env_model
from dectl.output import emit_document
from dectl.output import error
from dectl.output import info
from dectl.output import stderr_console
from dectl.output import strip_control_sequences
from dectl.output import success
from dectl.run_outcome import run_fields

if TYPE_CHECKING:
    import httpx2

# Every result Jenkins gives a build, and UNKNOWN for a finished build that carries none.
FINISHED_RESULTS = frozenset({'SUCCESS', 'UNSTABLE', 'FAILURE', 'NOT_BUILT', 'ABORTED', 'UNKNOWN'})
FAILED_RESULTS = FINISHED_RESULTS - {'SUCCESS'}


def resolve_env(value: str) -> str:
    if value.startswith('${') and value.endswith('}'):
        var_name = value[2:-1]
        resolved = os.environ.get(var_name, '')
        if not resolved:
            error(f'environment variable {var_name} is not set')
            raise typer.Exit(1)
        return resolved
    return value


class JenkinsError(Exception):
    """A Jenkins request that failed in transport or answered a status its caller did not expect.

    The root group ends on its message, so no caller checks a status or catches a transport
    error itself, and the next verb gets both by passing the status it expects. `status` is the
    one Jenkins answered, or None where no answer came."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def jenkins_request(config: DectlConfig, method: str, path: str, expected_status: int, **kwargs) -> 'httpx2.Response':
    # The HTTP client is imported when a request is made, so no command that sends none loads it.
    # 322ms → 272ms on `dectl --help`, 2026-12-03
    import httpx2

    jenkins = config.jenkins
    if not jenkins:
        error('the config has no jenkins block: "dectl config example" shows one, and "dectl config edit" opens the file to add it')
        raise typer.Exit(1)

    url = f'{jenkins.url.rstrip("/")}/{path.lstrip("/")}'
    auth = (resolve_env(jenkins.user), resolve_env(jenkins.token))

    try:
        with httpx2.Client(auth=auth, timeout=30) as client:
            resp = client.request(method, url, **kwargs)
    except httpx2.HTTPError as exc:
        raise JenkinsError(f'Jenkins {method} {url} failed: {exc}') from exc

    if resp.status_code != expected_status:
        # Jenkins answers most errors with a whole HTML page, whose markup buries the status.
        body = '' if 'html' in resp.headers.get('Content-Type', '') else resp.text.strip()
        detail = f': {body}' if body else ''
        raise JenkinsError(f'Jenkins {method} {url} answered {resp.status_code}, expected {expected_status}{detail}', resp.status_code)
    return resp


def job_url_path(job: JenkinsJobConfig) -> str:
    """The job's URL path on the Jenkins server, from a `folder/job` path."""
    return '/job/' + job.job_path.replace('/', '/job/')


def build_url_path(job: JenkinsJobConfig, build: int | None) -> str:
    """One build's URL path: the numbered one, or with None the job's most recent."""
    return f'{job_url_path(job)}/{"lastBuild" if build is None else build}'


def build_request(config: DectlConfig, job: JenkinsJobConfig, build: int | None, resource: str) -> 'httpx2.Response':
    """GET one resource of a build, naming a build number the job does not have.

    Jenkins answers 404 alike for a missing build, a missing job, and a job this user may not
    read. So the job is read next. The build is called missing only when the job answers, and
    otherwise the job's own failed request is what the reader sees."""
    try:
        return jenkins_request(config, 'GET', f'{build_url_path(job, build)}/{resource}', 200)
    except JenkinsError as exc:
        if build is None or exc.status != 404:
            raise
    last_build = jenkins_request(config, 'GET', f'{job_url_path(job)}/api/json', 200).json().get('lastBuild')
    newest = f'its most recent is {last_build["number"]}' if last_build else 'it has not been built yet'
    raise JenkinsError(f'Jenkins job {job.job_path} has no build {build}: {newest}', 404)


def build_run_fields(build: dict) -> dict[str, Any]:
    """A build's `result`, and the `finished` and `outcome` it comes to, from Jenkins's own description of it.

    `building` is read before the result, because Jenkins can set a result while the build's
    last steps still run. It sends `"result": null` until then, so a key default would never fire."""
    building = build.get('building', False)
    result = build.get('result') or ('IN PROGRESS' if building else 'UNKNOWN')
    return {'result': result, **run_fields(None if building else result, finished=FINISHED_RESULTS, failed=FAILED_RESULTS)}


# Jenkins names the queue item in the 201's Location. Only its number is read, and the request
# goes to the configured URL, because a proxy can make the Location's host differ from it.
QUEUE_ITEM_LOCATION = re.compile(r'/queue/item/(\d+)/?$')
QUEUE_POLL_SECONDS = 2


def queue_item_number(response: 'httpx2.Response') -> int:
    location = response.headers.get('Location', '')
    match = QUEUE_ITEM_LOCATION.search(location)
    if match is None:
        raise JenkinsError(
            f'Jenkins queued the build without naming its queue item (Location: {location or "absent"}), '
            'so dectl cannot tell its build from any other'
        )
    return int(match.group(1))


def wait_for_build_number(config: DectlConfig, item: int) -> dict:
    """Poll one queue item until Jenkins starts its build, and return the build's `executable`.

    A build has no number while it is queued, and `lastBuild` is meanwhile the previous one, so
    the number is the only handle that names the build this POST queued. Each new reason Jenkins
    gives for the wait is printed once, compared without its digits so a countdown is one reason."""
    reported = None
    while True:
        queued = jenkins_request(config, 'GET', f'/queue/item/{item}/api/json', 200).json()
        if queued.get('executable'):
            return queued['executable']
        if queued.get('cancelled'):
            error(f'queue item {item} was cancelled in Jenkins before its build started')
            raise typer.Exit(1)
        why = queued.get('why') or ''
        reason = re.sub(r'[\d.]+', '', why)
        if why and reason != reported:
            reported = reason
            info(f'waiting for Jenkins to start it: {why}')
        time.sleep(QUEUE_POLL_SECONDS)


def make_jenkins_app(pipeline_name: str, pipeline: PipelineConfig, config: DectlConfig) -> typer.Typer:
    """Build `dectl PIPELINE jenkins`: one verb per configured action, then `status` and `logs`.

    What a build does is the job's business, so dectl names no action itself. The panel and each
    verb's help show the config as written, because they are built before `--env` is parsed."""
    job_config = pipeline.jenkins
    if job_config is None:
        raise ValueError(f'{pipeline_name} declares no jenkins job, so it has no jenkins command')
    if job_config.actions:
        verbs = 'Each action from the config queues a build posting its own parameters, and prints its number once it starts.'
    else:
        verbs = (
            'No actions are configured, so nothing here queues a build. Each key under this '
            "pipeline's jenkins.actions becomes a verb, posting its own parameters on top of the "
            'job\'s, as "dectl config example" shows.'
        )
    jenkins_app = typer.Typer(
        help=(
            f'Build the Jenkins job of **{pipeline_name}**: {job_config.job_path}\n\n'
            f'{verbs} "status" and "logs" read the build whose number they are given, or the most recent one.'
        ),
        no_args_is_help=True,
    )

    def resolved() -> JenkinsJobConfig:
        # Per call rather than once, because --env is not parsed until the command runs.
        return render_env_model(job_config)

    def queue_build(action: str, follow: bool) -> None:
        job = resolved()
        params = {**job.parameters, **job.actions[action]}
        response = jenkins_request(config, 'POST', f'{job_url_path(job)}/buildWithParameters', 201, data=params)
        item = queue_item_number(response)
        info(f'build queued for {pipeline_name} ({action}) as queue item {item}')
        executable = wait_for_build_number(config, item)
        number = int(executable['number'])
        success(f'build #{number} started: {executable.get("url", build_url_path(job, number))}')

        if follow:
            stream_console(job, number)
            ended = finished_run_fields(job, number)
            if ended['outcome'] == 'failed':
                error(f'build #{number} - {ended["result"]}')
                raise typer.Exit(3)

    def finished_run_fields(job: JenkinsJobConfig, number: int) -> dict[str, Any]:
        """The run fields of a build whose console has ended, read once Jenkins marks it finished."""
        while True:
            fields = build_run_fields(jenkins_request(config, 'GET', f'{build_url_path(job, number)}/api/json', 200).json())
            if fields['finished']:
                return fields
            time.sleep(2)

    def add_action_verb(action: str, own_parameters: dict[str, str]) -> None:
        posted = ', '.join(f'{name}={value}' for name, value in own_parameters.items())
        summary = f'posting {posted} on top of its parameters' if posted else 'posting its parameters alone'

        @jenkins_app.command(
            name=action,
            help=f'Queue a build of the job, {summary}.',
            epilog=f'Example:\n\ndectl {pipeline_name} jenkins {action} --follow  # queue a build and stream its console until it ends',
        )
        def queue(
            follow: Annotated[
                bool, typer.Option('--follow', '-f', help='Stream console output after triggering, and exit 3 unless the build succeeds')
            ] = False,
        ) -> None:
            queue_build(action, follow)

    for action, own_parameters in job_config.actions.items():
        add_action_verb(action, own_parameters)

    build_argument = typer.Argument(help='The build number an action printed. Defaults to the most recent build.', metavar='BUILD', min=1)

    @jenkins_app.command(epilog=f'Example:\n\ndectl {pipeline_name} jenkins status 42  # how build 42 ended, or that it is still building')
    def status(
        build: Annotated[int | None, build_argument] = None,
        as_json: Annotated[bool, typer.Option('--json', help='Emit machine-readable JSON to stdout.')] = False,
    ) -> None:
        """Show the result of one Jenkins build of this pipeline, the most recent by default.

        Exits 0 while the build runs or once it succeeded, and 3 when it finished any other way."""
        data = build_request(config, resolved(), build, 'api/json').json()
        run = build_run_fields(data)
        number = data.get('number', '?')
        display = data.get('displayName', f'#{number}')
        failed = run['outcome'] == 'failed'

        if as_json:
            emit_document('jenkins-status', {'build': display, 'number': number, 'building': not run['finished'], **run})
        elif not run['finished']:
            info(f'{display} - [yellow]BUILDING[/yellow]')
        elif failed:
            error(f'{display} - {run["result"]}')
        else:
            success(f'{display} - {run["result"]}')

        if failed:
            raise typer.Exit(3)

    @jenkins_app.command(
        epilog=f'Example:\n\ndectl {pipeline_name} jenkins logs 42 --follow  # stream the console of build 42 until it ends'
    )
    def logs(
        build: Annotated[int | None, build_argument] = None,
        follow: Annotated[bool, typer.Option('--follow', '-f', help='Keep tailing while the build is still running')] = False,
    ) -> None:
        """Show (and optionally tail) console output from one build, the most recent by default."""
        stream_console(resolved(), build, follow=follow)

    def strip_jenkins_noise(text: str) -> str:
        # The hidden-text spans go whole before the strip, which would leave their contents behind.
        text = strip_control_sequences(re.sub(r'\x1b\[8m.*?\x1b\[0m', '', text))
        lines = text.splitlines(keepends=True)
        return ''.join(line for line in lines if not line.strip().startswith('[Pipeline]'))

    def stream_console(job: JenkinsJobConfig, build: int | None, follow: bool = True) -> None:
        offset = 0

        while True:
            resp = build_request(config, job, build, f'logText/progressiveText?start={offset}')
            text = resp.text
            if text:
                print(strip_jenkins_noise(text), end='')

            new_offset = int(resp.headers.get('X-Text-Size', offset))
            more_data = resp.headers.get('X-More-Data', 'false').lower() == 'true'

            if not more_data or not follow:
                if not follow and more_data:
                    stderr_console.print('\n[yellow](build still running — use --follow to tail)[/yellow]')
                break

            offset = new_offset
            time.sleep(2)

    return jenkins_app
