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
- `app/routes.py`
  - HTTP endpoints for booking events/reminders and external webhooks.
  - Booking events are processed in background tasks with a fresh `Scope.REQUEST` container.
- `scripts/migrate_to_zoom.py`
  - One-off move of future bookings (start >= `zoom_enabled_since`) from Jitsi to Zoom, keeping their short links;
    dry run by default, `--apply` to write. Logic in `controllers/zoom_migration.py`; bookings whose window has
    opened or whose organizer was reassigned go to "manual"; `--apply` persists that as a `zoom_meeting` row with
    status `manual` (no host), which the repair job and webhooks then leave alone. Exits with 1 when any booking failed.
  - Shipped in the Docker image: `python -m scripts.migrate_to_zoom [--apply]`.

## HTTP Routes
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
- `POST /meeting/tick`
  - Protected by `admin-api-token` header; called by a minute cron.
  - Runs `MeetingSchedulerController.tick`: closes meetings, cleans up, repairs, and checks that Cal.com's Zoom
    license limits (`Team.zoomLicenseLimit`, `EventType.usesZoomLicense`) fit the configured hosts.
- `POST /webhook/zoom`
  - Validates Zoom signature (`x-zm-signature`, HMAC-SHA256 with the webhook secret token) and answers the
    `endpoint.url_validation` challenge; malformed payloads are acknowledged.
  - Stores participant events and forwards them to `ZoomWebhookController`.

## Interfaces (Protocols)
Interfaces are grouped by domain in `app/interfaces` and re-exported from `app/interfaces/__init__.py`:
- Booking: `IBookingDatabaseAdapter`, `IBookingController`
- Booking constraints: `IBookingConstraintsAnalyzer`
- Meeting: `IMeetingController`, `IMeetingSchedulerController`, `INotificationStateController`
- Zoom: `IZoomClient`, `IZoomMeetingDatabaseAdapter`, `IZoomEventDatabaseAdapter`, `IZoomWebhookController`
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
  - Publishes short links (`{uid}`, `client_{uid}`) valid from start - 4 min to start + 54 min and syncs
    booking metadata (`videoCallUrl`, `clientVideoCallUrl`).
  - Under the booking lock re-reads the booking from Cal.com and stops unless it is `accepted`; a cancellation
    without a row leaves a `cancelled` tombstone (no host). A meeting not created in the same call gets its time
    set in Zoom before publishing. `manual` rows are never touched (one admin alert per booking).
  - Booking locks are prolonged while held. Rows are versioned: every update requires the version it read, so a
    handler that outlived its lock stops. The version is checked before every Shortify write; a stale write that
    was sent anyway (answered or not) unpublishes the current row for the repair job. A lost row deletes its Zoom meeting only if no
    active row (looked up by `zoom_meeting_id`) still uses it.
  - Deleting a meeting (close and cleanup queue) ends it first: Zoom does not delete a meeting in progress.
    Ending is asynchronous, so after a successful end the delete is retried a few times on code 3002.
- `MeetingSchedulerController`
  - Minute tick: closes meetings at start + 54 min, runs queued cleanups, repairs unpublished/failed meetings
    and alerts admins when something stays stuck. Once-per-key alerts are marked sent only when delivered;
    undelivered "meeting restored" alerts are queued in the cache and retried every tick.
  - A participant notified without a link ("it comes later"; `BookingController` marks them in the cache) gets the
    link once the repair publishes it: `TriggerEvent.MEETING_LINK_READY`.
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
  - `adapters/db.py`: `BookingDatabaseAdapter` with booking/user queries and mutation methods.
  - `adapters/email_event.py`: `EmailEventDatabaseAdapter` storing email delivery statuses in the
    service-owned `email_event` table (DDL in `migrations/`, applied manually).
- Zoom
  - `adapters/zoom.py`: `ZoomAdapter`, Zoom meetings API implementation of `IZoomClient` (Server-to-Server OAuth).
  - `adapters/zoom_meeting.py`: `ZoomMeetingDatabaseAdapter` over the service-owned `zoom_meeting` table.
  - `adapters/zoom_event.py`: `ZoomEventDatabaseAdapter` storing Zoom participant webhook events in the
    service-owned `zoom_participant_event` table (deduplicated by meeting uuid, event, participant and time).
  - DDL for both tables in `migrations/002_zoom_meeting.sql` (applied manually).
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
  booking constraints analyzer, booking controller, meeting scheduler, Zoom DB adapters, Zoom webhook controller.

All routes request dependencies via `FromDishka[...]`; some background processing explicitly creates a request
scope to resolve `IBookingController`.

## Important Behavioral Notes
- Booking processing is async/background and wrapped with structured logging context (`uid`, organizer/client email).
- Reminder notifications are deduplicated with TTL-based cache keys.
- Booking constraints can be toggled by settings (`is_enable_booking_constraints`).
- Signature/token checks are enforced for external webhook integrity.

## Notes for Future Changes
- Keep adding protocols first in `app/interfaces`, then implementations/controllers.
- Register every new implementation in `AppProvider` with correct scope.
- Prefer orchestration in controllers and keep adapters focused on external I/O.
