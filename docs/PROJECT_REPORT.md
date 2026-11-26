# Yaad: Hinglish-First Meeting-to-Execution System

## Project Report

## 1. Abstract

Yaad is a meeting follow-through application that turns speaker-labelled
meeting transcripts into structured decisions, action items, and intents.
It extracts owners and deadlines, preserves the supporting source quote,
interprets relative dates in English and Hinglish, and compares new
decisions with decisions stored from earlier meetings. Extracted work is
presented for human review before an approved action can be sent to a
connected task tracker.

The project addresses a common gap between what a team discusses in a
meeting and what team members later remember or complete. Instead of
acting only as a meeting summarizer, Yaad combines structured extraction,
verification, decision memory, conflict review, and approval-gated
follow-through in one workflow.

## 2. Problem Statement

Teams often discuss commitments in informal language, including
Hinglish, and record those discussions across multiple meetings. A
conventional summary may not reliably identify who owns a task, when it
is due, whether a tentative phrase is a real commitment, or whether a
new decision changes an earlier one. This can lead to missed deadlines,
repeated discussions, and unnoticed changes in plans.

Yaad is designed to address these problems by extracting structured
information from labelled transcripts, linking each extracted item to
its source, comparing decisions across meetings, and requiring human
approval before external actions are taken.

## 3. Project Objectives

- Accept pasted or uploaded speaker-labelled meeting transcripts.
- Extract decisions, actions, and intents with speaker attribution and
  supporting transcript quotes.
- Resolve team-member owners and meeting-relative deadlines, including
  supported Hinglish date expressions.
- Filter out unsupported extractions and distinguish tentative intent
  from actionable commitments.
- Store decisions and compare new decisions with earlier meeting
  records to identify contradictions, updates, and duplicates.
- Provide screens for meetings, review, conflicts, decision memory,
  people, and digest previews.
- Require human approval before creating tracker tasks or sending
  digest email.
- Provide scheduled reminders and weekly digest preparation where the
  required configuration is available.

## 4. Project Scope

The current application accepts labelled text transcripts by paste or
file upload. A saved meeting can be processed and replayed in the
Meeting Room, where transcript segments and extracted results are
presented to the user.

The project does not currently start or record a live microphone
meeting. “Live Replay” refers to streaming a stored transcript through
the meeting workflow for review and demonstration.

## 5. Technology Stack

| Area | Technology |
| --- | --- |
| Frontend | React, Vite, TypeScript |
| UI | Tailwind CSS, shadcn/ui, Framer Motion |
| Backend API | Python, FastAPI |
| Database | Supabase Postgres |
| Decision search | Structured topic filtering and optional pgvector embeddings |
| Language model | Gemini, configured through server environment variables |
| Task integrations | Trello or GitHub Issues |
| Notifications | Telegram |
| Email | Resend |
| Background jobs | APScheduler |

The implementation uses React with Vite and FastAPI, and Gemini with
Supabase. These are the selected project stack; they differ from some
technologies named in the original proposal.

## 6. System Architecture

The system is organised as a React client and a FastAPI server. The
client communicates with the server API. The server owns secret
credentials and communicates with Supabase and optional external
providers.

### Main processing pipeline

1. **Meeting input:** A user creates a meeting and provides a
   speaker-labelled transcript.
2. **Ingest:** The server separates the transcript into ordered,
   speaker-attributed segments.
3. **Extraction:** The language model returns structured candidates
   using validated data schemas.
4. **Resolution:** Team names and aliases are matched to known members;
   relative deadlines are interpreted using the meeting date and the
   Asia/Kolkata timezone.
5. **Critic:** Candidates are checked against the transcript. Items
   without a matching quote and speaker are removed; soft phrases are
   classified as intent rather than actionable work.
6. **Decision memory:** Decisions are stored and related earlier
   decisions are retrieved for comparison.
7. **Conflict review:** Related decisions can be classified as a
   contradiction, update, or duplicate, with an explanation.
8. **Human review:** A user can inspect, edit, approve, or reject
   extracted items.
9. **Approved follow-through:** Approved actions may be posted to the
   configured tracker. Reminders and digest functions are handled by
   scheduled jobs and configured integrations.

### Architecture safeguards

- The Gemini and Supabase secret keys are used on the server, not
  exposed as browser credentials.
- Pydantic schemas validate structured extraction and comparison data.
- The critic checks that an extracted quote belongs to the attributed
  speaker in the transcript.
- The Action Agent checks persisted approval status before posting an
  action to a tracker.
- Digest email is prepared as a reviewable draft and is sent only after
  approval.

## 7. Data Model

The Supabase migrations define the application's primary records:

- **Members:** Team names, roles, aliases, and optional contact details.
- **Meetings:** Meeting title, date, attendees, transcript, and status.
- **Segments:** Ordered transcript lines and speaker labels.
- **Items:** Decisions, actions, and intents, including owner, deadline,
  confidence, source quote, review status, and tracker reference.
- **Decisions:** Structured decision records, optional embeddings, and
  links to superseded decisions.
- **Conflicts:** Related new and prior decisions, classification,
  explanation, and resolution.
- **Reminders:** Scheduled notification records.
- **Commitment statistics:** Completion and timing metrics for members.
- **Digests:** Reviewable per-person digest records.

The schema migrations are located in `supabase/migrations/`. They must
be applied in order in the Supabase SQL Editor before using the
corresponding database features.

## 8. User Interface and Workflow

### Dashboard

The Dashboard provides an overview of meetings and work, including
upcoming deadlines, open items, and conflicts where data is available.

### Meetings and Meeting Room

The user opens **New meeting**, enters a title, date, and attendees,
then pastes a labelled transcript or uploads a text file. Selecting
**Save and open meeting** opens the Meeting Room. **Live replay** streams
the saved transcript and presents the processing results.

### Review and Confirm

The review screen displays the extracted item, owner, deadline,
confidence, and source quote. The user can edit, approve, or reject
items. Approved actions are eligible for tracker creation; rejected
items are not sent as tasks.

### Conflicts and Decision Memory

The conflicts screen presents comparisons between new and earlier
decisions. Decision Memory provides a view of stored decisions to
support continuity across meetings.

### People and Digest

People profiles show responsibility and commitment information where
available. Digest previews are prepared for an individual team member
and remain pending until approved for sending.

## 9. Hinglish and Commitment Handling

Yaad anchors relative date interpretation to the meeting date instead
of the computer's current date. The date helper is configured for
Asia/Kolkata. Supported phrases include examples such as “kal,”
“parso,” “agle Monday,” and English weekday or relative-date phrases.

The system distinguishes a concrete commitment from tentative
discussion. Expressions such as “dekhte hain” and “I'll think about
it” are treated as intent rather than tasks. A phrase such as “ho
jayega” without a deadline is also treated as non-actionable intent by
the critic.

Each retained item has a source quote and speaker so that a reviewer can
compare the extracted result with the transcript.

## 10. Approval and External Integrations

Human approval is a core safety and reliability control. Ingestion and
extraction do not themselves create external tracker tasks. Tracker
creation requires an approved action and valid Trello or GitHub
configuration.

Telegram reminders and Resend email depend on their provider
credentials and operational setup. Weekly digest drafts are intended
to be reviewed and approved before email delivery. These external
services should only be described as live in a demonstration after
their credentials and connections have been configured and tested.

## 11. Demo Data and Evaluation

The repository includes four demo transcripts and an expected-results
file:

- `data/meeting1.txt`
- `data/meeting2.txt`
- `data/meeting3.txt`
- `data/meetingE1.txt`
- `data/expected.json`

The data is designed to demonstrate tasks, tentative intent, relative
dates, and cross-meeting decision changes. The evaluation script in
`server/scripts/eval.py` compares extraction results with the expected
items. The conflict evaluation mode checks the demo conflict cases and
the false-positive guard for the “no paid ads” statement.

The backend tests cover health, meeting APIs, extraction and processing,
memory/conflicts, item approval, read APIs, and digest approval.

## 12. Setup and Operation

1. Install the root and client Node dependencies.
2. Create and activate a Python virtual environment in `server/`, then
   install `server/requirements.txt`.
3. Copy the committed environment examples to local environment files.
4. Set the required server-side Gemini and Supabase settings.
5. Apply the Supabase migrations in order.
6. Start the API and client using the documented development commands.
7. Create a meeting, add a labelled transcript, run Live replay, and
   review the extracted results.
8. Configure tracker, Telegram, or Resend credentials only when
   demonstrating those integrations.

Secrets belong in local or hosting environment configuration and must
not be committed to the repository.

## 13. Testing and Validation

The repository contains automated backend tests for the main API and
workflow areas, as well as a demo evaluation script for extraction and
conflict scenarios. The frontend has a production build command.

End-to-end verification of external services requires valid provider
credentials and a configured deployment. In particular, a local
application build does not by itself prove that a live tracker task,
Telegram message, or email has been sent.

## 14. Limitations and Future Enhancements

- The current meeting input flow uses text transcripts and replay; it
  does not record live audio.
- Audio transcription and automatic speaker diarization would require
  an additional transcription integration and a speaker-review flow.
- Tracker, Telegram, email, and production deployment need correctly
  configured external credentials and URLs.
- Embedding-based retrieval is optional; topic filtering and model
  comparison can be used when an embeddings provider is unavailable.
- Additional improvements could include richer transcript formats,
  stronger identity mapping for speaker names, enhanced reliability
  analytics, and expanded language support after evaluation.

## 15. Conclusion

Yaad brings together transcript processing, structured extraction,
Hinglish-aware date resolution, quote verification, decision memory,
conflict detection, and approval-gated execution. Its key distinction
from a basic meeting summarizer is the traceable path from a spoken
commitment to a reviewed, structured item and—after human approval—an
external follow-up action.
