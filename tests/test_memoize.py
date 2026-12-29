import json
import os
import stat
import threading

from kroger_cli import config as cfg
from kroger_cli.memoize import MISSING, JsonCache, memoized


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def test_no_pickle_anywhere():
    import kroger_cli.memoize as m

    src = open(m.__file__).read()
    assert "import pickle" not in src and "pickle." not in src


def test_roundtrip_perms_and_json_format():
    cache = JsonCache()
    cache.set(("kroger.com", "acct", "f"), {"a": [1, 2]})
    assert cache.get(("kroger.com", "acct", "f")) == {"a": [1, 2]}
    path = cfg.cache_file()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    data = json.loads(path.read_text())
    assert data["version"] == 2 and len(data["entries"]) == 1
    data["version"] = 1  # An older client could cache data under the wrong account.
    path.write_text(json.dumps(data))
    assert cache.get(("kroger.com", "acct", "f")) is MISSING


def test_isolation_by_domain_account_func():
    cache = JsonCache()
    cache.set(("kroger.com", "a", "f"), 1)
    cache.set(("ralphs.com", "a", "f"), 2)
    cache.set(("kroger.com", "b", "f"), 3)
    cache.set(("kroger.com", "a", "g"), 4)
    assert [cache.get(k) for k in [("kroger.com", "a", "f"), ("ralphs.com", "a", "f"),
                                   ("kroger.com", "b", "f"), ("kroger.com", "a", "g")]] == [1, 2, 3, 4]
    assert cache.get(("qfc.com", "a", "f")) is MISSING


def test_per_entry_expiry_checked_at_call_time():
    clock = Clock()
    cache = JsonCache(clock=clock)
    cache.set(("d", "a", "short"), "s", ttl=10)
    cache.set(("d", "a", "long"), "l", ttl=100)
    clock.now += 50
    assert cache.get(("d", "a", "short")) is MISSING
    assert cache.get(("d", "a", "long")) == "l"
    cache.set(("d", "a", "other"), "o")  # write prunes expired entries
    assert len(json.loads(cfg.cache_file().read_text())["entries"]) == 2


def test_stale_instances_do_not_clobber_each_other():
    a, b = JsonCache(), JsonCache()
    a.set(("d", "x", "f1"), 1)
    b.set(("d", "x", "f2"), 2)
    assert JsonCache().get(("d", "x", "f1")) == 1
    assert JsonCache().get(("d", "x", "f2")) == 2


def test_concurrent_writers_keep_all_entries():
    def worker(n):
        cache = JsonCache()
        for i in range(15):
            cache.set(("d", f"w{n}", f"f{i}"), n * 100 + i)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    cache = JsonCache()
    assert all(cache.get(("d", f"w{n}", f"f{i}")) == n * 100 + i for n in range(8) for i in range(15))


def test_corrupt_cache_is_ignored():
    path = cfg.cache_file()
    path.parent.mkdir(parents=True)
    path.write_text("\x80not json")
    cache = JsonCache()
    assert cache.get(("d", "a", "f")) is MISSING
    cache.set(("d", "a", "f"), 1)
    assert cache.get(("d", "a", "f")) == 1


def test_clear_by_domain():
    cache = JsonCache()
    cache.set(("kroger.com", "a", "f"), 1)
    cache.set(("ralphs.com", "a", "f"), 2)
    assert cache.clear("kroger.com") == 1
    assert cache.get(("kroger.com", "a", "f")) is MISSING
    assert cache.get(("ralphs.com", "a", "f")) == 2


class Thing:
    def __init__(self, no_cache=False, account="a"):
        self.cache = JsonCache()
        self.no_cache = no_cache
        self.account = account
        self.calls = 0

    def cache_key(self):
        return "kroger.com", self.account

    @memoized
    def fetch(self):
        self.calls += 1
        return {"n": self.calls}

    @memoized(ttl=60)
    def nothing(self):
        self.calls += 1
        return None


def test_memoized_caches_across_instances():
    t1 = Thing()
    assert t1.fetch() == {"n": 1}
    assert t1.fetch() == {"n": 1}
    t2 = Thing()
    assert t2.fetch() == {"n": 1} and t2.calls == 0
    assert Thing(account="b").fetch() == {"n": 1}  # separate account: real call


def test_memoized_no_cache_bypasses_read_and_write():
    t = Thing(no_cache=True)
    t.fetch()
    t.fetch()
    assert t.calls == 2
    assert not cfg.cache_file().exists()


def test_memoized_does_not_cache_none():
    t = Thing()
    t.nothing()
    t.nothing()
    assert t.calls == 2
