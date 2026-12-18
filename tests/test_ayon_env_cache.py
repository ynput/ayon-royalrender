"""Tests of the environment cache shared by render nodes of a job."""
import json
import multiprocessing
import os
import sys
import time
import uuid

import pytest

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "client", "ayon_royalrender", "rr_root", "render_apps", "scripts",
))
import ayon_env_cache  # noqa: E402

ENVIRONMENTS = {"FOO": "bar"}


def _fake_extract(export_path, calls_dir, delay=0.0):
    """Stand-in for 'ayon_console extractenvironments', counts its calls."""
    with open(os.path.join(calls_dir, uuid.uuid4().hex), "w"):
        pass
    time.sleep(delay)
    with open(export_path, "w") as stream:
        json.dump(ENVIRONMENTS, stream)


def _worker(export_path, calls_dir):
    return ayon_env_cache.get_shared_environments(
        export_path,
        timeout=30,
        extract_to=lambda path: _fake_extract(path, calls_dir, delay=1.0),
    )


@pytest.fixture
def cache(tmp_path):
    calls_dir = tmp_path / "calls"
    calls_dir.mkdir()
    export_path = ayon_env_cache.get_env_cache_path(
        str(tmp_path), "42", ayon_env_cache.get_shared_env_group("site")
    )
    return export_path, str(calls_dir)


def _count(calls_dir):
    return len(os.listdir(calls_dir))


def test_concurrent_workers_extract_once(cache):
    export_path, calls_dir = cache
    with multiprocessing.Pool(6) as pool:
        results = pool.starmap(_worker, [(export_path, calls_dir)] * 6)

    assert results == [ENVIRONMENTS] * 6
    assert _count(calls_dir) == 1
    assert sorted(os.listdir(os.path.dirname(export_path))) == [
        os.path.basename(export_path)
    ]


def test_abandoned_lock_is_reclaimed(cache):
    export_path, calls_dir = cache
    lock_path = f"{export_path}.lock"
    with open(lock_path, "w") as stream:
        stream.write("dead_worker")
    old = time.time() - ayon_env_cache.ENV_CACHE_LOCK_STALE_TIMEOUT - 1
    os.utime(lock_path, (old, old))

    result = ayon_env_cache.get_shared_environments(
        export_path, 5, lambda path: _fake_extract(path, calls_dir)
    )

    assert result == ENVIRONMENTS
    assert _count(calls_dir) == 1
    assert not os.path.exists(lock_path)


def test_held_lock_times_out_without_extracting(cache):
    export_path, calls_dir = cache
    with open(f"{export_path}.lock", "w") as stream:
        stream.write("busy_worker")

    result = ayon_env_cache.get_shared_environments(
        export_path, 0, lambda path: _fake_extract(path, calls_dir)
    )

    assert result is None
    assert _count(calls_dir) == 0


def test_corrupt_cache_is_not_used(cache):
    export_path, calls_dir = cache
    with open(export_path, "w") as stream:
        stream.write("{not json")

    result = ayon_env_cache.get_shared_environments(
        export_path, 5, lambda path: _fake_extract(path, calls_dir)
    )

    assert result is None
    assert _count(calls_dir) == 0


def test_unusable_cache_folder_is_not_fatal(tmp_path, cache):
    _, calls_dir = cache
    export_path = str(tmp_path / "missing" / "env_42_x.json")

    result = ayon_env_cache.get_shared_environments(
        export_path, 5, lambda path: _fake_extract(path, calls_dir)
    )

    assert result is None
    assert _count(calls_dir) == 0


def test_failed_extraction_raises_and_releases_lock(cache):
    export_path, _ = cache

    def extract_to(path):
        raise RuntimeError("extraction failed")

    with pytest.raises(RuntimeError, match="extraction failed"):
        ayon_env_cache.get_shared_environments(export_path, 5, extract_to)

    assert os.listdir(os.path.dirname(export_path)) == []


def test_lock_taken_over_by_another_worker_is_kept(cache):
    export_path, _ = cache
    lock_path = f"{export_path}.lock"

    def extract_to(path):
        # Our lock was considered abandoned and reclaimed meanwhile
        with open(lock_path, "w") as stream:
            stream.write("other_worker")
        with open(path, "w") as stream:
            json.dump(ENVIRONMENTS, stream)

    result = ayon_env_cache.get_shared_environments(
        export_path, 5, extract_to
    )

    assert result == ENVIRONMENTS
    with open(lock_path) as stream:
        assert stream.read() == "other_worker"


def test_private_extraction_requires_output(cache):
    _, calls_dir = cache
    assert ayon_env_cache.extract_private_environments(
        lambda path: _fake_extract(path, calls_dir)
    ) == ENVIRONMENTS

    with pytest.raises(RuntimeError, match="did not create"):
        ayon_env_cache.extract_private_environments(lambda path: None)
