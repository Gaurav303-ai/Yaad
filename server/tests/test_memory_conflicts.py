"""Tests for structured decision-memory matching and embedding fallback."""

import asyncio
from datetime import date
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.agents import conflict, memory
from app.agents.memory import topics_related
from app.core import embeddings
from app.core.schemas import Decision


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        ("Vendor installment 2", "Vendor installment 2 payment", True),
        ("Weekly demo schedule", "Weekly demo to Thursdays at 4 pm", True),
        ("Launch date", "Launch schedule", True),
        ("Vendor installment 1", "Vendor installment 2", False),
        ("Press note", "Login bug", False),
    ],
)
def test_structured_topic_filter(first: str, second: str, expected: bool) -> None:
    """Topic filtering retains cross-meeting concepts but separates distinct commitments."""
    assert topics_related(first, second) is expected


def test_embedding_lookup_falls_back_when_voyage_key_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing optional Voyage credentials select structured topic matching."""
    monkeypatch.setattr(embeddings.settings, "embeddings_provider", "voyage")
    monkeypatch.setattr(embeddings.settings, "voyage_api_key", None)

    assert asyncio.run(embeddings.embed_text("Weekly demo schedule")) is None


def test_memory_topic_filter_does_not_infer_conflicts_from_shared_generic_words() -> None:
    """A generic shared term alone is not sufficient to compare two decisions."""
    assert not topics_related("Paid ads policy", "Ads launch timing")


class _MemoryQuery:
    """Small in-memory query double for decision and conflict writes."""

    def __init__(self, client: "_MemorySupabase", table_name: str) -> None:
        self.client = client
        self.table_name = table_name
        self.filters: dict[str, str] = {}
        self.inserted_values: dict[str, object] | None = None
        self.updated_values: dict[str, object] | None = None

    def select(self, _: str) -> "_MemoryQuery":
        return self

    def eq(self, column: str, value: str) -> "_MemoryQuery":
        self.filters[column] = value
        return self

    def insert(self, values: dict[str, object]) -> "_MemoryQuery":
        self.inserted_values = values
        return self

    def update(self, values: dict[str, object]) -> "_MemoryQuery":
        self.updated_values = values
        return self

    async def execute(self) -> SimpleNamespace:
        rows = self.client.rows[self.table_name]
        if self.inserted_values is not None:
            row = {
                **self.inserted_values,
                "id": str(uuid4()),
                "status": "active" if self.table_name == "decisions" else None,
                "supersedes_id": None,
                "resolution": None,
            }
            rows.append(row)
            return SimpleNamespace(data=[row])
        matched = [
            row
            for row in rows
            if all(row.get(column) == value for column, value in self.filters.items())
        ]
        if self.updated_values is not None:
            for row in matched:
                row.update(self.updated_values)
        return SimpleNamespace(data=matched)


class _MemorySupabase:
    """Decision/conflict table storage for idempotency tests."""

    def __init__(self) -> None:
        self.rows: dict[str, list[dict[str, object]]] = {
            "decisions": [],
            "conflicts": [],
        }

    def table(self, table_name: str) -> _MemoryQuery:
        return _MemoryQuery(self, table_name)


def _decision(
    *,
    meeting_id: UUID,
    topic: str = "Launch date",
    quote: str = "We will launch on 30 November.",
) -> Decision:
    return Decision(
        topic=topic,
        statement="Launch on 30 November.",
        meeting_id=meeting_id,
        meeting_date=date(2026, 10, 12),
        source_quote=quote,
        speaker="Priya",
    )


def test_update_memory_reuses_decision_and_preserves_its_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replaying the same meeting decision updates one row without resetting status."""
    supabase = _MemorySupabase()

    async def no_embedding(text: str, *, input_type: str) -> None:
        assert text
        assert input_type in {"query", "document"}
        return None

    monkeypatch.setattr(memory, "embed_text", no_embedding)
    decision = _decision(meeting_id=UUID("00000000-0000-0000-0000-000000000010"))

    first = asyncio.run(memory.update_memory(supabase, decision))  # type: ignore[arg-type]
    supabase.rows["decisions"][0]["status"] = "superseded"
    second = asyncio.run(memory.update_memory(supabase, decision))  # type: ignore[arg-type]

    assert first.id == second.id
    assert len(supabase.rows["decisions"]) == 1
    assert supabase.rows["decisions"][0]["status"] == "superseded"


def test_detect_conflicts_reuses_conflict_and_preserves_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retrying comparison cannot duplicate or erase a human conflict resolution."""
    supabase = _MemorySupabase()
    meeting_id = UUID("00000000-0000-0000-0000-000000000011")
    current = _decision(meeting_id=meeting_id)
    earlier = _decision(
        meeting_id=UUID("00000000-0000-0000-0000-000000000012"),
        quote="The launch is planned for 20 November.",
    ).model_copy(update={"id": UUID("00000000-0000-0000-0000-000000000013")})
    item_id = UUID("00000000-0000-0000-0000-000000000014")
    persisted_decision_id = UUID("00000000-0000-0000-0000-000000000015")

    async def related_decisions(*_: object) -> list[Decision]:
        return [earlier]

    async def compare(*_: object) -> conflict._ConflictAssessment:
        return conflict._ConflictAssessment(
            label="contradiction",
            explanation="The committed launch date changed.",
        )

    async def save_memory(*_: object) -> Decision:
        return current.model_copy(update={"id": persisted_decision_id})

    monkeypatch.setattr(conflict, "find_related_decisions", related_decisions)
    monkeypatch.setattr(conflict, "compare_decisions", compare)
    monkeypatch.setattr(conflict, "update_memory", save_memory)

    asyncio.run(conflict.detect_conflicts(supabase, item_id, current))  # type: ignore[arg-type]
    supabase.rows["conflicts"][0]["resolution"] = "keep_new"
    asyncio.run(conflict.detect_conflicts(supabase, item_id, current))  # type: ignore[arg-type]

    assert len(supabase.rows["conflicts"]) == 1
    assert supabase.rows["conflicts"][0]["resolution"] == "keep_new"
