"""One log line per applied action of the club step.

The line carries ids and the action's outcome only: never a name, an e-mail, a chat id, a token or a message text.
It mirrors the `Club access dry run: ...` lines of dry mode, which say what live mode would do.
"""

import structlog


logger = structlog.get_logger(__name__)


def log_action(
    action: str,
    *,
    booking_user_uuid: str,
    booking_uid: str | None = None,
    outcome: str = "applied",
    reason: str | None = None,
) -> None:
    fields: dict[str, str] = {"action": action, "outcome": outcome, "booking_user_uuid": booking_user_uuid}
    if booking_uid is not None:
        fields["booking_uid"] = booking_uid
    if reason is not None:
        fields["reason"] = reason
    logger.info(f"Club access action: {action}", **fields)
