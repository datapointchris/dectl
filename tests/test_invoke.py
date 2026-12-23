import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.exceptions import ReadTimeoutError

from dectl.config import DectlConfig
from dectl.config import LambdaConfig
from dectl.invoke import ADMISSION_RETRY_ATTEMPTS
from dectl.invoke import EVENT_ACK_TIMEOUT_SECONDS
from dectl.invoke import INVOKE_TIMEOUT_MARGIN_SECONDS
from dectl.invoke import LAMBDA_MAX_TIMEOUT_SECONDS
from dectl.invoke import invoke_read_timeout
from dectl.invoke import issue_invoke
from dectl.invoke import make_invoke_client
from dectl.session import make_session

CEILING = LAMBDA_MAX_TIMEOUT_SECONDS + INVOKE_TIMEOUT_MARGIN_SECONDS


def lambda_config(**overrides) -> LambdaConfig:
    return LambdaConfig.model_validate({'name': 'fn', 'source_dir': 'code'} | overrides)


def empty_session() -> boto3.Session:
    return make_session(DectlConfig.model_validate({'defaults': {'account_id': '123456789012'}, 'pipelines': {}}))


def one_line(text: str) -> str:
    """rich soft-wraps to the console width, so a value splits across a newline at one width and
    not another."""
    return ' '.join(text.split())


def client_error(code: str, status: int = 400) -> ClientError:
    response = {'Error': {'Code': code, 'Message': 'nope'}, 'ResponseMetadata': {'HTTPStatusCode': status}}
    return ClientError(response, 'Invoke')


class FakeLambdaConfigReader:
    """Answers GetFunctionConfiguration, or refuses it the way a caller without the permission is refused."""

    def __init__(self, timeout: int | None = None, error_code: str | None = None) -> None:
        self.timeout = timeout
        self.error_code = error_code
        self.calls: list[str] = []

    def get_function_configuration(self, FunctionName: str) -> dict:
        self.calls.append(FunctionName)
        if self.error_code:
            raise client_error(self.error_code)
        return {'Timeout': self.timeout, 'FunctionName': FunctionName}


class FakeInvoker:
    """Raises a queue of failures before answering, so a caller's re-issue policy is what decides
    whether the call ever succeeds."""

    def __init__(self, failures: list[ClientError] | None = None) -> None:
        self.failures = list(failures or [])
        self.attempts = 0

    def invoke(self, **kwargs) -> dict:
        self.attempts += 1
        if self.failures:
            raise self.failures.pop(0)
        return {'Payload': None, 'kwargs': kwargs}


def test_the_invoke_client_carries_no_retries_and_the_read_timeout_it_was_given():
    client = make_invoke_client(empty_session(), 930)

    assert client.meta.config.retries['total_max_attempts'] == 1
    assert client.meta.config.retries['mode'] == 'standard'
    assert client.meta.config.read_timeout == 930


def test_every_client_carries_the_shared_settings_under_its_own():
    plain = empty_session().client('s3')
    invoke = make_invoke_client(empty_session(), 930)

    assert plain.meta.config.retries['mode'] == 'standard'
    assert plain.meta.config.user_agent_extra.startswith('dectl/')
    assert invoke.meta.config.user_agent_extra.startswith('dectl/')


def test_an_event_invoke_waits_on_the_acknowledgement_not_the_function():
    # An Event invoke returns as soon as Lambda has the event. Giving it the synchronous wait blocks
    # the command for a quarter of an hour on a stalled endpoint, for a call that takes milliseconds.
    reader = FakeLambdaConfigReader(timeout=LAMBDA_MAX_TIMEOUT_SECONDS)

    assert invoke_read_timeout(reader, lambda_config(), run_async=True) == EVENT_ACK_TIMEOUT_SECONDS
    assert invoke_read_timeout(reader, lambda_config(durable=True), run_async=True) == EVENT_ACK_TIMEOUT_SECONDS
    assert reader.calls == []


def test_an_unreadable_timeout_falls_back_to_the_ceiling_and_warns_the_wait_it_takes(capsys):
    # Invoke and GetFunctionConfiguration are separate permissions. Losing the command over the
    # second would be a worse failure than waiting longer than needed. The warning has to name the
    # number actually used, or one invocation reports two different waits.
    reader = FakeLambdaConfigReader(error_code='AccessDeniedException')

    timeout = invoke_read_timeout(reader, lambda_config())

    assert timeout == CEILING
    warning = one_line(capsys.readouterr().err)
    assert 'AccessDeniedException' in warning
    assert f'{timeout}s' in warning


def test_a_throttle_backs_off_exponentially_and_then_gives_up():
    failures = [client_error('TooManyRequestsException', status=429) for _ in range(ADMISSION_RETRY_ATTEMPTS)]
    invoker = FakeInvoker(failures)
    slept: list[float] = []

    with pytest.raises(ClientError):
        issue_invoke(invoker, sleep=slept.append, FunctionName='fn', Payload=b'{}')

    assert invoker.attempts == ADMISSION_RETRY_ATTEMPTS
    assert slept == [1, 2, 4, 8]


def test_a_failure_that_may_have_started_an_execution_is_never_sent_again():
    # The whole point: anything that might already be running is reported, not repeated.
    invoker = FakeInvoker([client_error('ServiceException', status=500)])

    with pytest.raises(ClientError):
        issue_invoke(invoker, sleep=lambda seconds: None, FunctionName='fn', Payload=b'{}')

    assert invoker.attempts == 1


def test_a_read_timeout_is_never_sent_again():
    class TimingOutInvoker:
        def __init__(self) -> None:
            self.attempts = 0

        def invoke(self, **kwargs):
            self.attempts += 1
            raise ReadTimeoutError(endpoint_url='https://lambda.us-east-2.amazonaws.com')

    invoker = TimingOutInvoker()

    with pytest.raises(ReadTimeoutError):
        issue_invoke(invoker, sleep=lambda seconds: None, FunctionName='fn', Payload=b'{}')

    assert invoker.attempts == 1
