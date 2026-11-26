"""Meeting creation and listing API routes."""

import asyncio
import hashlib
import json
import logging
from datetime import UTC, date, datetime
from typing import Annotated, Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from google.genai import errors as genai_errors
from postgrest.exceptions import APIError
from supabase import AsyncClient
from starlette.responses import StreamingResponse

from app.agents.conflict import detect_conflicts
from app.agents.ingest import ingest_transcript
from app.agents.orchestrator import orchestrate
from app.core.schemas import (
    Conflict,
    Decision,
    Item,
    MeetingExtraction,
    TeamMember,
    TranscriptSegment,
)

router = APIRouter(prefix="/meetings", tags=["meetings"])
logger = logging.getLogger(__name__)


class MeetingCreate(BaseModel):
    """Payload for recording a labelled meeting transcript."""

    model_config = ConfigDict(str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=200)
    meeting_date: date
    attendees: list[str] = Field(default_factory=list)
    raw_transcript: str = Field(min_length=1)


class MeetingResponse(BaseModel):
    """Meeting representation returned to the client."""

    id: UUID
    title: str
    meeting_date: date
    attendees: list[str]
    raw_transcript: str
    status: str
    processing_stage: str | None = None
    processing_error: str | None = None
    created_at: datetime


class _MemberRow(BaseModel):
    """Subset of member data needed to resolve attendee names."""

    id: UUID
    name: str
    aliases: list[str] = Field(default_factory=list)


class _MeetingRow(BaseModel):
    """Database representation used by the meetings API."""

    id: UUID
    title: str
    meeting_date: date
    attendees: list[UUID]
    raw_transcript: str
    status: str
    processing_stage: str | None = None
    processing_error: str | None = None
    created_at: datetime


class _StoredMeeting(BaseModel):
    """Meeting fields required by the extraction and memory pipeline."""

    id: UUID
    meeting_date: date
    raw_transcript: str
    status: str
    processing_stage: str | None = None
    processing_error: str | None = None
    processing_payload: dict[str, object] | None = None


class _InsertedItem(BaseModel):
    """Generated database identifier for a persisted extracted item."""

    id: UUID


class MeetingItemResponse(BaseModel):
    """Persisted extraction item with its resolved owner."""

    id: UUID
    meeting_id: UUID
    type: Literal["decision", "action", "intent"]
    topic: str
    text: str
    owner_name: str | None
    deadline: datetime | None
    confidence: float | None
    source_quote: str
    speaker: str | None
    status: str


class MeetingProcessingStatus(BaseModel):
    """Current processing state safe for clients to poll or reconnect to."""

    meeting_id: UUID
    status: Literal["ingested", "processing", "review", "complete", "failed"]
    stage: str | None
    error: str | None


class MeetingDetailResponse(BaseModel):
    """Meeting record plus its stored transcript segments and items."""

    meeting: MeetingResponse
    segments: list[TranscriptSegment]
    items: list[MeetingItemResponse]


class _StoredSegment(BaseModel):
    """Database transcript segment."""

    speaker: str
    text: str
    segment_order: int


class _StoredItem(BaseModel):
    """Database extraction item used in meeting details."""

    id: UUID
    type: Literal["decision", "action", "intent"]
    topic: str
    text: str
    owner_id: UUID | None
    deadline: datetime | None
    confidence: float | None
    source_quote: str
    speaker: str | None
    status: str


class _ExistingItem(BaseModel):
    """Existing row identity used to update an extraction without duplicating it."""

    id: UUID
    processing_key: str
    status: str


def get_supabase_client(request: Request) -> AsyncClient:
    """Return the application-scoped admin client."""
    client = getattr(request.app.state, "supabase_admin", None)
    if not isinstance(client, AsyncClient):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Supabase is not available yet. Check server startup configuration.",
        )
    return client


SupabaseDependency = Annotated[AsyncClient, Depends(get_supabase_client)]
member_rows = TypeAdapter(list[_MemberRow])
meeting_rows = TypeAdapter(list[_MeetingRow])
stored_meeting_rows = TypeAdapter(list[_StoredMeeting])
inserted_item_rows = TypeAdapter(list[_InsertedItem])
stored_segments = TypeAdapter(list[_StoredSegment])
stored_items = TypeAdapter(list[_StoredItem])
existing_items = TypeAdapter(list[_ExistingItem])


def _meeting_response(row: _MeetingRow, member_names: dict[UUID, str]) -> MeetingResponse:
    unknown_member_ids = [member_id for member_id in row.attendees if member_id not in member_names]
    if unknown_member_ids:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="A meeting references attendees missing from the team roster.",
        )
    return MeetingResponse(
        id=row.id,
        title=row.title,
        meeting_date=row.meeting_date,
        attendees=[member_names[member_id] for member_id in row.attendees],
        raw_transcript=row.raw_transcript,
        status=row.status,
        processing_stage=row.processing_stage,
        processing_error=row.processing_error,
        created_at=row.created_at,
    )


@router.get("", response_model=list[MeetingResponse])
async def list_meetings(supabase: SupabaseDependency) -> list[MeetingResponse]:
    """Return meetings ordered by meeting date, newest first."""
    try:
        meetings_response = await (
            supabase.table("meetings")
            .select(
                "id,title,meeting_date,attendees,raw_transcript,status,"
                "processing_stage,processing_error,created_at"
            )
            .order("meeting_date", desc=True)
            .execute()
        )
        members_response = await supabase.table("members").select("id,name").execute()
    except APIError as error:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Supabase could not load meetings: {error.message}",
        ) from error
    except httpx.HTTPError as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not connect to Supabase. Verify SUPABASE_URL and network access.",
        ) from error

    meetings = meeting_rows.validate_python(meetings_response.data)
    members = member_rows.validate_python(members_response.data)
    member_names = {member.id: member.name for member in members}
    return [_meeting_response(meeting, member_names) for meeting in meetings]


@router.post("", response_model=MeetingResponse, status_code=status.HTTP_201_CREATED)
async def create_meeting(
    payload: MeetingCreate,
    supabase: SupabaseDependency,
) -> MeetingResponse:
    """Store a meeting and resolve its attendee names against the seeded team."""
    try:
        members_response = await supabase.table("members").select("id,name").execute()
        members = member_rows.validate_python(members_response.data)
        members_by_name = {member.name.casefold(): member for member in members}

        attendee_names = list(dict.fromkeys(name.strip() for name in payload.attendees))
        unknown_names = [name for name in attendee_names if name.casefold() not in members_by_name]
        if unknown_names:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Unknown attendees: {', '.join(unknown_names)}.",
            )

        attendee_members = [members_by_name[name.casefold()] for name in attendee_names]
        inserted = await (
            supabase.table("meetings")
            .insert(
                {
                    "title": payload.title,
                    "meeting_date": payload.meeting_date.isoformat(),
                    "attendees": [str(member.id) for member in attendee_members],
                    "raw_transcript": payload.raw_transcript,
                }
            )
            .execute()
        )
    except APIError as error:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Supabase could not save the meeting: {error.message}",
        ) from error
    except httpx.HTTPError as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not connect to Supabase. Verify SUPABASE_URL and network access.",
        ) from error

    inserted_rows = meeting_rows.validate_python(inserted.data)
    if len(inserted_rows) != 1:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Supabase did not return the saved meeting.",
        )
    member_names = {member.id: member.name for member in attendee_members}
    return _meeting_response(inserted_rows[0], member_names)


@router.get("/{meeting_id}", response_model=MeetingDetailResponse)
async def get_meeting(
    meeting_id: UUID,
    supabase: SupabaseDependency,
) -> MeetingDetailResponse:
    """Return one meeting with its saved segments and extraction items."""
    try:
        meeting_response = await (
            supabase.table("meetings")
            .select(
                "id,title,meeting_date,attendees,raw_transcript,status,"
                "processing_stage,processing_error,created_at"
            )
            .eq("id", str(meeting_id))
            .execute()
        )
        meetings = meeting_rows.validate_python(meeting_response.data)
        if not meetings:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Meeting not found.",
            )
        meeting = meetings[0]
        segment_response = await (
            supabase.table("segments")
            .select("speaker,text,segment_order")
            .eq("meeting_id", str(meeting_id))
            .order("segment_order")
            .execute()
        )
        item_response = await (
            supabase.table("items")
            .select(
                "id,type,topic,text,owner_id,deadline,confidence,source_quote,speaker,status"
            )
            .eq("meeting_id", str(meeting_id))
            .order("created_at")
            .execute()
        )
        members_response = await supabase.table("members").select("id,name").execute()
    except APIError as error:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Supabase could not load meeting details: {error.message}",
        ) from error
    except httpx.HTTPError as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not connect to Supabase while loading meeting details.",
        ) from error

    members = member_rows.validate_python(members_response.data)
    member_names = {member.id: member.name for member in members}
    segments = stored_segments.validate_python(segment_response.data)
    items = stored_items.validate_python(item_response.data)
    return MeetingDetailResponse(
        meeting=_meeting_response(meeting, member_names),
        segments=[
            TranscriptSegment(speaker=row.speaker, text=row.text, order=row.segment_order)
            for row in segments
        ],
        items=[
            MeetingItemResponse(
                id=item.id,
                meeting_id=meeting_id,
                type=item.type,
                topic=item.topic,
                text=item.text,
                owner_name=member_names.get(item.owner_id) if item.owner_id else None,
                deadline=item.deadline,
                confidence=item.confidence,
                source_quote=item.source_quote,
                speaker=item.speaker,
                status=item.status,
            )
            for item in items
        ],
    )


def _item_processing_key(meeting_id: UUID, item: Item) -> str:
    """Return the deterministic database key used to make item writes retry-safe."""
    key_material = (
        f"{meeting_id}\x1f{item.type}\x1f{item.topic}\x1f"
        f"{item.speaker or ''}\x1f{item.source_quote}"
    )
    return hashlib.md5(key_material.encode("utf-8"), usedforsecurity=False).hexdigest()


async def _load_stored_meeting(supabase: AsyncClient, meeting_id: UUID) -> _StoredMeeting:
    response = await (
        supabase.table("meetings")
        .select(
            "id,meeting_date,raw_transcript,status,processing_stage,"
            "processing_error,processing_payload"
        )
        .eq("id", str(meeting_id))
        .execute()
    )
    meetings = stored_meeting_rows.validate_python(response.data)
    if not meetings:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Meeting not found.",
        )
    return meetings[0]


async def _set_processing_state(
    supabase: AsyncClient,
    meeting_id: UUID,
    values: dict[str, object],
) -> None:
    await (
        supabase.table("meetings")
        .update(values)
        .eq("id", str(meeting_id))
        .execute()
    )


def _processing_status(meeting: _StoredMeeting) -> MeetingProcessingStatus:
    return MeetingProcessingStatus(
        meeting_id=meeting.id,
        status=meeting.status,
        stage=meeting.processing_stage,
        error=meeting.processing_error,
    )


async def _process_meeting(supabase: AsyncClient, meeting_id: UUID) -> None:
    """Run extraction and memory checks independently of any streaming request."""
    meeting = await _load_stored_meeting(supabase, meeting_id)
    member_response = await supabase.table("members").select("id,name,aliases").execute()
    members = member_rows.validate_python(member_response.data)

    if meeting.processing_payload is not None:
        extraction = MeetingExtraction.model_validate(meeting.processing_payload)
        await _set_processing_state(
            supabase,
            meeting.id,
            {
                "status": "processing",
                "processing_stage": "persisting",
                "processing_error": None,
                "processing_updated_at": datetime.now(UTC).isoformat(),
            },
        )
    else:
        await _set_processing_state(
            supabase,
            meeting.id,
            {
                "status": "processing",
                "processing_stage": "extracting",
                "processing_error": None,
                "processing_updated_at": datetime.now(UTC).isoformat(),
            },
        )
        team = [TeamMember(name=member.name, aliases=member.aliases) for member in members]
        extraction = await orchestrate(meeting.raw_transcript, meeting.meeting_date, team)
        await _set_processing_state(
            supabase,
            meeting.id,
            {
                "processing_payload": extraction.model_dump(mode="json"),
                "processing_stage": "persisting",
                "processing_updated_at": datetime.now(UTC).isoformat(),
            },
        )

    if extraction.segments:
        await (
            supabase.table("segments")
            .upsert(
                [
                    {
                        "meeting_id": str(meeting.id),
                        "speaker": segment.speaker,
                        "text": segment.text,
                        "segment_order": segment.order,
                    }
                    for segment in extraction.segments
                ],
                on_conflict="meeting_id,segment_order",
            )
            .execute()
        )

    member_ids = {member.name.casefold(): member.id for member in members}
    existing_response = await (
        supabase.table("items")
        .select("id,processing_key,status")
        .eq("meeting_id", str(meeting.id))
        .execute()
    )
    existing_by_key = {
        row.processing_key: row for row in existing_items.validate_python(existing_response.data)
    }

    persisted_items: list[tuple[Item, UUID]] = []
    seen_keys: set[str] = set()
    for item in extraction.items:
        processing_key = _item_processing_key(meeting.id, item)
        if processing_key in seen_keys:
            continue
        seen_keys.add(processing_key)
        values: dict[str, object] = {
            "meeting_id": str(meeting.id),
            "processing_key": processing_key,
            "type": item.type,
            "topic": item.topic,
            "text": item.text,
            "owner_id": str(member_ids[item.owner_name.casefold()])
            if item.owner_name and item.owner_name.casefold() in member_ids
            else None,
            "deadline": item.deadline.isoformat() if item.deadline else None,
            "confidence": item.confidence,
            "source_quote": item.source_quote,
            "speaker": item.speaker,
        }
        existing = existing_by_key.get(processing_key)
        if existing is not None:
            await (
                supabase.table("items")
                .update(values)
                .eq("id", str(existing.id))
                .execute()
            )
            item_id = existing.id
        else:
            try:
                inserted_response = await supabase.table("items").insert(values).execute()
            except APIError as error:
                if error.code != "23505":
                    raise
                duplicate_response = await (
                    supabase.table("items")
                    .select("id,processing_key,status")
                    .eq("processing_key", processing_key)
                    .execute()
                )
                duplicate_rows = existing_items.validate_python(duplicate_response.data)
                if not duplicate_rows:
                    raise
                existing = duplicate_rows[0]
                await (
                    supabase.table("items")
                    .update(values)
                    .eq("id", str(existing.id))
                    .execute()
                )
                item_id = existing.id
            else:
                inserted_items = inserted_item_rows.validate_python(inserted_response.data)
                if len(inserted_items) != 1:
                    raise RuntimeError("Supabase did not return the saved extraction item.")
                item_id = inserted_items[0].id
                existing_by_key[processing_key] = _ExistingItem(
                    id=item_id,
                    processing_key=processing_key,
                    status="pending",
                )
        persisted_items.append((item, item_id))

    await _set_processing_state(
        supabase,
        meeting.id,
        {
            "processing_stage": "checking_conflicts",
            "processing_updated_at": datetime.now(UTC).isoformat(),
        },
    )
    for item, item_id in persisted_items:
        if item.type != "decision":
            continue
        decision = Decision(
            topic=item.topic,
            statement=item.text,
            meeting_id=meeting.id,
            meeting_date=meeting.meeting_date,
            deadline=item.deadline,
            source_quote=item.source_quote,
            speaker=item.speaker,
        )
        await detect_conflicts(supabase, item_id, decision)

    await _set_processing_state(
        supabase,
        meeting.id,
        {
            "status": "review",
            "processing_stage": "complete",
            "processing_error": None,
            "processing_payload": None,
            "processing_updated_at": datetime.now(UTC).isoformat(),
        },
    )


def _public_processing_error(error: Exception, stage: str | None) -> str:
    if isinstance(error, genai_errors.APIError):
        return (
            f"Gemini returned HTTP {error.code} while {stage or 'processing the meeting'}. "
            "Retry Live Replay to continue safely."
        )
    return (
        f"Meeting processing failed during {stage or 'an unknown stage'} "
        f"({type(error).__name__}). Retry Live Replay to continue safely."
    )


async def _mark_processing_failed(
    supabase: AsyncClient,
    meeting_id: UUID,
    error: Exception,
) -> None:
    stage: str | None = None
    try:
        meeting = await _load_stored_meeting(supabase, meeting_id)
        stage = meeting.processing_stage
    except Exception:
        logger.exception("Could not read the meeting stage after processing failed.")
    await _set_processing_state(
        supabase,
        meeting_id,
        {
            "status": "failed",
            "processing_error": _public_processing_error(error, stage),
            "processing_updated_at": datetime.now(UTC).isoformat(),
        },
    )


async def _run_processing_job(supabase: AsyncClient, meeting_id: UUID) -> None:
    try:
        await _process_meeting(supabase, meeting_id)
    except asyncio.CancelledError:
        try:
            await asyncio.shield(
                _mark_processing_failed(
                    supabase,
                    meeting_id,
                    RuntimeError("The server stopped while processing."),
                )
            )
        except Exception:
            logger.exception("Could not persist the interrupted meeting state.")
        raise
    except Exception as error:
        logger.exception("Meeting processing failed for meeting %s.", meeting_id)
        try:
            await _mark_processing_failed(supabase, meeting_id, error)
        except Exception:
            logger.exception("Could not persist the failed meeting state.")


async def _start_processing(
    meeting_id: UUID,
    request: Request,
    supabase: AsyncClient,
) -> MeetingProcessingStatus:
    task_registry: dict[UUID, asyncio.Task[None]] = getattr(
        request.app.state,
        "meeting_processing_tasks",
        {},
    )
    request.app.state.meeting_processing_tasks = task_registry
    lock_registry: dict[UUID, asyncio.Lock] = getattr(
        request.app.state,
        "meeting_processing_locks",
        {},
    )
    request.app.state.meeting_processing_locks = lock_registry
    lock = lock_registry.setdefault(meeting_id, asyncio.Lock())

    async with lock:
        current_task = task_registry.get(meeting_id)
        meeting = await _load_stored_meeting(supabase, meeting_id)
        if current_task is not None and not current_task.done():
            return _processing_status(meeting)
        if meeting.status in {"review", "complete"}:
            return _processing_status(meeting)
        if meeting.status not in {"ingested", "processing", "failed"}:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Meeting cannot be processed from status '{meeting.status}'.",
            )

        updated = await (
            supabase.table("meetings")
            .update(
                {
                    "status": "processing",
                    "processing_stage": "queued",
                    "processing_error": None,
                    "processing_updated_at": datetime.now(UTC).isoformat(),
                }
            )
            .eq("id", str(meeting_id))
            .eq("status", meeting.status)
            .select("id")
            .execute()
        )
        if not updated.data:
            meeting = await _load_stored_meeting(supabase, meeting_id)
            if meeting.status != "processing":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Meeting cannot be processed from status '{meeting.status}'.",
                )

        task = asyncio.create_task(_run_processing_job(supabase, meeting_id))
        task_registry[meeting_id] = task

        def forget_finished_task(finished_task: asyncio.Task[None]) -> None:
            if task_registry.get(meeting_id) is finished_task:
                task_registry.pop(meeting_id, None)

        task.add_done_callback(forget_finished_task)
        return MeetingProcessingStatus(
            meeting_id=meeting_id,
            status="processing",
            stage="queued",
            error=None,
        )


@router.post(
    "/{meeting_id}/process",
    response_model=MeetingProcessingStatus,
    status_code=status.HTTP_202_ACCEPTED,
)
async def process_meeting(
    meeting_id: UUID,
    request: Request,
    supabase: SupabaseDependency,
) -> MeetingProcessingStatus:
    """Queue processing so its lifetime is independent of the request connection."""
    return await _start_processing(meeting_id, request, supabase)


@router.get(
    "/{meeting_id}/processing",
    response_model=MeetingProcessingStatus,
)
async def get_processing_status(
    meeting_id: UUID,
    supabase: SupabaseDependency,
) -> MeetingProcessingStatus:
    """Return persisted processing progress for polling and reconnect recovery."""
    return _processing_status(await _load_stored_meeting(supabase, meeting_id))


@router.get("/{meeting_id}/replay")
async def replay_meeting(
    meeting_id: UUID,
    request: Request,
    supabase: SupabaseDependency,
) -> StreamingResponse:
    """Stream transcript and persisted processing progress without owning the job."""
    detail = await get_meeting(meeting_id, supabase)
    segments = detail.segments or ingest_transcript(detail.meeting.raw_transcript).segments
    await _start_processing(meeting_id, request, supabase)

    async def stream_events():
        yield _sse_event("agent", {"message": "Reading speaker-labelled transcript"})
        for segment in segments:
            yield _sse_event("segment", segment.model_dump(mode="json"))
            await asyncio.sleep(0.12)
        last_stage: str | None = None
        heartbeat_at = asyncio.get_running_loop().time()
        try:
            while True:
                current = await _load_stored_meeting(supabase, meeting_id)
                if current.status == "failed":
                    yield _sse_event(
                        "error",
                        {
                            "message": current.processing_error
                            or "Meeting processing failed. Retry Live Replay to continue safely."
                        },
                    )
                    return
                if current.status in {"review", "complete"}:
                    completed = await get_meeting(meeting_id, supabase)
                    item_ids = [str(item.id) for item in completed.items]
                    conflict_values: list[Conflict] = []
                    if item_ids:
                        conflict_response = await (
                            supabase.table("conflicts")
                            .select(
                                "new_item_id,old_decision_id,label,explanation,resolution"
                            )
                            .in_("new_item_id", item_ids)
                            .execute()
                        )
                        conflict_values = TypeAdapter(list[Conflict]).validate_python(
                            conflict_response.data
                        )
                    yield _sse_event(
                        "conflicts",
                        [conflict.model_dump(mode="json") for conflict in conflict_values],
                    )
                    for item in completed.items:
                        yield _sse_event("item", item.model_dump(mode="json"))
                        await asyncio.sleep(0.08)
                    yield _sse_event(
                        "complete",
                        {
                            "meeting_id": str(meeting_id),
                            "item_count": len(completed.items),
                        },
                    )
                    return

                stage = current.processing_stage or "queued"
                if stage != last_stage:
                    stage_messages = {
                        "queued": "Processing accepted; continuing in the background",
                        "extracting": "Extracting decisions, actions, and intents",
                        "persisting": "Saving verified items and transcript segments",
                        "checking_conflicts": "Comparing decisions with earlier meeting memory",
                    }
                    yield _sse_event(
                        "agent",
                        {"message": stage_messages.get(stage, "Processing meeting")},
                    )
                    last_stage = stage
                now = asyncio.get_running_loop().time()
                if now - heartbeat_at >= 10:
                    yield ": keep-alive\n\n"
                    heartbeat_at = now
                await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Could not stream meeting processing state for %s.", meeting_id)
            yield _sse_event(
                "error",
                {"message": "Could not read processing progress. Reconnect to check the saved status."},
            )

    return StreamingResponse(
        stream_events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _sse_event(event: str, data: object) -> str:
    """Encode one server-sent event frame."""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
