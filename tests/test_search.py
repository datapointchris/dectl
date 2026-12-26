import json
from types import SimpleNamespace

import pytest
import typer

from dectl.commands import search as search_mod


def test_run_search_json_keeps_matches_and_unreadable_services_apart(monkeypatch, capsys):
    # Stub the per-service scan so the test exercises the JSON assembly, not boto3.
    def scan(client, keyword, service):
        if service == 's3':
            return search_mod.ServiceScan([[f'{keyword}-{service}']])
        if service == 'glue':
            return search_mod.ServiceScan([], 'AccessDeniedException')
        return search_mod.ServiceScan([])

    monkeypatch.setattr(search_mod, 'search_service', scan)

    with pytest.raises(typer.Exit) as exited:
        search_mod.run_search(
            session=SimpleNamespace(client=lambda *_args, **_kwargs: None), keyword='found', region='us-east-2', as_json=True
        )

    assert exited.value.exit_code == 1
    data = json.loads(capsys.readouterr().out)
    assert data['keyword'] == 'found'
    assert data['region'] == 'us-east-2'
    assert data['matches'] == {'s3': [['found-s3']]}  # empty services are dropped
    assert data['unreadable'] == {'glue': 'AccessDeniedException'}
