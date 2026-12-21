import json

from test_worker import FIXED, block, create_run, run_worker_once, task_archive
from worker.model_client import FakeModelClient


def read_events(client, run_id: str, headers: dict) -> list[dict]:
    with client.stream("GET", f"/runs/{run_id}/stream", headers=headers) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        body = "".join(response.iter_text())

    events = []
    for chunk in body.strip().split("\n\n"):
        fields = {}
        for line in chunk.splitlines():
            if line.startswith(":"):
                continue
            key, _, value = line.partition(": ")
            fields[key] = value
        if fields:
            events.append({**fields, "data": json.loads(fields["data"])})
    return events


def finished_run(client, make_user) -> tuple[str, dict]:
    headers = make_user()
    run_id = create_run(client, make_user, task_archive())
    assert run_worker_once(FakeModelClient(block("slugify.py", FIXED))) == "passed"
    return run_id, headers


def test_stream_sends_every_step_then_end(client, make_user):
    run_id, headers = finished_run(client, make_user)
    events = read_events(client, run_id, headers)

    steps = [e for e in events if e["event"] == "step"]
    assert [e["data"]["kind"] for e in steps] == [
        "setup", "run_tests", "model_call", "apply_patch", "run_tests", "finish",
    ]
    assert [e["id"] for e in steps] == ["1", "2", "3", "4", "5", "6"]
    assert events[-1] == {"event": "end", "data": {"status": "passed"}}


def test_stream_resumes_after_last_event_id(client, make_user):
    run_id, headers = finished_run(client, make_user)
    events = read_events(client, run_id, {**headers, "Last-Event-ID": "3"})

    steps = [e for e in events if e["event"] == "step"]
    assert [e["id"] for e in steps] == ["4", "5", "6"]
    assert events[-1]["event"] == "end"


def test_stream_of_someone_elses_run_is_404(client, make_user):
    run_id, _ = finished_run(client, make_user)
    stranger = make_user(email="b@x.com")
    response = client.get(f"/runs/{run_id}/stream", headers=stranger)
    assert response.status_code == 404
