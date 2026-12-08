# Zoom Topic By Tariff Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Zoom meetings are named `Психолог {name} - Социальный тариф` / `Психолог {name} - Коммерческий тариф`, the name follows a reassigned psychologist, and existing future meetings are renamed by a one-off script.

**Architecture:** One module owns the tariff rule and the topic text. `MeetingController` passes the topic on create and patches it when it registers an organizer on a meeting that already exists. A separate controller function plus a script rename existing meetings.

**Tech Stack:** Python 3.13, FastAPI, Dishka, pytest (asyncio_mode = auto), ruff (select = ALL).

**Spec:** `docs/superpowers/specs/2026-12-08-zoom-topic-by-tariff-design.md`

## Global Constraints

- Topic text exactly: `Психолог {name} - Социальный тариф`, `Психолог {name} - Коммерческий тариф` (plain hyphen with spaces).
- `{name}` is `booking.user.name` as is; a booking without `user` keeps `booking.title`.
- Commercial: `event_type_parent_id is not None and event_type_slug == settings.full_price_event_slug`. Everything else is social.
- Project rules from `CLAUDE.md`: no `elif`, guard clauses, keyword-only parameters, f-string structlog messages, `uv run ruff check app tests` clean.

## Review Focus

- Zoom fails on the topic update during a reassignment: the row stays `pending` without an organizer, a retry updates the topic and registers the organizer.
- The saved Zoom meeting is gone (`ZoomNotFoundError` on the topic update): the existing recreate path makes a new meeting with the new topic.
- Rename script meets a booking without a row, without `zoom_meeting_id`, or in a status other than `pending`/`scheduled`: skipped, not failed.
- Rename script: one meeting fails in Zoom, the rest are still renamed, exit code 1.
- Dry run makes no Zoom calls.

---

### Task 1: Tariff rule and topic text

**Files:**
- Create: `app/controllers/tariff.py`
- Modify: `app/controllers/notification.py` (`build_rebook_url`)
- Test: `tests/controllers/test_tariff.py`

**Interfaces:**
- Produces: `is_commercial(*, booking: BookingDTO, settings: Settings) -> bool`, `zoom_topic(*, booking: BookingDTO, settings: Settings) -> str`.

- [ ] Tests: commercial booking (`event_type_parent_id=42`, slug `consultation`) → `Психолог Анна Иванова - Коммерческий тариф`; team event (no parent) → `Психолог Анна Иванова - Социальный тариф`; parent set but another slug → social; no event type data → social; `user=None` → `booking.title`.
- [ ] Implement both functions; `build_rebook_url` uses `is_commercial(...) and username`. Existing `TestBuildRebookUrl` stays green.

### Task 2: `update_meeting_topic` in the Zoom client

**Files:**
- Modify: `app/clients/zoom_client/client.py`, `app/adapters/zoom.py`, `app/interfaces/zoom.py`, `tests/fakes.py`
- Test: `tests/clients/test_zoom.py`

**Interfaces:**
- Produces: `IZoomClient.update_meeting_topic(*, zoom_meeting_id: int, topic: str) -> None`; `FakeZoomClient` records `("update_meeting_topic", {"zoom_meeting_id": ..., "topic": ...})`.

- [ ] Test `test_update_meeting_topic_request`: `PATCH /meetings/7` with JSON `{"topic": "T"}`.
- [ ] Implement next to `update_meeting_time` in all three layers and the fake.

### Task 3: Topic on create and on reassignment

**Files:**
- Modify: `app/controllers/meeting.py` (`_try_create_zoom_parts`)
- Test: `tests/controllers/test_meeting.py`

**Interfaces:**
- Consumes: `zoom_topic`, `IZoomClient.update_meeting_topic`.

- [ ] Tests: create passes `topic="Психолог Psychologist - Социальный тариф"`; a commercial booking passes the commercial topic; a fresh create makes no `update_meeting_topic` call; `reassign_organizer` calls `update_meeting_topic(zoom_meeting_id=555, topic="Психолог New - Социальный тариф")` before `add_registrant`; with `failures["update_meeting_topic"]` the row stays `pending` without an organizer and a later `create_meeting` renames and schedules it; with meeting 555 in `missing_meetings` a new meeting is created with the new topic.
- [ ] Implement: inside the existing `try`, when the meeting id was not created in this call and `progress.organizer is None and booking.user is not None`, update the topic before `add_registrant`.

### Task 4: One-off rename of existing meetings

**Files:**
- Create: `app/controllers/zoom_rename.py`, `scripts/rename_zoom_meetings.py`
- Test: `tests/controllers/test_zoom_rename.py`, `tests/test_rename_zoom_meetings.py`

**Interfaces:**
- Produces: `RenameReport(renamed: list[tuple[str, str]], skipped: list[str], failed: list[tuple[str, str]])`; `rename_meetings(*, bookings: list[BookingDTO], zoom_db: IZoomMeetingDatabaseAdapter, zoom_client: IZoomClient, settings: Settings, apply: bool) -> RenameReport`.

- [ ] Controller tests: renamed with the right topic under `apply=True`; dry run reports the same and calls Zoom zero times; no row / no `zoom_meeting_id` / status `cancelled` → skipped; a `ZoomError` on one booking lands in `failed` and the next booking is still renamed.
- [ ] Script: same shape as `scripts/migrate_to_zoom.py`; bookings from `now` to `now + 365 days`; prints uid and new topic per meeting; exits 1 when something failed. Script tests mirror `tests/test_migrate_to_zoom.py`.

### Task 5: Docs and gates

- [ ] `PROJECT_CONTEXT.md`: the topic rule and the script.
- [ ] `uv run pytest`, `uv run ruff check app tests scripts`, `uv run ruff format --check app tests scripts`.
