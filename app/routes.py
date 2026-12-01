import hashlib
import hmac
import json
import re
from asyncio import Task, create_task
from collections.abc import Awaitable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import jwt
import structlog
from aiogram import Bot, types
from dishka import Scope
from dishka.integrations.fastapi import DishkaRoute, FromDishka
from fastapi import APIRouter, FastAPI, Header, HTTPException, status
from starlette.requests import Request
from starlette.responses import HTMLResponse

from app.dtos import ZoomWebhookEventType
from app.interfaces.booking import IBookingController
from app.interfaces.jitsi import IMeetWebhookController
from app.interfaces.mail import IMailWebhookController
from app.interfaces.meeting import IMeetingSchedulerController
from app.interfaces.zoom import IZoomWebhookController
from app.ioc import dp
from app.schemas import BookingEvent, BookingReminderBody, JitsiWebhookEvent, MailWebhookEvent, ZoomWebhookEvent
from app.settings import Settings


logger = structlog.get_logger(__name__)
background_tasks: set[Task[Awaitable[None] | None]] = set()
# Zoom repeats an undelivered webhook 5, 25 and 85 minutes after the first try and does not document whether the
# repeat is signed with a new timestamp. A 403 is never repeated, so the tolerance has to cover the last one.
ZOOM_TIMESTAMP_TOLERANCE_SECONDS = 90 * 60

ZOOM_JOIN_PAGE = (Path(__file__).parent / "static" / "zoom_join.html").read_text(encoding="utf-8")
# The page works on the link in its own address and loads nothing; the policy keeps it that way.
ZOOM_JOIN_PAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex",
    "Cache-Control": "no-store",
}

root_router = APIRouter(
    prefix="",
    tags=["root"],
    responses={404: {"description": "Not found"}},
    route_class=DishkaRoute,
)


async def validate_signature(signature: str, request: Request) -> bool:
    body = await request.body()
    settings: Settings = await request.app.state.dishka_container.get(Settings)
    return signature == hmac.new(settings.cal_signature.encode(), body, hashlib.sha256).hexdigest()


def _replace_auth_with_api_key(body: str, api_key: str) -> str:
    return re.sub(r'("auth"\s*:\s*")[^"]*(")', rf"\g<1>{api_key}\g<2>", body, count=1)


async def validate_mail_signature(request: Request, settings: Settings) -> bool:
    body = (await request.body()).decode("utf-8")
    auth_match = re.search(r'"auth"\s*:\s*"([^"]*)"', body)
    if not auth_match:
        return False

    auth = auth_match.group(1)
    body_with_api_key = _replace_auth_with_api_key(body=body, api_key=settings.email_api_key)
    expected_signature = hashlib.md5(body_with_api_key.encode("utf-8")).hexdigest()  # noqa: S324
    return hmac.compare_digest(auth, expected_signature)


def validate_zoom_signature(*, body: bytes, timestamp: str, signature: str, secret: str) -> bool:
    message = b"v0:" + timestamp.encode() + b":" + body
    expected = "v0=" + hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    # Compared as bytes: compare_digest raises on a non-ASCII str, and the header comes from anyone.
    return hmac.compare_digest(signature.encode(), expected.encode())


def is_fresh_zoom_timestamp(*, timestamp: str, now: datetime) -> bool:
    """Tell whether the signed timestamp is close to now, so a recorded request cannot be sent again later."""
    if not timestamp.isascii() or not timestamp.isdigit():
        return False
    return abs(now.timestamp() - int(timestamp)) <= ZOOM_TIMESTAMP_TOLERANCE_SECONDS


def zoom_url_validation_response(*, plain_token: str, secret: str) -> dict[str, str]:
    encrypted = hmac.new(secret.encode(), plain_token.encode(), hashlib.sha256).hexdigest()
    return {"plainToken": plain_token, "encryptedToken": encrypted}


async def _process_booking_event_in_new_scope(app: FastAPI, booking_event: BookingEvent) -> None:
    try:
        async with app.state.dishka_container({}, scope=Scope.REQUEST) as request_container:
            booking_controller = await request_container.get(IBookingController)
            await booking_controller.handle_booking(booking_event.to_dto())
    except Exception:
        logger.exception("Error while processing booking event in background", event=booking_event.model_dump())


@root_router.get("/join", response_class=HTMLResponse)
async def zoom_join_page() -> HTMLResponse:
    """Serve the page with the two ways into a Zoom meeting; the meeting link is in the address after "#"."""
    return HTMLResponse(ZOOM_JOIN_PAGE, headers=ZOOM_JOIN_PAGE_HEADERS)


@root_router.post("/booking/reminder", status_code=status.HTTP_201_CREATED)
async def booking_reminder(
    booking_controller: FromDishka[IBookingController],
    settings: FromDishka[Settings],
    body: BookingReminderBody | None = None,
    admin_api_token: Annotated[str | None, Header(alias="admin-api-token")] = None,
) -> int:
    if admin_api_token != settings.admin_api_token:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    if not body:
        body = BookingReminderBody()
    count_sent_reminders = await booking_controller.handle_booking_reminder(
        start_time_from_shift=body.start_time_from_shift,
        start_time_to_shift=body.start_time_to_shift,
        booking_uid=body.booking_uid,
    )
    logger.info(f"Sent {count_sent_reminders} reminders")
    return count_sent_reminders


@root_router.post("/meeting/tick")
async def meeting_tick(
    scheduler: FromDishka[IMeetingSchedulerController],
    settings: FromDishka[Settings],
    admin_api_token: Annotated[str | None, Header(alias="admin-api-token")] = None,
) -> dict[str, int]:
    if admin_api_token != settings.admin_api_token:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    return await scheduler.tick(now=datetime.now(UTC))


@root_router.post("/booking")
async def booking(
    booking_event: BookingEvent,
    request: Request,
    signature: Annotated[str | None, Header(alias="x-cal-signature-256")],
    settings: FromDishka[Settings],
) -> None:
    if not settings.debug and not await validate_signature(signature=signature, request=request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Signature validation error")
    request_body = await request.json()
    logger.info(f"Received booking event {request_body}")

    task = create_task(_process_booking_event_in_new_scope(app=request.app, booking_event=booking_event))
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)
    return None


@root_router.get("/webhook/mail")
async def mail_webhook_healthcheck() -> None:
    return None


@root_router.post("/webhook/mail")
async def mail_webhook(
    request: Request,
    event: MailWebhookEvent,
    settings: FromDishka[Settings],
    mail_controller: FromDishka[IMailWebhookController],
) -> None:
    if not await validate_mail_signature(request=request, settings=settings):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Signature validation error")

    logger.info(event)
    await mail_controller.handle_webhook(event.to_dto())
    return None


@root_router.post("/webhook/zoom")
async def zoom_webhook(
    request: Request,
    settings: FromDishka[Settings],
    zoom_controller: FromDishka[IZoomWebhookController],
    signature: Annotated[str | None, Header(alias="x-zm-signature")] = None,
    timestamp: Annotated[str | None, Header(alias="x-zm-request-timestamp")] = None,
) -> dict[str, str] | None:
    body = await request.body()
    secret = settings.zoom_webhook_secret_token
    if (
        not signature
        or not timestamp
        or not is_fresh_zoom_timestamp(timestamp=timestamp, now=datetime.now(UTC))
        or not validate_zoom_signature(
            body=body,
            timestamp=timestamp,
            signature=signature,
            secret=secret,
        )
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Signature validation error")

    # Past the signature check a 5xx would only make Zoom retry (and eventually disable the
    # endpoint) a payload that will never parse, so unparseable bodies are acknowledged.
    try:
        raw = json.loads(body)
        event_name = raw.get("event")
        if event_name == "endpoint.url_validation":
            return zoom_url_validation_response(plain_token=raw["payload"]["plainToken"], secret=secret)
        if event_name not in set(ZoomWebhookEventType):
            logger.info(f"Ignoring Zoom event {event_name}")
            return None
        event = ZoomWebhookEvent.model_validate(raw).to_dto(raw)
    except (ValueError, KeyError, TypeError, AttributeError):
        logger.exception("Ignoring malformed Zoom webhook payload")
        return None

    await zoom_controller.handle_event(event)
    return None


@root_router.post("/telegram")
async def bot_webhook(
    update: dict,
    bot: FromDishka[Bot],
    settings: FromDishka[Settings],
    x_telegram_bot_api_secret_token: Annotated[str | None, Header()] = None,
) -> None | dict:
    if x_telegram_bot_api_secret_token != settings.telegram_my_token:
        logger.error("Wrong secret token !")
        return {"status": "error", "message": "Wrong secret token !"}
    telegram_update = types.Update(**update)
    await dp.feed_webhook_update(bot=bot, update=telegram_update)
    return None


# JITSI-FALLBACK
@root_router.post("/jitsi/webhook")
async def jitsi_webhook(
    event: JitsiWebhookEvent,
    meet_controller: FromDishka[IMeetWebhookController],
    settings: FromDishka[Settings],
) -> None:
    try:
        jwt.decode(
            event.jwt,
            settings.jitsi_jwt_token,
            algorithms=["HS256"],
            audience=settings.meeting_jwt_aud,
            issuer=settings.meeting_jwt_iss,
        )
    except jwt.PyJWTError as e:
        logger.exception("Jitsi webhook JWT validation error")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="JWT validation error") from e

    await meet_controller.handle_webhook(event.to_dto())
