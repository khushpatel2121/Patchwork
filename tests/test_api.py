from uuid import uuid4


def upload(client, headers, archive):
    return client.post(
        "/repos",
        headers=headers,
        data={"name": "demo"},
        files={"file": ("demo.tar.gz", archive, "application/gzip")},
    )


def create_task(client, headers, repo_id, test_command="pytest -q"):
    return client.post(
        "/tasks",
        headers=headers,
        json={"repo_id": repo_id, "title": "Fix slugify", "test_command": test_command},
    )


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_duplicate_email_is_case_insensitive(client):
    client.post("/auth/register", json={"email": "a@x.com", "password": "password123"})
    r = client.post("/auth/register", json={"email": "A@X.com", "password": "password123"})
    assert r.status_code == 409


def test_wrong_password_is_rejected(client, make_user):
    make_user()
    r = client.post("/auth/token", data={"username": "a@x.com", "password": "wrong-password"})
    assert r.status_code == 401


def test_endpoints_require_a_token(client):
    assert client.get(f"/runs/{uuid4()}").status_code == 401


def test_full_flow(client, make_user, archive):
    h = make_user()
    repo = upload(client, h, archive).json()
    task = create_task(client, h, repo["id"]).json()

    r = client.post(f"/tasks/{task['id']}/runs", headers=h)
    assert r.status_code == 202
    run = r.json()
    assert run["status"] == "queued"

    r = client.get(f"/runs/{run['id']}", headers=h)
    assert r.status_code == 200
    assert r.json()["id"] == run["id"]


def test_rejects_unsafe_test_command(client, make_user, archive):
    h = make_user()
    repo = upload(client, h, archive).json()
    r = create_task(client, h, repo["id"], test_command="pytest; rm -rf /")
    assert r.status_code == 422


def test_rejects_newline_in_test_command(client, make_user, archive):
    h = make_user()
    repo = upload(client, h, archive).json()
    r = create_task(client, h, repo["id"], test_command="pytest\nrm -rf /")
    assert r.status_code == 422


def test_rejects_non_archive(client, make_user):
    h = make_user()
    assert upload(client, h, b"not an archive").status_code == 422


def test_rejects_path_traversal(client, make_user, make_archive):
    h = make_user()
    evil = make_archive({"../evil.py": "x = 1\n"})
    assert upload(client, h, evil).status_code == 422


def test_user_cannot_see_another_users_run(client, make_user, archive):
    alice = make_user("alice@x.com")
    bob = make_user("bob@x.com")

    repo = upload(client, alice, archive).json()
    task = create_task(client, alice, repo["id"]).json()
    run = client.post(f"/tasks/{task['id']}/runs", headers=alice).json()

    assert client.get(f"/runs/{run['id']}", headers=bob).status_code == 404


def test_user_cannot_use_another_users_repo(client, make_user, archive):
    alice = make_user("alice@x.com")
    bob = make_user("bob@x.com")

    repo = upload(client, alice, archive).json()
    assert create_task(client, bob, repo["id"]).status_code == 404
