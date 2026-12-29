import pytest

from hookline.signing import SignatureError, headers, new_secret, sign, verify

SECRET = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
BODY = b'{"test": 2432232314}'


def test_matches_the_example_in_the_standard_webhooks_libraries() -> None:
    # From the reference implementation's own tests, so a receiver can use any of its libraries.
    expected = "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="
    assert sign(SECRET, "msg_p5jXN8AQM9LWM0D4loKWxJek", 1614265330, BODY) == expected


def test_a_genuine_request_passes_even_beside_an_old_signature() -> None:
    good = headers(SECRET, "m", BODY, now=1000)
    verify(SECRET, good, BODY, now=1000)
    verify(SECRET, {**good, "webhook-signature": "v1,bm9wZQ== " + good["webhook-signature"]}, BODY, now=1299)


@pytest.mark.parametrize(
    ("change", "body", "now", "message"),
    [
        ({}, b"{}", 1000, "does not match"),
        ({"webhook-id": "other"}, BODY, 1000, "does not match"),
        ({"webhook-timestamp": "1001"}, BODY, 1000, "does not match"),
        ({}, BODY, 1301, "too old"),
        ({}, BODY, 699, "too old"),
        ({"webhook-timestamp": "soon"}, BODY, 1000, "malformed"),
        ({"webhook-signature": ""}, BODY, 1000, "does not match"),
        ({"webhook-signature": "v1,\u00e9"}, BODY, 1000, "does not match"),
    ],
)
def test_refuses_anything_changed_or_old(change: dict[str, str], body: bytes, now: int, message: str) -> None:
    with pytest.raises(SignatureError, match=message):
        verify(SECRET, headers(SECRET, "m", BODY, now=1000) | change, body, now=now)


def test_refuses_a_different_secret_and_missing_headers() -> None:
    with pytest.raises(SignatureError, match="does not match"):
        verify(new_secret(), headers(SECRET, "m", BODY, now=1000), BODY, now=1000)
    with pytest.raises(SignatureError, match="missing"):
        verify(SECRET, {}, BODY)
