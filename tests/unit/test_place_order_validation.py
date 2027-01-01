import base64
import json

import pytest

from common.schema import FlashOrder, FlashOrderItem, ValidationError
from handlers import place_order


def test_extract_idempotency_key_is_case_insensitive_and_trimmed():
    event = {"headers": {"Idempotency-Key": "  key-123  "}}
    assert place_order._extract_idempotency_key(event) == "key-123"

    lower = {"headers": {"idempotency-key": "key-456"}}
    assert place_order._extract_idempotency_key(lower) == "key-456"


def test_extract_idempotency_key_supports_multi_value_headers():
    event = {"multiValueHeaders": {"Idempotency-Key": ["key-789", "ignored"]}}
    assert place_order._extract_idempotency_key(event) == "key-789"


@pytest.mark.parametrize(
    "event",
    [
        {},
        {"headers": {}},
        {"headers": {"Idempotency-Key": None}},
        {"headers": {"Idempotency-Key": ""}},
        {"headers": {"Idempotency-Key": "   "}},
    ],
)
def test_extract_idempotency_key_requires_non_empty_header(event):
    with pytest.raises(ValidationError) as exc_info:
        place_order._extract_idempotency_key(event)
    assert any("Idempotency-Key" in error for error in exc_info.value.errors)


def test_extract_idempotency_key_accepts_value_at_byte_limit():
    key = "k" * place_order.MAX_IDEMPOTENCY_KEY_BYTES
    assert place_order._extract_idempotency_key({"headers": {"Idempotency-Key": key}}) == key


def test_extract_idempotency_key_enforces_utf8_byte_limit():
    key = "é" * (place_order.MAX_IDEMPOTENCY_KEY_BYTES // 2)
    assert len(key) == place_order.MAX_IDEMPOTENCY_KEY_BYTES // 2
    assert len(key.encode("utf-8")) == place_order.MAX_IDEMPOTENCY_KEY_BYTES
    assert place_order._extract_idempotency_key({"headers": {"Idempotency-Key": key}}) == key

    with pytest.raises(ValidationError) as exc_info:
        place_order._extract_idempotency_key({"headers": {"Idempotency-Key": key + "a"}})
    assert any("at most" in error for error in exc_info.value.errors)


def test_extract_idempotency_key_rejects_oversized_value():
    event = {"headers": {"Idempotency-Key": "k" * (place_order.MAX_IDEMPOTENCY_KEY_BYTES + 1)}}
    with pytest.raises(ValidationError) as exc_info:
        place_order._extract_idempotency_key(event)
    assert any("at most" in error for error in exc_info.value.errors)


def test_idempotency_key_limit_matches_dynamodb_sort_key_limit():
    assert place_order.MAX_IDEMPOTENCY_KEY_BYTES == 1024


def test_derive_idempotency_key_is_deterministic_and_bounded():
    first = place_order.derive_idempotency_key("sale-1", "sub-1", "client-key")
    second = place_order.derive_idempotency_key("sale-1", "sub-1", "client-key")
    assert first == second
    assert first.startswith("v1:")
    assert len(first) == len("v1:") + 64
    assert all(char in "0123456789abcdef" for char in first[3:])
    assert len(first.encode("utf-8")) <= place_order.MAX_IDEMPOTENCY_KEY_BYTES


def test_derive_idempotency_key_scopes_by_sale_subject_and_client_key():
    base = place_order.derive_idempotency_key("sale-1", "sub-1", "client-key")
    assert place_order.derive_idempotency_key("sale-2", "sub-1", "client-key") != base
    # The same Idempotency-Key used by a different verified customer must map
    # to an independent idempotency record.
    assert place_order.derive_idempotency_key("sale-1", "sub-2", "client-key") != base
    assert place_order.derive_idempotency_key("sale-1", "sub-1", "client-key-2") != base


def test_derive_idempotency_key_avoids_delimiter_collisions():
    first = place_order.derive_idempotency_key("ab", "c", "d")
    second = place_order.derive_idempotency_key("a", "bc", "d")
    third = place_order.derive_idempotency_key("a", "b", "cd")
    assert len({first, second, third}) == 3


def test_parse_body_accepts_json_and_base64_json():
    assert place_order._parse_body({"body": '{"customer_id": "C001"}'}) == {
        "customer_id": "C001"
    }
    encoded = base64.b64encode(b'{"customer_id": "C001"}').decode("ascii")
    assert place_order._parse_body({"body": encoded, "isBase64Encoded": True}) == {
        "customer_id": "C001"
    }


@pytest.mark.parametrize(
    "event",
    [
        {},
        {"body": None},
        {"body": ""},
        {"body": "   "},
        {"body": "not valid json"},
        {"body": "[]"},
        {"body": '"text"'},
        {"body": "9" * 5000},
    ],
)
def test_parse_body_rejects_missing_malformed_or_non_object_body(event):
    with pytest.raises(ValidationError):
        place_order._parse_body(event)


def test_parse_body_rejects_invalid_base64():
    event = {"body": "not-base64!!!", "isBase64Encoded": True}
    with pytest.raises(ValidationError) as exc_info:
        place_order._parse_body(event)
    assert any("base64" in error for error in exc_info.value.errors)


def test_extract_sale_id_from_path_parameters_and_raw_path():
    assert place_order._extract_sale_id({"pathParameters": {"sale_id": " sale-1 "}}) == (
        "sale-1"
    )
    assert place_order._extract_sale_id({"pathParameters": {"sale_id": "sale%201"}}) == (
        "sale%201"
    )
    assert place_order._extract_sale_id({"rawPath": "/sales/sale-2/orders"}) == "sale-2"
    assert place_order._extract_sale_id({"path": "/sales/sale-3/orders/"}) == "sale-3"
    assert place_order._extract_sale_id(
        {"rawPath": "/sales/sale%204/orders"}
    ) == "sale 4"


@pytest.mark.parametrize(
    "event",
    [
        {},
        {"pathParameters": {"sale_id": ""}},
        {"pathParameters": {"sale_id": "   "}},
        {"rawPath": "/sales//orders"},
        {"rawPath": "/sales/sale-1/inventory"},
    ],
)
def test_extract_sale_id_rejects_missing_or_mismatched_path(event):
    with pytest.raises(ValidationError) as exc_info:
        place_order._extract_sale_id(event)
    assert any("sale_id" in error for error in exc_info.value.errors)


def test_request_digest_is_deterministic_and_canonical():
    first = FlashOrder(
        customer_id="C001",
        items=[FlashOrderItem(sku="PHONE-001", quantity=2), FlashOrderItem(sku="CASE-001", quantity=1)],
    )
    reordered = FlashOrder(
        customer_id="C001",
        items=[FlashOrderItem(sku="CASE-001", quantity=1), FlashOrderItem(sku="PHONE-001", quantity=2)],
    )

    digest = place_order._request_digest("sale-1", first)
    assert digest == place_order._request_digest("sale-1", reordered)
    assert len(digest) == 64
    assert all(char in "0123456789abcdef" for char in digest)
    assert place_order._request_digest("sale-2", first) != digest


def test_request_digest_changes_with_customer_or_quantity():
    base = FlashOrder(
        customer_id="C001",
        items=[FlashOrderItem(sku="PHONE-001", quantity=2)],
    )
    other_customer = FlashOrder(
        customer_id="C002",
        items=[FlashOrderItem(sku="PHONE-001", quantity=2)],
    )
    other_quantity = FlashOrder(
        customer_id="C001",
        items=[FlashOrderItem(sku="PHONE-001", quantity=3)],
    )

    digest = place_order._request_digest("sale-1", base)
    assert place_order._request_digest("sale-1", other_customer) != digest
    assert place_order._request_digest("sale-1", other_quantity) != digest


def test_extract_correlation_id_preserves_header_or_generates_one():
    assert place_order._extract_correlation_id(
        {"headers": {"X-Correlation-Id": "  corr-1  "}}
    ) == "corr-1"
    generated = place_order._extract_correlation_id({})
    assert generated
    assert place_order._extract_correlation_id({}) != generated


def test_extract_correlation_id_rejects_unsafe_or_overlong_values():
    for value in ("bad id", "line\nbreak", "x" * 129, "corr\x00"):
        generated = place_order._extract_correlation_id(
            {"headers": {"X-Correlation-Id": value}}
        )
        assert generated != value
        assert len(generated) <= 128


def test_normalize_correlation_id_bounds_and_charset():
    from common.logging_utils import normalize_correlation_id

    assert normalize_correlation_id(" corr-1.2:3_4 ") == "corr-1.2:3_4"
    assert normalize_correlation_id("x" * 128) == "x" * 128
    assert normalize_correlation_id("x" * 129) is None
    assert normalize_correlation_id("has space") is None
    assert normalize_correlation_id("\x1b[31m") is None
    assert normalize_correlation_id(None) is None
    assert normalize_correlation_id(123) is None


def test_parse_body_keeps_valid_json_object():
    assert json.loads(json.dumps(place_order._parse_body({"body": '{"a": 1}'}))) == {"a": 1}
