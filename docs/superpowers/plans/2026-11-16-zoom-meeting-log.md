# Zoom Meeting Log Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One chronological log per Zoom meeting — bot actions, Zoom webhooks, participant connections and
per-minute quality from the Dashboard API (live polling + final collection) — and an admin-only "Лог встречи" panel on
the booking history page of the calendar.

**Architecture:** calendar-bot writes `zoom_meeting_log` (new table in Cal.com's PostgreSQL). Bot events go through a
`MeetingLogController` that resolves the row owner and never raises. A Dashboard step in `/meeting/tick` polls live
participants + QoS for meetings inside their window and later collects `type=past` data per session, upserting by
`dedup_key`. The calendar (separate repo) reads the table with kysely, exposes an admin-only tRPC query and renders a
panel next to the email/fiscal panels.

**Tech Stack:** bot — Python 3.13, FastAPI, Dishka, raw SQL via `ISqlExecutor`, niquests `BaseClient`, Redis, pytest;
calendar — Next.js, tRPC, kysely, vitest.

**Spec:** `docs/superpowers/specs/2026-11-16-zoom-meeting-log-design.md` (builds on
`docs/superpowers/specs/2026-11-15-zoom-meetings-design.md`).

## Global Constraints

- Bot: follow `CLAUDE.md` — interface in `app/interfaces/` → adapter/client → controller → `AppProvider` (`ioc.py`);
  `class Foo(IFoo)`; keyword-only params in new multi-param methods; no `elif`; `else` only when clearly better;
  `structlog.get_logger(__name__)`, f-string messages; `uv run ruff check app tests scripts` and
  `uv run ruff format app tests scripts` clean, `uv run pytest` green after every task.
- Bot commits on branch `feat/zoom-meetings`, conventional style, no task number, no Claude attribution.
- Calendar (`~/PycharmProjects/calendar`): new branch `feat/meeting-log` from `main`; follow its `CLAUDE.md`
  (`yarn type-check:ci --force`, `yarn biome check --write <files>`, `TZ=UTC yarn test <path>`); commit messages in
  the repo's style — `feat(bookings): <описание по-русски>`; no Claude attribution. Do not touch the untracked files
  already in that repo (`Ry`, `docs/superpowers/plans/2026-11-07-selectel-migration.md`,
  `packages/features/schedules/hooks/useTimesForSchedule.dayCount.test.ts`).
- Logging must never break meeting work: any failure to write the log or to call the Dashboard is caught and logged,
  the calling operation continues.
- Dashboard requests: no retries (a `429` ends the Dashboard step until the next tick), request timeout 10 s, the whole
  Dashboard step stops starting new requests after 20 s, guarded by a non-blocking Redis lock `zoom:dashboard_poll`
  with TTL 60 s.
- No Zoom tokens in log data: store short links and meeting/registrant IDs, never `join_url`.
- Panel visible only to admins: `canManageUnconfirmedBookings(ctx.user.role)` else `FORBIDDEN`.

## Review Focus

1. A participant who drops and rejoins keeps `participant_uuid` but gets a new `user_id` → two `connection` entries and
   separate QoS keys, two cards in the panel. (Tests in Tasks 4 and 9.)
2. QoS strings that are empty, `"-"`, unknown units or new keys → `null` in `metrics`, raw kept, no exception.
   (Task 5.)
3. A meeting in its window that has not started (live endpoint answers "not found"), a `429`, or a Zoom error on one
   meeting → silently skipped, other meetings still polled, `closed`/`cleaned`/`repaired` unaffected. (Task 6.)
4. A late webhook about a meeting that was recreated on another host still lands on the right booking via the log;
   a rescheduled booking's panel shows entries of its `fromReschedule` ancestors. (Tasks 2 and 9.)
5. The database rejecting a log insert while a meeting is created or closed → the meeting is still created/closed and
   notifications still go out. (Task 3.)

---

### Task 1: Log table, DTOs and database adapter

**Files:**
- Create: `migrations/003_zoom_meeting_log.sql`
- Modify: `app/dtos.py`, `app/interfaces/zoom.py`, `app/interfaces/__init__.py`, `app/ioc.py`
- Create: `app/adapters/zoom_meeting_log.py`
- Test: `tests/adapters/test_zoom_meeting_log.py`

**Interfaces:**
- Produces:
  - `class MeetingLogSource(StrEnum)`: `BOT = "bot"`, `ZOOM_WEBHOOK = "zoom_webhook"`, `ZOOM_DASHBOARD = "zoom_dashboard"`.
  - `@dataclass(frozen=True, slots=True) class MeetingLogEntryDTO`: `occurred_at: datetime`, `source: MeetingLogSource`,
    `kind: str`, `booking_uid: str | None = None`, `meeting_row_id: int | None = None`,
    `zoom_meeting_id: int | None = None`, `meeting_uuid: str | None = None`, `role: str | None = None`,
    `participant_uuid: str | None = None`, `participant_user_id: str | None = None`, `dedup_key: str | None = None`,
    `data: dict = field(default_factory=dict)`.
  - `@dataclass(frozen=True, slots=True) class MeetingSessionDTO`: `meeting_row_id: int | None`,
    `booking_uid: str | None`, `zoom_meeting_id: int`, `meeting_uuid: str | None`, `ended_at: datetime`.
  - `IMeetingLogDatabaseAdapter` (in `app/interfaces/zoom.py`):
    - `async def add(self, entry: MeetingLogEntryDTO) -> None` — insert; with `dedup_key` it is an upsert
      (`ON CONFLICT (dedup_key) WHERE dedup_key IS NOT NULL DO UPDATE SET occurred_at, data, role, booking_uid,
      meeting_row_id, updated_at = now()`).
    - `async def find_owner(self, zoom_meeting_id: int) -> tuple[int | None, str | None]` — `(meeting_row_id,
      booking_uid)` of the newest log entry with that `zoom_meeting_id` and a non-null `meeting_row_id`; `(None, None)`.
    - `async def get_session_uuids(self, zoom_meeting_id: int) -> list[str]` — distinct non-null `meeting_uuid` of
      entries with kind `meeting_started`, `connection` or `meeting_ended` for that meeting.
    - `async def get_sessions_to_collect(self, *, ended_before: datetime) -> list[MeetingSessionDTO]` — one row per
      Zoom meeting that has a `meeting_ended` (webhook) or `meeting_closed` (bot) entry with
      `occurred_at <= ended_before`, and no `qos_collected` entry for each of its sessions yet (see Task 7); `ended_at`
      is the earliest of those two entries.
    - `async def get_collection_passes(self, meeting_uuid: str) -> int` — count of `qos_collect_pass` entries.
- DI: `provide_meeting_log_db` → `IMeetingLogDatabaseAdapter`, `Scope.REQUEST`.

- [ ] **Step 1: Write the migration** exactly as the spec's table: columns `id bigserial PK`, `meeting_row_id bigint`,
  `booking_uid text`, `zoom_meeting_id bigint`, `meeting_uuid text`, `occurred_at timestamptz NOT NULL`,
  `source text NOT NULL`, `kind text NOT NULL`, `role text`, `participant_uuid text`, `participant_user_id text`,
  `dedup_key text`, `data jsonb NOT NULL DEFAULT '{}'`, `created_at`/`updated_at timestamptz NOT NULL DEFAULT now()`;
  `CREATE UNIQUE INDEX IF NOT EXISTS zoom_meeting_log_dedup_idx ON zoom_meeting_log (dedup_key) WHERE dedup_key IS NOT
  NULL`; indexes `(meeting_row_id, occurred_at)`, `(booking_uid)`, `(zoom_meeting_id, kind)`. Header comment like
  `001`/`002` (why the table exists, applied by hand).
- [ ] **Step 2: Write failing adapter tests** with `FakeSqlExecutor`:
  - `test_add_without_dedup_key_inserts` — one `execute` whose query has `INSERT INTO zoom_meeting_log` and no
    `ON CONFLICT`; values carry `data` as JSON text.
  - `test_add_with_dedup_key_upserts` — query contains `ON CONFLICT (dedup_key) WHERE dedup_key IS NOT NULL DO UPDATE`.
  - `test_find_owner_returns_newest_row` / `test_find_owner_without_entries` → `(None, None)`.
  - `test_get_session_uuids_reads_started_and_connection_entries` — values `{"zoom_meeting_id": 555}`; result list.
  - `test_get_sessions_to_collect_maps_rows` — `MeetingSessionDTO` from a fetched row.
- [ ] **Step 3: Run** `uv run pytest tests/adapters/test_zoom_meeting_log.py -q` → fails (module missing).
- [ ] **Step 4: Implement** DTOs, interface, adapter (`ZoomMeetingLogDatabaseAdapter(IMeetingLogDatabaseAdapter)`,
  SQL as raw text with `:name` params, `CAST(:data AS jsonb)`), DI provider.
- [ ] **Step 5: Run** the adapter tests → pass; full `uv run pytest -q` → pass.
- [ ] **Step 6: Apply the migration locally** (`docker exec -i -e PGSSLMODE=disable calcom-database psql -U calendar -d
  calendso_upgrade_test < migrations/003_zoom_meeting_log.sql`) and run `\d zoom_meeting_log` → table and 4 indexes.
- [ ] **Step 7: Commit** `feat(zoom): add zoom_meeting_log table and adapter`.

### Task 2: `MeetingLogController` — owner resolution, never raises

**Files:**
- Create: `app/controllers/meeting_log.py`
- Modify: `app/interfaces/meeting.py`, `app/interfaces/__init__.py`, `app/ioc.py`
- Test: `tests/controllers/test_meeting_log.py`, fake `FakeMeetingLogDb` in `tests/fakes.py`

**Interfaces:**
- Consumes: Task 1 `IMeetingLogDatabaseAdapter`, `MeetingLogEntryDTO`; `IZoomMeetingDatabaseAdapter.get_by_zoom_meeting_id`.
- Produces `IMeetingLogController`:
  - `async def record_bot(self, *, kind: str, booking_uid: str, meeting: ZoomMeetingDTO | None = None,
    data: dict | None = None) -> None` — `source=BOT`, `occurred_at=now(UTC)`, row id / Zoom ID from `meeting`.
  - `async def record(self, entry: MeetingLogEntryDTO) -> None` — for webhook/Dashboard entries: when
    `meeting_row_id` is `None` and `zoom_meeting_id` is set, fill `meeting_row_id`/`booking_uid` from
    `get_by_zoom_meeting_id`, else from `find_owner`; then `add`.
  - Both catch `Exception`, `logger.exception(...)`, return.
- `FakeMeetingLogDb`: keeps `entries: list[MeetingLogEntryDTO]` (upsert replaces by `dedup_key`), `failing: bool`.
- DI: `Scope.REQUEST`.

- [ ] **Step 1: Failing tests:**
  - `test_record_bot_fills_row_and_zoom_ids_from_meeting` — entry has `meeting_row_id=7`, `zoom_meeting_id=555`,
    `source=BOT`, given `kind="meeting_created"`.
  - `test_record_resolves_owner_from_current_row` — `get_by_zoom_meeting_id(555)` returns row 7 / `"booking-uid"`.
  - `test_record_resolves_owner_of_recreated_meeting_from_log` — no row has 555; log already has an entry
    `meeting_row_id=7, zoom_meeting_id=555` → new entry gets 7.
  - `test_record_keeps_unknown_owner_empty` — neither → `meeting_row_id is None`.
  - `test_failed_write_does_not_raise` — `failing=True`; `record_bot` returns, a log line `exception` is captured.
- [ ] **Step 2–4:** run (fail), implement, run (pass) + full suite.
- [ ] **Step 5: Commit** `feat(zoom): add meeting log controller`.

### Task 3: Write bot and webhook events to the log

**Files:**
- Modify: `app/controllers/meeting.py`, `app/controllers/meeting_scheduler.py`, `app/controllers/zoom_webhook.py`,
  `app/ioc.py` (inject `IMeetingLogController`)
- Test: `tests/controllers/test_meeting.py`, `test_meeting_scheduler.py`, `test_zoom_webhook.py` (pass a
  `MeetingLogController` over `FakeMeetingLogDb` in each `Env`)

**Interfaces:**
- Consumes: Task 2 `IMeetingLogController`.
- Kinds and the place they are written (data keys in parentheses; no `join_url`):
  - `MeetingController`: `meeting_created` after `_schedule` saves `scheduled` (`host_user_id`, `zoom_meeting_id`,
    `window_start`, `window_end`); `links_published` after `_publish` saves (`organizer_url`, `client_url` short
    links); `meeting_moved` after `_move` saves (`from_booking_uid`, `window_start`, `host_changed: bool`);
    `meeting_recreated` in `_recreate`; `organizer_reassigned` after `_drop_organizer` saves (`old_email`,
    `new_email`); `meeting_cancelled` after `_cancel_row` saves; `marked_manual` after `_turn_manual` saves;
    `no_free_host` in `_alert_no_host`; `zoom_error` where a `ZoomError` is caught in `_schedule`/`_resume_publish`
    (`step`, `error`); `shortener_error` in `_publish_link` on `UrlShortenerError`.
  - `MeetingSchedulerController`: `meeting_closed` after `_close` saves `closed`; `close_failed` in its `except`
    (`error`); `late_link_sent` in `_send_late_links` (`role`).
  - Cleanup (`MeetingController._delete_meeting` path): `meeting_deleted` when `end_and_delete` succeeds
    (`zoom_meeting_id`).
  - `ZoomWebhookController.handle_event`: one entry per event, `source=ZOOM_WEBHOOK`, kinds `meeting_started`,
    `meeting_ended`, `participant_joined`, `participant_left`; `meeting_uuid`, `participant_uuid`,
    `participant_user_id`, `role` (same detection as today); `dedup_key =
    f"webhook:{event.event}:{event.meeting_uuid}:{participant_uuid or ''}:{event_time.isoformat()}"`; data:
    `user_name`, `email`, `registrant_id`, `leave_reason` from `raw` when present. Written also when no row matches
    (owner resolved by `record`).

- [ ] **Step 1: Failing tests** (assert on `FakeMeetingLogDb.entries` kinds/data):
  - `test_create_logs_created_and_published` — kinds `["meeting_created", "links_published"]` in order; no value in
    `data` contains `"tk="`.
  - `test_reschedule_logs_move` — `meeting_moved` with `from_booking_uid="old-uid"`.
  - `test_reassign_logs_organizer_change`, `test_cancel_logs_cancellation`, `test_no_free_host_is_logged`.
  - `test_close_logs_closed` and `test_close_failure_logs_close_failed` (scheduler).
  - `test_webhook_join_is_logged_with_role` and `test_duplicate_webhook_is_logged_once` (same dedup key twice → one
    entry).
  - `test_log_failure_does_not_stop_meeting_creation` — `FakeMeetingLogDb(failing=True)`; meeting still `scheduled`,
    links published.
- [ ] **Step 2–4:** run (fail), add the `record_bot`/`record` calls, run (pass) + full suite.
- [ ] **Step 5: Commit** `feat(zoom): log bot and webhook meeting events`.

### Task 4: Dashboard calls in the Zoom client

**Files:**
- Modify: `app/clients/zoom_client/client.py`, `app/adapters/zoom.py`, `app/interfaces/zoom.py`, `app/dtos.py`,
  `tests/fakes.py` (`FakeZoomClient` gains the methods)
- Create: `tests/fixtures/zoom_dashboard/{live_participants,live_qos,past_meeting,past_participants,past_qos}.json` —
  copied from the spike (`scratchpad/dashboard_spike_out/`), IP addresses replaced with `203.0.113.10` /
  `2001:db8::10`, emails kept as the test ones.
- Test: `tests/clients/test_zoom.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True, slots=True) class DashboardConnectionDTO`: `participant_uuid: str`, `user_id: str`,
    `registrant_id: str | None`, `user_name: str | None`, `email: str | None`, `join_time: datetime | None`,
    `leave_time: datetime | None`, `leave_reason: str | None`, `raw: dict`.
  - `@dataclass(frozen=True, slots=True) class DashboardQosDTO`: `participant_uuid: str`, `user_id: str`,
    `points: tuple[dict, ...]` (each the raw `user_qos` item).
  - `IZoomClient` additions (all `*`-only):
    - `async def get_meeting_metrics(self, *, meeting: str, live: bool) -> dict | None` — `None` on not found.
    - `async def get_participants(self, *, meeting: str, live: bool) -> list[DashboardConnectionDTO]`
    - `async def get_participants_qos(self, *, meeting: str, live: bool) -> list[DashboardQosDTO]`
    - `meeting` is the numeric ID as text or a session UUID; the adapter encodes a UUID once, twice when it starts
      with `/` or contains `//`.
  - Lists follow `next_page_token` (`page_size=30` participants, `10` QoS); past participants request
    `include_fields=registrant_id`.
- No retries: these calls bypass the `@retry` on `BaseClient._make_request` (call it through
  `ZoomClient._make_request.retry_with(stop=stop_after_attempt(1))` or a non-decorated sibling — implementer's
  choice) and pass a 10 s timeout. `429` → `ZoomRateLimitError`, `404` → `ZoomNotFoundError`; a live request for a
  meeting that is not running → `ZoomNotFoundError` too (Zoom answers 404/`3001`; if the real answer differs, map it
  here and note it in the test).
- `_make_request` gains an optional `params: dict | None` query argument (or the endpoint carries an encoded query —
  implementer's choice).

- [ ] **Step 1: Failing tests** (`FakeSession` responses from the fixtures):
  - `test_live_participants_map_connections` — 2 DTOs, client `user_id == "16783360"`, `registrant_id ==
    "KkxUUH3xRta1yOsZKIDkXA"`.
  - `test_participants_follow_next_page_token` — two pages → combined list, second request carries the token.
  - `test_past_qos_by_uuid_double_encodes_slash_uuid` — uuid `"/ab//c=="` → path contains `%252Fab%252F%252Fc%253D%253D`.
  - `test_dashboard_429_is_not_retried` — one `429` response → `ZoomRateLimitError`, exactly one request sent.
  - `test_live_metrics_of_not_started_meeting_is_none` — 404 `{"code": 3001}` → `None`.
  - `test_rejoin_gives_two_connections` — fixture variant with the same `participant_uuid` and two `user_id`s → two DTOs.
- [ ] **Step 2–4:** run (fail), implement, run (pass) + full suite.
- [ ] **Step 5: Commit** `feat(zoom): read Dashboard participants and quality`.

### Task 5: QoS normalization

**Files:**
- Create: `app/controllers/meeting_quality.py` (pure functions)
- Test: `tests/controllers/test_meeting_quality.py`

**Interfaces:**
- Produces `def normalize_qos_point(raw: dict) -> dict` returning
  `{"streams": {name: {...}}, "cpu": {...}, "socket_breaks": [...]}` where:
  - streams = `audio_input`, `audio_output`, `video_input`, `video_output`, `as_input`, `as_output` (only those
    present) with `bitrate_kbps`, `latency_ms`, `jitter_ms`, `avg_loss_pct`, `max_loss_pct` (float | None) and, for
    video/`as_*`, `resolution` (str | None) and `fps` (float | None);
  - `cpu` = `zoom_avg_pct`, `zoom_max_pct`, `system_max_pct` from `cpu_usage` keys `zoom_avg_cpu_usage`,
    `zoom_max_cpu_usage`, `system_max_cpu_usage`;
  - `socket_breaks` = names of `*_socket_break` objects with `socket_break: true`.
- Produces `def parse_quantity(value: object) -> float | None` — `"56 ms"`→56.0, `"0.0%"`→0.0, `"295 kbps"`→295.0,
  `"26 fps"`→26.0, `""`/`"-"`/`None`/unparseable → `None`.

- [ ] **Step 1: Failing tests:** parametrized `test_parse_quantity` over the values above plus `"1,5 ms"`→`None`
  (no locale guessing); `test_normalize_point_from_spike` on the organizer point from `past_qos.json` (asserts
  `streams["audio_output"]["latency_ms"] == 5.0`, `streams["video_output"]["resolution"] == "640*360"`);
  `test_normalize_ignores_unknown_and_empty` — point with only `{"date_time": ..., "foo": {"x": "1"}}` → empty
  `streams`, no exception.
- [ ] **Step 2–4:** run (fail), implement, run (pass).
- [ ] **Step 5: Commit** `feat(zoom): normalize Dashboard quality points`.

### Task 6: Live polling step in the tick

**Files:**
- Create: `app/controllers/meeting_dashboard.py` — `MeetingDashboardController(IMeetingDashboardController)`
- Modify: `app/controllers/meeting_scheduler.py` (new tick part `"polled"`), `app/interfaces/meeting.py`,
  `app/interfaces/zoom.py` (`IZoomMeetingDatabaseAdapter.get_in_window(*, now: datetime) -> list[ZoomMeetingDTO]` —
  `status = 'scheduled' AND window_start <= :now AND window_end > :now`), `app/adapters/zoom_meeting.py`, `app/ioc.py`,
  `app/routes.py` test (`/meeting/tick` response now has `polled`), `tests/fakes.py`
- Test: `tests/controllers/test_meeting_dashboard.py`, `tests/controllers/test_meeting_scheduler.py`

**Interfaces:**
- Consumes: Tasks 1, 2, 4, 5.
- Produces `IMeetingDashboardController.poll_live(*, now: datetime) -> int` (meetings polled) and
  `collect_finished(*, now: datetime) -> int` (Task 7). Constants: `DASHBOARD_LOCK_KEY = "zoom:dashboard_poll"`,
  `DASHBOARD_LOCK_TTL_SECONDS = 60`, `DASHBOARD_BUDGET_SECONDS = 20`.
- Per polled meeting: `get_participants(meeting=str(zoom_meeting_id), live=True)` and `get_participants_qos(...)`;
  one `connection` entry per DTO (`occurred_at = join_time or now`, `dedup_key =
  f"connection:{meeting_uuid}:{participant_uuid}:{user_id}"`, role by `registrant_id` vs row registrants, data = the raw participant object); one `qos` entry per point (`occurred_at = date_time`, `dedup_key =
  f"qos:{meeting_uuid}:{participant_uuid}:{user_id}:{date_time}"`, data `{"raw": point, "metrics":
  normalize_qos_point(point)}`). `meeting_uuid` from `get_meeting_metrics(live=True)["uuid"]`; `None` metrics →
  meeting not running → skip it.
- Lock: `cache.acquire_lock(key=DASHBOARD_LOCK_KEY, ttl_seconds=60)`; `None` → return 0 at once; release in `finally`.
- Budget: stop starting meetings after `DASHBOARD_BUDGET_SECONDS` (loop clock injectable for tests).
- `ZoomRateLimitError` → `logger.warning`, stop the whole step; other errors → `logger.exception`, next meeting.
- Tick: `"polled": self.dashboard.poll_live` and `"collected": self.dashboard.collect_finished` added after
  `"cleaned"` and before `"repaired"`; existing keys and order otherwise unchanged.

- [ ] **Step 1: Failing tests:**
  - `test_polls_meetings_in_window_and_writes_connections_and_qos` — fixture data → 2 `connection`, 6 `qos` entries,
    roles `organizer`/`client`.
  - `test_repeated_poll_overwrites_the_same_points` — two polls → still 6 `qos` entries (dedup).
  - `test_not_running_meeting_is_skipped_quietly` — metrics `None` → no entries, no exception log.
  - `test_rate_limit_stops_the_step` — first meeting raises `ZoomRateLimitError` → second meeting not requested.
  - `test_error_on_one_meeting_does_not_stop_others`.
  - `test_held_lock_skips_polling` — lock pre-acquired in `FakeCache` → 0, no Zoom calls.
  - `test_budget_stops_starting_new_meetings` — injected clock past 20 s after first meeting → second not polled.
  - scheduler: `test_tick_reports_polled_and_collected` and update existing equality asserts on the tick dict to
    include `"polled": 0, "collected": 0`.
- [ ] **Step 2–4:** run (fail), implement, run (pass) + full suite.
- [ ] **Step 5: Commit** `feat(zoom): poll live Dashboard quality of running meetings`.

### Task 7: Final collection after the meeting

**Files:**
- Modify: `app/controllers/meeting_dashboard.py`, `app/adapters/zoom_meeting_log.py` (queries from Task 1)
- Modify docs: `PROJECT_CONTEXT.md` (tick steps, log table, Dashboard), spec status line
- Test: `tests/controllers/test_meeting_dashboard.py`

**Interfaces:**
- `collect_finished(*, now)`: under the same lock and budget as `poll_live` (one acquisition for both when called
  from one tick is fine). Constants `COLLECT_PASS_DELAYS = (timedelta(minutes=5), timedelta(minutes=30))`.
  - Sessions: `get_sessions_to_collect(ended_before=now - 5 min)`; for each meeting, UUIDs from
    `get_session_uuids`; none → `get_meeting_metrics(meeting=str(zoom_meeting_id), live=False)["uuid"]`.
  - Pass `n` (0 or 1) is due when `now >= ended_at + COLLECT_PASS_DELAYS[n]` and `get_collection_passes(uuid) == n`.
  - A pass: `get_participants(live=False)` + `get_participants_qos(live=False)` by UUID → upsert `connection`/`qos`
    exactly as Task 6 (same keys, so past data overwrites live), plus `connection` data gets `leave_time`,
    `leave_reason`; then entry `kind="qos_collect_pass"`, `dedup_key=f"collect_pass:{uuid}:{n}"`.
  - After pass 1: entry `kind="qos_collected"`, `dedup_key=f"collected:{uuid}"`, `data={"missing": True}` when both
    passes returned nothing.
  - Rate limit / errors as in Task 6.

- [ ] **Step 1: Failing tests:**
  - `test_first_pass_waits_five_minutes` — ended 4 min ago → nothing; 6 min → pass 0 entries.
  - `test_second_pass_after_thirty_minutes_marks_collected`.
  - `test_past_data_overwrites_live_points` — live then past for the same minute → one `qos` entry with past `raw`.
  - `test_session_found_by_numeric_id_without_webhooks`.
  - `test_empty_past_data_is_marked_missing`.
  - `test_restarted_meeting_collects_every_session` — two `meeting_started` UUIDs → both collected.
- [ ] **Step 2–4:** run (fail), implement, run (pass) + full suite.
- [ ] **Step 5: Commit** `feat(zoom): collect Dashboard quality after a meeting ends`.

### Task 8: Calendar — loader

**Repo:** `~/PycharmProjects/calendar`, branch `feat/meeting-log`.

**Files:**
- Create: `packages/features/bookings/lib/getBookingMeetingLog.ts`,
  `packages/features/bookings/lib/getBookingMeetingLog.test.ts`
- Create (client-safe types/helpers if the component needs them): `apps/web/modules/bookings/components/meetingLogTimeline.ts`

**Interfaces:**
- Produces:
  - `export type MeetingLogEntry = { occurredAt: Date; source: string; kind: string; role: string | null;
    participantUuid: string | null; participantUserId: string | null; meetingUuid: string | null;
    zoomMeetingId: string | null; bookingUid: string | null; data: Record<string, unknown> }` (bigint as string).
  - `export async function getBookingMeetingLog(bookingUid: string): Promise<MeetingLogEntry[]>`:
    1. booking chain — `bookingUid` and its ancestors via `Booking.fromReschedule` (recursive CTE, depth ≤ 20);
    2. `meeting_row_id`s of `zoom_meeting` rows whose `booking_uid` is in the chain;
    3. log rows where `booking_uid` in chain **or** `meeting_row_id` in those ids, ordered by `occurred_at, id`.
    One statement. Missing `zoom_meeting_log` or `zoom_meeting` relation (`isMissingRelation`) → `[]` with a warning
    log, like `getBookingEmailDeliveries`.
- Header comment explains, as in the neighbours, why no `server-only` and no client imports from this module.

- [ ] **Step 1: Failing tests** in the style of `getBookingEmailDeliveries.test.ts`: maps rows (dates, bigint as
  string, `data` object); missing relation → `[]`; query includes the `fromReschedule` recursion.
- [ ] **Step 2–4:** run `TZ=UTC yarn test packages/features/bookings/lib/getBookingMeetingLog.test.ts` (fail),
  implement, run (pass); `yarn type-check:ci --force`.
- [ ] **Step 5: Commit** `feat(bookings): загрузчик лога встречи Zoom`.

### Task 9: Calendar — admin-only tRPC query

**Files:**
- Create: `packages/trpc/server/routers/viewer/bookings/getMeetingLog.schema.ts`, `getMeetingLog.handler.ts`,
  `getMeetingLog.handler.test.ts`
- Modify: `packages/trpc/server/routers/viewer/bookings/_router.tsx` (register `getMeetingLog` next to
  `getEmailDeliveries`)

**Interfaces:**
- Consumes: Task 8 `getBookingMeetingLog`.
- Produces `viewer.bookings.getMeetingLog` input `{ bookingUid: string }` → `{ bookingUid: string; entries:
  MeetingLogEntry[] }`; non-admin → `TRPCError FORBIDDEN` via `canManageUnconfirmedBookings(ctx.user.role)`.

- [ ] **Step 1: Failing tests:** admin gets entries (loader mocked); non-admin → FORBIDDEN and loader not called.
- [ ] **Step 2–4:** run (fail), implement + register, run (pass); type check.
- [ ] **Step 5: Commit** `feat(bookings): процедура лога встречи только для администратора`.

### Task 10: Calendar — "Лог встречи" panel

**Files:**
- Create: `apps/web/modules/bookings/components/MeetingLog.tsx`, `MeetingLog.test.tsx`, `meetingLogLabels.ts`,
  `meetingLogLabels.test.ts`, `meetingLogTimeline.ts`, `meetingLogTimeline.test.ts`
- Modify: `apps/web/modules/booking-audit/components/BookingHistoryPage.tsx` (render `<MeetingLog>` right after
  `<MeetingLinks>`, with a comment why there)

**Interfaces:**
- Consumes: Task 9 query.
- Pure helpers (client-safe, tested):
  - `groupConnections(entries) -> Connection[]` — one per (`participantUuid`, `participantUserId`) from `connection`
    entries, ordered by join time; a rejoin of the same `participantUuid` is a separate item.
  - `summarizeQuality(entries, connection) -> { audioLatencyAvgMs, audioLossMaxPct, videoLatencyAvgMs,
    videoLossMaxPct, jitterMaxMs, cpuMaxPct }` from `qos` `data.metrics` (nulls ignored).
  - `minuteRows(entries) -> { minute: string; organizer?: Metrics; client?: Metrics }[]`.
  - `isBad(metric, value)` with thresholds latency > 300 ms, loss > 5 %, jitter > 40 ms, CPU > 90 %.
  - `meetingLogLabels`: Russian labels for known `kind`s; unknown kind → shown raw.
- Panel: hidden for non-admins (query error FORBIDDEN → render nothing, like `FiscalDocuments`); empty log → short
  "Записей о встрече нет"; sections «Участники», «Хронология», «Качество по минутам».

- [ ] **Step 1: Failing tests:** helpers (rejoin → two connections; nulls ignored; thresholds); component renders the
  three sections from a fixture built from the bot's test fixtures; FORBIDDEN → renders nothing; unknown kind shown raw.
- [ ] **Step 2–4:** run (fail), implement, run (pass); `yarn biome check --write <files>`; type check.
- [ ] **Step 5: Commit** `feat(bookings): панель лога встречи Zoom на странице истории брони`.

### Task 11: End-to-end check on the Business test account

No code unless a defect shows up (fix it in the task that owns the code, with a test).

- [ ] Point the bot's `.env` at the Business account (`ZOOM_ACCOUNT_ID`/`CLIENT_ID`/`CLIENT_SECRET` from
  `scratchpad/zoom_business.env`, `ZOOM_HOST_USER_IDS=["VaCLdX3tTKGPXJU0d_9P0A"]`, webhook secret of that app's event
  subscription to `https://forward.lelikov.cloud/webhook/zoom`); apply `003` locally; restart bot; start calendar dev
  from `feat/meeting-log`. Do not change the account's email notification settings.
- [ ] Book a slot a few minutes ahead, join from two devices, rejoin once from one; watch `polled` > 0 in tick logs.
- [ ] After close: entries `meeting_closed`, `meeting_ended`; after 5 and 30 min: `qos_collect_pass` ×2 and
  `qos_collected`.
- [ ] Open the booking history page as admin → panel shows both participants (rejoin as two cards), chronology and the
  minute table; as a non-admin → no panel.
