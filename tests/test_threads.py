from concurrent.futures import ThreadPoolExecutor

from shadowmap import config, dialects, env_guard


def test_cached_lookups_are_thread_safe():
    """The GUI server is threaded: DuckDB's shared default connection refuses concurrent calls."""
    lookups = [config.reserved_words, lambda: dialects.builtins("duckdb"), env_guard._sql_words]
    for _ in range(5):
        for f in (config.reserved_words, dialects.builtins, env_guard._sql_words):
            f.cache_clear()
        with ThreadPoolExecutor(16) as pool:
            results = list(pool.map(lambda i: lookups[i % 3](), range(48)))
        assert all(results)
