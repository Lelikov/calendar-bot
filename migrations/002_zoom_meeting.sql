-- Zoom meetings created for bookings, with everything needed to reconcile them with
-- Zoom: which host owns the slot, registrants, publish state and queued cleanups.
--
-- Applied by hand: the service owns these tables, but the database is Cal.com's and the
-- project has no migration tool.

CREATE TABLE IF NOT EXISTS zoom_meeting
(
    id                      bigserial PRIMARY KEY,
    booking_uid             text        NOT NULL UNIQUE,
    zoom_meeting_id         bigint,
    -- NULL only for rows that never had a meeting: a tombstone left by a cancellation that came before any
    -- row (so a late create stops) and a booking left to manual migration. Neither holds a host.
    host_user_id            text,
    window_start            timestamptz NOT NULL,
    window_end              timestamptz NOT NULL,
    organizer_registrant_id text,
    organizer_join_url      text,
    organizer_email         text,
    client_registrant_id    text,
    client_join_url         text,
    client_email            text,
    status                  text        NOT NULL,
    links_published_at      timestamptz,
    -- Zoom calls that failed and must be repeated (delete meeting, cancel registrant).
    pending_cleanup         jsonb       NOT NULL DEFAULT '[]',
    attempts                int         NOT NULL DEFAULT 0,
    last_error              text,
    -- Bumped by every update, which also requires the version it read: a handler that outlived its booking
    -- lock cannot overwrite what a newer one wrote.
    version                 integer     NOT NULL DEFAULT 0,
    created_at              timestamptz NOT NULL DEFAULT now(),
    updated_at              timestamptz NOT NULL DEFAULT now(),
    closed_at               timestamptz,
    CONSTRAINT zoom_meeting_host_required
        CHECK (host_user_id IS NOT NULL OR status IN ('cancelled', 'manual'))
);

-- Background jobs pick meetings by status and the end of their window.
CREATE INDEX IF NOT EXISTS zoom_meeting_status_window_end_idx
    ON zoom_meeting (status, window_end);

-- Host selection looks for overlapping windows of one host.
CREATE INDEX IF NOT EXISTS zoom_meeting_host_window_idx
    ON zoom_meeting (host_user_id, window_start, window_end);

-- The cleanup job only cares about the few rows that have something queued.
CREATE INDEX IF NOT EXISTS zoom_meeting_pending_cleanup_idx
    ON zoom_meeting (id) WHERE pending_cleanup <> '[]'::jsonb;

-- The repair job looks for meetings that were created but never had links published.
CREATE INDEX IF NOT EXISTS zoom_meeting_unpublished_idx
    ON zoom_meeting (updated_at) WHERE status = 'scheduled' AND links_published_at IS NULL;

-- Participant events from Zoom webhooks, kept to know who actually joined a meeting.
CREATE TABLE IF NOT EXISTS zoom_participant_event
(
    id                  bigserial PRIMARY KEY,
    zoom_meeting_id     bigint      NOT NULL,
    meeting_uuid        text        NOT NULL,
    booking_uid         text,
    event               text        NOT NULL,
    event_time          timestamptz NOT NULL,
    participant_uuid    text,
    participant_user_id text,
    registrant_id       text,
    role                text,
    user_name           text,
    email               text,
    raw                 jsonb       NOT NULL,
    created_at          timestamptz NOT NULL DEFAULT now()
);

-- Zoom retries webhooks until they are answered with 200, so the same event arrives
-- more than once. This index is what makes the insert idempotent.
CREATE UNIQUE INDEX IF NOT EXISTS zoom_participant_event_unique_idx
    ON zoom_participant_event (meeting_uuid, event, COALESCE(participant_uuid, ''), event_time);

CREATE INDEX IF NOT EXISTS zoom_participant_event_booking_uid_idx
    ON zoom_participant_event (booking_uid);
