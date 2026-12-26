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
    the club admin page) of `get_unlocked_user_contacts()`: a dedicated read of `id, uuid, email, name` of unlocked users, with
    no club column, so it works BEFORE the fork's club migration is applied (the step itself needs it, the export does not).
    It lists EVERY unlocked booking user, not only psychologists, and omits locked ones (`locked = FALSE`): run it before locks
    are switched on, or the users the club has locked are missing from the file. The service user is left out, users without
    e-mail or uuid are skipped and counted on stderr; names starting with `=`, `+`, `-`, `@`, tab or CR get a leading `'`.
    Nothing is written anywhere else and no row is logged.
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
    messages `booking_service_user_id` and sends each message once per `reassign_prev|reassign_new:{version}:{user}` and channel (`:telegram`, `:email`): `notify_organizer` returns the outcome per channel, a channel is marked delivered only after the delivery is confirmed (a short `:sending` claim covers the send and runs out on its own after a failure or a crash, and a claim held by another handler counts as not delivered yet), Telegram's "bot blocked" and "chat not found" and a 400/422 of the mail service are final outcomes (like no chat), and the handler reports the change as unfinished (`handle_reassigned_for_current` is False; the webhook, also when it raises, defers it when the club step is on and not in dry mode), so the next tick or webhook repeats only the channel that did not get through.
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
    per-step containment as the others: `except Exception` is logged (the exception TYPE only, no message and no traceback) and leaves the zeros in the result, a failure of any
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
  - Prerequisites before anything is switched on (names only, no values here): 1) the fork's migration
    `20261221120000_add_club_access` is applied (needed only for the step: the export does not use it); 2) the bot's migration
    `004_club_access.sql` is applied by hand and RE-APPLIED wherever an earlier version of it already ran (it is safe to apply
    twice and adds `closed_detail` AND the lock columns `lock_pending`, `lock_notice`, `lock_notice_since`); 3) the club token on
    both sides: billing `booking_bot_api_token` = bot `CLUB_ACCESS_TOKEN`, with `CLUB_ACCESS_URL` set and billing reachable from
    the booking VM; 4) the hand-over endpoint: fork `CLUB_ACCESS_SERVICE_TOKEN` = bot `BOOKING_SERVICE_TOKEN`, plus
    `BOOKING_SERVICE_URL` (and optionally `BOOKING_SERVICE_TIMEOUT_SECONDS`, 1..120, default 30; the club read has its own
    `CLUB_ACCESS_TIMEOUT_SECONDS`); 5) fork `CLUB_ACCESS_SERVICE_USER_ID` = bot `BOOKING_SERVICE_USER_ID`: a team admin or owner,
    unlocked, hosting nothing; 6) fork `CLUB_ACCESS_EVENT_TYPE_IDS` contains the bot's social event type id
    (`SOCIAL_EVENT_TYPE_ID`); 7) `ADMIN_CHAT_IDS` is set. Settings go to the infra env file, secrets to the host's secret env
    file; the previous image stays on the VM with a label.
  - Rollout, each step only by the owner's word. 1) `CLUB_ACCESS_ENABLED=true`, `CLUB_ACCESS_DRY_RUN=true` with
    `CLUB_ACCESS_WINDOWS_ENABLED`, `CLUB_ACCESS_TRANSFERS_ENABLED` and `CLUB_ACCESS_LOCKS_ENABLED` ALL on, and
    `CLUB_ACCESS_MAX_CHANGES_PER_TICK` raised for the dry run: dry mode stores nothing, so the same lines repeat on every tick
    and a low limit would only show the `limit_exceeded` lines. Compare the `Club access dry run: ...` log with the owner's
    expectations (who gets which window, warning, hand-over, lock). 2) Transfers and locks back off, dry off, windows on: the
    first live window write touches every linked psychologist, so the limit has to be raised for that tick and restored after
    it. 3) Transfers on (warnings and hand-overs together): first check the fork's token and URL with one real call (a
    `GET <BOOKING_SERVICE_URL>/api/club-access/reassign/<any URL-safe key>` with the bearer token; the expected answer is HTTP 200
    with outcome `unknown` for an unknown attempt key; 401 means the token is wrong OR the fork's `CLUB_ACCESS_SERVICE_TOKEN` is unset or blank; 404 a wrong URL; a key longer than 200 characters answers 400), then switch on. 4) Locks on: raise the limit for the first locking tick, then restore it. Locks are set whether
    or not the psychologist has a Telegram chat (without one the lock still happens and nobody is messaged).
  - Deploy notes. Migration `004_club_access.sql` was extended after it may have been applied somewhere (`last_checked_at` on
    `club_access_transfer` and `club_access_pending_reassign`, the ordering column of recovery): APPLY IT AGAIN, it is safe to
    repeat (`IF NOT EXISTS`, `ADD COLUMN IF NOT EXISTS`); without the columns recovery fails to read its rows. The same file also gained
    `club_access_transfer.fork_done_at` (the booking system's completion mark): apply it again for that too. Deploy the booking
    system (the `/complete` command and the `completion` field) BEFORE this bot: an older one has no `/complete` route and answers
    HTTP 404, which the bot cannot tell from a permanent refusal (see the rule below: an alert after the start or after 6 hours, then the
    mark). The dedupe keys of a
    manual change of psychologist changed format: `reassign_prev|reassign_new:{version}:{user}` became one key per channel,
    `...:{channel}` (delivered, long) and `...:{channel}:sending` (in flight, 5 minutes). Marks of the old format are not read: a
    message that was sent before the deploy and whose webhook arrives again after it may be sent once more.
  - Rollback, in this order and never the reverse: 1) locks off, 2) transfers off, 3) windows off. While `CLUB_ACCESS_ENABLED`
    is true and the mode is live, turning a switch off stops only NEW things: no new lock (a lock of ours is still released
    when the psychologist is paid again, and told once), no new or changed non-null window (the windows of a psychologist who
    is no longer unpaid or frozen are still cleared), no warnings or hand-overs. Transfers off closes the unfulfilled
    promises (`switch_off`, one alert and, if the warning reached the psychologist, a keep notice); rows whose hand-over attempt is still open (or reassigned but not completed) are closed only after recovery settles the attempt (possibly later than the tick in which the switch was turned off). Windows off while transfers
    are on is a configuration error (transfers pause, see below). Before `CLUB_ACCESS_DRY_RUN=true` or
    `CLUB_ACCESS_ENABLED=false` (these two write NOTHING, so psychologists who pay meanwhile stay closed until it is done by
    hand or the step is switched back on) 1) drain the open transfers: `SELECT count(*) FROM club_access_transfer WHERE
    status = 'open' OR (status = 'reassigned' AND completed_at IS NULL);` and `SELECT count(*) FROM
    club_access_pending_reassign;` must both be 0 (or switch to dry mode first and wait: recovery keeps finishing them there);
    2) check what the bot still holds: `SELECT count(*) FROM club_access_user WHERE locked_by_us;`, the ids to release
    `SELECT user_id FROM club_access_user WHERE locked_by_us;` (list A) and the users with a window
    `SELECT id FROM users WHERE "clubUnpaidFrom" IS NOT NULL OR "clubFreezeStart" IS NOT NULL OR "clubFreezeEnd" IS NOT NULL;` (list B).
    Release by hand (`locked` follows from `lockedByAdmin OR lockedByClub` by trigger and is not written): the lock only for
    list A, a lock the bot does not own must not be cleared: `UPDATE users SET "lockedByClub" = false WHERE id IN (<list A>);`;
    the windows for list B with its own ids: `UPDATE users SET "clubUnpaidFrom" = NULL, "clubFreezeStart" = NULL,
    "clubFreezeEnd" = NULL WHERE id IN (<list B>);`; and reset the bot's state row (list A), `UPDATE club_access_user SET locked_by_us = false, lock_pending = false, lock_notice = NULL,
    lock_notice_since = NULL WHERE user_id IN (...);`.
  - One `run(now)` per tick under the non-blocking lock `club:access_step` (120 s); never raises, returns counts of
    `CLUB_RESULT_KEYS`. Modes: `off` (the tick does nothing at all), `dry`, `live`. Dry mode stops new decisions (no warnings, keep notices,
    attempts, closures by decision, window writes or clears, cleanups, locks or unlocks; it only logs `Club access dry run: ...`) but never the
    finishing of what was already started: recovery (open attempts: `result`/`cancel`/`finish_transfer`, reassigned transfers,
    deferred reassignments) and the owed alerts and messages of existing rows run as in live mode, with one warning per tick when
    something in flight is finished. With nothing in flight dry mode writes nothing and calls nothing.
    `CLUB_ACCESS_ENABLED=false` stops the tick entirely and nothing finishes unfinished work while it is off (see the rollback checks).
  - Action log: in live mode every APPLIED action writes one info line, `Club access action: <action>`, with `action`, `outcome`,
    `booking_user_uuid`, and `booking_uid` / `reason` where they apply: `write_windows`, `clear_windows`, `cleanup_unlinked`,
    `warning_sent`, `keep_notice_sent` (also the owed keep notice after a given-up promise), `keep_notice_skipped`,
    `transfer_attempt_started`, `transfer_attempt_outcome` (outcome and reason), `close_row` (reason), `lock`, `unlock`,
    `reconcile_lock`. Logs carry ids and exception TYPES only: never names, e-mails, chat ids, tokens or message texts.
  - Reads the club snapshot (`club:last_fresh_snapshot`, `club:first_run`; stale or failed -> one `stale_snapshot`
    alert per episode, key `club:alert:<episode>` 24 h, reset by the next fresh snapshot; no snapshot, no decisions: nothing
    below runs), plans window writes and cleanup of users the club answers 404 for, then checks `club_access_max_changes_per_tick`.
    Counted toward the limit: non-null window writes, cleanups of unlinked users, hand-over attempts and new locks. NOT counted:
    window clears (the three columns emptied for a psychologist the snapshot no longer shows as unpaid or frozen), unlocks and
    reconciliations, closures and warnings. Over the limit one `limit_exceeded` alert is sent and nothing counted is done, but
    the clears, the unlocks and the tail of earlier locks still run (the safe direction). Then: windows, cleanup, rows closed,
    warnings and hand-overs, locks.
  - Safe direction: while the step is on and live (not dry), a psychologist who is no longer unpaid is released even with the
    switches off: a lock of ours is cleared (and the psychologist told once) with `CLUB_ACCESS_LOCKS_ENABLED=false`, and their
    window columns are cleared with `CLUB_ACCESS_WINDOWS_ENABLED=false`. The switches still gate everything NEW.
  - Locks (`club_access_locks_enabled`): the bot writes only `users."lockedByClub"` (`set_locked_by_club`); `locked` is derived
    by the fork and `lockedByAdmin` is never touched. Lock: the psychologist has lost access now (`unpaid_now`, a freeze counts),
    `lockedByClub` is False and `may_lock` holds (no consultation unpaid or still running; their bookings are read once per tick,
    shared with transfer planning); at applying the club is point-checked and `may_lock` runs again on fresh bookings and the
    fresh clock. Unlock: the lock is ours (`club_access_user.locked_by_us`) and access is back. A lock that is not ours is
    never cleared; a lock of ours that somebody cleared by hand is only forgotten (`locked_by_us=false`, no message, no booking
    write; while still unpaid it is set again on the next tick). Live mode with locks on and no `admin_chat_ids` is a
    configuration error: no new locks, one error log per tick.
    Write order of a lock: state row `locked_by_us=true, lock_pending=true` -> `lockedByClub=true` -> state row
    `lock_pending=false, lock_notice=lock_unpaid|lock_freeze` -> message -> `lock_notice=null`. A crash anywhere resolves on the
    next tick (a pending lock is finished while allowed, otherwise forgotten; a confirmed-but-unannounced one gets its message).
    Order of an unlock: state row `lock_notice=unlock` -> `lockedByClub=false` -> state row `locked_by_us=false` -> message ->
    `lock_notice=null`; nothing is said when the lock message never got through. A message is retried every tick until
    `delivered` or `no_chat`; after 24 h the admins get one `notice_undelivered` alert (cache key `club:alert:lock_notice:<uuid>:<since>`)
    and it is dropped. Dry mode only logs `would_lock` / `would_unlock` (counted in `club_locked` / `club_unlocked`) but finishes
    pending confirmations and messages of locks made earlier. With locks off the finishing work still runs (confirmations, owed
    messages, their 24 h give-up) and a pending lock whose booking write never happened stays pending until locks are enabled.
    An `unlock` message is never sent while the lock is still ours: if the psychologist is unpaid again before the
    unlock went through, the stale intent is dropped; an unlock that did happen (booking flag clear, state not yet reset) is
    completed and announced once.
  - Booking admins are never locked by the club: `is_booking_admin` of `ClubUserDTO` comes from the same club user read
    (`users.role = 'ADMIN'` OR an accepted `"Membership"` with `role IN ('ADMIN', 'OWNER')` in the CLUB's team only, the team of the event type `social_event_type_id` (bound parameter `:social_event_type_id`, passed to `BookingDatabaseAdapter` from settings in `provide_db`; no event type or no team: no membership counts). Only that team, because in Cal.com anyone can create their own team and become its OWNER, which would let an unpaid psychologist skip the lock; no extra query). For them no
    new lock is planned, in live or dry mode (no `would_lock`), one info line `Club access: lock skipped, booking admin <uuid>` per
    tick; a club lock already on them is released like a paid user's, ours or not (a lock that is not ours silently), with locks off too,
    and is not set again. Such a lock never counts toward the change limit. Windows, warnings and hand-overs are not affected. A lock
    not set by the club (`lockedByAdmin`) is never touched.
  - Transfers (`club_access_transfers_enabled`, needs windows on): for each psychologist's unpaid or frozen
    consultation (organizer bookings read once per tick in planning) the first decision is warn / keep / wait; a
    warned booking is handed over through the booking system's reassign endpoint from `transfer_not_before` until 24 h
    before the start, only for `social_event_type_id` (everything else: keep notice + `commercial` alert). An attempt is
    stored (`club_access_transfer`, key `<uid>:<uuid4 hex>`) before the endpoint is called and a command is never re-sent with
    the same key; one open attempt per booking; only due attempts count toward the change limit; no attempts when a window write failed.
    Recovery runs first on every tick (also when the snapshot
    failed): open attempts are asked for `result` (unknown or running > `club_access_attempt_stale_minutes` ->
    `cancel`), reassigned ones without `completed_at` are completed, deferred reassignments (`club_access_pending_reassign`)
    go to the completer or to `IBookingController.handle_reassigned_for_current`; at most `club_access_recovery_batch`
    of each per tick (reassigned rows whose consultation is still ahead go before rows past their start; the starts of all unfinished reassigned rows come from one `get_booking_starts` query, only the processing is bounded by the batch). With a batch of 2 or more, a quarter of it (at least one row) is kept for the rows past their start; with a batch of 1 the two groups take the single slot in turns, a minute each. Inside each group rows go in the order of `last_checked_at` (NULL first, then the longest unchecked), and a row is stamped before it is handled, so rows that stay unfinished go to the back of the line and a full batch of stuck rows never hides the ones behind it. Alerts of a booking are one per booking and kind (`club:alert:<kind>:<uid>`, reset when its row closes).
  - A hand-over that is never answered: an open attempt still unresolved when the consultation's hand-over deadline (`start - club_access_transfer_deadline_hours`,
    the deadline planning uses, on a fresh clock) has passed sends ONE `transfer_incomplete` alert per attempt key
    (`club:alert:transfer_incomplete:<attempt key>`, 7 days; ids only, retried until delivered) and stays open: recovery keeps asking the fork. The same holds for a
    transfer row that is `reassigned` without a target user.
  - Configuration errors pause transfers (live mode, one error log per tick, nothing stored before an attempt): windows off, no `admin_chat_ids`,
    no `booking_service_user_id`, a blank `booking_service_url` or a blank or non-ASCII `booking_service_token`. Paused is not silent: while transfers are ON but paused, the
    closure part still runs: rows warned "will be transferred" whose deadline has passed are closed `deadline_missed` with the durable alert (as planning would
    do), and rows whose booking is gone are closed; no warning, no keep decision and no hand-over attempt is made. (Transfers switched OFF is the `switch_off` path below, not an error.)
  - Rows that stop mattering: an open row whose consultation is over, cancelled or no longer with that psychologist (it is missing from their accepted,
    unfinished organizer bookings) is closed silently with `closed_reason = 'booking_gone'` (no alert, no message), so decided `keep` rows
    stop being re-read every tick. A booking with an unfinished hand-over is not closed this way (recovery closes it as `transferred`). `booking_gone`
    is final (like `transferred`, `commercial`, `not_permitted`, `deadline_missed`); only `paid`, `switch_off` and `unlinked` are decided afresh.
    `switch_off` (transfers switched off) alerts only for rows whose booking is still the psychologist's, and `closed_reason` has no CHECK in the schema.
  - Keep notice after a given-up promise: whenever a row whose warning "will be transferred" reached the psychologist is closed WITHOUT a hand-over
    (`deadline_missed`, `switch_off`, a `commercial` or `not_permitted` refusal), the psychologist gets the keep notice («остаётся за вами») once. It is
    owed by the row and sent by the same durable delivery pass as the admin alerts (`club_access_alerts`: marked in `admin_alerts` as `keep_notice` only after delivery
    or `no_chat`, so a failed send is repeated and a crash repeats it: at least once). Not sent when the consultation has started, the booking is not accepted any more or
    the psychologist is no longer its organizer; unlink closures send nothing.
  - `ClubTransferCompleter` (`controllers/club_transfer.py`, `IClubTransferCompleter`; also `ClubAccessController.complete_transfer`):
    the only acquirer of the booking lock on the hand-over path; under it re-reads the transfer and the booking, tells
    the previous psychologist, moves Zoom (`reassign_organizer_locked`), reads the link again (`published_link_locked`)
    and tells the new psychologist per channel; each step is marked after it succeeded, `completed_at` comes last. A
    transfer whose booking moved on (newer assignment version) is skipped as stale after the newer assignment is queued.
    The booking system's own work after the recorded change (calendar, mails to the client, workflows) is asked for
    first, whatever else is left: `POST {REASSIGN_PATH}/{key}/complete` answers the stored outcome with
    `completion` = `pending | done | superseded | failed | null`. `done`, `superseded` and a `null` field set `fork_done_at`;
    `pending` leaves it for the next tick (the row takes part in the recovery rotation like any other); `failed` (the booking system
    gave up) sends ONE `calendar_sync_failed` alert (`club:alert:calendar_sync_failed:<attempt key>`) and sets the mark only after the
    admins were told. No usable answer (HTTP 404, `unknown`, `refused`/`cancelled`, a malformed body, a timeout, a network error, 5xx)
    is repeated every tick until the consultation has started (or the booking is not accepted) or `FORK_COMPLETE_PATIENCE` (6 hours
    since the hand-over was recorded) has passed; from then on it follows the `failed` rule (one alert, mark after delivery), so a
    permanently refusing booking system never holds a transfer open silently. After the first error of `complete` in a tick the other
    rows of that tick do not call it and are neither alerted nor marked for it (not asked, wait for the next tick; the flag lives only inside a tick, the webhook path neither sets nor reads it) (the club step resets this at the start and the end of every tick; the other steps of those rows
    go on). A transfer whose booking is gone calls `complete` once (the fork answers `superseded`); if that fails it is closed anyway,
    with a log line. `completed_at`
    and the give-up of a started consultation require `fork_done_at`. Dry mode calls `complete` too, for a hand-over
    already recorded (finishing what was started, like the other steps); it never creates a call for a booking without a transfer. A refusal
    that no retry can change (bot blocked, chat not found) at a message to a psychologist ends that message like "no chat"; admin alerts are
    still repeated until delivered. Depends on neither the
    booking controller nor the club step. Club instants are truncated to ms (TIMESTAMP(3)); every linked user gets a `club_access_user` row; point checks have a time budget; the lock is prolonged before applying. The service user (`booking_service_user_id`) is never touched.
  - Alert keys: an alert of an episode that ends and may come back uses a 24 h key (`ALERT_EPISODE_TTL_SECONDS`, reset explicitly when the episode ends); an
    alert about one transfer attempt uses a 7 day key (`club_transfer.ALERT_TTL_SECONDS`) because nothing resets it and it must outlive the attempt.
  - Known limits: `club_access_user.state_version` and `updated_at` are written but never read. A consultation that an admin returns to the same
    unpaid psychologist after a hand-over is not handled again (its row is closed for good). A second warning is possible for the same consultation after
    paid -> unpaid again (the closed `paid` row is decided afresh). The `close_row` log line repeats every tick for a hand-over that is
    reassigned but not yet completed. The keep notice to a psychologist who blocked the bot is retried until the consultation's start
    (at most 48 h) without a separate admin alert.
    A hand-over attempt the fork never answers stays `open`: admins get one `transfer_incomplete` alert after the deadline (repeated every 7 days),
    and its booking row is not closed by any path until the fork answers; once the fork confirms the booking was not moved, the row can be
    released by hand by setting that attempt's `status` to `cancelled` - the next tick then closes the row.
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
    reads as None, and reassignment notices are then not deduplicated, as before) and the club step must stay disabled: its reads and writes fail loudly. `get_unlocked_user_contacts` (used by the export script) reads
    only `id, uuid, email, name` and needs no migration; `get_unlocked_booking_users` still returns the full `ClubUserDTO`.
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
    (`migrations/004_club_access.sql`, applied manually and safe to apply again (re-apply it where an earlier version ran: it adds `closed_detail` and the lock columns to tables created by an earlier version of the file); timestamps are naive UTC). Each "only if" rule is one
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
