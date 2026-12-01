from dashforge.queries import shard_query, seed_queries


def test_seed_unique():
    seeds = seed_queries()
    qs = [s[0] for s in seeds]
    assert len(qs) == len(set(qs))
    assert len(seeds) >= 30


def test_shard_saturated_only():
    assert shard_query("q", 50, 500) == []
    children = shard_query("q", 50, 5000)
    assert len(children) > 30
    assert all(c[0].startswith("q ") for c in children)


def test_no_double_shard():
    assert shard_query("q language:python", 50, 5000) == []
