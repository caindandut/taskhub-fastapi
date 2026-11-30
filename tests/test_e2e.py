from fastapi.testclient import TestClient

from app.core.constants import PROCESS_TIME_HEADER, REQUEST_ID_HEADER
from app.main import app
from app.models.enums import TaskStatus


def test_end_to_end_full_api_workflow(database_url: str) -> None:
    with TestClient(app) as client:
        # 1. Health & OpenAPI check
        health = client.get("/api/v1/health")
        assert health.status_code == 200
        assert REQUEST_ID_HEADER in health.headers
        assert float(health.headers[PROCESS_TIME_HEADER]) >= 0.0
        assert client.get("/openapi.json").status_code == 200

        # 2. Register & login new workspace owner + editor
        for idx in (1, 2):
            reg = client.post(
                "/api/v1/auth/register",
                json={
                    "email": f"e2e-u{idx}@example.com",
                    "full_name": f"E2E User {idx}",
                    "password": "StrongPassword123!",
                },
            )
            assert reg.status_code == 201

        login_1 = client.post(
            "/api/v1/auth/login",
            json={"email": "e2e-u1@example.com", "password": "StrongPassword123!"},
        ).json()
        login_2 = client.post(
            "/api/v1/auth/login",
            json={"email": "e2e-u2@example.com", "password": "StrongPassword123!"},
        ).json()
        h1 = {"Authorization": f"Bearer {login_1['access_token']}"}
        h2 = {"Authorization": f"Bearer {login_2['access_token']}"}
        u2_id = client.get("/api/v1/users/me", headers=h2).json()["id"]

        # 3. Workspace + member + project + task + label + comment flow
        ws_id = client.post(
            "/api/v1/workspaces", headers=h1, json={"name": "E2E Workspace"}
        ).json()["id"]
        assert (
            client.post(
                f"/api/v1/workspaces/{ws_id}/members",
                headers=h1,
                json={"user_id": u2_id, "role": "EDITOR"},
            ).status_code
            == 201
        )
        proj_id = client.post(
            f"/api/v1/workspaces/{ws_id}/projects",
            headers=h1,
            json={"name": "E2E Project"},
        ).json()["id"]
        task = client.post(
            f"/api/v1/projects/{proj_id}/tasks",
            headers=h1,
            json={"title": "Ship v1", "assignee_id": u2_id},
        ).json()
        label = client.post(
            f"/api/v1/projects/{proj_id}/labels",
            headers=h1,
            json={"name": "Release", "color": "#22AA44"},
        ).json()
        assert (
            client.post(
                f"/api/v1/tasks/{task['id']}/labels/{label['id']}",
                headers=h2,
            ).status_code
            == 201
        )
        assert (
            client.post(
                f"/api/v1/tasks/{task['id']}/comments",
                headers=h2,
                json={"content": "Ready to verify"},
            ).status_code
            == 201
        )

        # 4. Update task, check paginated task/comment lists, refresh & logout
        upd = client.patch(
            f"/api/v1/tasks/{task['id']}",
            headers=h2,
            json={"status": TaskStatus.DONE.value},
        )
        assert upd.status_code == 200
        assert upd.json()["status"] == TaskStatus.DONE.value

        listed_tasks = client.get(
            f"/api/v1/projects/{proj_id}/tasks", headers=h1
        ).json()
        assert listed_tasks["total"] == 1
        assert listed_tasks["items"][0]["status"] == TaskStatus.DONE.value

        listed_comments = client.get(
            f"/api/v1/tasks/{task['id']}/comments", headers=h1
        ).json()
        assert listed_comments["total"] == 1

        refreshed = client.post(
            "/api/v1/auth/refresh",
            json={"refresh_token": login_1["refresh_token"]},
        )
        assert refreshed.status_code == 200
        logout = client.post(
            "/api/v1/auth/logout",
            json={"refresh_token": refreshed.json()["refresh_token"]},
        )
        assert logout.status_code == 204
