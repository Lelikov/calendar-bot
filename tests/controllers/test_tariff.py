from app.controllers.tariff import is_commercial, zoom_topic
from tests.factories import make_booking, make_settings, make_user


PSYCHOLOGIST = make_user(name="Анна Иванова")


def test_personal_copy_of_the_full_price_event_is_commercial() -> None:
    booking = make_booking(event_type_parent_id=42, event_type_slug="consultation", user=PSYCHOLOGIST)

    assert is_commercial(booking=booking, settings=make_settings())
    assert zoom_topic(booking=booking, settings=make_settings()) == "Психолог Анна Иванова - Коммерческий тариф"


def test_team_event_is_social() -> None:
    booking = make_booking(event_type_slug="volunteer-psychologist", user=PSYCHOLOGIST)

    assert not is_commercial(booking=booking, settings=make_settings())
    assert zoom_topic(booking=booking, settings=make_settings()) == "Психолог Анна Иванова - Социальный тариф"


def test_personal_copy_of_another_event_is_social() -> None:
    booking = make_booking(event_type_parent_id=42, event_type_slug="supervision", user=PSYCHOLOGIST)

    assert zoom_topic(booking=booking, settings=make_settings()) == "Психолог Анна Иванова - Социальный тариф"


def test_full_price_slug_comes_from_settings() -> None:
    booking = make_booking(event_type_parent_id=42, event_type_slug="paid", user=PSYCHOLOGIST)
    settings = make_settings(full_price_event_slug="paid")

    assert zoom_topic(booking=booking, settings=settings) == "Психолог Анна Иванова - Коммерческий тариф"


def test_booking_without_event_type_data_is_social() -> None:
    booking = make_booking(user=PSYCHOLOGIST)

    assert zoom_topic(booking=booking, settings=make_settings()) == "Психолог Анна Иванова - Социальный тариф"


def test_booking_without_psychologist_keeps_its_title() -> None:
    booking = make_booking(title="Consultation", user=None)

    assert zoom_topic(booking=booking, settings=make_settings()) == "Consultation"
