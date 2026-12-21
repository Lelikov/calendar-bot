-- What a closing of a club booking row was about, for the admin alert of the closing: the reason of a missed
-- deadline (`freeze`, `unpaid` or `too_late`). Nullable: the other closings do not need it.
--
-- Applied by hand, like 004_club_access.sql.

ALTER TABLE club_access_booking
    ADD COLUMN IF NOT EXISTS closed_detail text NULL;
