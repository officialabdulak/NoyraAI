def maintenance_blocks_generation(role: str | None, maintenance_enabled: bool) -> bool:
    """Return whether maintenance mode should block this account's replies."""
    return bool(maintenance_enabled) and str(role or "").strip().lower() != "super_admin"
