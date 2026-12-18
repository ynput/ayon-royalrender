"""Environment cache shared by render nodes working on the same job.

Extracting AYON environments boots AYON and queries the server, which is
expensive when many chunks of a job start at once. Only a single node of a
group extracts, the others wait for its result and read it from a file on a
shared location.

Ported from 'GlobalJobPreLoad.py' of ayon-deadline, without any farm manager
specific API. Uses only the standard library, as it runs before AYON.
"""
import json
import os
import platform
import random
import re
import tempfile
import time
import uuid
from hashlib import sha256
from typing import Callable, Dict, Optional, Tuple

# Maximum seconds a worker waits for another worker to extract the environment
# cache before it stops waiting and extracts the environment just for itself.
# Waiting workers continue as soon as the cache file appears, so this only
# matters when the extraction is slow. Fresh render nodes download addons as
# part of the extraction which easily takes longer than a few seconds, and
# each worker that gives up queries the AYON server on its own.
EXTRACT_ENVIRONMENT_TIMEOUT = 60
# Seconds between checks while waiting for another worker. Checks only touch
# the file system, not the AYON server.
ENV_CACHE_POLL_INTERVAL = 0.5
# Age at which an extraction lock file is considered left behind by a worker
# that will never come back, e.g. because its machine lost power.
ENV_CACHE_LOCK_STALE_TIMEOUT = 300
ENV_CACHE_DIRNAME = ".ayon_env_cache"
# Results of '_acquire_env_cache_lock'.
_LOCK_ACQUIRED = "acquired"
_LOCK_CACHE_READY = "cache_ready"
_LOCK_UNAVAILABLE = "unavailable"

ExtractTo = Callable[[str], None]


def get_shared_env_group(*parts: str) -> str:
    """Short hash identifying workers that can share extracted environments.

    Args:
        *parts (str): Values the environment depends on, e.g. site id and
            user name.

    Returns:
        str: Filename safe identifier of the group.
    """
    return sha256("|".join(parts).encode()).hexdigest()[-10:]


def get_env_cache_timeout(value: Optional[str]) -> int:
    """How long a worker waits for the environment extraction of another one.

    Args:
        value (Optional[str]): Override of the default timeout, e.g. from
            the 'AYON_EXTRACT_ENVIRONMENT_TIMEOUT' environment variable.

    Returns:
        int: Wait time in seconds.
    """
    try:
        timeout = int(value)
    except (TypeError, ValueError):
        timeout = EXTRACT_ENVIRONMENT_TIMEOUT
    return max(timeout, 0)


def get_env_cache_path(
    output_dir: str, job_id: str, shared_env_group: str
) -> Optional[str]:
    """Path of the environment cache file shared by the workers of a job.

    Args:
        output_dir (str): Shared folder of the job, e.g. its render output.
        job_id (str): Identifier of the job.
        shared_env_group (str): Result of 'get_shared_env_group', so that
            only workers with a matching environment share a cache file.

    Returns:
        Optional[str]: Path of the shared JSON cache file. 'None' when its
            folder can't be created, in which case the caller falls back to
            a worker private environment file.
    """
    export_dir = os.path.join(output_dir, ENV_CACHE_DIRNAME)
    try:
        # 'exist_ok' keeps this safe when many workers start at once
        os.makedirs(export_dir, exist_ok=True)
    except OSError as exc:
        print(f">>> Unable to prepare environment cache folder: {exc}")
        return None

    return os.path.join(export_dir, f"env_{job_id}_{shared_env_group}.json")


def get_shared_environments(
    export_path: str, timeout: int, extract_to: ExtractTo
) -> Optional[Dict[str, str]]:
    """Get environments through the cache file shared by the job's workers.

    Only a single worker runs the expensive extraction process, all others
    wait for its result. Problems with the shared cache itself - a lock that
    can't be taken, a worker that takes too long, an unreadable file - return
    'None' instead of raising, so the caller can fall back to a private
    extraction. A failure of the extraction process itself is raised.

    Args:
        export_path (str): Path to the shared cache file.
        timeout (int): Seconds to wait for another worker before giving up.
        extract_to (Callable[[str], None]): Runs the extraction process into
            the path it receives.

    Returns:
        Optional[dict[str, str]]: Extracted environment variables.
    """
    status, token = _acquire_env_cache_lock(export_path, timeout)
    if status == _LOCK_ACQUIRED:
        try:
            # Re-check: another worker may have completed the extraction
            # between our last check and acquiring the lock.
            if os.path.exists(export_path):
                print(">>> Environment cache appeared while taking the lock.")
            else:
                return _extract_to_env_cache(export_path, extract_to)
        finally:
            _release_env_cache_lock(export_path, token)

    return _read_env_cache(export_path)


def extract_private_environments(extract_to: ExtractTo) -> Dict[str, str]:
    """Extract environments into a file used by this worker only.

    Args:
        extract_to (Callable[[str], None]): Runs the extraction process into
            the path it receives.

    Returns:
        dict[str, str]: Extracted environment variables.
    """
    export_path = os.path.join(
        tempfile.gettempdir(), f"ayon_env_{_get_worker_id()}.json"
    )
    try:
        print(
            ">>> Running extraction process for this worker only into"
            f" '{export_path}'..."
        )
        extract_to(export_path)
        if not os.path.exists(export_path):
            raise RuntimeError(
                "Extraction process did not create expected file"
                f" '{export_path}'."
            )
        return load_environments(export_path)
    finally:
        _remove_silently(export_path)


def load_environments(path: str) -> Dict[str, str]:
    """Read extracted environment variables from a JSON file.

    Args:
        path (str): Path to the JSON file.

    Returns:
        dict[str, str]: Environment variables.

    Raises:
        ValueError: If the file is not valid JSON or does not hold a mapping.
    """
    with open(path) as stream:
        contents = json.load(stream)

    if not isinstance(contents, dict):
        raise ValueError(
            f"File '{path}' does not contain environment variables."
        )
    return contents


def _extract_to_env_cache(
    export_path: str, extract_to: ExtractTo
) -> Dict[str, str]:
    """Run the extraction and publish its result as the shared cache file.

    Extraction writes to a path unique for this worker, so even a second
    worker that reclaimed an abandoned lock can't write into the same file.
    Only the final atomic replace makes the result visible to others.

    Returns:
        dict[str, str]: Extracted environment variables, read back from the
            file this worker extracted. Publishing it for the other workers
            is best effort and never fails this worker.
    """
    temp_export_path = f"{export_path}.{_get_worker_id()}.tmp"
    try:
        print(
            f">>> '{export_path}' with extracted environment doesn't exist"
            " yet, running extraction process..."
        )
        extract_to(temp_export_path)
        if not os.path.exists(temp_export_path):
            raise RuntimeError(
                "Extraction process did not create expected file"
                f" '{temp_export_path}'."
            )
        contents = load_environments(temp_export_path)

        print(f">>> Creating env var file {export_path}")
        try:
            # atomic for readers, they see either no file or the full one
            os.replace(temp_export_path, export_path)
        except OSError as exc:
            # e.g. Windows refuses to replace a file another worker reads
            print(f">>> Could not publish environment cache file: {exc}")
        return contents
    finally:
        _remove_silently(temp_export_path)


def _read_env_cache(export_path: str) -> Optional[Dict[str, str]]:
    """Read the shared cache file extracted by another worker.

    Returns:
        Optional[dict[str, str]]: Environment variables or 'None' when the
            file is missing or unusable, so that the caller falls back to a
            private extraction instead of failing the job.
    """
    if not os.path.exists(export_path):
        return None

    print(f">>> Loading file '{export_path}' ...")
    try:
        return load_environments(export_path)
    except (OSError, ValueError) as exc:
        print(f">>> Unable to use environment cache '{export_path}': {exc}")
        return None


def _acquire_env_cache_lock(
    export_path: str, timeout: int
) -> Tuple[str, Optional[str]]:
    """Try to become the single worker that extracts the environments.

    Uses 'os.open' with 'O_CREAT | O_EXCL' which is atomic on local
    filesystems and on the NFS v4+ / SMB shares used by render farms, so only
    one worker of a job can create the lock file, all others wait for it.

    Waiting is never fatal and ends as soon as the cache file appears. A
    worker that doesn't get the lock in time extracts the environment for
    itself instead of failing the job. The moment of giving up is spread
    randomly, so such workers don't all query the AYON server in the same
    second.

    A lock file older than 'ENV_CACHE_LOCK_STALE_TIMEOUT' seconds is treated
    as abandoned and removed, so a job is not stuck behind it.

    Returns:
        tuple[str, Optional[str]]: Status and, when acquired, the token
            identifying our ownership of the lock file:
            - '_LOCK_ACQUIRED': run the extraction, then release the lock.
            - '_LOCK_CACHE_READY': the cache file is there, just read it.
            - '_LOCK_UNAVAILABLE': neither happened in time, extract into a
              worker private file instead.
    """
    lock_path = f"{export_path}.lock"
    token = _get_worker_id()
    give_up_at = time.time() + timeout * random.uniform(1.0, 1.25)
    waiting_logged = False

    while True:
        # Short-circuit, the final file appeared - nothing to extract.
        if os.path.exists(export_path):
            return _LOCK_CACHE_READY, None

        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            pass  # another worker holds the lock, fall through to wait
        except OSError as exc:
            # locking is not possible at all, e.g. on a read only share
            print(f">>> Cannot use environment cache lock: {exc}")
            return _LOCK_UNAVAILABLE, None
        else:
            try:
                # 'fdopen' takes ownership of the descriptor and closes it,
                # also when writing the token fails
                with os.fdopen(fd, "w") as stream:
                    stream.write(token)
            except OSError as exc:
                # e.g. the share ran out of space. Leaving the lock file
                # behind would block every other worker of this job until
                # it ages out.
                print(f">>> Cannot write environment cache lock: {exc}")
                _remove_silently(lock_path)
                return _LOCK_UNAVAILABLE, None
            print(f">>> Acquired extraction lock: {lock_path}")
            return _LOCK_ACQUIRED, token

        if _remove_abandoned_lock(lock_path):
            continue  # retry acquisition immediately

        if time.time() >= give_up_at:
            print(
                ">>> Another worker did not finish extracting the"
                f" environment within {timeout}s, extracting for this worker"
                " instead."
            )
            return _LOCK_UNAVAILABLE, None

        if not waiting_logged:
            print(
                ">>> Another worker is extracting the environment cache"
                f" file, waiting up to {timeout}s for: {export_path}"
            )
            waiting_logged = True

        time.sleep(ENV_CACHE_POLL_INTERVAL)


def _remove_abandoned_lock(lock_path: str) -> bool:
    """Remove a lock file left behind by a worker that never came back.

    The threshold is much larger than the time any extraction should take,
    because the lock file's timestamp comes from the file server while the
    current time comes from the render node.

    Returns:
        bool: Whether an abandoned lock file was removed.
    """
    try:
        lock_age = time.time() - os.path.getmtime(lock_path)
    except OSError:
        return False  # lock disappeared, the caller retries anyway

    if lock_age < ENV_CACHE_LOCK_STALE_TIMEOUT:
        return False

    print(
        f">>> Lock '{lock_path}' looks abandoned ({lock_age:.0f}s old),"
        " removing it."
    )
    try:
        os.remove(lock_path)
    except OSError:
        return False  # another worker removed it first
    return True


def _release_env_cache_lock(export_path: str, token: str) -> None:
    """Release the extraction lock, but only while it is still ours.

    A lock considered abandoned may have been reclaimed by another worker
    while we were extracting. Removing that worker's lock would let a third
    one start extracting in parallel, so the token is verified first.
    """
    lock_path = f"{export_path}.lock"
    try:
        with open(lock_path) as stream:
            current_token = stream.read().strip()
    except OSError:
        return  # already removed by somebody else

    if current_token and current_token != token:
        print(
            f">>> Extraction lock '{lock_path}' was taken over by another"
            " worker, leaving it alone."
        )
        return

    try:
        os.remove(lock_path)
        print(f">>> Released extraction lock: {lock_path}")
    except OSError:
        pass


def _remove_silently(path: str) -> None:
    """Remove a file if it exists, ignoring any failure to do so."""
    try:
        os.remove(path)
    except OSError:
        pass


def _get_worker_id() -> str:
    """Identifier unique for a single extraction attempt on this worker.

    Used both for temporary file names and as the lock ownership token.
    """
    return "{}_{}_{}".format(
        re.sub(r"\W", "", platform.node()),
        os.getpid(),
        uuid.uuid4().hex[:8]
    )
