"""End-to-end HTTP integration tests for the local LifeOS Web API.

These tests exercise real HTTP round-trips through FastAPI's TestClient
against an isolated temporary SQLite database. They cover routing assembly,
query/body parsing, dependency injection, transactional sessions, status
codes, and representative error paths for a set of core routers.

They complement the payload/serialization tests in ``test_web_cli.py`` and
the OpenAPI contract tests in ``test_web_api_contracts.py``: this module
verifies what endpoints actually execute, not just their declared schemas.
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError

from lifeos_cli import cli
from lifeos_cli.config import clear_config_cache
from lifeos_cli.db import session as db_session
from tests.config_support import write_test_config


@pytest.fixture
def http_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Provide a TestClient backed by an isolated temporary SQLite database."""
    from fastapi.testclient import TestClient

    from lifeos_web.app import create_app

    database_path = tmp_path / "lifeos-http-test.db"
    database_url = f"sqlite+aiosqlite:///{database_path}"
    config_path = write_test_config(
        tmp_path / "lifeos-config.toml",
        include_database=True,
        database_url=database_url,
        database_schema=None,
        include_preferences=True,
        timezone="UTC",
        # These tests derive dates from the UTC calendar, so keep the
        # operational day boundary aligned with UTC midnight.
        day_starts_at="00:00",
        language="en",
    )
    clear_config_cache()
    db_session.clear_session_cache()
    monkeypatch.setenv("LIFEOS_CONFIG_FILE", str(config_path))
    monkeypatch.setenv("LIFEOS_WEB_RATE_LIMIT_PER_MINUTE", "100000")

    assert cli.main(["db", "upgrade"]) == 0

    app = create_app(
        allowed_hosts=["testserver", "127.0.0.1", "localhost", "::1"],
    )
    with TestClient(app) as client:
        yield client

    clear_config_cache()
    db_session.clear_session_cache()


def test_health_endpoint_round_trip(http_client) -> None:
    response = http_client.get("/healthy")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["timestamp"]


def test_vision_task_create_list_detail_and_not_found(http_client) -> None:
    vision_response = http_client.post(
        "/api/v1/visions/",
        json={"name": "HTTP integration vision"},
    )
    assert vision_response.status_code == 200
    vision_id = vision_response.json()["id"]

    task_response = http_client.post(
        "/api/v1/tasks/",
        json={
            "vision_id": vision_id,
            "content": "Exercise HTTP task lifecycle",
        },
    )
    assert task_response.status_code == 200
    task = task_response.json()
    task_id = task["id"]
    assert task["content"] == "Exercise HTTP task lifecycle"

    list_response = http_client.get(
        "/api/v1/tasks/",
        params={"page": 1, "size": 10},
    )
    assert list_response.status_code == 200
    assert any(item["id"] == task_id for item in list_response.json()["items"])

    detail_response = http_client.get(f"/api/v1/tasks/{task_id}")
    assert detail_response.status_code == 200
    assert detail_response.json()["id"] == task_id

    missing_response = http_client.get(f"/api/v1/tasks/{uuid.uuid4()}")
    assert missing_response.status_code == 404


def test_task_list_supports_id_in_batch_filter(http_client) -> None:
    vision_response = http_client.post(
        "/api/v1/visions/",
        json={"name": "Batch filter vision"},
    )
    vision_id = vision_response.json()["id"]

    created_ids = []
    for content in ("Batch task one", "Batch task two"):
        task_response = http_client.post(
            "/api/v1/tasks/",
            json={"vision_id": vision_id, "content": content},
        )
        assert task_response.status_code == 200
        created_ids.append(task_response.json()["id"])

    batch_response = http_client.get(
        "/api/v1/tasks/",
        params={"id_in": ",".join(created_ids), "fields": "full"},
    )
    assert batch_response.status_code == 200
    payload = batch_response.json()
    assert {item["id"] for item in payload["items"]} == set(created_ids)
    assert payload["meta"]["id_in"] == ",".join(created_ids)
    assert payload["pagination"]["total"] == len(created_ids)


def test_task_list_id_in_composes_with_planning_filters(http_client) -> None:
    vision_response = http_client.post(
        "/api/v1/visions/",
        json={"name": "Planning batch vision"},
    )
    vision_id = vision_response.json()["id"]
    planned_response = http_client.post(
        "/api/v1/tasks/",
        json={
            "vision_id": vision_id,
            "content": "Planned batch task",
            "planning_cycle_type": "year",
            "planning_cycle_days": 366,
            "planning_cycle_start_date": "2026-07-26",
        },
    )
    assert planned_response.status_code == 200, planned_response.text
    planned_id = planned_response.json()["id"]
    unplanned_id = http_client.post(
        "/api/v1/tasks/",
        json={"vision_id": vision_id, "content": "Unplanned batch task"},
    ).json()["id"]

    response = http_client.get(
        "/api/v1/tasks/",
        params={
            "id_in": f"{planned_id},{unplanned_id}",
            "planning_cycle_type": "year",
            "planning_cycle_start_date": "2026-07-26",
        },
    )
    assert response.status_code == 200
    assert [item["id"] for item in response.json()["items"]] == [planned_id]


def test_task_list_id_in_rejects_malformed_and_oversized_input(http_client) -> None:
    malformed = http_client.get(
        "/api/v1/tasks/",
        params={"id_in": "not-a-uuid"},
    )
    assert malformed.status_code == 400

    oversized_ids = ",".join(str(uuid.uuid4()) for _ in range(101))
    oversized = http_client.get(
        "/api/v1/tasks/",
        params={"id_in": oversized_ids},
    )
    assert oversized.status_code == 400
    assert "at most 100" in oversized.json()["detail"]


def test_task_list_id_in_returns_empty_for_unknown_ids(http_client) -> None:
    response = http_client.get(
        "/api/v1/tasks/",
        params={"id_in": str(uuid.uuid4())},
    )
    assert response.status_code == 200
    assert response.json()["items"] == []
    assert response.json()["pagination"]["total"] == 0


def test_task_list_id_in_with_vision_id_returns_matching_subtasks(http_client) -> None:
    vision_id = http_client.post(
        "/api/v1/visions/",
        json={"name": "ID-in vision filter vision"},
    ).json()["id"]
    root_id = http_client.post(
        "/api/v1/tasks/",
        json={"vision_id": vision_id, "content": "Root task"},
    ).json()["id"]
    child_id = http_client.post(
        "/api/v1/tasks/",
        json={
            "vision_id": vision_id,
            "parent_task_id": root_id,
            "content": "Child task",
        },
    ).json()["id"]

    response = http_client.get(
        "/api/v1/tasks/",
        params={"id_in": child_id, "vision_id": vision_id},
    )

    assert response.status_code == 200
    assert [item["id"] for item in response.json()["items"]] == [child_id]


def test_task_list_id_in_returns_all_matches_regardless_of_page_size(http_client) -> None:
    vision_id = http_client.post(
        "/api/v1/visions/",
        json={"name": "ID-in page size vision"},
    ).json()["id"]
    created_ids = [
        http_client.post(
            "/api/v1/tasks/",
            json={"vision_id": vision_id, "content": f"Bulk task {index}"},
        ).json()["id"]
        for index in range(3)
    ]

    response = http_client.get(
        "/api/v1/tasks/",
        params={"id_in": ",".join(created_ids), "size": 1},
    )

    assert response.status_code == 200
    assert {item["id"] for item in response.json()["items"]} == set(created_ids)


def test_timelog_create_list_detail_and_not_found(http_client) -> None:
    create_response = http_client.post(
        "/api/v1/timelogs/",
        json={
            "title": "HTTP integration timelog",
            "start_time": "2026-08-14T01:20:00.000Z",
            "end_time": "2026-08-14T01:30:00.000Z",
            "tracking_method": "manual",
            "area_id": None,
            "person_ids": None,
        },
    )
    assert create_response.status_code == 200
    timelog_id = create_response.json()["id"]

    list_response = http_client.get(
        "/api/v1/timelogs/",
        params={
            "window_start": "2026-08-13T16:00:00.000Z",
            "window_end": "2026-08-14T15:59:59.999Z",
            "page": 1,
            "size": 500,
        },
    )
    assert list_response.status_code == 200
    assert any(item["id"] == timelog_id for item in list_response.json()["items"])

    detail_response = http_client.get(f"/api/v1/timelogs/{timelog_id}")
    assert detail_response.status_code == 200
    assert detail_response.json()["id"] == timelog_id

    missing_response = http_client.get(f"/api/v1/timelogs/{uuid.uuid4()}")
    assert missing_response.status_code == 404


def test_person_activities_timeline_returns_all_filters_without_timelog_stats(
    http_client,
) -> None:
    person_response = http_client.post(
        "/api/v1/person/",
        json={"name": "Timeline subject"},
    )
    assert person_response.status_code == 200
    person_id = person_response.json()["id"]

    timelog_response = http_client.post(
        "/api/v1/timelogs/",
        json={
            "title": "Person-linked timelog",
            "start_time": "2026-08-14T01:00:00.000Z",
            "end_time": "2026-08-14T01:30:00.000Z",
            "tracking_method": "manual",
            "area_id": None,
            "person_ids": [person_id],
        },
    )
    assert timelog_response.status_code == 200

    # The default "all" timeline must serialize without timelog stats; this is
    # the regression that previously raised a response validation error.
    default_response = http_client.get(
        f"/api/v1/person/{person_id}/activities/",
        params={"page": 1, "size": 50},
    )
    assert default_response.status_code == 200
    default_meta = default_response.json()["meta"]
    assert default_meta["activity_type"] is None
    assert "timelog_count" not in default_meta
    assert "timelog_total_minutes" not in default_meta

    # Every non-timelog tab relies on the same meta contract.
    for activity_type in ("vision", "task", "planned_event", "note"):
        response = http_client.get(
            f"/api/v1/person/{person_id}/activities/",
            params={"page": 1, "size": 50, "activity_type": activity_type},
        )
        assert response.status_code == 200
        meta = response.json()["meta"]
        assert meta["activity_type"] == activity_type
        assert "timelog_count" not in meta
        assert "timelog_total_minutes" not in meta

    # The "all" alias is accepted and must also omit the timelog stats.
    alias_response = http_client.get(
        f"/api/v1/person/{person_id}/activities/",
        params={"page": 1, "size": 50, "activity_type": "all"},
    )
    assert alias_response.status_code == 200
    assert "timelog_count" not in alias_response.json()["meta"]

    # Only the timelog tab reports the derived stats.
    stats_response = http_client.get(
        f"/api/v1/person/{person_id}/activities/",
        params={"page": 1, "size": 50, "activity_type": "timelog"},
    )
    assert stats_response.status_code == 200
    stats_meta = stats_response.json()["meta"]
    assert stats_meta["activity_type"] == "timelog"
    assert stats_meta["timelog_count"] == 1
    assert stats_meta["timelog_total_minutes"] == 30


def test_list_filter_domain_validation_errors_return_400(http_client) -> None:
    cases = [
        ("/api/v1/visions/", {"status_filter": "not-a-status"}),
        ("/api/v1/habits/", {"status_filter": "not-a-status"}),
        ("/api/v1/habits/overviews", {"status_filter": "not-a-status"}),
        (
            "/api/v1/planned-events/",
            {
                "start": "2026-08-01T00:00:00.000Z",
                "end": "2026-08-31T00:00:00.000Z",
                "status": "not-a-status",
            },
        ),
        ("/api/v1/planned-events/raw", {"status": "not-a-status"}),
        ("/api/v1/timelogs/", {"tracking_method": "not-a-method"}),
    ]

    for path, params in cases:
        response = http_client.get(path, params=params)
        assert response.status_code == 400, (path, response.status_code, response.text)
        assert response.json()["detail"]


def test_vision_with_tasks_endpoint_includes_active_tasks(http_client) -> None:
    vision_id = http_client.post(
        "/api/v1/visions/",
        json={"name": "Vision with tasks"},
    ).json()["id"]
    task_id = http_client.post(
        "/api/v1/tasks/",
        json={"vision_id": vision_id, "content": "Nested task"},
    ).json()["id"]

    response = http_client.get(f"/api/v1/visions/{vision_id}/with-tasks")

    assert response.status_code == 200
    assert [task["id"] for task in response.json()["tasks"]] == [task_id]


def test_get_routes_return_no_server_errors(http_client) -> None:
    """Guard the declared response contract of every GET route.

    Each endpoint is called with a representative request on seeded data; any
    5xx means a handler produced a payload its response model rejects. Routes
    whose path parameters cannot be resolved from the seed data are skipped.
    """
    area_id = http_client.post("/api/v1/areas/", json={"name": "Sweep area"}).json()["id"]
    vision_id = http_client.post("/api/v1/visions/", json={"name": "Sweep vision"}).json()["id"]
    task_id = http_client.post(
        "/api/v1/tasks/",
        json={"vision_id": vision_id, "content": "Sweep task"},
    ).json()["id"]
    person_id = http_client.post("/api/v1/person/", json={"name": "Sweep subject"}).json()["id"]
    tag_id = http_client.post(
        "/api/v1/tags/",
        json={"name": "Sweep tag", "entity_type": "note", "category": "topic"},
    ).json()["id"]
    timelog_id = http_client.post(
        "/api/v1/timelogs/",
        json={
            "title": "Sweep timelog",
            "start_time": "2026-08-14T01:00:00.000Z",
            "end_time": "2026-08-14T01:30:00.000Z",
            "tracking_method": "manual",
            "area_id": area_id,
            "task_id": task_id,
            "person_ids": [person_id],
        },
    ).json()["id"]
    note_id = http_client.post("/api/v1/notes/", json={"content": "Sweep note"}).json()["id"]
    habit_id = http_client.post(
        "/api/v1/habits/",
        json={
            "title": "Sweep habit",
            "start_date": "2026-08-01",
            "duration_days": 30,
            "cadence_frequency": "daily",
        },
    ).json()["id"]
    planned_event_id = http_client.post(
        "/api/v1/planned-events/",
        json={
            "title": "Sweep event",
            "start_time": "2026-08-14T02:00:00.000Z",
            "end_time": "2026-08-14T03:00:00.000Z",
        },
    ).json()["id"]
    measurement_id = http_client.post(
        "/api/v1/body-measurements/",
        json={"measured_at": "2026-08-14T01:00:00.000Z", "weight": 70},
    ).json()["id"]
    segment_id = http_client.post(
        "/api/v1/sleep-segments/",
        json={
            "start_at": "2026-08-14T00:00:00.000Z",
            "end_at": "2026-08-14T07:00:00.000Z",
        },
    ).json()["id"]
    menstrual_day_id = http_client.post(
        "/api/v1/menstrual-days/",
        json={"log_date": "2026-08-14"},
    ).json()["id"]
    finance_tree_id = http_client.post(
        "/api/v1/finance/trees",
        json={"name": "Sweep tree"},
    ).json()["id"]
    finance_node_id = http_client.post(
        f"/api/v1/finance/trees/{finance_tree_id}/nodes",
        json={"name": "Sweep node"},
    ).json()["id"]
    snapshot_id = http_client.post(
        f"/api/v1/finance/trees/{finance_tree_id}/snapshots",
        json={"entries": [{"node_id": finance_node_id, "amount": "10"}]},
    ).json()["id"]
    rate_snapshot_id = http_client.post(
        "/api/v1/finance/rate-snapshots",
        json={"entries": [{"base_currency": "USD", "quote_currency": "CNY", "rate": "7.1"}]},
    ).json()["id"]

    path_ids = {
        "area_id": area_id,
        "vision_id": vision_id,
        "task_id": task_id,
        "person_id": person_id,
        "tag_id": tag_id,
        "note_id": note_id,
        "habit_id": habit_id,
        "timelog_id": timelog_id,
        "planned_event_id": planned_event_id,
        "measurement_id": measurement_id,
        "segment_id": segment_id,
        "day_id": menstrual_day_id,
        "tree_id": finance_tree_id,
        "snapshot_id": snapshot_id,
        "rate_snapshot_id": rate_snapshot_id,
        "key": "language",
        "entity_type": "note",
        "day": "2026-08-14",
        "action_date": "2026-08-05",
    }
    required_params = {
        "/api/v1/planned-events/": {
            "start": "2026-08-01T00:00:00.000Z",
            "end": "2026-08-31T00:00:00.000Z",
        },
        "/api/v1/stats/daily-areas": {"start": "2026-08-01", "end": "2026-08-31"},
        "/api/v1/stats/aggregated-areas": {
            "granularity": "day",
            "start": "2026-08-01",
            "end": "2026-08-31",
        },
        "/api/v1/stats/day-breakdown": {"day": "2026-08-14"},
        "/api/v1/tags/categories/": {"entity_type": "note"},
        "/api/v1/sleep-segments/summary": {
            "start_date": "2026-08-01",
            "end_date": "2026-08-31",
        },
        "/api/v1/habits/actions": {
            "start_date": "2026-08-01",
            "end_date": "2026-08-31",
            "reference_date": "2026-08-14",
        },
    }

    failures: list[tuple[str, str]] = []
    for path, item in http_client.app.openapi()["paths"].items():
        if "get" not in item:
            continue
        request_path = path
        unresolved = False
        for segment in [part for part in path.split("/") if part.startswith("{")]:
            name = segment.strip("{}")
            if path_ids.get(name):
                request_path = request_path.replace(segment, str(path_ids[name]))
            else:
                unresolved = True
        if unresolved:
            continue
        try:
            response = http_client.get(request_path, params=required_params.get(path, {}))
        except Exception as exc:  # pragma: no cover - only on an unexpected 5xx
            failures.append((path, repr(exc)))
            continue
        if response.status_code >= 500:
            failures.append((path, f"{response.status_code} {response.text[:120]}"))

    assert failures == []


def test_timelog_list_filters_by_duration_minutes(http_client) -> None:
    for title, start_time, end_time in (
        ("Duration untimed", "2026-08-14T00:00:00.000Z", "2026-08-14T00:00:00.000Z"),
        ("Duration short", "2026-08-14T01:00:00.000Z", "2026-08-14T01:15:00.000Z"),
        ("Duration medium", "2026-08-14T02:00:00.000Z", "2026-08-14T02:45:00.000Z"),
        ("Duration exact", "2026-08-14T03:00:00.000Z", "2026-08-14T04:00:00.000Z"),
        ("Duration long", "2026-08-14T05:00:00.000Z", "2026-08-14T07:00:00.000Z"),
    ):
        create_response = http_client.post(
            "/api/v1/timelogs/",
            json={
                "title": title,
                "start_time": start_time,
                "end_time": end_time,
                "tracking_method": "manual",
                "area_id": None,
                "person_ids": None,
            },
        )
        assert create_response.status_code == 200

    bounded_response = http_client.get(
        "/api/v1/timelogs/",
        params={"min_duration_minutes": 30, "max_duration_minutes": 60, "size": 500},
    )
    assert bounded_response.status_code == 200
    assert {item["title"] for item in bounded_response.json()["items"]} == {
        "Duration medium",
        "Duration exact",
    }
    assert bounded_response.json()["meta"]["min_duration_minutes"] == 30
    assert bounded_response.json()["meta"]["max_duration_minutes"] == 60

    minimum_response = http_client.get(
        "/api/v1/timelogs/",
        params={"min_duration_minutes": 60, "size": 500},
    )
    assert minimum_response.status_code == 200
    assert {item["title"] for item in minimum_response.json()["items"]} == {
        "Duration exact",
        "Duration long",
    }

    maximum_response = http_client.get(
        "/api/v1/timelogs/",
        params={"max_duration_minutes": 30, "size": 500},
    )
    assert maximum_response.status_code == 200
    assert {item["title"] for item in maximum_response.json()["items"]} == {
        "Duration short",
        "Duration untimed",
    }

    anomaly_response = http_client.get(
        "/api/v1/timelogs/",
        params={
            "min_duration_minutes": -1,
            "max_duration_minutes": 0,
            "size": 500,
        },
    )
    assert anomaly_response.status_code == 200
    assert {item["title"] for item in anomaly_response.json()["items"]} == {"Duration untimed"}
    assert anomaly_response.json()["meta"]["min_duration_minutes"] == -1

    inverted_response = http_client.get(
        "/api/v1/timelogs/",
        params={"min_duration_minutes": 60, "max_duration_minutes": 30},
    )
    assert inverted_response.status_code == 400

    negative_maximum_response = http_client.get(
        "/api/v1/timelogs/",
        params={"max_duration_minutes": -1},
    )
    assert negative_maximum_response.status_code == 400
    assert "between 0 and 4320" in negative_maximum_response.json()["detail"]

    oversized_minimum_response = http_client.get(
        "/api/v1/timelogs/",
        params={"min_duration_minutes": 2881},
    )
    assert oversized_minimum_response.status_code == 400
    assert "between -4320 and 2880" in oversized_minimum_response.json()["detail"]


def test_note_create_list_and_delete(http_client) -> None:
    create_response = http_client.post(
        "/api/v1/notes/",
        json={"content": "HTTP integration note"},
    )
    assert create_response.status_code == 200
    note_id = create_response.json()["id"]

    list_response = http_client.get("/api/v1/notes/")
    assert list_response.status_code == 200
    assert any(item["id"] == note_id for item in list_response.json()["items"])

    delete_response = http_client.delete(f"/api/v1/notes/{note_id}")
    assert delete_response.status_code == 204


def test_note_filters_and_pagination_use_real_results(http_client) -> None:
    tag_id = http_client.post(
        "/api/v1/tags/",
        json={"name": "note-pagination", "entity_type": "note"},
    ).json()["id"]
    person_id = http_client.post(
        "/api/v1/person/",
        json={"name": "Note Pagination Person"},
    ).json()["id"]
    vision_id = http_client.post(
        "/api/v1/visions/",
        json={"name": "Note pagination vision"},
    ).json()["id"]
    task_id = http_client.post(
        "/api/v1/tasks/",
        json={"vision_id": vision_id, "content": "Note pagination task"},
    ).json()["id"]
    tagged_id = http_client.post(
        "/api/v1/notes/",
        json={
            "content": "Tagged searchable note",
            "tag_ids": [tag_id],
            "person_ids": [person_id],
            "task_id": task_id,
        },
    ).json()["id"]
    untagged_id = http_client.post(
        "/api/v1/notes/",
        json={"content": "Untagged searchable note"},
    ).json()["id"]

    first_page = http_client.get("/api/v1/notes/", params={"page": 1, "size": 1})
    assert first_page.status_code == 200
    assert first_page.json()["pagination"] == {
        "page": 1,
        "size": 1,
        "total": 2,
        "pages": 2,
    }
    second_page = http_client.get("/api/v1/notes/", params={"page": 2, "size": 1})
    assert second_page.status_code == 200
    assert second_page.json()["pagination"] == {
        "page": 2,
        "size": 1,
        "total": 2,
        "pages": 2,
    }
    assert {
        first_page.json()["items"][0]["id"],
        second_page.json()["items"][0]["id"],
    } == {tagged_id, untagged_id}

    untagged = http_client.get("/api/v1/notes/", params={"untagged": "true"})
    assert untagged.status_code == 200
    assert [item["id"] for item in untagged.json()["items"]] == [untagged_id]
    assert untagged.json()["pagination"]["total"] == 1
    assert untagged.json()["meta"]["untagged"] is True

    tagged = http_client.get("/api/v1/notes/", params={"tag_id": tag_id})
    assert tagged.status_code == 200
    assert [item["id"] for item in tagged.json()["items"]] == [tagged_id]

    person_filtered = http_client.get("/api/v1/notes/", params={"person_id": person_id})
    assert person_filtered.status_code == 200
    assert [item["id"] for item in person_filtered.json()["items"]] == [tagged_id]

    task_filtered = http_client.get("/api/v1/notes/", params={"task_id": task_id})
    assert task_filtered.status_code == 200
    assert [item["id"] for item in task_filtered.json()["items"]] == [tagged_id]

    searched = http_client.get("/api/v1/notes/", params={"keyword": "searchable"})
    assert searched.status_code == 200
    assert searched.json()["pagination"]["total"] == 2


def test_resource_lists_report_true_pagination(http_client) -> None:
    for index in range(3):
        area_response = http_client.post(
            "/api/v1/areas/",
            json={"name": f"Pagination area {index}"},
        )
        assert area_response.status_code == 200
        tag_response = http_client.post(
            "/api/v1/tags/",
            json={"name": f"pagination-tag-{index}", "entity_type": "note"},
        )
        assert tag_response.status_code == 200
        vision_response = http_client.post(
            "/api/v1/visions/",
            json={"name": f"Pagination vision {index}"},
        )
        assert vision_response.status_code == 200
        person_response = http_client.post(
            "/api/v1/person/",
            json={"name": f"Pagination Person {index}"},
        )
        assert person_response.status_code == 200

    paths = ("/api/v1/areas/", "/api/v1/tags/", "/api/v1/visions/", "/api/v1/person/")
    for path in paths:
        response = http_client.get(path, params={"page": 1, "size": 2})
        assert response.status_code == 200, (path, response.text)
        assert response.json()["pagination"] == {
            "page": 1,
            "size": 2,
            "total": 3,
            "pages": 2,
        }
        second_page = http_client.get(path, params={"page": 2, "size": 2})
        assert second_page.status_code == 200, (path, second_page.text)
        assert len(second_page.json()["items"]) == 1
        assert second_page.json()["pagination"] == {
            "page": 2,
            "size": 2,
            "total": 3,
            "pages": 2,
        }


def test_validation_error_maps_to_422(http_client) -> None:
    response = http_client.post(
        "/api/v1/tasks/",
        json={"content": "missing vision_id"},
    )

    assert response.status_code == 422


def test_tag_business_error_maps_to_400(http_client) -> None:
    response = http_client.post(
        "/api/v1/tags/",
        json={"name": "invalid-entity", "entity_type": "not-a-real-entity"},
    )

    assert response.status_code == 400
    assert "not-a-real-entity" in response.json()["detail"]


def test_tag_create_list_detail_update_and_delete(http_client) -> None:
    create_response = http_client.post(
        "/api/v1/tags/",
        json={
            "name": "HTTP integration tag",
            "entity_type": "note",
            "category": "topic",
            "description": "Created over HTTP",
        },
    )
    assert create_response.status_code == 200
    tag = create_response.json()
    tag_id = tag["id"]
    assert tag["name"] == "http integration tag"
    assert tag["category"] == "topic"
    assert "person" not in tag

    list_response = http_client.get(
        "/api/v1/tags/",
        params={"page": 1, "size": 100},
    )
    assert list_response.status_code == 200
    assert any(item["id"] == tag_id for item in list_response.json()["items"])

    detail_response = http_client.get(f"/api/v1/tags/{tag_id}")
    assert detail_response.status_code == 200
    assert detail_response.json()["id"] == tag_id
    assert "person" not in detail_response.json()

    update_response = http_client.patch(
        f"/api/v1/tags/{tag_id}",
        json={"color": "#123456"},
    )
    assert update_response.status_code == 200
    assert update_response.json()["color"] == "#123456"

    second_response = http_client.post(
        "/api/v1/tags/",
        json={"name": "HTTP batch tag", "entity_type": "note"},
    )
    assert second_response.status_code == 200
    second_tag_id = second_response.json()["id"]

    batch_response = http_client.patch(
        "/api/v1/tags/batch-update",
        json={"ids": [tag_id, second_tag_id], "category": "work"},
    )
    assert batch_response.status_code == 200
    assert batch_response.json()["updated_count"] == 2
    assert all("person" not in item for item in batch_response.json()["updated_tags"])
    assert {item["category"] for item in batch_response.json()["updated_tags"]} == {"work"}

    missing_response = http_client.get(f"/api/v1/tags/{uuid.uuid4()}")
    assert missing_response.status_code == 404

    delete_response = http_client.delete(f"/api/v1/tags/{tag_id}")
    assert delete_response.status_code == 204


def test_habit_action_list_and_update(http_client) -> None:
    habit_response = http_client.post(
        "/api/v1/habits/",
        json={
            "title": "HTTP integration habit",
            "start_date": "2026-08-01",
            "duration_days": 30,
            "cadence_frequency": "daily",
            "target_per_cycle": 1,
        },
    )
    assert habit_response.status_code == 200
    habit_id = habit_response.json()["id"]

    actions_response = http_client.get(
        f"/api/v1/habits/{habit_id}/actions",
        params={"start_date": "2026-08-10", "end_date": "2026-08-12"},
    )
    assert actions_response.status_code == 200
    actions = actions_response.json()["items"]
    assert actions
    action = actions[0]
    assert set(action) == {"id", "habit_id", "action_date", "status", "notes", "linked_notes_count"}
    assert action["habit_id"] == habit_id

    update_response = http_client.patch(
        f"/api/v1/habits/{habit_id}/actions/{action['id']}",
        json={"status": "done"},
    )
    assert update_response.status_code == 200
    assert update_response.json()["status"] == "done"
    assert set(update_response.json()) == {
        "id",
        "habit_id",
        "action_date",
        "status",
        "notes",
        "linked_notes_count",
    }


def test_habit_notes_aggregate_all_actions_and_deduplicate(http_client) -> None:
    habit_id = http_client.post(
        "/api/v1/habits/",
        json={
            "title": "HTTP habit notes",
            "start_date": "2026-08-01",
            "duration_days": 30,
            "cadence_frequency": "daily",
            "target_per_cycle": 1,
        },
    ).json()["id"]
    other_habit_id = http_client.post(
        "/api/v1/habits/",
        json={
            "title": "Other HTTP habit notes",
            "start_date": "2026-08-01",
            "duration_days": 30,
            "cadence_frequency": "daily",
            "target_per_cycle": 1,
        },
    ).json()["id"]
    actions = http_client.get(
        f"/api/v1/habits/{habit_id}/actions",
        params={"start_date": "2026-08-10", "end_date": "2026-08-11"},
    ).json()["items"]
    other_action = http_client.get(
        f"/api/v1/habits/{other_habit_id}/actions",
        params={"start_date": "2026-08-10", "end_date": "2026-08-10"},
    ).json()["items"][0]

    shared_note_id = http_client.post(
        "/api/v1/notes/",
        json={
            "content": "Shared note across two actions",
            "habit_action_ids": [action["id"] for action in actions],
        },
    ).json()["id"]
    single_note_id = http_client.post(
        "/api/v1/notes/",
        json={
            "content": "Single action note",
            "habit_action_ids": [actions[0]["id"]],
        },
    ).json()["id"]
    http_client.post(
        "/api/v1/notes/",
        json={
            "content": "Other habit note",
            "habit_action_ids": [other_action["id"]],
        },
    )

    response = http_client.get(
        f"/api/v1/habits/{habit_id}/notes",
        params={"page": 1, "size": 1},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["pagination"] == {
        "page": 1,
        "size": 1,
        "total": 2,
        "pages": 2,
    }
    assert payload["meta"] == {"habit_id": habit_id}

    second_page = http_client.get(
        f"/api/v1/habits/{habit_id}/notes",
        params={"page": 2, "size": 1},
    )
    assert second_page.status_code == 200
    assert {item["id"] for item in payload["items"]} | {
        item["id"] for item in second_page.json()["items"]
    } == {shared_note_id, single_note_id}

    missing = http_client.get(f"/api/v1/habits/{uuid.uuid4()}/notes")
    assert missing.status_code == 404


def test_habit_area_association_round_trip(http_client) -> None:
    area_response = http_client.post(
        "/api/v1/areas/",
        json={"name": "HTTP habit area"},
    )
    assert area_response.status_code == 200
    area_id = area_response.json()["id"]

    create_response = http_client.post(
        "/api/v1/habits/",
        json={
            "title": "Area-linked habit",
            "start_date": "2026-08-01",
            "duration_days": 30,
            "cadence_frequency": "daily",
            "target_per_cycle": 1,
            "area_id": area_id,
        },
    )
    assert create_response.status_code == 200
    habit = create_response.json()
    assert habit["area_id"] == area_id

    overview_response = http_client.get("/api/v1/habits/overviews")
    assert overview_response.status_code == 200
    overview_habit = next(
        item["habit"]
        for item in overview_response.json()["items"]
        if item["habit"]["id"] == habit["id"]
    )
    assert overview_habit["area_id"] == area_id

    filtered_response = http_client.get(
        "/api/v1/habits/",
        params={"area_id": area_id},
    )
    assert filtered_response.status_code == 200
    filtered = filtered_response.json()
    assert {item["id"] for item in filtered["items"]} == {habit["id"]}
    assert filtered["meta"]["area_id"] == area_id

    clear_response = http_client.patch(
        f"/api/v1/habits/{habit['id']}",
        json={"area_id": None},
    )
    assert clear_response.status_code == 200
    assert clear_response.json()["area_id"] is None


def test_habit_overviews_return_derived_stats(http_client) -> None:
    today = datetime.now(UTC).date()
    start_date = today - timedelta(days=2)
    create_response = http_client.post(
        "/api/v1/habits/",
        json={
            "title": "Derived stats habit",
            "start_date": start_date.isoformat(),
            "duration_days": 3,
            "cadence_frequency": "daily",
            "target_per_cycle": 1,
        },
    )
    assert create_response.status_code == 200
    habit_id = create_response.json()["id"]

    for offset, status in enumerate(("done", "miss", "done")):
        action_response = http_client.patch(
            f"/api/v1/habits/{habit_id}/actions/by-date/{start_date + timedelta(days=offset)}",
            json={"status": status},
        )
        assert action_response.status_code == 200

    expected_stats = {
        "habit_id": habit_id,
        "total_actions": 3,
        "completed_actions": 2,
        "missed_actions": 1,
        "skipped_actions": 0,
        "progress_percentage": pytest.approx(200 / 3),
        "current_streak": 1,
        "longest_streak": 1,
    }
    overview_response = http_client.get(f"/api/v1/habits/{habit_id}/overview")
    assert overview_response.status_code == 200
    assert overview_response.json()["stats"] == expected_stats

    list_response = http_client.get(
        "/api/v1/habits/overviews",
        params={"status_filter": "active"},
    )
    assert list_response.status_code == 200
    overview = next(
        item for item in list_response.json()["items"] if item["habit"]["id"] == habit_id
    )
    assert overview["stats"] == expected_stats


def test_habit_overview_pagination_reports_filtered_total(http_client) -> None:
    today = datetime.now(UTC).date()
    area_id = http_client.post(
        "/api/v1/areas/",
        json={"name": "Paginated habits"},
    ).json()["id"]
    habit_ids = []
    for index in range(4):
        response = http_client.post(
            "/api/v1/habits/",
            json={
                "title": f"Paginated habit {index}",
                "start_date": today.isoformat(),
                "duration_days": 30,
                "cadence_frequency": "daily",
                "target_per_cycle": 1,
                "area_id": area_id,
            },
        )
        assert response.status_code == 200
        habit_ids.append(response.json()["id"])

    paused_response = http_client.patch(
        f"/api/v1/habits/{habit_ids[-1]}",
        json={"status": "paused"},
    )
    assert paused_response.status_code == 200

    first_page = http_client.get(
        "/api/v1/habits/overviews",
        params={
            "status_filter": "active",
            "area_id": area_id,
            "page": 1,
            "size": 2,
        },
    )
    assert first_page.status_code == 200
    first_payload = first_page.json()
    assert len(first_payload["items"]) == 2
    assert first_payload["pagination"] == {
        "page": 1,
        "size": 2,
        "total": 3,
        "pages": 2,
    }

    second_page = http_client.get(
        "/api/v1/habits/overviews",
        params={
            "status_filter": "active",
            "area_id": area_id,
            "page": 2,
            "size": 2,
        },
    )
    assert second_page.status_code == 200
    second_payload = second_page.json()
    assert len(second_payload["items"]) == 1
    assert second_payload["pagination"] == {
        "page": 2,
        "size": 2,
        "total": 3,
        "pages": 2,
    }
    assert {
        item["habit"]["id"] for item in first_payload["items"] + second_payload["items"]
    } == set(habit_ids[:3])


def test_habit_list_and_action_lists_report_true_pagination(http_client) -> None:
    today = datetime.now(UTC).date()
    habit_ids = []
    for index in range(3):
        response = http_client.post(
            "/api/v1/habits/",
            json={
                "title": f"Pagination habit {index}",
                "start_date": today.isoformat(),
                "duration_days": 30,
                "cadence_frequency": "daily",
                "target_per_cycle": 1,
            },
        )
        assert response.status_code == 200
        habit_ids.append(response.json()["id"])

    first_page = http_client.get("/api/v1/habits/", params={"page": 1, "size": 2})
    assert first_page.status_code == 200
    assert first_page.json()["pagination"] == {
        "page": 1,
        "size": 2,
        "total": 3,
        "pages": 2,
    }
    second_page = http_client.get("/api/v1/habits/", params={"page": 2, "size": 2})
    assert second_page.status_code == 200
    assert second_page.json()["pagination"] == {
        "page": 2,
        "size": 2,
        "total": 3,
        "pages": 2,
    }

    first_actions = http_client.get(
        f"/api/v1/habits/{habit_ids[0]}/actions",
        params={"start_date": today, "end_date": today, "size": 1},
    )
    second_actions = http_client.get(
        f"/api/v1/habits/{habit_ids[1]}/actions",
        params={"start_date": today, "end_date": today, "size": 1},
    )
    mismatched = http_client.patch(
        f"/api/v1/habits/{habit_ids[0]}/actions/{second_actions.json()['items'][0]['id']}",
        json={"status": "done"},
    )
    assert mismatched.status_code == 404
    matched = http_client.patch(
        f"/api/v1/habits/{habit_ids[0]}/actions/{first_actions.json()['items'][0]['id']}",
        json={"status": "done"},
    )
    assert matched.status_code == 200


def test_planned_events_paginate_and_reject_invalid_scope(http_client) -> None:
    for index in range(3):
        response = http_client.post(
            "/api/v1/planned-events/",
            json={
                "title": f"Pagination event {index}",
                "start_time": f"2026-10-{20 + index:02d}T02:00:00Z",
                "end_time": f"2026-10-{20 + index:02d}T03:00:00Z",
            },
        )
        assert response.status_code == 200, response.text

    first_page = http_client.get(
        "/api/v1/planned-events/raw",
        params={"page": 1, "size": 2},
    )
    assert first_page.status_code == 200
    assert first_page.json()["pagination"] == {
        "page": 1,
        "size": 2,
        "total": 3,
        "pages": 2,
    }

    event_id = first_page.json()["items"][0]["id"]
    invalid_scope = http_client.patch(
        f"/api/v1/planned-events/{event_id}",
        params={"updateType": "not-a-scope"},
        json={"title": "Must not update"},
    )
    assert invalid_scope.status_code == 422
    unchanged = http_client.get(f"/api/v1/planned-events/{event_id}")
    assert unchanged.status_code == 200
    assert unchanged.json()["title"] != "Must not update"


def test_task_status_cascade_applies_done_to_open_subtasks(http_client) -> None:
    vision_response = http_client.post(
        "/api/v1/visions/",
        json={"name": "Cascade vision"},
    )
    assert vision_response.status_code == 200
    vision_id = vision_response.json()["id"]

    parent_response = http_client.post(
        "/api/v1/tasks/",
        json={"vision_id": vision_id, "content": "Cascade parent"},
    )
    assert parent_response.status_code == 200
    parent_id = parent_response.json()["id"]

    child_response = http_client.post(
        "/api/v1/tasks/",
        json={
            "vision_id": vision_id,
            "content": "Cascade child",
            "parent_task_id": parent_id,
        },
    )
    assert child_response.status_code == 200
    child_id = child_response.json()["id"]

    blocked_response = http_client.patch(
        f"/api/v1/tasks/{parent_id}/status",
        json={"status": "done"},
    )
    assert blocked_response.status_code == 400
    assert "cannot be completed" in blocked_response.json()["detail"]

    cascaded_response = http_client.patch(
        f"/api/v1/tasks/{parent_id}/status",
        json={"status": "done", "apply_to_subtasks": True},
    )
    assert cascaded_response.status_code == 200
    assert cascaded_response.json()["status"] == "done"

    child_detail_response = http_client.get(f"/api/v1/tasks/{child_id}")
    assert child_detail_response.status_code == 200
    assert child_detail_response.json()["status"] == "done"


def test_finance_tree_copy_round_trip(http_client) -> None:
    create_response = http_client.post(
        "/api/v1/finance/trees",
        json={"name": "HTTP finance tree", "primary_currency": "USD"},
    )
    assert create_response.status_code == 200
    tree_id = create_response.json()["id"]

    node_response = http_client.post(
        f"/api/v1/finance/trees/{tree_id}/nodes",
        json={"name": "Cash"},
    )
    assert node_response.status_code == 200

    copy_response = http_client.post(
        f"/api/v1/finance/trees/{tree_id}/copy",
        json={},
    )
    assert copy_response.status_code == 200
    copy = copy_response.json()
    assert copy["id"] != tree_id
    assert copy["name"] == "HTTP finance tree Copy"
    assert copy["is_default"] is False
    assert [node["name"] for node in copy["nodes"]] == ["Cash"]

    missing_response = http_client.post(
        "/api/v1/finance/trees/ffffffff-ffff-ffff-ffff-ffffffffffff/copy",
        json={},
    )
    assert missing_response.status_code == 404


def test_area_order_round_trip(http_client) -> None:
    created_ids = [
        http_client.post(
            "/api/v1/areas/",
            json={"name": f"HTTP order area {index}"},
        ).json()["id"]
        for index in range(3)
    ]

    reordered = list(reversed(created_ids))
    response = http_client.put("/api/v1/areas/order", json=reordered)
    assert response.status_code == 204
    assert http_client.get("/api/v1/areas/order").json() == reordered


def test_health_preferences_persist_round_trip(http_client) -> None:
    height_response = http_client.put(
        "/api/v1/preferences/health.body_height_cm", json={"value": 175}
    )
    assert height_response.status_code == 200
    assert height_response.json()["value"] == 175

    unit_response = http_client.put("/api/v1/preferences/health.weight_unit", json={"value": "jin"})
    assert unit_response.status_code == 200
    assert unit_response.json()["value"] == "jin"

    font_response = http_client.put("/api/v1/preferences/appearance.font", json={"value": "serif"})
    assert font_response.status_code == 200
    assert font_response.json()["value"] == "serif"

    assert http_client.get("/api/v1/preferences/health.body_height_cm").json()["value"] == 175
    assert http_client.get("/api/v1/preferences/health.weight_unit").json()["value"] == "jin"
    assert http_client.get("/api/v1/preferences/appearance.font").json()["value"] == "serif"


def test_area_order_unknown_id_returns_404(http_client) -> None:
    response = http_client.put(
        "/api/v1/areas/order",
        json=[str(uuid.uuid4())],
    )

    assert response.status_code == 404


def test_experience_preference_lock_does_not_change_config(http_client, monkeypatch) -> None:
    from lifeos_web.routers import preferences

    writes = []
    monkeypatch.setattr(
        preferences, "set_runtime_config_value", lambda **kwargs: writes.append(kwargs)
    )
    database_path = str(db_session.get_async_engine().url).removeprefix("sqlite+aiosqlite:///")
    holder = sqlite3.connect(database_path)
    try:
        holder.execute("BEGIN IMMEDIATE")
        response = http_client.put(
            "/api/v1/preferences/visions.experience_rate_per_hour", json={"value": 120}
        )
        assert response.status_code == 503
        assert response.headers["retry-after"] == "1"
        assert writes == []
    finally:
        holder.rollback()
        holder.close()


def test_area_order_database_locked_returns_503_without_replay(
    http_client,
    monkeypatch,
) -> None:
    from lifeos_web import routers

    area_id = http_client.post(
        "/api/v1/areas/",
        json={"name": "Locked retry area"},
    ).json()["id"]
    attempts = {"count": 0}

    async def flaky_reorder(session, *, order):
        attempts["count"] += 1
        raise OperationalError(
            "UPDATE areas SET display_order=?",
            {},
            Exception("(sqlite3.OperationalError) database is locked"),
        )

    monkeypatch.setattr(
        routers.areas.area_services,
        "reorder_areas",
        flaky_reorder,
    )

    response = http_client.put("/api/v1/areas/order", json=[area_id])

    assert response.status_code == 503
    assert response.headers.get("retry-after") == "1"
    assert attempts["count"] == 1


def test_area_order_non_lock_operational_error_is_not_mapped_to_503(
    http_client,
    monkeypatch,
) -> None:
    from lifeos_web import routers

    area_id = http_client.post(
        "/api/v1/areas/",
        json={"name": "Broken database area"},
    ).json()["id"]

    async def broken_reorder(session, *, order):
        raise OperationalError(
            "UPDATE areas SET display_order=?",
            {},
            Exception("disk I/O error"),
        )

    monkeypatch.setattr(
        routers.areas.area_services,
        "reorder_areas",
        broken_reorder,
    )

    with pytest.raises(OperationalError, match="disk I/O error"):
        http_client.put("/api/v1/areas/order", json=[area_id])


@pytest.mark.parametrize("sqlstate", ["40001", "40P01", "55P03"])
def test_area_order_postgres_lock_sqlstates_are_retryable(sqlstate: str) -> None:
    from lifeos_web.db_errors import is_lock_contention_error

    class PostgreSQLLockError(Exception):
        def __init__(self, code: str) -> None:
            super().__init__("PostgreSQL operation failed")
            self.sqlstate = code

    original = PostgreSQLLockError(sqlstate)
    error = OperationalError("UPDATE areas", {}, original)

    assert is_lock_contention_error(error)


def test_area_order_recovers_after_transient_lock(
    http_client,
    monkeypatch,
) -> None:
    from lifeos_web import routers

    area_id = http_client.post(
        "/api/v1/areas/",
        json={"name": "Recovered area"},
    ).json()["id"]
    original_reorder = routers.areas.area_services.reorder_areas
    attempts = {"count": 0}

    async def flaky_once(session, *, order):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise OperationalError(
                "UPDATE areas SET display_order=?",
                {},
                Exception("(sqlite3.OperationalError) database is locked"),
            )
        await original_reorder(session, order=order)

    monkeypatch.setattr(
        routers.areas.area_services,
        "reorder_areas",
        flaky_once,
    )

    response = http_client.put("/api/v1/areas/order", json=[area_id])

    assert response.status_code == 503
    assert attempts["count"] == 1
    response = http_client.put("/api/v1/areas/order", json=[area_id])
    assert response.status_code == 204
    assert attempts["count"] == 2
    assert http_client.get("/api/v1/areas/order").json() == [area_id]


def test_area_order_database_locked_by_raw_connection_returns_503(
    http_client,
    monkeypatch,
) -> None:
    first_id = http_client.post(
        "/api/v1/areas/",
        json={"name": "Raw locked area A"},
    ).json()["id"]
    second_id = http_client.post(
        "/api/v1/areas/",
        json={"name": "Raw locked area B"},
    ).json()["id"]

    database_url = str(db_session.get_async_engine().url)
    database_path = database_url.removeprefix("sqlite+aiosqlite:///")
    lock_holder = sqlite3.connect(database_path, timeout=0.1)
    lock_holder.execute("PRAGMA busy_timeout=0")
    try:
        lock_holder.execute("BEGIN IMMEDIATE")
        lock_holder.execute(
            "UPDATE areas SET display_order=display_order WHERE id=?",
            (first_id,),
        )
        response = http_client.put(
            "/api/v1/areas/order",
            json=[second_id, first_id],
        )

        assert response.status_code == 503
        assert response.headers.get("retry-after") == "1"
    finally:
        lock_holder.rollback()
        lock_holder.close()


def test_note_batch_update_replaces_content_across_notes(http_client) -> None:
    first_id = http_client.post(
        "/api/v1/notes/",
        json={"content": "alpha bravo alpha"},
    ).json()["id"]
    untouched_id = http_client.post(
        "/api/v1/notes/",
        json={"content": "charlie"},
    ).json()["id"]
    missing_id = str(uuid.uuid4())

    response = http_client.post(
        "/api/v1/notes/batch-update",
        json={
            "note_ids": [first_id, untouched_id, missing_id],
            "content": {"find_text": "alpha", "replace_text": "delta"},
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["updated_count"] == 1
    assert body["replacement_count"] == 2
    assert body["unchanged_ids"] == [untouched_id]
    assert body["failed_ids"] == [missing_id]
    assert len(body["errors"]) == 1

    updated = http_client.get("/api/v1/notes/", params={"keyword": "delta"})
    assert [item["content"] for item in updated.json()["items"]] == ["delta bravo delta"]

    blank_find = http_client.post(
        "/api/v1/notes/batch-update",
        json={"note_ids": [first_id], "content": {"find_text": "   "}},
    )
    assert blank_find.status_code == 400
    assert blank_find.json()["detail"] == "Find text must not be empty"


def test_note_batch_delete_reports_partial_failures(http_client) -> None:
    first_id = http_client.post(
        "/api/v1/notes/",
        json={"content": "Batch delete one"},
    ).json()["id"]
    second_id = http_client.post(
        "/api/v1/notes/",
        json={"content": "Batch delete two"},
    ).json()["id"]
    missing_id = str(uuid.uuid4())

    response = http_client.post(
        "/api/v1/notes/batch-delete",
        json={"note_ids": [first_id, missing_id, second_id]},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["deleted_count"] == 2
    assert body["failed_ids"] == [missing_id]
    assert len(body["errors"]) == 1

    remaining = http_client.get("/api/v1/notes/")
    assert remaining.json()["pagination"]["total"] == 0


def test_note_batch_create_reports_partial_failures(http_client) -> None:
    tag_id = http_client.post(
        "/api/v1/tags/",
        json={"name": "batch-create-tag", "entity_type": "note"},
    ).json()["id"]

    response = http_client.post(
        "/api/v1/notes/batch-create",
        json={
            "notes": [
                {"content": "first batch note"},
                {"content": "   "},
                {"content": "third batch note"},
            ],
            "tag_ids": [tag_id],
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["created_count"] == 2
    assert body["failed_count"] == 1
    assert [note["content"] for note in body["created_notes"]] == [
        "first batch note",
        "third batch note",
    ]
    assert all(tag_id in [tag["id"] for tag in note["tags"]] for note in body["created_notes"])
    assert body["failed_items"] == [
        {
            "index": 1,
            "content_preview": "   ",
            "error": "Note content must not be empty.",
        }
    ]

    listed = http_client.get("/api/v1/notes/", params={"keyword": "batch note"})
    assert listed.json()["pagination"]["total"] == 2


def test_task_person_links_are_persisted_and_replaceable(http_client) -> None:
    vision_id = http_client.post(
        "/api/v1/visions/",
        json={"name": "Person-linked tasks vision"},
    ).json()["id"]
    first_person_id = http_client.post(
        "/api/v1/person/",
        json={"name": "Task owner one"},
    ).json()["id"]
    second_person_id = http_client.post(
        "/api/v1/person/",
        json={"name": "Task owner two"},
    ).json()["id"]

    create_response = http_client.post(
        "/api/v1/tasks/",
        json={
            "vision_id": vision_id,
            "content": "Person-linked task",
            "person_ids": [first_person_id],
        },
    )
    assert create_response.status_code == 200
    created = create_response.json()
    task_id = created["id"]
    assert [person["id"] for person in created["person"]] == [first_person_id]

    detail_response = http_client.get(f"/api/v1/tasks/{task_id}")
    assert detail_response.status_code == 200
    assert [person["id"] for person in detail_response.json()["person"]] == [first_person_id]

    replace_response = http_client.patch(
        f"/api/v1/tasks/{task_id}",
        json={"person_ids": [second_person_id]},
    )
    assert replace_response.status_code == 200
    assert [person["id"] for person in replace_response.json()["person"]] == [second_person_id]

    untouched_response = http_client.patch(
        f"/api/v1/tasks/{task_id}",
        json={"content": "Renamed person-linked task"},
    )
    assert untouched_response.status_code == 200
    assert [person["id"] for person in untouched_response.json()["person"]] == [second_person_id]

    clear_response = http_client.patch(
        f"/api/v1/tasks/{task_id}",
        json={"person_ids": []},
    )
    assert clear_response.status_code == 200
    assert clear_response.json()["person"] == []

    unknown_person_response = http_client.post(
        "/api/v1/tasks/",
        json={
            "vision_id": vision_id,
            "content": "Task with unknown person",
            "person_ids": [str(uuid.uuid4())],
        },
    )
    assert unknown_person_response.status_code == 400
    assert "Unknown target IDs" in unknown_person_response.json()["detail"]


def test_completing_habit_keeps_action_on_inclusive_range_endpoint_day(http_client) -> None:
    today = datetime.now(UTC).date()
    start_date = today - timedelta(days=3)
    habit_id = http_client.post(
        "/api/v1/habits/",
        json={
            "title": "Habit completed through the web form",
            "start_date": start_date.isoformat(),
            "duration_days": 30,
            "cadence_frequency": "daily",
            "target_per_cycle": 1,
        },
    ).json()["id"]

    range_params = {
        "start_date": start_date.isoformat(),
        "end_date": today.isoformat(),
        "reference_date": today.isoformat(),
    }
    actions = http_client.get("/api/v1/habits/actions", params=range_params).json()["items"]
    today_action = next(action for action in actions if action["action_date"] == today.isoformat())

    # The Web edit form submits the schedule together with the new status, so
    # the update reconciles the schedule against the occurrence window.
    update_response = http_client.patch(
        f"/api/v1/habits/{habit_id}",
        json={"status": "completed", "duration_days": 30},
    )
    assert update_response.status_code == 200
    assert update_response.json()["status"] == "completed"

    refreshed_actions = http_client.get(
        "/api/v1/habits/actions",
        params=range_params,
    ).json()["items"]
    assert any(action["id"] == today_action["id"] for action in refreshed_actions)

    note_response = http_client.post(
        "/api/v1/notes/",
        json={
            "content": "Completion day reflection",
            "habit_action_ids": [today_action["id"]],
        },
    )
    assert note_response.status_code == 200
    assert note_response.json()["habit_actions"][0]["id"] == today_action["id"]
