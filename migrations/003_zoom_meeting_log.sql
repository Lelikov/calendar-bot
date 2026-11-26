-- Chronological log of every Zoom meeting: what the bot did, what Zoom's webhooks reported and what the
-- Dashboard API returned about connection quality. One table keeps the whole story of a meeting in one place.
--
-- Applied by hand: the service owns this table, but the database is Cal.com's and the project has no
-- migration tool.

CREATE TABLE IF NOT EXISTS zoom_meeting_log
(
    id                  bigserial PRIMARY KEY,
    -- zoom_meeting.id, never changes on a reschedule, so the log moves together with the meeting.
    -- NULL for entries written before the row exists (no free host).
    meeting_row_id      bigint,
    booking_uid         text,
    zoom_meeting_id     bigint,
    meeting_uuid        text,
    occurred_at         timestamptz NOT NULL,
    source              text        NOT NULL,
    kind                text        NOT NULL,
    role                text,
    participant_uuid    text,
    participant_user_id text,
    dedup_key           text,
    data                jsonb       NOT NULL DEFAULT '{}',
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now()
);

-- Zoom retries webhooks and the Dashboard is polled repeatedly, so the same entry arrives more than once.
-- This index is what makes the write idempotent; entries that never repeat have no key.
CREATE UNIQUE INDEX IF NOT EXISTS zoom_meeting_log_dedup_idx
    ON zoom_meeting_log (dedup_key) WHERE dedup_key IS NOT NULL;

-- Reading the log of one meeting in time order.
CREATE INDEX IF NOT EXISTS zoom_meeting_log_row_time_idx
    ON zoom_meeting_log (meeting_row_id, occurred_at);

CREATE INDEX IF NOT EXISTS zoom_meeting_log_booking_uid_idx
    ON zoom_meeting_log (booking_uid);

-- Finding the owner and the sessions of a Zoom meeting by its Zoom id.
CREATE INDEX IF NOT EXISTS zoom_meeting_log_zoom_meeting_kind_idx
    ON zoom_meeting_log (zoom_meeting_id, kind);

-- The final Dashboard collection looks for meetings that ended recently, every minute.
CREATE INDEX IF NOT EXISTS zoom_meeting_log_end_time_idx
    ON zoom_meeting_log (occurred_at) WHERE kind IN ('meeting_ended', 'meeting_closed');
