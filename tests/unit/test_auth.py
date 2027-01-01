import pytest

from common.auth import (
    MAX_SUBJECT_BYTES,
    AuthenticationError,
    extract_verified_subject,
    normalize_verified_subject,
)


def _event(claims=None, **overrides):
    event = {
        "requestContext": {
            "authorizer": {
                "jwt": {
                    "claims": claims if claims is not None else {"sub": "subject-1"}
                }
            }
        }
    }
    event.update(overrides)
    return event


def test_extract_verified_subject_reads_only_authorizer_claims_sub():
    assert extract_verified_subject(_event()) == "subject-1"


@pytest.mark.parametrize(
    "event",
    [
        None,
        [],
        "event",
        {},
        {"headers": {"Authorization": "Bearer forged"}},
        {"requestContext": None},
        {"requestContext": {}},
        {"requestContext": {"authorizer": {}}},
        {"requestContext": {"authorizer": {"jwt": {}}}},
        {"requestContext": {"authorizer": {"jwt": {"claims": {}}}}},
        {"requestContext": {"authorizer": {"jwt": {"claims": {"sub": None}}}}},
        {"requestContext": {"authorizer": {"jwt": {"claims": {"sub": ""}}}}},
        {"requestContext": {"authorizer": {"jwt": {"claims": {"sub": 123}}}}},
        {"requestContext": {"authorizer": {"jwt": {"claims": ["sub"]}}}},
    ],
)
def test_extract_verified_subject_rejects_missing_or_malformed_claims(event):
    with pytest.raises(AuthenticationError) as exc_info:
        extract_verified_subject(event)
    assert "subject-1" not in str(exc_info.value)
    assert "forged" not in str(exc_info.value)


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        123,
        ["sub"],
        " subject-1 ",
        "subject-1 ",
        "sub\nject",
        "sub\x00ject",
        "sub\x7fject",
        "s" * (MAX_SUBJECT_BYTES + 1),
        "é" * (MAX_SUBJECT_BYTES // 2 + 1),
    ],
)
def test_normalize_verified_subject_rejects_invalid_values(value):
    with pytest.raises(AuthenticationError):
        normalize_verified_subject(value)


def test_normalize_verified_subject_accepts_boundary_value():
    value = "s" * MAX_SUBJECT_BYTES
    assert normalize_verified_subject(value) == value


def test_extract_verified_subject_does_not_trust_body_or_headers():
    event = _event(
        {"sub": "verified-subject"},
        body='{"customer_id": "attacker"}',
        headers={"X-Customer-Id": "attacker", "Authorization": "Bearer attacker"},
    )
    assert extract_verified_subject(event) == "verified-subject"
