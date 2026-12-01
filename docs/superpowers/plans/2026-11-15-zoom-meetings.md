# Zoom Meetings Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace Jitsi + GetStream with one Zoom meeting per Cal.com booking, personal registrant links behind the
existing Shortify short links, closing at `start + 54 min`, Zoom participant webhooks, and a re-runnable migration
of future bookings.

**Architecture:** A `zoom_meeting` table (our rows in Cal.com's PostgreSQL) is the source of truth for
booking → Zoom meeting → host → registrants → publication state → pending access revocations. `MeetingController`
works under a per-booking Redis lock: reserve (`pending`, under a short host-allocation lock) → Zoom → `scheduled`
→ publish links (`links_published_at`). Every write is conditional on the expected status. A minute cron hits
`/meeting/tick`: close due meetings, retry revocations (`pending_cleanup`), repair unfinished work. `/webhook/zoom`
stores participant events and drives the "client joined" Telegram message.

**Tech Stack:** Python 3.13, FastAPI, Dishka, raw SQL via `ISqlExecutor`, niquests via `BaseClient`, Redis, pytest
(`asyncio_mode = auto`), uv.

**Spec:** `docs/superpowers/specs/2026-11-15-zoom-meetings-design.md`

**Precondition:** spec "Этап 0" checks are done on a test Zoom account before Task 3; their results (error codes,
email behaviour) feed Task 3's `ZoomNotFoundError` mapping.

## Global Constraints

- Follow `CLAUDE.md`: interface in `app/interfaces/` → adapter/client → controller → `AppProvider` → route;
  `class Foo(IFoo)`; keyword-only params (`*`) in new multi-param methods; no `elif`, `else` only when clearly
  better; logs `structlog.get_logger(__name__)` with f-string messages (kwargs only for OpenSearch-filterable fields).
- `uv run ruff check app tests` and `uv run ruff format app tests` clean; `uv run pytest` green after every task.
- Commit messages: conventional style, no task number, no Claude attribution (e.g. `feat(zoom): ...`).
- Window from the booking **start only**: `window_start = start_time − 4 min`, `window_end = start_time + 54 min`.
  `end_time` is not used (Cal.com bookings are 60 min; 50 min consultation + rest). One function
  `meeting_window(start_time: datetime) -> tuple[datetime, datetime]` in `app/controllers/meeting.py`.
- Zoom meeting body: `type 2`, `timezone "UTC"`, `duration 54`, settings `join_before_host true`, `jbh_time 5`,
  `waiting_room false`, `use_pmi false`, `approval_type 0`, `registration_type 1`,
  `registrants_confirmation_email false`, `registrants_email_notification false`, `auto_recording "none"`.
- Short-link external ids stay: organizer `{uid}`, client `client_{uid}`; `not_before = window_start`,
  `expires_at = window_end` (unix seconds). Metadata keys stay `videoCallUrl` / `clientVideoCallUrl`.
- Locks: per booking `zoom:booking:{uid}` TTL 120 s; host allocation `zoom:host_allocation` TTL 30 s, **no Zoom calls
  while held**; acquire polls every 0.2 s up to the TTL; release only with the owner token.
- Timings: host "recent" gap 5 min; close alert 5 min after `window_end`; cleanup alert 5 min after the item was
  queued; repair settle 5 min; urgent repair alert when `window_start − now < 1 h`.
- Participants never get emails from migration or repair; Zoom registrant emails are off.
- Never match participants by display name.

## Review Focus

1. Crash after `scheduled` but before publication, or Shortify failing for one of the two links → row stays
   `links_published_at IS NULL`, repair republishes without emailing participants. Tests in Tasks 5 and 8.
2. Concurrency: two creates for one uid; cancel during create; reschedule during close → one Zoom meeting per
   booking, a cancelled booking never ends `scheduled`, extra meetings land in `pending_cleanup`. Tests in Tasks 5, 6, 8.
3. A lock expiring during a slow Zoom call is not released by its former owner (token check). Test in Task 4.
4. Failed revocations (old organizer's registrant, cancelled booking's meeting) are retried until done and alert
   after 5 min. Tests in Tasks 6 and 8.
5. Webhook signature over raw bytes with Cyrillic and spaces; crash between event insert and Telegram still
   notifies on redelivery; external participant without ids → `role = None`. Tests in Task 9.

Also pinned: single-word names (Task 3), reschedule of a booking without a row (Task 6), migration re-run over a
`pending` row and success only on confirmed short-link updates (Task 11), `ZoomNotFoundError` on close (Task 8).

---

## File Structure

| File | Responsibility |
|---|---|
| `migrations/002_zoom_meeting.sql` | tables `zoom_meeting`, `zoom_participant_event` |
| `app/dtos.py` | Zoom DTOs and enums |
| `app/interfaces/zoom.py` | `IZoomClient`, `IZoomMeetingDatabaseAdapter`, `IZoomEventDatabaseAdapter`, `IZoomWebhookController` |
| `app/interfaces/meeting.py` | new `IMeetingController`, `IMeetingSchedulerController` |
| `app/clients/zoom_client/` | low-level Zoom REST client on `BaseClient` + OAuth token fetch |
| `app/adapters/zoom.py` | `ZoomAdapter(IZoomClient)`: token cache, opens `ZoomClient` per call (like `adapters/mail.py`) |
| `app/adapters/zoom_meeting.py` | `ZoomMeetingDatabaseAdapter` |
| `app/adapters/zoom_event.py` | `ZoomEventDatabaseAdapter` |
| `app/controllers/locks.py` | `hold_lock`, `hold_booking_locks` context managers over `ICacheController` |
| `app/controllers/meeting.py` | rewritten `MeetingController`, `meeting_window()`, `pick_host()` |
| `app/controllers/meeting_scheduler.py` | `MeetingSchedulerController`: close, cleanup, repair |
| `app/controllers/zoom_webhook.py` | `ZoomWebhookController` |
| `app/controllers/zoom_migration.py` | `migrate_bookings()` logic for the script |
| `scripts/migrate_to_zoom.py` | CLI wiring for the migration |
| `tests/factories.py` | shared `make_settings`, `make_user`, `make_booking` |
| `tests/fakes.py` | `FakeSqlExecutor`, `FakeZoomClient`, `FakeShortener`, `FakeCache`, `FakeZoomMeetingDb` |

---

### Task 1: Shared test factories and Zoom settings

**Files:**
- Create: `tests/factories.py`, `tests/fakes.py`
- Modify: `tests/controllers/test_notification.py`, `tests/adapters/test_db.py`, `app/settings.py`

**Interfaces:**
- Produces: `make_settings(**overrides) -> Settings`, `make_user(**overrides) -> UserDTO`, `make_booking(**overrides) -> BookingDTO` in `tests/factories.py`; `FakeSqlExecutor` in `tests/fakes.py`, extended so `execute`/`execute_returning` record into `execute_calls: list[tuple[str, dict]]` and `execute_returning` returns `execute_returning_result`.
- Settings fields: `zoom_account_id: str`, `zoom_client_id: str`, `zoom_client_secret: str = Field(strict=True)`, `zoom_webhook_secret_token: str = Field(strict=True)`, `zoom_host_user_ids: list[str]` (env JSON: `ZOOM_HOST_USER_IDS='["id1","id2","id3"]'`), `zoom_enabled_since: datetime` (timezone-aware), `zoom_api_url: str = "https://api.zoom.us/v2"`, `zoom_oauth_url: str = "https://zoom.us/oauth/token"`.

- [ ] **Step 1:** Move the three factories from `test_notification.py` to `tests/factories.py` unchanged; add zoom defaults to `make_settings` (`zoom_host_user_ids=["host-1", "host-2", "host-3"]`, `zoom_enabled_since=datetime(2025, 12, 1, tzinfo=UTC)`, secrets `"test-..."`). Move `FakeSqlExecutor` to `tests/fakes.py`.
- [ ] **Step 2:** Add the fields to `Settings`.
- [ ] **Step 3:** `uv run pytest -q` → the 14 existing tests pass; ruff clean.
- [ ] **Step 4:** Commit `test: share factories and fakes; feat(settings): add Zoom settings`.

---

### Task 2: `zoom_meeting` storage

**Files:**
- Create: `migrations/002_zoom_meeting.sql`, `app/interfaces/zoom.py`, `app/adapters/zoom_meeting.py`, `tests/adapters/test_zoom_meeting.py`
- Modify: `app/dtos.py`, `app/interfaces/__init__.py`, `app/ioc.py`

**Interfaces:**
- Produces (in `app/dtos.py`):
  ```python
  class ZoomMeetingStatus(StrEnum): PENDING = "pending"; SCHEDULED = "scheduled"; CLOSED = "closed"; CANCELLED = "cancelled"
  class CleanupKind(StrEnum): DELETE_MEETING = "delete_meeting"; CANCEL_REGISTRANT = "cancel_registrant"

  @dataclass(frozen=True, slots=True)
  class ZoomRegistrantDTO: registrant_id: str; join_url: str; email: str

  @dataclass(frozen=True, slots=True)
  class CleanupActionDTO:
      kind: CleanupKind; zoom_meeting_id: int; queued_at: datetime
      registrant_id: str | None = None; email: str | None = None

  @dataclass(frozen=True, slots=True)
  class HostWindowDTO: booking_uid: str; host_user_id: str; window_start: datetime; window_end: datetime

  @dataclass(frozen=True, slots=True)
  class ZoomMeetingDTO:
      id: int; booking_uid: str; host_user_id: str; window_start: datetime; window_end: datetime
      status: ZoomMeetingStatus; zoom_meeting_id: int | None = None
      organizer: ZoomRegistrantDTO | None = None; client: ZoomRegistrantDTO | None = None
      links_published_at: datetime | None = None
      pending_cleanup: tuple[CleanupActionDTO, ...] = ()
      attempts: int = 0; last_error: str | None = None; updated_at: datetime | None = None
  ```
  Controllers derive new versions with `dataclasses.replace`.
- Produces `IZoomMeetingDatabaseAdapter` (`ZoomMeetingDatabaseAdapter(sql: ISqlExecutor)`, `Scope.REQUEST`):
  - `get_active_windows(*, start: datetime, end: datetime, exclude_booking_uid: str | None = None) -> list[HostWindowDTO]` — `pending`/`scheduled` with `window_start < :end AND window_end > :start`.
  - `insert_pending(*, booking_uid: str, host_user_id: str, window_start: datetime, window_end: datetime) -> ZoomMeetingDTO`
  - `get_by_booking_uid(booking_uid: str) -> ZoomMeetingDTO | None`
  - `get_by_zoom_meeting_id(zoom_meeting_id: int) -> ZoomMeetingDTO | None`
  - `update(meeting: ZoomMeetingDTO, *, expected_status: ZoomMeetingStatus) -> bool` — `UPDATE ... SET <all mutable columns>, updated_at = now() WHERE id = :id AND status = :expected_status RETURNING id`; `False` when nothing matched.
  - `get_due_for_close(*, now: datetime) -> list[ZoomMeetingDTO]` — `scheduled` and `window_end <= :now`.
  - `get_expired_pending(*, now: datetime) -> list[ZoomMeetingDTO]`
  - `get_with_pending_cleanup() -> list[ZoomMeetingDTO]` — `pending_cleanup <> '[]'::jsonb`.
  - `get_booking_uids_needing_repair(*, now: datetime, settled_before: datetime, starting_from: datetime) -> list[str]` — `public."Booking"` LEFT JOIN `zoom_meeting` on uid: `status = 'accepted'`, `"startTime" >= :starting_from`, `"startTime" + interval '54 minutes' > :now`, `"createdAt" < :settled_before`, and (`zm.id IS NULL` or (`zm.updated_at < :settled_before` and (`zm.status = 'pending'` or (`zm.status = 'scheduled'` and `zm.links_published_at IS NULL`)))).

- [ ] **Step 1:** Write `migrations/002_zoom_meeting.sql` (style of `001`, comment why each table exists). `zoom_meeting`: `id bigserial`, `booking_uid text NOT NULL UNIQUE`, `zoom_meeting_id bigint`, `host_user_id text NOT NULL`, `window_start/window_end timestamptz NOT NULL`, `organizer_registrant_id/organizer_join_url/organizer_email text`, same `client_`, `status text NOT NULL`, `links_published_at timestamptz`, `pending_cleanup jsonb NOT NULL DEFAULT '[]'`, `attempts int NOT NULL DEFAULT 0`, `last_error text`, `created_at/updated_at timestamptz NOT NULL DEFAULT now()`, `closed_at timestamptz`. Indexes: `(status, window_end)`; `(host_user_id, window_start, window_end)`; partial `(id) WHERE pending_cleanup <> '[]'::jsonb`; partial `(updated_at) WHERE status = 'scheduled' AND links_published_at IS NULL`. `zoom_participant_event` (used in Task 9): `id bigserial`, `zoom_meeting_id bigint NOT NULL`, `meeting_uuid text NOT NULL`, `booking_uid text`, `event text NOT NULL`, `event_time timestamptz NOT NULL`, `participant_uuid text`, `participant_user_id text`, `registrant_id text`, `role text`, `user_name text`, `email text`, `raw jsonb NOT NULL`, `created_at`; unique index `(meeting_uuid, event, COALESCE(participant_uuid, ''), event_time)`; index `booking_uid`.
- [ ] **Step 2: Write failing tests** (`FakeSqlExecutor`):
  - `test_get_active_windows_passes_bounds_and_maps_rows`.
  - `test_get_by_booking_uid_maps_registrants_and_cleanup` — row with registrant columns and `pending_cleanup=[{"kind": "delete_meeting", "zoom_meeting_id": 5, "queued_at": "2026-01-01T12:00:00+00:00"}]` → `organizer == ZoomRegistrantDTO(...)`, `pending_cleanup == (CleanupActionDTO(CleanupKind.DELETE_MEETING, 5, datetime(2026,1,1,12,tzinfo=UTC)),)`; null registrant columns → `None`.
  - `test_update_is_conditional` — values contain `id`, `expected_status="pending"`, `status="scheduled"`, `links_published_at`, `pending_cleanup` as JSON; `execute_returning_result=None` → `False`, `{"id": 1}` → `True`.
  - `test_needing_repair_passes_bounds` — values `now`, `settled_before`, `starting_from`.
- [ ] **Step 3:** Run `uv run pytest tests/adapters/test_zoom_meeting.py -v` → FAIL.
- [ ] **Step 4:** Implement DTOs, interface (re-export), adapter (docstring like `EmailEventDatabaseAdapter`: our table), `provide_zoom_meeting_db` (`Scope.REQUEST`). asyncpg datetimes are naive — attach UTC as `adapters/db.py::_fill_booking_dto` does.
- [ ] **Step 5:** Tests PASS; suite green; ruff clean.
- [ ] **Step 6:** Commit `feat(zoom): add zoom_meeting storage`.

---

### Task 3: Zoom API client

**Files:**
- Create: `app/clients/zoom_client/__init__.py`, `client.py`, `exceptions.py`; `app/adapters/zoom.py`; `tests/clients/__init__.py`, `tests/clients/test_zoom.py`
- Modify: `app/clients/base_client.py` (empty body → `{}`), `app/interfaces/zoom.py`, `app/ioc.py`

**Interfaces:**
- Produces `IZoomClient` (`ZoomAdapter(settings: Settings)`, `Scope.APP`):
  - `create_meeting(*, host_user_id: str, topic: str, start_time: datetime) -> int`
  - `update_meeting_time(*, zoom_meeting_id: int, start_time: datetime) -> None`
  - `add_registrant(*, zoom_meeting_id: int, email: str, name: str) -> ZoomRegistrantDTO`
  - `cancel_registrant(*, zoom_meeting_id: int, registrant_id: str, email: str) -> None`
  - `end_meeting(*, zoom_meeting_id: int) -> None`
  - `delete_meeting(*, zoom_meeting_id: int) -> None`
- Exceptions: `ZoomError(BaseClientError)`, `ZoomAuthenticationError(ZoomError, BaseAuthenticationError)`, `ZoomRateLimitError(ZoomError, BaseRateLimitError)`, `ZoomNotFoundError(ZoomError)` — HTTP 404 and the stage-0 codes for "meeting not started / not found / registrant not found".
- `ZoomClient(BaseClient)` takes the access token as `api_key`, header `Authorization: Bearer ...`. Module function `async def fetch_access_token(*, session: AsyncSession, oauth_url: str, account_id: str, client_id: str, client_secret: str) -> tuple[str, int]` (form POST, Basic auth, `grant_type=account_credentials`).
- `ZoomAdapter` caches `(token, expires_at)`, refetches when `< 5 min` left; on `ZoomAuthenticationError` drops the cache and re-raises.

Endpoints: `POST /users/{host}/meetings` (body from Global Constraints, `start_time` `%Y-%m-%dT%H:%M:%SZ`), `PATCH /meetings/{id}` (`start_time`), `POST /meetings/{id}/registrants` (`email`, `first_name`, `last_name`), `PUT /meetings/{id}/registrants/status` (`{"action": "cancel", "registrants": [{"id", "email"}]}`), `PUT /meetings/{id}/status` (`{"action": "end"}`), `DELETE /meetings/{id}`.

- [ ] **Step 1: Write failing tests** with a fake niquests session (records `method`, `url`, `json`, `headers`; returns objects with `status_code`, `content`, `json()`):
  - `test_create_meeting_sends_spec_settings` — URL `.../users/host-1/meetings`; `json["duration"] == 54`; `settings` equal to the Global Constraints dict exactly (incl. `registrants_confirmation_email is False`, `registrants_email_notification is False`, `jbh_time == 5`); `start_time == "2026-01-01T12:00:00Z"`; returns `int(response["id"])`.
  - `test_add_registrant_splits_name` — `"Анна Мария Петрова"` → `"Анна"` / `"Мария Петрова"`; returns `ZoomRegistrantDTO`.
  - `test_add_registrant_single_word_name` — `"Анна"` → `last_name == ""`.
  - `test_delete_meeting_404_raises_not_found`.
  - `test_empty_body_response_is_ok` — 204 on `end_meeting`.
  - `test_adapter_reuses_token_until_expiry` — two calls → one fetch; token with 4 min left → refetch.
- [ ] **Step 2:** Run `uv run pytest tests/clients/test_zoom.py -v` → FAIL.
- [ ] **Step 3:** Implement; `BaseClient._make_request` returns `{}` for empty `response.content`. Register `provide_zoom_client` (`Scope.APP`).
- [ ] **Step 4:** Tests PASS; suite green; ruff clean.
- [ ] **Step 5:** Commit `feat(zoom): add Zoom API client`.

---

### Task 4: Owner-token locks and admin alerts

**Files:**
- Create: `app/controllers/locks.py`, `tests/controllers/test_locks.py`
- Modify: `app/interfaces/cache.py`, `app/controllers/cache.py`, `app/interfaces/notification.py`, `app/controllers/notification.py`, `tests/controllers/test_notification.py`

**Interfaces:**
- `ICacheController.acquire_lock(*, key: str, ttl_seconds: int) -> str | None` — `SET key <uuid4 token> NX EX ttl`, returns the token or `None`.
- `ICacheController.release_lock(*, key: str, token: str) -> None` — Lua `if redis.call("get", KEYS[1]) == ARGV[1] then return redis.call("del", KEYS[1]) end return 0`.
- `app/controllers/locks.py`: `class LockTimeoutError(Exception)`; `@asynccontextmanager async def hold_lock(cache: ICacheController, *, key: str, ttl_seconds: int) -> AsyncIterator[None]` (poll 0.2 s up to `ttl_seconds`, then `LockTimeoutError`; release with token in `finally`); `@asynccontextmanager async def hold_booking_locks(cache: ICacheController, *, booking_uids: list[str]) -> AsyncIterator[None]` (keys `zoom:booking:{uid}` for unique uids in sorted order, TTL 120).
- `INotificationController.notify_admins(text: str) -> None` — to each `settings.admin_chat_ids`, HTML, link preview off; logs and swallows per-chat errors (as `MailWebhookController._notify_admins`).

- [ ] **Step 1: Write failing tests:**
  - `test_acquire_lock_uses_nx_ex_and_returns_token` (fake redis).
  - `test_release_lock_keeps_foreign_lock` — Review Focus 3: A acquires with ttl, key expires, B acquires, A releases with its token → key still holds B's token.
  - `test_hold_lock_waits_then_times_out` — held key, `ttl_seconds=1` → `LockTimeoutError`.
  - `test_hold_booking_locks_orders_keys` — `["b", "a", "b"]` → acquired `zoom:booking:a` then `zoom:booking:b`, both released.
  - `test_notify_admins_sends_to_every_admin_and_survives_failure`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement (`FakeCache` in `tests/fakes.py` honours NX/TTL with an injectable clock). **Step 4:** PASS, suite green.
- [ ] **Step 5:** Commit `feat: add owner-token locks and admin Telegram alerts`.

---

### Task 5: `MeetingController` — creation and publication

**Files:**
- Modify: `app/controllers/meeting.py` (rewrite), `app/interfaces/meeting.py`, `app/dtos.py`, `app/ioc.py`
- Test: `tests/controllers/test_meeting.py`

**Interfaces:**
- Consumes: Tasks 2–4.
- Produces in `app/dtos.py`: `@dataclass(frozen=True, slots=True) class MeetingLinksDTO: organizer_url: str | None; client_url: str | None`.
- `meeting_window(start_time: datetime) -> tuple[datetime, datetime]` → `(start − 4 min, start + 54 min)`.
- `pick_host(*, hosts: list[str], windows: list[HostWindowDTO], window_start: datetime, window_end: datetime) -> str | None` — busy = overlapping; recent = `window_start − 5 min <= w.window_end <= window_start`; first free non-recent in `hosts` order, else first free, else `None`.
- `IMeetingController`: `create_meeting(*, booking: BookingDTO, notify_admins_on_finish: bool = False) -> MeetingLinksDTO`; `get_meeting_url(booking: BookingDTO, external_id_prefix: str = "") -> str | None` (unchanged). `notify_admins_on_finish` is used by repair (Task 8).
- `MeetingController.__init__(self, *, booking_db: IBookingDatabaseAdapter, zoom_db: IZoomMeetingDatabaseAdapter, zoom_client: IZoomClient, shortener: IUrlShortener, cache: ICacheController, notification_controller: INotificationController, settings: Settings)`.
- Private helpers reused by Tasks 6, 8, 11: `_run_cleanup(meeting) -> ZoomMeetingDTO` (tries each `pending_cleanup` item, keeps failed ones; `ZoomNotFoundError` = done), `_publish(*, booking, meeting, old_booking_uid: str) -> MeetingLinksDTO` (spec "Публикация ссылок").

Flow under `hold_booking_locks([booking.uid])`, continuing from the row's state:
1. No row → under `hold_lock("zoom:host_allocation")`: `get_active_windows(start=window_start − 5 min, end=window_end)`, `pick_host`, `insert_pending`. No host → `logger.error`, `notify_admins` (uid, start), return `MeetingLinksDTO(None, None)`.
2. `pending` → `create_meeting`, both `add_registrant` (`booking.user`, `booking.client`), `update(..., status=scheduled, links_published_at=None, expected_status=PENDING)`. `False` (cancelled meanwhile) → append `DELETE_MEETING` for the new Zoom meeting to the current row's cleanup via `update(expected_status=<its current status>)`, run cleanup, return `MeetingLinksDTO(None, None)`. `ZoomError` → `update` with `attempts + 1`, `last_error`, return `(None, None)`.
3. `scheduled` and `links_published_at` null → `_publish`; `scheduled` with `links_published_at` → read links from Shortify via `get_meeting_url` (no Zoom calls).
4. `_publish`: per participant — Shortify `get_url(old)` exists → `update_url_data(old→new)` else `create_url`; both returned URLs → metadata (`_ensure_metadata_sync`, both keys) and `update(links_published_at=now, expected_status=SCHEDULED)`; any `None` → leave `links_published_at` null, `logger.warning`, the missing link in the returned DTO is the registrant's `join_url`.

- [ ] **Step 1: Write failing tests** (fakes in `tests/fakes.py`: `FakeZoomClient` with per-method failure injection, `FakeZoomMeetingDb` in memory honouring `expected_status`, `FakeShortener`, `FakeCache`; `AsyncMock` notifications):
  - `test_meeting_window_uses_start_only` — start 10:00, end 11:00 → `(9:56, 10:54)`.
  - `pick_host` cases: none busy → `"host-1"`; host-1 overlaps → `"host-2"`; all overlap → `None`; host-1 window ends 9:54 for a 9:56 window and host-2 free → `"host-2"`; only host-1 free and recent → `"host-1"`; end at `window_start − 5 min` is recent, `− 6 min` is not.
  - `test_create_meeting_creates_zoom_meeting_and_publishes` — booking 12:00–13:00 → row `scheduled`, window 11:56–12:54, `links_published_at` set; links created for `"booking-uid"` and `"client_booking-uid"` with `not_before == window_start.timestamp()`, `expires_at == window_end.timestamp()`; metadata both keys; returns short URLs.
  - `test_one_short_link_fails_leaves_unpublished` (Review Focus 1) — `create_url` returns `None` for the client → `links_published_at is None`, `client_url == client join_url`, organizer short URL returned.
  - `test_resume_scheduled_unpublished_only_publishes` — row `scheduled`, unpublished → no Zoom calls, links published.
  - `test_fourth_meeting_in_slot_alerts_admins`.
  - `test_zoom_failure_leaves_pending_row` — `add_registrant` raises `ZoomError` → `pending`, `attempts == 1`.
  - `test_parallel_creates_same_uid_make_one_meeting` (Review Focus 2) — `asyncio.gather` of two `create_meeting` for one booking → one Zoom meeting.
  - `test_parallel_creates_get_distinct_hosts` — three bookings, one slot → hosts `{"host-1","host-2","host-3"}`.
  - `test_cancel_during_create_queues_meeting_for_deletion` (Review Focus 2) — `FakeZoomClient.add_registrant` hook flips the row to `cancelled` → final status `cancelled`, the created Zoom meeting deleted (or in `pending_cleanup` if delete fails).
- [ ] **Step 2:** Run `uv run pytest tests/controllers/test_meeting.py -v` → FAIL.
- [ ] **Step 3:** Implement; `provide_meeting_controller` (`Scope.REQUEST`). Keep the old `create_meeting_url`/`delete_meeting_url` until Task 7 so the suite stays green.
- [ ] **Step 4:** PASS; suite green; ruff clean.
- [ ] **Step 5:** Commit `feat(zoom): create and publish Zoom meetings`.

---

### Task 6: Reschedule, reassign, cancel

**Files:**
- Modify: `app/controllers/meeting.py`, `app/interfaces/meeting.py`
- Test: `tests/controllers/test_meeting.py`

**Interfaces:**
- `IMeetingController.reschedule_meeting(*, booking: BookingDTO, notify_admins_on_finish: bool = False) -> MeetingLinksDTO` (`booking.from_reschedule` = old uid)
- `IMeetingController.reassign_organizer(*, booking: BookingDTO) -> str | None`
- `IMeetingController.cancel_meeting(*, booking: BookingDTO) -> None`
- `IMeetingController.run_cleanup(*, booking_uid: str) -> int` — public wrapper over `_run_cleanup` under the booking lock (used by Task 8); returns the number of items done.

Behaviour (spec "Сценарии брони"), all under `hold_booking_locks`:
- Reschedule (locks old + new uid). Old row `scheduled`: under the host lock, `get_active_windows(..., exclude_booking_uid=old_uid)`; own host free → `update(uid=new, window=new, links_published_at=None, expected_status=SCHEDULED)`, release host lock, then `update_meeting_time`; busy → `pick_host`, `update(uid=new, window=new, host=new, status=PENDING, zoom_meeting_id=None, registrants=None, links_published_at=None, pending_cleanup += DELETE_MEETING(old id))`, release host lock, then Task 5 step 2 onwards. No host → alert as in Task 5. Then `_run_cleanup`, `_publish(old_booking_uid=old_uid)`. Old row missing or not `scheduled` → old row (if `pending`) `cancelled`; Task 5 flow for the new uid with `_publish(old_booking_uid=old_uid)`.
- Reassign (lock uid). No row → `logger.error`, `notify_admins` ("бронь на Jitsi, переназначение вручную"), return `None`. Row `scheduled`: `pending_cleanup += CANCEL_REGISTRANT(old organizer)`, `add_registrant(booking.user)`, `update(organizer=new, links_published_at=None, ...)`, `_run_cleanup`, `_publish(old_booking_uid=uid)`; return organizer link.
- Cancel (lock uid). Row `pending`/`scheduled` → `update(status=CANCELLED, pending_cleanup += DELETE_MEETING if zoom_meeting_id)`, `_run_cleanup`. Always `shortener.delete_url` for both external ids.

- [ ] **Step 1: Write failing tests:**
  - `test_reschedule_same_host_patches_meeting` — old row host-1 at 12:00, booking at 15:00 with `from_reschedule="old-uid"` → `update_meeting_time(start_time=15:00)`, row uid `"booking-uid"`, window 14:56–15:54; `update_url_data` old `"old-uid"` → new `"booking-uid"` and `"client_old-uid"` → `"client_booking-uid"`.
  - `test_reschedule_to_busy_host_recreates_meeting` — host-1 busy at 15:00 → new meeting on host-2, old meeting deleted, cleanup empty.
  - `test_reschedule_old_delete_fails_stays_in_cleanup` — `delete_meeting` raises `ZoomError` → `pending_cleanup` holds `DELETE_MEETING(old id)`.
  - `test_reschedule_without_old_row_creates_and_renames_links` — Shortify has `old-uid` links → new meeting, `update_url_data` old→new, no `create_url`.
  - `test_reassign_replaces_organizer_registrant` — `cancel_registrant(old id)`, new registrant, client unchanged, organizer link returned.
  - `test_reassign_cancel_registrant_failure_kept_for_retry` (Review Focus 4) — `cancel_registrant` raises → `pending_cleanup` holds `CANCEL_REGISTRANT(old id, old email)`, new organizer still registered.
  - `test_reassign_without_row_alerts_admins`.
  - `test_cancel_deletes_meeting_and_links`; `test_cancel_delete_failure_kept_for_retry` → status `cancelled`, cleanup holds the delete.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** PASS; suite green; ruff clean.
- [ ] **Step 5:** Commit `feat(zoom): handle reschedule, reassign and cancel`.

---

### Task 7: Switch `BookingController` to Zoom

**Files:**
- Modify: `app/controllers/booking.py`, `app/interfaces/meeting.py` (drop `create_meeting_url`, `delete_meeting_url`), `app/controllers/meeting.py` (drop JWT/Jitsi code), `app/ioc.py`
- Test: `tests/controllers/test_booking.py`

**Interfaces:**
- Consumes Tasks 5–6. `BookingController.__init__` loses `shortener` and `chat_controller`.

- [ ] **Step 1: Write failing tests** (`AsyncMock` meeting/notification controllers, fake booking db):
  - `test_created_booking_notifies_with_zoom_links` — `MeetingLinksDTO("o", "c")` → `notify_organizer(meeting_url="o")`, `notify_client(meeting_url="c")`.
  - `test_rescheduled_booking_uses_reschedule_meeting`.
  - `test_reassigned_booking_uses_reassign_organizer`.
  - `test_cancelled_booking_cancels_meeting`; `test_calendar_pay_cancellation_does_not_touch_meeting`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement: `_process_booking_flow` → `reschedule_meeting` when `is_update_url_data` else `create_meeting`; remove `_create_new_chat` and chat deletions. **Step 4:** PASS; suite green; ruff clean.
- [ ] **Step 5:** Commit `feat(zoom): use Zoom meetings in booking flow`.

---

### Task 8: Scheduler — close, cleanup, repair

**Files:**
- Create: `app/controllers/meeting_scheduler.py`, `tests/controllers/test_meeting_scheduler.py`
- Modify: `app/interfaces/meeting.py`, `app/routes.py`, `app/ioc.py`

**Interfaces:**
- `IMeetingSchedulerController.tick(*, now: datetime) -> dict[str, int]` → `{"closed": n, "cleaned": k, "repaired": m}`; `MeetingSchedulerController(*, zoom_db, zoom_client, booking_db, meeting_controller: IMeetingController, notification_controller, notification_state_controller: INotificationStateController, cache: ICacheController, settings: Settings)` (`Scope.REQUEST`).
- Route `POST /meeting/tick`, `admin-api-token` like `/booking/reminder`, calls `tick(now=datetime.now(UTC))`.

Each part in its own `try` (exception logged, other parts run); each row under `hold_booking_locks([uid])`, re-read after locking.
- Close: `end_meeting`, `delete_meeting` (`ZoomNotFoundError` = fine), `update(status=CLOSED, closed_at=now, expected_status=SCHEDULED)`. `ZoomError` → `attempts + 1`, `last_error`; `now − window_end > 5 min` → alert once (state key `zoom_close_alert`, room uid, ttl 1 day). `get_expired_pending` → `CANCELLED`.
- Cleanup: `get_with_pending_cleanup` → `meeting_controller.run_cleanup(booking_uid=...)` (Task 6); any item with `now − queued_at > 5 min` still failing → alert once (key `zoom_cleanup_alert`, room `{uid}:{kind}:{zoom_meeting_id}:{registrant_id}`).
- Repair: `get_booking_uids_needing_repair(now=now, settled_before=now − 5 min, starting_from=settings.zoom_enabled_since)`; load booking; `from_reschedule` and no row → `reschedule_meeting(..., notify_admins_on_finish=True)`, else `create_meeting(..., notify_admins_on_finish=True)`. Finished (row `scheduled` with `links_published_at`) → `notify_admins` "встреча восстановлена для брони {uid}, проверьте, что у участников есть ссылка". Not finished and `window_start − now < 1 h` → urgent alert once (key `zoom_repair_alert`). No participant notifications.

- [ ] **Step 1: Write failing tests:**
  - `test_tick_closes_due_meeting`.
  - `test_close_treats_not_found_as_done`.
  - `test_close_failure_retries_and_alerts_once_after_5_minutes` — at `+2 min` no alert, `+6 min` alert, `+7 min` none.
  - `test_reschedule_during_close_is_serialized` (Review Focus 2) — close and `reschedule_meeting` of the same row run concurrently → either the row is closed and reschedule recreates, or rescheduled and not closed; never a `closed` row with the new uid and a live window.
  - `test_cleanup_retries_and_alerts_after_5_minutes` (Review Focus 4).
  - `test_expired_pending_row_becomes_cancelled`.
  - `test_repair_creates_missing_meeting_and_alerts_admins`; `test_repair_publishes_scheduled_unpublished` (Review Focus 1); `test_repair_uses_reschedule_for_rescheduled_booking`; `test_repair_passes_zoom_enabled_since`; `test_repair_failure_close_to_start_sends_urgent_alert_once`.
  - `test_close_error_does_not_block_repair`.
  - `test_tick_route_requires_admin_token` — `TestClient` with Dishka overrides, wrong token → 403.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** PASS; suite green; ruff clean.
- [ ] **Step 5:** Commit `feat(zoom): close, clean up and repair meetings on schedule`.

---

### Task 9: Zoom webhooks

**Files:**
- Create: `app/adapters/zoom_event.py`, `app/controllers/zoom_webhook.py`, `tests/controllers/test_zoom_webhook.py`, `tests/test_zoom_signature.py`
- Modify: `app/schemas.py`, `app/dtos.py`, `app/interfaces/zoom.py`, `app/routes.py`, `app/ioc.py`

**Interfaces:**
- DTOs: `ZoomWebhookEventType(StrEnum)` (`MEETING_STARTED="meeting.started"`, `MEETING_ENDED="meeting.ended"`, `PARTICIPANT_JOINED="meeting.participant_joined"`, `PARTICIPANT_LEFT="meeting.participant_left"`); `ZoomParticipantDTO(participant_uuid, user_id, user_name, email, registrant_id)` all `str | None`; `ZoomWebhookEventDTO(event: ZoomWebhookEventType, event_time: datetime, zoom_meeting_id: int, meeting_uuid: str, participant: ZoomParticipantDTO | None, raw: dict)`.
- Schema `ZoomWebhookEvent` (`event`, `event_ts` ms, `payload.object.id` str|int → int, `payload.object.uuid`, optional `payload.object.participant`) with `.to_dto(raw: dict)`.
- `IZoomEventDatabaseAdapter.save_event(*, event: ZoomWebhookEventDTO, booking_uid: str | None, role: str | None) -> bool` — `INSERT ... ON CONFLICT DO NOTHING RETURNING id`.
- `IZoomWebhookController.handle_event(event: ZoomWebhookEventDTO) -> None`; deps `zoom_db`, `zoom_event_db`, `booking_db`, `notification_controller`, `notification_state_controller`.
- In `app/routes.py`: `def validate_zoom_signature(*, body: bytes, timestamp: str, signature: str, secret: str) -> bool` — message is `b"v0:" + timestamp.encode() + b":" + body` (raw bytes, never an f-string of `body`), `"v0=" + hexdigest`, `hmac.compare_digest`; `def zoom_url_validation_response(*, plain_token: str, secret: str) -> dict[str, str]`.
- Route `POST /webhook/zoom` reads `await request.body()` before parsing: bad signature → 403; `endpoint.url_validation` → validation response; event not in `ZoomWebhookEventType` → 200 ignored; else parse and `handle_event`.

Role: registrant id match → role; else case-insensitive email match → role; else `None`. Client joined → if not `was_notified(room=uid, key="client_enter_notified")`: `notify_organizer_telegram(user=booking.user, booking=booking, trigger_event=TriggerEvent.MEET_CLIENT_JOINED, meeting_url=booking.metadata.get("videoCallUrl"))`, then `mark_notified(ttl 2 h)`. This check does **not** depend on `save_event`'s result.

- [ ] **Step 1: Write failing tests:**
  - `test_signature_matches_independent_hmac` — body `'{"event": "meeting.started", "payload": {"name": "Встреча с психологом"}}'.encode()`, timestamp `"1700000000"`, secret `"s3cret"`; expected signature computed in the test with `hmac.new(b"s3cret", b"v0:1700000000:" + body, hashlib.sha256).hexdigest()` → valid; one byte changed → invalid.
  - `test_url_validation_response`.
  - `test_client_joined_saves_event_and_notifies_organizer`.
  - `test_role_by_email_when_no_registrant_id`.
  - `test_external_participant_without_ids_saved_without_role` → `role=None`, no Telegram.
  - `test_duplicate_delivery_notifies_once` — second delivery, `save_event` `False`, state already marked → one Telegram.
  - `test_redelivery_after_crash_before_telegram_notifies` — `save_event` returns `False` (row exists) and state not marked → Telegram sent.
  - `test_unknown_meeting_saved_without_booking`.
  - `test_schema_accepts_string_meeting_id`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement and register providers. **Step 4:** PASS; suite green; ruff clean.
- [ ] **Step 5:** Commit `feat(zoom): store Zoom participant webhooks`.

---

### Task 10: Remove Jitsi, GetStream and `/meeting_test`; update docs

**Files:**
- Delete: `app/adapters/get_stream.py`, `app/controllers/chat.py`, `app/interfaces/chat.py`, `app/controllers/meet_webhook.py`
- Modify: `app/interfaces/__init__.py` (imports and `__all__` entries `IChatClient`, `IChatController`, `IMeetWebhookController`), `app/handlers/messages.py` (drop `MEETING_TEST_*`, `_send_meeting_test_links`, `meeting_test`, `cancel_meeting_test`, `_parse_meeting_test_value`, `meeting_test_interactive`), `app/controllers/telegram.py` (bot command menu, if it lists `meeting_test`), `app/routes.py` (`/jitsi/webhook`), `app/schemas.py` (`JitsiWebhookEvent`), `app/dtos.py` (`MeetWebhookEventType`, `MeetWebhookEventDTO`), `app/interfaces/meeting.py` (`IMeetWebhookController`; keep `INotificationStateController`), `app/ioc.py`, `app/settings.py` (remove `jitsi_jwt_token`, `meeting_host_url`, `meeting_jwt_aud`, `meeting_jwt_iss`, `chat_api_key`, `chat_api_secret`, `chat_user_id_encryption_key`), `tests/factories.py`, `pyproject.toml` + `uv.lock` (`uv remove stream-chat`; `uv remove pyjwt` if `grep -rn "import jwt" app` is empty), `PROJECT_CONTEXT.md`, `CLAUDE.md`.

- [ ] **Step 1:** Delete and edit as listed.
- [ ] **Step 2:** `grep -rniE "jitsi|getstream|get_stream|stream_chat|meeting_test|IChatC|IMeetWebhook|chat_api" app tests` → no matches.
- [ ] **Step 3:** `uv run python -c "import app.interfaces, app.ioc, app.routes, app.handlers.messages"` → no ImportError; `uv run pytest -q` green; ruff clean.
- [ ] **Step 4:** Commit `refactor: remove Jitsi, GetStream and meeting_test`.

---

### Task 11: Migration script

**Files:**
- Create: `app/controllers/zoom_migration.py`, `scripts/__init__.py`, `scripts/migrate_to_zoom.py`, `tests/controllers/test_zoom_migration.py`

**Interfaces:**
- `@dataclass class MigrationReport: migrated: list[str]; skipped: list[str]; failed: list[tuple[str, str]]; manual: list[str]`
- `async def migrate_bookings(*, bookings: list[BookingDTO], meeting_controller: IMeetingController, zoom_db: IZoomMeetingDatabaseAdapter, shortener: IUrlShortener, now: datetime, apply: bool) -> MigrationReport`
- CLI: `uv run python -m scripts.migrate_to_zoom [--apply]`. Builds `make_async_container(AppProvider())`, `Scope.REQUEST`, loads `booking_db.get_bookings(start_time_from=settings.zoom_enabled_since, start_time_to=now + 365 days)` (accepted only), prints the report, closes the container. No check against the clock: the boundary is fixed and re-runs are safe.

Per booking, in order: `meeting_window(start)[0] <= now` → `manual`; row `scheduled` with `links_published_at` → `skipped`; `shortener.get_url` is `None` for `uid` or `client_{uid}` → `failed` "no short link", no Zoom calls; `apply=False` → `migrated` (dry run) without calls; else `create_meeting(booking=booking)` → row now `scheduled` with `links_published_at` → `migrated`, else `failed` with the row's `last_error` or "links not published".

- [ ] **Step 1: Write failing tests:**
  - `test_dry_run_makes_no_zoom_calls`.
  - `test_published_row_is_skipped`.
  - `test_pending_row_is_resumed` — row `pending` → migrated, one Zoom meeting.
  - `test_missing_short_link_is_failed_and_untouched`.
  - `test_opened_window_goes_to_manual`.
  - `test_apply_updates_existing_short_links` — `update_url_data` with `old == new` for both, `create_url` not called, `migrated`.
  - `test_short_link_update_returning_none_is_failed` — `update_url_data` → `None` for the client → `failed`; re-run with Shortify healthy → `migrated`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** PASS; suite green; ruff clean.
- [ ] **Step 5:** Commit `feat(zoom): add migration script for future bookings`.

---

## Rollout (not code; from spec)

1. Stage 0 checks on a test Zoom account (spec list) — before Task 3.
2. Apply `migrations/002_zoom_meeting.sql`; set Zoom env vars and a fixed `ZOOM_ENABLED_SINCE` (e.g. the next full
   hour after the planned script run); never move it afterwards.
3. Deploy. Run `python -m scripts.migrate_to_zoom`, review, then `--apply`; re-run until `failed` is empty; handle
   `manual` by hand.
4. Enable the minute cron on `/meeting/tick` and the Zoom webhook subscription (`meeting.started`, `meeting.ended`,
   `meeting.participant_joined`, `meeting.participant_left`) at `/webhook/zoom`.
5. Keep Jitsi and GetStream running until the last booking before the boundary and every `manual` booking has ended.
