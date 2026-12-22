-- Own state of the members'-club access step: which psychologists were warned and locked by us, which
-- bookings were handed over or kept, the transfer operations and the reassignments deferred until the
-- booking user's state is known. Every conditional write of the adapter relies on these keys and indexes.
--
-- Applied by hand: the service owns these tables, but the database is Cal.com's and the project has no
-- migration tool. Safe to apply twice. All timestamps are naive UTC.

-- What we last saw for a booking user and whether the lock on the account is ours.
CREATE TABLE IF NOT EXISTS club_access_user
(
    booking_user_uuid text PRIMARY KEY,
    user_id           integer   NOT NULL,
    state_version     text      NOT NULL,
    locked_by_us      boolean   NOT NULL DEFAULT false,
    updated_at        timestamp NOT NULL,
    -- The lock was started (locked_by_us is written first) and the write to the booking user is not confirmed yet.
    lock_pending      boolean   NOT NULL DEFAULT false,
    -- A message about the lock that is still owed, and since when.
    lock_notice       text      NULL CHECK (lock_notice IN ('lock_unpaid', 'lock_freeze', 'unlock')),
    lock_notice_since timestamp NULL
);

-- One row per booking and user the club decision was taken for; closed rows stay as history, so a decision
-- is never taken twice.
CREATE TABLE IF NOT EXISTS club_access_booking
(
    booking_uid         text      NOT NULL,
    booking_user_uuid   text      NOT NULL,
    decision            text      NOT NULL CHECK (decision IN ('transfer', 'keep')),
    transfer_not_before timestamp NULL,      -- only for 'transfer'
    first_message_at    timestamp NOT NULL,
    message_delivered   boolean   NOT NULL,
    admin_alerts        text[]    NOT NULL DEFAULT '{}',
    closed_at           timestamp NULL,
    closed_reason       text      NULL,
    closed_detail       text      NULL,      -- what a missed deadline was about: freeze, unpaid or too_late
    PRIMARY KEY (booking_uid, booking_user_uuid)
);

CREATE INDEX IF NOT EXISTS club_access_booking_open_idx
    ON club_access_booking (booking_user_uuid)
    WHERE closed_at IS NULL;

-- A handover of a booking to another psychologist and the consequences still to be carried out.
CREATE TABLE IF NOT EXISTS club_access_transfer
(
    attempt_key          text PRIMARY KEY,
    booking_uid          text      NOT NULL,
    from_user_uuid       text      NOT NULL,
    expected_version     integer   NOT NULL,
    status               text      NOT NULL CHECK (status IN ('open', 'reassigned', 'refused', 'cancelled')),
    reason               text      NULL,
    to_user_uuid         text      NULL,
    result_version       integer   NULL,
    previous_notified_at timestamp NULL,
    zoom_done_at         timestamp NULL,
    new_notified_at      timestamp NULL,      -- Telegram to the new psychologist: delivered or no chat
    new_emailed_at       timestamp NULL,      -- email to the new psychologist
    skipped_stale        boolean   NOT NULL DEFAULT false,  -- Zoom and the new psychologist skipped: stale or cancelled
    completed_at         timestamp NULL,      -- all consequences done or skipped
    created_at           timestamp NOT NULL,
    finished_at          timestamp NULL,
    fork_done_at         timestamp NULL,      -- the booking system finished its own work after the change (or had none)
    last_checked_at      timestamp NULL       -- recovery looked at the row last then; NULL: not yet. Orders the queue
);

CREATE INDEX IF NOT EXISTS club_access_transfer_booking_idx
    ON club_access_transfer (booking_uid);

-- At most one open transfer per booking: the design relies on it, so the database enforces it.
CREATE UNIQUE INDEX IF NOT EXISTS club_access_transfer_one_open_idx
    ON club_access_transfer (booking_uid)
    WHERE status = 'open';

-- A change of psychologist whose handling is deferred.
CREATE TABLE IF NOT EXISTS club_access_pending_reassign
(
    booking_uid        text PRIMARY KEY,
    assignment_version integer   NOT NULL,
    created_at         timestamp NOT NULL,
    last_checked_at    timestamp NULL       -- recovery looked at the row last then; NULL: not yet. Orders the queue
);

-- Environments that applied an earlier 004 (without closed_detail) get the column here.
ALTER TABLE club_access_booking
    ADD COLUMN IF NOT EXISTS closed_detail text NULL;

-- Environments that applied an earlier 004 (without the lock columns) get them here.
ALTER TABLE club_access_user
    ADD COLUMN IF NOT EXISTS lock_pending boolean NOT NULL DEFAULT false;
ALTER TABLE club_access_user
    ADD COLUMN IF NOT EXISTS lock_notice text NULL CHECK (lock_notice IN ('lock_unpaid', 'lock_freeze', 'unlock'));
ALTER TABLE club_access_user
    ADD COLUMN IF NOT EXISTS lock_notice_since timestamp NULL;

-- Environments that applied an earlier 004 (without last_checked_at) get the column here.
ALTER TABLE club_access_transfer
    ADD COLUMN IF NOT EXISTS last_checked_at timestamp NULL;
ALTER TABLE club_access_transfer
    ADD COLUMN IF NOT EXISTS fork_done_at timestamp NULL;
ALTER TABLE club_access_pending_reassign
    ADD COLUMN IF NOT EXISTS last_checked_at timestamp NULL;
