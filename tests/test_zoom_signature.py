# ruff: noqa: S106
import hashlib
import hmac

from app.routes import validate_zoom_signature, zoom_url_validation_response


BODY = '{"event": "meeting.started", "payload": {"name": "Встреча с психологом"}}'.encode()


def test_signature_matches_independent_hmac() -> None:
    expected = "v0=" + hmac.new(b"s3cret", b"v0:1700000000:" + BODY, hashlib.sha256).hexdigest()

    assert validate_zoom_signature(body=BODY, timestamp="1700000000", signature=expected, secret="s3cret")
    tampered = BODY[:-1] + b"X"
    assert not validate_zoom_signature(body=tampered, timestamp="1700000000", signature=expected, secret="s3cret")


def test_url_validation_response() -> None:
    result = zoom_url_validation_response(plain_token="abc", secret="s3cret")

    assert result == {
        "plainToken": "abc",
        "encryptedToken": hmac.new(b"s3cret", b"abc", hashlib.sha256).hexdigest(),
    }
