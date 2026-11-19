from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import g

from trompaalign import api_auth, tasks, webserver


@pytest.fixture(autouse=True)
def authenticated_payload_request(monkeypatch):
    def identify_caller():
        g.webid = "profile"

    monkeypatch.setattr(api_auth, "authenticate_request", identify_caller)


@pytest.fixture
def submit_to_celery(monkeypatch):
    submit = Mock(return_value=SimpleNamespace(task_id="task-add"))
    monkeypatch.setattr(tasks.add_score, "delay", submit)
    return submit


def test_add_accepts_score_string_without_url_validation(client, submit_to_celery):
    response = client.post("/api/add", json={"score": "score"})
    assert response.status_code == 200
    assert response.json == {"status": "queued", "task_id": "task-add"}
    submit_to_celery.assert_called_once_with("profile", "score")


def test_add_rejects_missing_field(client, submit_to_celery):
    response = client.post("/api/add", json={})
    assert response.status_code == 400
    submit_to_celery.assert_not_called()


def test_add_rejects_extra_field(client, submit_to_celery):
    response = client.post("/api/add", json={"score": "score", "extra": "value"})
    assert response.status_code == 400
    submit_to_celery.assert_not_called()


def test_add_rejects_object_score(client, submit_to_celery):
    response = client.post("/api/add", json={"score": {"nested": "value"}})
    assert response.status_code == 400
    submit_to_celery.assert_not_called()


def test_align_status_returns_performance_dictionary(client, monkeypatch):
    performance = {"id": "p", "uri": "u", "timeline_uri": "t", "audio_uri": "a"}
    result = Mock(result={"performance": performance})
    result.failed.return_value = False
    result.ready.return_value = True
    monkeypatch.setattr(webserver, "AsyncResult", Mock(return_value=result))
    response = client.get("/api/align/status", query_string={"task": "task-align"})
    assert response.status_code == 200
    assert response.json == {"status": "ok", "performance": performance}
