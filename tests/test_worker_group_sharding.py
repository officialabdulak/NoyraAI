from app.workers import _xviews_shard_config


def test_three_worker_groups_get_disjoint_three_way_shards():
    assert _xviews_shard_config("a_xviews0") == (3, 0)
    assert _xviews_shard_config("b2_xviews1") == (3, 1)
    assert _xviews_shard_config("bookmarks_xviews2") == (3, 2)


def test_legacy_worker_groups_keep_single_or_two_way_sharding():
    assert _xviews_shard_config("xviews") == (1, 0)
    assert _xviews_shard_config("xviews0") == (2, 0)
    assert _xviews_shard_config("xviews1") == (2, 1)
