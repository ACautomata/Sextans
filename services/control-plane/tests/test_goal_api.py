from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from django.db import connections
from django.test import Client
from testsupport.rbac_fixtures import tenants, users


@pytest.mark.django_db(databases=["default", "session"])
class TestGoalApi:
    def test_create_once_and_restore(self):
        owner = users.create(tenant=tenants.create())
        client = Client()
        users.login(client, owner)
        task = client.post("/api/sessions", {}, content_type="application/json").json()["session"]
        url = f"/api/sessions/{task['id']}/goals"
        assert client.get(url).json()["goals"] == []
        payload = {"objective": "寻找五个候选", "request_id": str(uuid4())}
        created = client.post(url, payload, content_type="application/json")
        assert created.status_code == 201, created.content
        goal = created.json()["goal"]
        assert goal["objective"] == "寻找五个候选"
        assert goal["status"] == "running"
        assert client.post(url, payload, content_type="application/json").json()["goal"] == goal
        assert client.get(url).json()["goals"] == [goal]

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_competing_requests_never_replace_the_winner(self):
        owner = users.create(tenant=tenants.create())
        client = Client()
        users.login(client, owner)
        task = client.post("/api/sessions", {}, content_type="application/json").json()["session"]
        url = f"/api/sessions/{task['id']}/goals"
        start = Barrier(2)

        def submit(objective):
            try:
                worker = Client()
                worker.cookies = client.cookies.copy()
                start.wait(timeout=10)
                return worker.post(
                    url,
                    {"objective": objective, "request_id": str(uuid4())},
                    content_type="application/json",
                )
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(submit, ["检索", "验证"]))
        assert sorted(r.status_code for r in responses) == [201, 409]
        winner = next(r.json()["goal"] for r in responses if r.status_code == 201)
        assert client.get(url).json()["goals"] == [winner]

    def test_cancellation_is_scoped_and_does_not_revive_or_replace_history(self):
        tenant = tenants.create()
        owner = users.create(tenant=tenant)
        client = Client()
        users.login(client, owner)
        task = client.post("/api/sessions", {}, content_type="application/json").json()["session"]
        url = f"/api/sessions/{task['id']}/goals"
        payload = {"objective": "检索", "request_id": str(uuid4())}
        goal = client.post(url, payload, content_type="application/json").json()["goal"]
        cancel = f"{url}/{goal['id']}/cancel"
        for actor, status in (
            (users.create(tenant=tenant, role="viewer"), 403),
            (users.create(tenant=tenant, role="admin"), 403),
            (users.create(tenant=tenant), 403),
            (users.create(tenant=tenants.create()), 404),
        ):
            other = Client()
            users.login(other, actor)
            assert other.post(url, payload, content_type="application/json").status_code == status
            assert other.post(cancel).status_code == status
            if actor.role == "viewer":
                assert other.get(url).json()["goals"] == [goal]

        cancelled = client.post(cancel).json()["goal"]
        assert cancelled["status"] == "cancelled"
        second = client.post(
            url, {**payload, "request_id": str(uuid4())}, content_type="application/json"
        ).json()["goal"]
        assert second["id"] != goal["id"]
        assert client.post(cancel).json()["goal"] == cancelled
        assert (
            client.post(url, payload, content_type="application/json").json()["goal"] == cancelled
        )
        assert client.get(url).json()["goals"] == [second, cancelled]
