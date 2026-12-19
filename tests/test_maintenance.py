from app.maintenance import maintenance_blocks_generation


def test_maintenance_blocks_regular_users_and_admins():
    assert maintenance_blocks_generation("user", True)
    assert maintenance_blocks_generation("admin", True)


def test_maintenance_does_not_block_super_admin():
    assert not maintenance_blocks_generation("super_admin", True)


def test_maintenance_off_does_not_block_any_role():
    assert not maintenance_blocks_generation("user", False)
    assert not maintenance_blocks_generation("admin", False)
    assert not maintenance_blocks_generation("super_admin", False)


def test_unknown_role_remains_blocked_during_maintenance():
    assert maintenance_blocks_generation(None, True)
