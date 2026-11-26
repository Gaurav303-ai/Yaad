"""Tests for background-safe, idempotent meeting processing."""

import time
from datetime import UTC, date, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from google.genai.errors import ServerError
import pytest

from app.core.schemas import Conflict, Item, MeetingExtraction, TranscriptSegment
from app.main import app
from app.routers import meetings as meeting_routes
from app.routers.meetings import get_supabase_client

MEETING_ID = UUID("00000000-0000-0000-0000-000000000010")
PRIYA_ID = UUID("00000000-0000-0000-0000-000000000001")
RAHUL_ID = UUID("00000000-0000-0000-0000-000000000002")


class FakeQuery:
    """Subset of the Supabase query builder used by meeting processing."""

    def __init__(self, client: "FakeSupabase", table_name: str) -> None:
        self.client = client
        self.table_name = table_name
        self.filters: dict[str, object] = {}
        self.inserted_values: list[dict[str, object]] | None = None
        self.updated_values: dict[str, object] | None = None
        self.upserted_values: list[dict[str, object]] | None = None
        self.upsert_conflict_columns: list[str] = []
        self.selected_columns = ""

    def select(self, columns: str) -> "FakeQuery":
        self.selected_columns = columns
        return self

    def order(self, _: str) -> "FakeQuery":
        return self

    def eq(self, column: str, value: object) -> "FakeQuery":
        self.filters[column] = value
        return self

    def in_(self, column: str, values: list[str]) -> "FakeQuery":
        self.filters[column] = values
        return self

    def insert(self, values: dict[str, object] | list[dict[str, object]]) -> "FakeQuery":
        self.inserted_values = values if isinstance(values, list) else [values]
        return self

    def upsert(
        self,
        values: list[dict[str, object]],
        *,
        on_conflict: str,
    ) -> "FakeQuery":
        self.upserted_values = values
        self.upsert_conflict_columns = on_conflict.split(",")
        return self

    def update(self, values: dict[str, object]) -> "FakeQuery":
        self.updated_values = values
        return self

    def _matches(self, row: dict[str, object]) -> bool:
        return all(
            row.get(column) in value if isinstance(value, list) else row.get(column) == value
            for column, value in self.filters.items()
        )

    async def execute(self) -> SimpleNamespace:
        if self.table_name == "members":
            return SimpleNamespace(data=self.client.members)
        if self.table_name == "meetings":
            rows = [meeting for meeting in self.client.meetings if self._matches(meeting)]
            if self.updated_values is not None:
                for row in rows:
                    row.update(self.updated_values)
                if self.selected_columns == "id":
                    return SimpleNamespace(data=[{"id": row["id"]} for row in rows])
                return SimpleNamespace(data=rows)
            return SimpleNamespace(data=rows)
        if self.table_name == "conflicts":
            return SimpleNamespace(
                data=[row for row in self.client.conflicts if self._matches(row)]
            )
        if self.table_name not in {"segments", "items"}:
            raise AssertionError(f"Unexpected table: {self.table_name}")

        rows = self.client.saved_rows[self.table_name]
        if self.updated_values is not None:
            matched_rows = [row for row in rows if self._matches(row)]
            for row in matched_rows:
                row.update(self.updated_values)
            return SimpleNamespace(data=matched_rows)
        if self.inserted_values is not None:
            values = self.inserted_values
            if self.table_name == "items":
                values = [
                    {**value, "id": str(uuid4()), "status": "pending"}
                    for value in values
                ]
            rows.extend(values)
            return SimpleNamespace(data=values)
        if self.upserted_values is not None:
            for value in self.upserted_values:
                existing = next(
                    (
                        row
                        for row in rows
                        if all(
                            row.get(column) == value.get(column)
                            for column in self.upsert_conflict_columns
                        )
                    ),
                    None,
                )
                if existing is None:
                    rows.append(value)
                else:
                    existing.update(value)
            return SimpleNamespace(data=rows)
        return SimpleNamespace(data=[row for row in rows if self._matches(row)])


class FakeSupabase:
    """In-memory database test double for meeting processing."""

    def __init__(self) -> None:
        self.members = [
            {"id": str(PRIYA_ID), "name": "Priya", "aliases": ["Priya"]},
            {"id": str(RAHUL_ID), "name": "Rahul", "aliases": ["Rahul"]},
        ]
        self.meetings: list[dict[str, object]] = [
            {
                "id": str(MEETING_ID),
                "title": "Weekly plan",
                "meeting_date": "2026-10-12",
                "attendees": [str(PRIYA_ID), str(RAHUL_ID)],
                "raw_transcript": "Priya: We will launch on 30 November.",
                "status": "ingested",
                "processing_stage": None,
                "processing_error": None,
                "processing_payload": None,
                "created_at": datetime.now(UTC).isoformat(),
            }
        ]
        self.saved_rows: dict[str, list[dict[str, object]]] = {
            "segments": [],
            "items": [],
        }
        self.conflicts: list[dict[str, object]] = []

    def table(self, table_name: str) -> FakeQuery:
        return FakeQuery(self, table_name)


def _extraction() -> MeetingExtraction:
    return MeetingExtraction(
        meeting_date=date(2026, 10, 12),
        segments=[
            TranscriptSegment(
                speaker="Priya",
                text="We will launch on 30 November.",
                order=0,
            )
        ],
        items=[
            Item(
                type="decision",
                topic="Launch date",
                text="Launch on 30 November.",
                owner_name="Priya",
                deadline_expression="30 November",
                deadline=datetime(2026, 11, 30, tzinfo=UTC),
                confidence=0.95,
                source_quote="We will launch on 30 November.",
                speaker="Priya",
            ),
            Item(
                type="intent",
                topic="Second vendor",
                text="Consider a second vendor.",
                owner_name="Rahul",
                confidence=0.8,
                source_quote="Maybe we should look at a second vendor.",
                speaker="Rahul",
            ),
        ],
    )


def _install_fake_supabase(supabase: FakeSupabase) -> None:
    app.dependency_overrides[get_supabase_client] = lambda: supabase  # type: ignore[return-value]


def _wait_for_status(client: TestClient, expected: str) -> dict[str, object]:
    for _ in range(100):
        response = client.get(f"/api/meetings/{MEETING_ID}/processing")
        assert response.status_code == 200
        current = response.json()
        if current["status"] == expected:
            return current
        time.sleep(0.01)
    raise AssertionError(f"Meeting did not reach status {expected!r}.")


def test_processing_continues_after_replay_disconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A closed replay stream does not cancel the independently scheduled job."""
    supabase = FakeSupabase()
    extraction = _extraction()

    async def fake_orchestrate(*_: object) -> MeetingExtraction:
        import asyncio

        await asyncio.sleep(0.2)
        return extraction

    async def fake_detect_conflicts(*_: object) -> list[Conflict]:
        return []

    monkeypatch.setattr(meeting_routes, "orchestrate", fake_orchestrate)
    monkeypatch.setattr(meeting_routes, "detect_conflicts", fake_detect_conflicts)
    _install_fake_supabase(supabase)

    try:
        with TestClient(app) as client:
            with client.stream("GET", f"/api/meetings/{MEETING_ID}/replay") as response:
                assert response.status_code == 200
                lines = response.iter_lines()
                assert next(lines).startswith("event: agent")
                assert next(lines).startswith("data:")

            state = _wait_for_status(client, "review")
            details = client.get(f"/api/meetings/{MEETING_ID}").json()
    finally:
        app.dependency_overrides.pop(get_supabase_client, None)

    assert state["stage"] == "complete"
    assert details["meeting"]["status"] == "review"
    assert len(details["segments"]) == 1
    assert len(details["items"]) == 2
    assert len(supabase.saved_rows["items"]) == 2


def test_failed_conflict_check_retries_without_duplicate_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 503 leaves a resumable state and retry reuses persisted extraction rows."""
    supabase = FakeSupabase()
    extraction = _extraction()
    extraction_calls = 0
    conflict_calls = 0

    async def fake_orchestrate(*_: object) -> MeetingExtraction:
        nonlocal extraction_calls
        extraction_calls += 1
        return extraction

    async def fake_detect_conflicts(*_: object) -> list[Conflict]:
        nonlocal conflict_calls
        conflict_calls += 1
        if conflict_calls == 1:
            raise ServerError(503, {"message": "temporary capacity issue"})
        return []

    monkeypatch.setattr(meeting_routes, "orchestrate", fake_orchestrate)
    monkeypatch.setattr(meeting_routes, "detect_conflicts", fake_detect_conflicts)
    _install_fake_supabase(supabase)

    try:
        with TestClient(app) as client:
            failed_stream = client.get(f"/api/meetings/{MEETING_ID}/replay")
            assert failed_stream.status_code == 200
            assert "event: error" in failed_stream.text
            assert "HTTP 503" in failed_stream.text
            failed_state = client.get(f"/api/meetings/{MEETING_ID}/processing").json()
            assert failed_state["status"] == "failed"
            assert failed_state["stage"] == "checking_conflicts"

            completed_stream = client.get(f"/api/meetings/{MEETING_ID}/replay")
            assert completed_stream.status_code == 200
            assert "event: complete" in completed_stream.text
            details = client.get(f"/api/meetings/{MEETING_ID}").json()
    finally:
        app.dependency_overrides.pop(get_supabase_client, None)

    assert details["meeting"]["status"] == "review"
    assert len(details["items"]) == 2
    assert len(supabase.saved_rows["items"]) == 2
    assert len(supabase.saved_rows["segments"]) == 1
    assert extraction_calls == 1
    assert conflict_calls == 2


def test_replaying_completed_meeting_does_not_add_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A repeat replay returns stored results without restarting completed work."""
    supabase = FakeSupabase()
    extraction = _extraction()
    extraction_calls = 0

    async def fake_orchestrate(*_: object) -> MeetingExtraction:
        nonlocal extraction_calls
        extraction_calls += 1
        return extraction

    async def fake_detect_conflicts(*_: object) -> list[Conflict]:
        return []

    monkeypatch.setattr(meeting_routes, "orchestrate", fake_orchestrate)
    monkeypatch.setattr(meeting_routes, "detect_conflicts", fake_detect_conflicts)
    _install_fake_supabase(supabase)

    try:
        with TestClient(app) as client:
            first = client.get(f"/api/meetings/{MEETING_ID}/replay")
            second = client.get(f"/api/meetings/{MEETING_ID}/replay")
    finally:
        app.dependency_overrides.pop(get_supabase_client, None)

    assert "event: complete" in first.text
    assert "event: complete" in second.text
    assert len(supabase.saved_rows["items"]) == 2
    assert extraction_calls == 1
