from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from trompaalign import tasks, webserver


@pytest.fixture
def queued(monkeypatch):
    queued = Mock(return_value=SimpleNamespace(task_id="task-add"))
    monkeypatch.setattr(tasks.add_score, "delay", queued)
    return queued


def test_add_accepts_string_fields_without_url_validation(client, queued):
    response = client.post("/api/add", json={"profile": "profile", "score": "score"})
    assert response.status_code == 200
    assert response.json == {"status": "queued", "task_id": "task-add"}
    queued.assert_called_once_with("profile", "score")


def test_add_rejects_missing_field(client, queued):
    response = client.post("/api/add", json={"profile": "profile"})
    assert response.status_code == 400
    queued.assert_not_called()


def test_add_rejects_extra_field(client, queued):
    response = client.post("/api/add", json={"profile": "profile", "score": "score", "extra": "value"})
    assert response.status_code == 400
    queued.assert_not_called()


def test_add_rejects_object_score(client, queued):
    response = client.post("/api/add", json={"profile": "profile", "score": {"nested": "value"}})
    assert response.status_code == 400
    queued.assert_not_called()


def test_add_rejects_numeric_profile(client, queued):
    response = client.post("/api/add", json={"profile": 123, "score": "score"})
    assert response.status_code == 400
    queued.assert_not_called()


def test_align_status_returns_performance_dictionary(client, monkeypatch):
    performance = {"id": "p", "uri": "u", "timeline_uri": "t", "audio_uri": "a"}
    result = Mock(result={"performance": performance})
    result.failed.return_value = False
    result.ready.return_value = True
    monkeypatch.setattr(webserver, "AsyncResult", Mock(return_value=result))
    response = client.get("/api/align/status", query_string={"task": "task-align"})
    assert response.status_code == 200
    assert response.json == {"status": "ok", "performance": performance}
