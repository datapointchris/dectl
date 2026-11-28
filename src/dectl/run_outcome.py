"""Whether a run has finished and how it ended, as every `--json` runs read prints them.

Each resource module owns its service's states, and these two fields carry what its sets decide.
So no reader keeps a second list of any service's states."""

from typing import Any


def run_fields(state: str | None, *, finished: frozenset[str], failed: frozenset[str]) -> dict[str, Any]:
    """`finished`, and an `outcome` of `succeeded` or `failed` once it has, else None."""
    done = state in finished
    if not done:
        return {'finished': False, 'outcome': None}
    return {'finished': True, 'outcome': 'failed' if state in failed else 'succeeded'}
