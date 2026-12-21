# Project Context: calendar-bot

## Overview
Calendar-bot is a FastAPI + Aiogram service for consultation booking workflows. It processes booking events,
creates Zoom meetings with personal join links, sends email/Telegram notifications, and consumes external
webhooks (booking provider, email provider, Zoom).

Architecture is interface-driven: domain protocols live in `app/interfaces`, while implementations are provided
through Dishka DI container (`app/ioc.py`) with `APP` and `REQUEST` scopes.

## Runtime & Entrypoints
- `app/main.py`
  - Creates FastAPI app and Dishka container (`AppProvider + FastapiProvider + AiogramProvider`).
  - Configures CORS and validation error handler.
  - Lifespan startup: logger setup, optional Sentry init, Telegram webhook/bootstrap startup.
  - Lifespan shutdown: disposes SQLAlchemy engine.
- `app/polling.py`
  - `python -m app.polling`: fetches Telegram updates by long polling instead of the `POST /telegram` webhook, so
    nothing has to reach the service from Telegram. Used with `TELEGRAM_UPDATES_MODE=polling`, set for this process
    and for the web app alike: the web app then leaves the webhook alone, and this process removes it (pending
    updates are kept) and sets the commands menu. Run exactly one such process per bot token - Telegram answers a
    second one with 409. Updates are handled one at a time; an update whose handler raised is logged and still
    confirmed - unlike the webhook, where Telegram repeats an update answered with an error. With the default `webhook` mode the process refuses to start.
- `app/routes.py`
  - HTTP endpoints for booking events/reminders and external webhooks.
  - Booking events are processed in background tasks with a fresh `Scope.REQUEST` container.
- `scripts/migrate_to_zoom.py`
  - One-off move of future bookings (start >= `zoom_enabled_since`) from Jitsi to Zoom, keeping their short links;
    dry run by default, `--apply` to write. Logic in `controllers/zoom_migration.py`; bookings whose window has
    opened or whose organizer was reassigned go to "manual"; `--apply` persists that as a `zoom_meeting` row with
    status `manual` (no host), which the repair job and webhooks then leave alone. Exits with 1 when any booking failed.
  - The repair job never takes a booking without a `zoom_meeting` row that was created before `zoom_released_at`
    (the moment this service started making Zoom meetings; unset, it is `zoom_enabled_since`):
    such bookings are migrated only by this script, so a `failed` one stays without Zoom until the script is re-run.
  - Shipped in the Docker image: `python -m scripts.migrate_to_zoom [--apply]`.
- `scripts/export_booking_users.py`
  - `python -m scripts.export_booking_users > users.csv`: read-only CSV (`email,booking_user_uuid,name`, the import format of
    the club admin page) of `get_unlocked_booking_users()`; the service user is left out, users without e-mail or uuid are
    skipped and counted on stderr; names starting with `=`, `+`, `-`, `@`, tab or CR get a leading `'`. Nothing is written
    anywhere else and no row is logged.
- `scripts/rename_zoom_meetings.py`
  - One-off rename of the Zoom meetings of future bookings to the topic by psychologist and tariff (see
    `MeetingController`); dry run by default, `--apply` to write, safe to re-run. Logic in
    `controllers/zoom_rename.py`: takes `pending` and `scheduled` rows that have a Zoom meeting, skips the rest.
    Exits with 1 when any meeting failed. `python -m scripts.rename_zoom_meetings [--apply]`.

## HTTP Routes
- `GET /join`
  - Static page (`app/static/zoom_join.html`) with the two ways into a Zoom meeting: the web client and the Zoom
    app. The participant's Zoom join link is in the address after `#`, so it is never sent to this service; the
    page accepts only `https://*.zoom.us/w|j/<id>` links. With `Settings.zoom_join_page_url` set, short links
    (and the direct links given while Shortify is down) lead to this page instead of Zoom's own one, which offers
    no browser option on a phone. Web client address: `https://app.zoom.us/wc/<id>/join?<same query>`.
- `POST /booking`
  - Validates Cal.com signature (`x-cal-signature-256`) unless debug mode.
  - Schedules async background booking processing.
- `POST /booking/reminder`
  - Protected by `admin-api-token` header.
  - Triggers reminder notifications for a time window or a specific booking UID.
- `GET /webhook/mail`
  - Healthcheck endpoint.
- `POST /webhook/mail`
  - Validates Unisender webhook signature (MD5 auth check), then handles event.
- `POST /telegram`
  - Validates Telegram secret token, forwards update to Aiogram dispatcher.
  - Not called by Telegram in `polling` mode (see `app/polling.py`).
- `POST /meeting/tick`
  - Protected by `admin-api-token` header; called by a minute cron.
  - Runs `MeetingSchedulerController.tick`: closes meetings, cleans up, reads Zoom Dashboard quality, repairs, and
    checks that Cal.com's Zoom license limits (`Team.zoomLicenseLimit`, `EventType.usesZoomLicense`) fit the
    configured hosts, then runs the club access step. Answers `{"warned", "closed", "cleaned", "polled", "collected", "repaired"}`
    plus `CLUB_RESULT_KEYS` (`club_windows`, `club_warned`, `club_transferred`, `club_locked`, `club_unlocked`) counts; counters only,
    no identifiers; the keys are always present (zeros when the club is off, busy or its step failed).
- `POST /webhook/zoom`
  - Validates Zoom signature (`x-zm-signature`, HMAC-SHA256 with the webhook secret token), rejects a
    `x-zm-request-timestamp` more than 90 minutes away from now (replay protection; the window covers Zoom's own retries) and answers the
    `endpoint.url_validation` challenge; malformed payloads are acknowledged.
  - Stores participant events and forwards them to `ZoomWebhookController`.

## Interfaces (Protocols)
Interfaces are grouped by domain in `app/interfaces` and re-exported from `app/interfaces/__init__.py`:
- Booking: `IBookingDatabaseAdapter`, `IBookingController`
- Booking constraints: `IBookingConstraintsAnalyzer`
- Meeting: `IMeetingController`, `IMeetingSchedulerController`, `IMeetingLogController`,
  `IMeetingDashboardController`, `INotificationStateController`
- Zoom: `IZoomClient`, `IZoomMeetingDatabaseAdapter`, `IZoomEventDatabaseAdapter`, `IMeetingLogDatabaseAdapter`,
  `IZoomWebhookController`
- Mail: `IEmailClient`, `IEmailController`, `IMailWebhookController`, `IEmailEventDatabaseAdapter`
- Notification: `INotificationController`
- Cache: `ICacheController`
- Infra: `ISqlExecutor`, `IUrlShortener`, `ITelegramController`

## Controllers
- `BookingController`
  - Main booking orchestration for events:
    - created, rescheduled, payment initiated (used as reassignment flow), cancelled.
  - Handles reminder sending with deduplication via notification state cache.
  - Performs booking constraints validation on create and can reject + delete invalid bookings.
  - Coordinates meeting lifecycle (create, reschedule, reassign, cancel) and organizer/client notifications.
  - Reassignment acts on the organizer read under the booking lock (`reassign_organizer` takes the lock once and
    re-reads; `reassign_organizer_locked` is the same work for a caller that already holds it; `published_link_locked`
    says whether the current psychologist has a link). `BookingController.handle_reassigned_for_current` never
    messages `booking_service_user_id` and sends each message once per `reassign_prev|reassign_new:{version}:{user}`.
  - Reassignment webhook (`_handle_reassigned`), club branches only when `club_access_enabled` is on and the booking has
    an `assignment_version` (otherwise: no club table read, no fork call, the ordinary path). The controller gets the
    club state db, the reassign client and `IClubTransferCompleter` (never the club controller: it depends on this one).
    1) An open transfer exists (the command answer is not stored): `result(attempt_key)`; `reassigned` -> `finish_transfer`
    (False: follow the stored status) -> close the previous psychologist's club row as `transferred`
    (`completer.close_booking_row`, the same helper the step uses) -> `complete_transfer`. Any other answer or an error
    -> `defer_reassign(booking, current version)` and return (recovery owns finishing the attempt). Dry mode behaves as
    live here: a webhook for a bot hand-over is completed (Zoom moved, messages sent) because the fork already moved it.
    2) Otherwise re-read the booking: a transfer with `result_version == assignment_version` -> `complete_transfer`; an
    unfinished older bot transfer of this booking (`unfinished_transfers_for_booking`) -> `complete_transfer` for it (queues the current assignment, skips itself as stale),
    the ordinary path for the current version, and `clear_pending_reassign` only when that path returned True.
    3) Otherwise the ordinary path. A failure in 1-2 never reaches the caller: it is logged (class name), the change is
    deferred when possible; when it cannot be, a booking whose `reassign_by_id` is the service user (the fork's mark of a bot
    hand-over) is left to recovery, and the ordinary path runs only when no bot hand-over is known for the booking.
- `BookingConstraintsAnalyzer`
  - Enforces constraints:
    - minimum interval between bookings,
    - max bookings per month,
    - max bookings per year,
    - no overlapping future active consultation.
  - Returns structured rejection data (`reasons`, `rejection_type`, `available_from`, etc.).
- `MeetingController`
  - Creates/reschedules/cancels one Zoom meeting per booking with registrant-based personal links.
  - Allocates a host from `zoom_host_user_ids` (per-booking and host-allocation locks via the cache).
  - Names the meeting `Психолог {name} - Социальный тариф` / `... - Коммерческий тариф` (`controllers/tariff.py`:
    commercial is a personal copy of the managed event type with slug `full_price_event_slug`, everything else is
    social; without an organizer the topic is the booking title). After a reassignment the kept meeting is renamed
    before the new organizer is registered, so a failed rename is retried with the registration.
  - Publishes short links (`{uid}`, `client_{uid}`) valid from start - 4 min to start + 54 min and syncs
    booking metadata (`videoCallUrl`, `clientVideoCallUrl`).
  - Under the booking lock re-reads the booking from Cal.com and stops unless it is `accepted`; a cancellation
    without a row leaves a `cancelled` tombstone (no host). A meeting not created in the same call gets its time
    set in Zoom before publishing. `manual` rows are never touched (one admin alert per booking).
  - Booking locks are prolonged while held. Rows are versioned: every update requires the version it read, so a
    handler that outlived its lock stops. The version is checked before every Shortify write; a stale write that
    was sent anyway (answered or not) unpublishes the current row for the repair job. A lost row deletes its Zoom meeting only if no
    active row (looked up by `zoom_meeting_id`) still uses it.
  - Every meeting is created with the agenda `booking:{uid}`. Creation is not repeated after a network error;
    a run that resumes a row left by an earlier one first looks the meeting up in the host's list by that agenda and takes it, so a
    meeting whose create answer was lost is not left behind (needs the Zoom scope to list a user's meetings; when
    the list cannot be read the meeting is created anyway). An unfinished row registered for an organizer the
    booking no longer has (a reschedule that changed the organizer) drops that registration before publishing.
  - Deleting a meeting (close and cleanup queue) ends it first: Zoom does not delete a meeting in progress.
    Ending is asynchronous, so after a successful end the delete is retried a few times on code 3002.
- `MeetingSchedulerController`
  - Minute tick: closes meetings at start + 54 min, runs queued cleanups, repairs unpublished/failed meetings
    and alerts admins when something stays stuck. Once-per-key alerts are marked sent only when delivered;
    undelivered "meeting restored" alerts are queued in the cache and retried every tick.
  - The club access step (`IClubAccessController.run`) is the LAST step of the tick, after the license check, inside the same
    per-step containment as the others: `except Exception` is logged and leaves the zeros in the result, a failure of any
    earlier step never stops it, and cancellation is not swallowed. The scheduler does not look at the club switches: the
    controller alone decides (`CLUB_ACCESS_ENABLED=false` -> zero counters, no calls). No tick-level lock is added; the step
    has its own lock `club:access_step`.
  - A participant notified without a link ("it comes later"; `BookingController` marks them in the cache) gets the
    link once the repair publishes it: `TriggerEvent.MEETING_LINK_READY`.
  - 5 minutes before a meeting is closed its organizer is told so in Telegram, once
    (`TriggerEvent.MEETING_ENDING_SOON`); skipped when less than 3 minutes are left or the meeting is not
    running (the last session event in the log is `meeting_started`, otherwise Zoom's meeting status is asked). Zoom has no API to write
    into the meeting's chat.
  - Tick steps in order: `warned`, `closed`, `cleaned`, Dashboard (`polled` + `collected`), `repaired`; a failing step does
    not stop the others. A failed step is logged under the result keys it fills (`closed`, `cleaned`,
    `polled/collected`, `repaired`).
- `MeetingLogController`
  - Writes the chronological meeting log (`zoom_meeting_log`); never raises, returns whether the entry was written. An entry without `meeting_row_id`
    gets its owner from `zoom_meeting` by Zoom ID, or from the log itself for a recreated meeting.
- `ClubAccessController` (`IClubAccessController`)
  - Switching on, each step only by the owner's word (the previous image stays on the VM with a label): 1) migration
    `004_club_access.sql` by hand (re-apply it where an earlier version already ran: it adds `closed_detail`); settings go to the
    infra env file, secrets to the host's secret env file; 2) `CLUB_ACCESS_ENABLED=true` with `CLUB_ACCESS_DRY_RUN=true`, compare the
    log with the owner's expectations; 3) `CLUB_ACCESS_DRY_RUN=false` and `CLUB_ACCESS_WINDOWS_ENABLED=true`; 4)
    `CLUB_ACCESS_TRANSFERS_ENABLED=true` (warnings and transfers together); 5) `CLUB_ACCESS_LOCKS_ENABLED=true`.
  - One `run(now)` per tick under the non-blocking lock `club:access_step` (120 s); never raises, returns counts of
    `CLUB_RESULT_KEYS`. Modes: `off` (the tick does nothing at all), `dry`, `live`. Dry mode stops new decisions (no warnings, keep notices,
    attempts, closures by decision, window writes, cleanups or locks; it only logs `Club access dry run: ...`) but never the
    finishing of what was already started: recovery (open attempts: `result`/`cancel`/`finish_transfer`, reassigned transfers,
    deferred reassignments) and the owed alerts of existing rows run as in live mode, with one warning per tick when
    something in flight is finished. With nothing in flight dry mode writes nothing and calls nothing.
    Rollout note: `CLUB_ACCESS_ENABLED=false` stops the tick entirely and nothing finishes unfinished work while it is off.
    Before switching it off check that nothing is in flight: `SELECT count(*) FROM club_access_transfer WHERE status = 'open' OR
    (status = 'reassigned' AND completed_at IS NULL);` and `SELECT count(*) FROM club_access_pending_reassign;` must both be 0
    (or switch to dry mode first and wait until they are).
  - Reads the club snapshot (`club:last_fresh_snapshot`, `club:first_run`; stale or failed -> one `stale_snapshot`
    alert per episode, key `club:alert:<episode>` 24 h, reset by the next fresh snapshot), plans window writes and
    cleanup of users the club answers 404 for, checks `club_access_max_changes_per_tick` before the first write
    (over the limit: nothing is written, one `limit_exceeded` alert), then writes windows, then (after transfers) locks.
  - Locks (`club_access_locks_enabled`): the bot writes only `users."lockedByClub"` (`set_locked_by_club`); `locked` is derived
    by the fork and `lockedByAdmin` is never touched. Lock: the psychologist has lost access now (`unpaid_now`, a freeze counts),
    `lockedByClub` is False and `may_lock` holds (no consultation unpaid or still running; their bookings are read once per tick,
    shared with transfer planning); at applying the club is point-checked and `may_lock` runs again on fresh bookings and the
    fresh clock. Unlock: the lock is ours (`club_access_user.locked_by_us`) and access is back. A lock that is not ours is
    never cleared; a lock of ours that somebody cleared by hand is only forgotten (`locked_by_us=false`, no message, no booking
    write; while still unpaid it is set again on the next tick). Only planned locks count toward the change limit; unlocks and reconciliations do not (a renewal day must not keep paid
    psychologists locked), and over the limit unlocks and the finishing work still run (no window writes, transfers or new locks).
    Live mode with locks on and no `admin_chat_ids` is a configuration error: no new locks, one error log per tick.
    Write order of a lock: state row `locked_by_us=true, lock_pending=true` -> `lockedByClub=true` -> state row
    `lock_pending=false, lock_notice=lock_unpaid|lock_freeze` -> message -> `lock_notice=null`. A crash anywhere resolves on the
    next tick (a pending lock is finished while allowed, otherwise forgotten; a confirmed-but-unannounced one gets its message).
    Order of an unlock: state row `lock_notice=unlock` -> `lockedByClub=false` -> state row `locked_by_us=false` -> message ->
    `lock_notice=null`; nothing is said when the lock message never got through. A message is retried every tick until
    `delivered` or `no_chat`; after 24 h the admins get one `notice_undelivered` alert (cache key `club:alert:lock_notice:<uuid>:<since>`)
    and it is dropped. Dry mode only logs `would_lock` / `would_unlock` (counted in `club_locked` / `club_unlocked`) but finishes
    pending confirmations and messages of locks made earlier. Turning `club_access_locks_enabled` off plans no new lock or
    unlock and unlocks nobody, but finishing work still runs (confirmations, owed messages, their 24 h give-up); to release locks
    enable it (paid psychologists are unlocked) or clear `"lockedByClub"` by hand and the `club_access_user` flag will be
    reconciled. An `unlock` message is never sent while the lock is still ours: if the psychologist is unpaid again before the
    unlock went through, the stale intent is dropped; an unlock that did happen (booking flag clear, state not yet reset) is completed and
    announced once even with locks off. With locks off a pending lock whose booking write never happened stays pending until locks
    are enabled. A psychologist unlocked while the tick is over the change limit keeps the stale unpaid window in booking until the
    limit episode clears.
  - Transfers (`club_access_transfers_enabled`, needs windows on): for each psychologist's unpaid or frozen
    consultation (organizer bookings read once per tick in planning) the first decision is warn / keep / wait; a
    warned booking is handed over through the booking system's reassign endpoint from `transfer_not_before` until 24 h
    before the start, only for `social_event_type_id` (everything else: keep notice + `commercial` alert). An attempt is
    stored (`club_access_transfer`, key `<uid>:<uuid4 hex>`) before the endpoint is called; only due attempts count toward
    the change limit; no attempts when a window write failed. Recovery runs first on every tick (also when the snapshot
    failed): open attempts are asked for `result` (unknown or running > `club_access_attempt_stale_minutes` ->
    `cancel`), reassigned ones without `completed_at` are completed, deferred reassignments (`club_access_pending_reassign`)
    go to the completer or to `IBookingController.handle_reassigned_for_current`; at most `club_access_recovery_batch`
    of each per tick (reassigned rows whose consultation is still ahead go before rows past their start; the starts of all unfinished reassigned rows come from one `get_booking_starts` query, only the processing is bounded by the batch). In live mode transfers
    with an empty `admin_chat_ids` or without `booking_service_user_id` are a configuration error: paused like "transfers on, windows off", one error log per tick. Alerts of a booking are one per booking and kind (`club:alert:<kind>:<uid>`, reset when its row closes).
  - `ClubTransferCompleter` (`controllers/club_transfer.py`, `IClubTransferCompleter`; also `ClubAccessController.complete_transfer`):
    the only acquirer of the booking lock on the hand-over path; under it re-reads the transfer and the booking, tells
    the previous psychologist, moves Zoom (`reassign_organizer_locked`), reads the link again (`published_link_locked`)
    and tells the new psychologist per channel; each step is marked after it succeeded, `completed_at` comes last. A
    transfer whose booking moved on (newer assignment version) is skipped as stale after the newer assignment is queued.
    Depends on neither the booking controller nor the club step. Club instants are truncated to ms (TIMESTAMP(3)); every linked user gets a `club_access_user` row; point checks have a time budget; the lock is prolonged before applying. The service user (`booking_service_user_id`) is never touched.
- `MeetingDashboardController`
  - Reads Zoom Dashboard (Metrics API) quality into the meeting log, one `run` per tick under the non-blocking
    Redis lock `zoom:dashboard_poll` and a shared 20 s budget, checked before every Dashboard call and, through the
    absolute `deadline` passed to `IZoomClient`, by `ZoomClient` before every page of a paginated list
    (`next_page_token`): a passed deadline raises `ZoomBudgetExceededError`, which stops the step like a spent
    budget. Only the request already in flight may run past it, by at most its 10 s timeout.
  - Live poll (`polled`): every `scheduled` row in its window; `connection` and `qos` entries are upserted by
    dedup keys `connection:{uuid}:{participant}:{user}` / `qos:{uuid}:{participant}:{user}:{minute}`. Only QoS
    points of the last 5 minutes are written live; the final collection writes them all.
  - A `connection` entry keeps only listed participant fields (device, client, OS/browser, location, network and
    connection types, data center, IP, health, join/leave time and reason, role, status); hardware identifiers
    of the raw object (`mac_addr`, `harddisk_id`, `pc_name`, ...) are dropped.
  - Final collection (`collected`): sessions of ended meetings (`meeting_ended` webhook or bot `meeting_closed`)
    get two passes of past data 5 and 30 min after their own end, overwriting live points under the same keys
    (`qos_collect_pass`, `collect_pass:{uuid}:{n}`), then `qos_collected` (`collected:{uuid}`, `missing` when both
    passes were empty). A pass with any entry not written (or whose own marker failed) is not counted and is read
    again on the next tick; `qos_collected` is not written after it. A session ends only by its own `meeting_ended` or by the bot's `meeting_closed` (after its
    start, if known); another session's `meeting_ended` never ends it, so a session still running after a restart,
    even one known only from Dashboard data, waits for its own end. Without any known session
    the last one is asked by numeric ID; Zoom knowing none by the second pass gives `collected:meeting:{id}`.
  - Nothing is collected forever: only ends of the last day are read, and a session (or a meeting without a known
    session) still not collected 3 h after its end is given up — `qos_collected` with `data.gave_up = true` (and
    `missing` unless an earlier pass found data). A session with both passes but no marker (its write failed)
    gets the marker without new Zoom requests.
  - Rate limit stops the whole Dashboard step for the tick; a 404 skips the meeting (live) or counts as an empty
    pass (past); other errors are logged and the next meeting/session goes on.
- `NotificationController`
  - Sends organizer/client email notifications and organizer Telegram notifications.
  - Renders message content with timezone and duration helpers.
  - Supports dedicated rejected-booking notification for client.
  - `notify_admins` returns whether at least one admin chat received the message.
- `ZoomWebhookController`
  - Matches Zoom participant events to bookings and sends the "client joined" Telegram notification with
    notification state deduplication.
- `NotificationStateController`
  - Cache-backed idempotency helper (`was_notified`, `mark_notified`).
- `MailWebhookController`, `EmailController`, `TelegramController`, `CacheController`
  - Thin wrappers over respective clients/integrations.

## Adapters & Integrations
- DB/SQL
  - `adapters/sql.py`: `SqlExecutor` over SQLAlchemy `AsyncSession`.
  - `adapters/db.py`: `BookingDatabaseAdapter` with booking/user queries and mutation methods. The club step
    (`get_club_users`, `set_club_windows`, `set_locked_by_club`, `get_organizer_bookings`) needs the Cal.com fork's
    migration `20261221120000_add_club_access` (`users."lockedByClub"`, `"clubUnpaidFrom"`, `"clubFreezeStart"`,
    `"clubFreezeEnd"`, `"Booking"."assignmentVersion"`). Without it the bot works as before (`assignment_version`
    reads as None, and reassignment notices are then not deduplicated, as before) and the club step must stay disabled: its reads and writes fail loudly.
  - `adapters/email_event.py`: `EmailEventDatabaseAdapter` storing email delivery statuses in the
    service-owned `email_event` table (DDL in `migrations/`, applied manually).
- Zoom
  - `adapters/zoom.py`: `ZoomAdapter`, Zoom meetings API implementation of `IZoomClient` (Server-to-Server OAuth).
  - `adapters/zoom_meeting.py`: `ZoomMeetingDatabaseAdapter` over the service-owned `zoom_meeting` table.
  - `adapters/zoom_event.py`: `ZoomEventDatabaseAdapter` storing Zoom participant webhook events in the
    service-owned `zoom_participant_event` table (deduplicated by meeting uuid, event, participant and time).
  - DDL for both tables in `migrations/002_zoom_meeting.sql` (applied manually).
  - `adapters/zoom_meeting_log.py`: `ZoomMeetingLogDatabaseAdapter` over the service-owned `zoom_meeting_log`
    table (`migrations/003_zoom_meeting_log.sql`): one chronological log per meeting from the bot, Zoom webhooks
    and the Dashboard; entries with a `dedup_key` are upserted. Also answers which sessions still need collection.
  - `adapters/club_access_state.py`: `ClubAccessStateDatabaseAdapter` (`IClubAccessStateDb`) over the service-owned
    `club_access_user`, `club_access_booking`, `club_access_transfer` and `club_access_pending_reassign` tables
    (`migrations/004_club_access.sql`, applied manually and safe to apply again (it also adds `closed_detail` to tables created by an earlier version of the file); timestamps are naive UTC). Each "only if" rule is one
    conditional statement, so repeats are no-ops; a booking has at most one `open` transfer (partial unique index).
  - `ZoomAdapter` Dashboard methods (`get_meeting_metrics`, `get_participants`, `get_participants_qos`, live or
    past) go without retries on 429 and with a 10 s timeout.
  - Network errors that outlive the client's retries reach callers as `ZoomError`.
- Meetings / URLs
  - `adapters/shortener.py`: URL shortener adapter for create/get/update/delete operations. `get_url` returns
    None only when Shortify answers 404 and raises `UrlShortenerError` on any other failure, so a transient error
    never leads to a second link being created.
- Email
  - `adapters/mail.py`: Unisender Go email client implementation.
- Cache
  - Redis is provided in IoC and consumed via `CacheController`.

## DI / IoC (Dishka)
`app/ioc.py` binds interfaces to concrete implementations and manages resource scopes:
- APP-scoped: `Settings`, `Bot`, DB engine/sessionmaker, Redis/cache controller, email client/controller,
  Zoom client, shortener, telegram controller, mail webhook controller, notification state controller.
- REQUEST-scoped: DB session, SQL executor, booking DB adapter, meeting/notification controllers,
  booking constraints analyzer, booking controller, meeting scheduler, meeting log and Dashboard controllers,
  Zoom DB adapters (including the meeting log), Zoom webhook controller.

All routes request dependencies via `FromDishka[...]`; some background processing explicitly creates a request
scope to resolve `IBookingController`.

## Important Behavioral Notes
- Booking processing is async/background and wrapped with structured logging context (`uid`, organizer/client email).
- Reminder notifications are deduplicated with TTL-based cache keys.
- Booking constraints can be toggled by settings (`is_enable_booking_constraints`).
- Signature/token checks are enforced for external webhook integrity.
- Zoom meeting log and Dashboard quality need the Zoom app scopes `dashboard:read:meeting:admin`,
  `dashboard:read:list_meeting_participants:admin` and `dashboard:read:list_meeting_participants_qos:admin`
  (Business plan or higher). Deploy order: migration `003_zoom_meeting_log.sql` → Dashboard scopes on the Zoom app
  → bot → calendar; the calendar tolerates the missing table, so it may also go before the bot.

## Notes for Future Changes
- Keep adding protocols first in `app/interfaces`, then implementations/controllers.
- Register every new implementation in `AppProvider` with correct scope.
- Prefer orchestration in controllers and keep adapters focused on external I/O.
