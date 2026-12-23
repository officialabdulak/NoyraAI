from app.workers import _xviews_shard_config


def test_worker_groups_get_disjoint_four_way_shards():
    groups = (
        "a_xviews0",
        "b2_xviews1",
        "bookmarks_xviews2",
        "bookmarks_xviews2_campaigns",
    )
    expected = tuple((4, index) for index in range(4))

    assert tuple(_xviews_shard_config(group) for group in groups) == expected


def test_latest_worker_groups_keep_their_four_way_partitions():
    assert _xviews_shard_config("xviews_shard0_trial") == (4, 0)
    assert _xviews_shard_config("provider_notifications_core") == (4, 1)
    assert _xviews_shard_config("xviews_shard2_notifications") == (4, 2)
    assert _xviews_shard_config("bookmarks_xviews2_campaigns_allowance") == (4, 3)


def test_legacy_worker_groups_keep_single_or_two_way_sharding():
    assert _xviews_shard_config("xviews") == (1, 0)
    assert _xviews_shard_config("xviews0") == (2, 0)
    assert _xviews_shard_config("xviews1") == (2, 1)
