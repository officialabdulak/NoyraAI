from app import db


SUPPORTED_GAS_QUOTE_ASSETS = {
    "ETH", "BNB", "POL", "AVAX", "CELO", "XDAI", "MNT", "S", "SEI", "SOL", "TON"
}


def test_fresh_gas_quote_schema_accepts_all_supported_native_assets():
    assert "asset TEXT NOT NULL CHECK (asset IN (" in db.MIGRATIONS
    for asset in SUPPORTED_GAS_QUOTE_ASSETS:
        assert f"'{asset}'" in db.MIGRATIONS


def test_existing_gas_quote_constraint_is_replaced_safely():
    assert "DROP CONSTRAINT IF EXISTS gas_purchase_quotes_asset_check" in db.MIGRATIONS
    assert "ADD CONSTRAINT gas_purchase_quotes_asset_check CHECK (asset IN (" in db.MIGRATIONS
