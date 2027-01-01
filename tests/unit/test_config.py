from common import config


def test_flash_table_names_are_read_lazily(monkeypatch):
    monkeypatch.setenv("INVENTORY_TABLE_NAME", "custom-inventory")
    monkeypatch.setenv("IDEMPOTENCY_TABLE_NAME", "custom-idempotency")
    monkeypatch.setenv("OUTBOX_TABLE_NAME", "custom-outbox")

    assert config.inventory_table_name() == "custom-inventory"
    assert config.idempotency_table_name() == "custom-idempotency"
    assert config.outbox_table_name() == "custom-outbox"


def test_flash_table_names_have_defaults(monkeypatch):
    monkeypatch.delenv("INVENTORY_TABLE_NAME", raising=False)
    monkeypatch.delenv("IDEMPOTENCY_TABLE_NAME", raising=False)
    monkeypatch.delenv("OUTBOX_TABLE_NAME", raising=False)

    assert config.inventory_table_name() == "inventory"
    assert config.idempotency_table_name() == "idempotency"
    assert config.outbox_table_name() == "outbox"
