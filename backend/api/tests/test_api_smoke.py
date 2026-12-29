"""FastAPI 路由层主链路烟测（建局、行动、快照回溯、基础字典接口）。

若当前环境未安装可选 Web 依赖（fastapi / httpx），本模块自动 skip，
不阻塞纯引擎或 AI 训练环境的测试执行。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient

from backend.api.main import app, sessions


@pytest.fixture(scope="module")
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture
def sample_sprite_selection(client: TestClient) -> dict:
    resp = client.get("/api/sprites")
    assert resp.status_code == 200
    data = resp.json()
    sprites = data["sprites"] if isinstance(data, dict) else data
    assert isinstance(sprites, list) and len(sprites) > 0
    for entry in sprites:
        skills = entry.get("skills") or []
        if skills:
            return {
                "name": entry["name"],
                "skills": skills[:4],
                "bloodline": None,
                "form": "",
            }
    pytest.fail("GET /api/sprites 未返回任何带技能的精灵")


def test_metadata_endpoints_return_200(client: TestClient) -> None:
    for path in ("/api/sprites", "/api/skills", "/api/items", "/api/type-chart", "/api/agents"):
        resp = client.get(path)
        assert resp.status_code == 200, f"{path} 返回了 {resp.status_code}"
        assert resp.json(), f"{path} 返回空响应"


def test_battle_init_empty_team_rejected(client: TestClient) -> None:
    resp = client.post("/api/battle/init", json={"team": []})
    assert resp.status_code >= 400


def test_battle_action_unknown_session_returns_404(client: TestClient) -> None:
    resp = client.post(
        "/api/battle/action",
        json={"session_id": "non-existent-session-id", "action_type": "gather"},
    )
    assert resp.status_code == 404


def test_battle_lifecycle_init_gather_and_snapshot_restore(
    client: TestClient,
    sample_sprite_selection: dict,
) -> None:
    init_resp = client.post(
        "/api/battle/init",
        json={
            "team": [sample_sprite_selection],
            "opponent_team": [sample_sprite_selection],
            "ai_agent": "RuleAgent",
        },
    )
    assert init_resp.status_code == 200, init_resp.text
    init_data = init_resp.json()
    session_id = init_data["session_id"]

    try:
        assert init_data["player_a"]["team"]
        assert init_data["player_b"]["team"]

        action_resp = client.post(
            "/api/battle/action",
            json={"session_id": session_id, "action_type": "gather"},
        )
        assert action_resp.status_code == 200, action_resp.text
        action_data = action_resp.json()
        assert "state" in action_data and "log" in action_data

        snaps_resp = client.post(
            "/api/battle/snapshots",
            json={"session_id": session_id, "turn": 0},
        )
        assert snaps_resp.status_code == 200, snaps_resp.text
        turns = snaps_resp.json()["turns"]
        assert isinstance(turns, list)

        if turns:
            restore_resp = client.post(
                "/api/battle/restore",
                json={"session_id": session_id, "turn": turns[0]},
            )
            assert restore_resp.status_code == 200, restore_resp.text
            assert restore_resp.json()["restored_turn"] == turns[0]
    finally:
        sessions.pop(session_id, None)
