from app.dtos import BookingDTO
from app.settings import Settings


def is_commercial(*, booking: BookingDTO, settings: Settings) -> bool:
    """Tell the tariff by the event type, not by the price.

    A commercial (full-price) booking lives on a personal child event type of a Cal.com MANAGED event type:
    parentId is set and the slug matches the configured full-price slug. Everything else is the social tariff.
    """
    return booking.event_type_parent_id is not None and booking.event_type_slug == settings.full_price_event_slug


def zoom_topic(*, booking: BookingDTO, settings: Settings) -> str:
    """Name of the booking's Zoom meeting; both participants see it in the Zoom window."""
    if booking.user is None:
        return booking.title
    tariff = "Коммерческий" if is_commercial(booking=booking, settings=settings) else "Социальный"
    return f"Психолог {booking.user.name} - {tariff} тариф"
