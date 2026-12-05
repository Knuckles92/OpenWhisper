"""Hugging Face cache detection and download-consent coordination.

Implements the cache-first, consent-driven access flow: cached models always
load locally with no network activity; Hugging Face is contacted only when a
requested model is missing from the local cache AND the persisted
``HuggingFaceAccessPolicy`` (or a one-time grant) permits the download.
"""

import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, Final, Optional, Set, Tuple

# Re-exported: callers have long imported format_size_bytes from here, and it
# is used throughout this module's own messages.
from services.cleanup.format_utils import format_size_bytes
# Re-exported for the Downloads rows; the catalog owns the sizes.
from services.speech.model_catalog import (
    MODEL_DOWNLOAD_SIZE_MB,
    MODEL_REPOSITORIES,
    format_download_mb,
)
from services.settings import (
    HuggingFaceAccessPolicy,
    is_hf_hub_offline_env_set,
    settings_manager,
)

logger = logging.getLogger(__name__)

_cache_scan_lock = threading.RLock()
_cache_scan_condition = threading.Condition(_cache_scan_lock)
_cache_scan_in_progress = False
_cache_scan_epoch = 0
_cached_model_snapshot: Optional[Dict[str, "CachedModelInfo"]] = None
_cached_model_snapshot_at = 0.0


class AccessDecision:
    """Outcome of evaluating a model request against cache and policy."""
    LOAD_CACHED: Final[str] = "load_cached"
    DOWNLOAD_ALLOWED: Final[str] = "download_allowed"
    NEEDS_CONSENT: Final[str] = "needs_consent"
    BLOCKED_BY_ENV: Final[str] = "blocked_by_env"


class ConsentAction:
    """User choices returned by the Hugging Face consent dialog.

    Defined here (not in the Qt dialog) so business logic in ``services`` can
    interpret results without importing UI modules.
    """
    CANCEL: Final[str] = "cancel"
    DOWNLOAD_ONCE: Final[str] = "download_once"
    ALWAYS_ALLOW: Final[str] = "always_allow"
    OPEN_SETTINGS: Final[str] = "open_settings"


def resolve_model_repo(model_name: str) -> str:
    """Resolve a faster-whisper name to its Hugging Face repository ID."""
    from services.speech.whisper_sources import is_custom_model, parse_source
    if is_custom_model(model_name):
        try:
            source = parse_source(model_name)
            return source.local_path or source.repo_id
        except ValueError:
            return model_name
    return MODEL_REPOSITORIES.get(model_name, model_name)


def format_download_size(model_name: str) -> Optional[str]:
    """Return the bundled approximate download size, if known."""
    size_mb = MODEL_DOWNLOAD_SIZE_MB.get(model_name)
    return None if size_mb is None else format_download_mb(size_mb)


#: How a missing network reads once it has crossed the download worker's
#: process boundary as text ("[Errno -3] Temporary failure in name
#: resolution", WinError 11001, httpx's ConnectError, urllib's reason).
_OFFLINE_MARKERS: Final = (
    "name resolution", "getaddrinfo", "name or service not known",
    "nodename nor servname", "network is unreachable", "no route to host",
    "connection refused", "connecterror", "failed to establish a new connection",
    "max retries exceeded", "could not reach the download server", "11001",
)
_DISK_FULL_MARKERS: Final = (
    "no space left on device", "[errno 28]", "not enough space on the disk",
    "[winerror 112]",
)


def describe_model_download_error(model_name: str, exc: BaseException) -> str:
    """Status-line copy for a failed model download, with what to do next.

    The raw error (an errno string from the HTTP client or the filesystem)
    belongs in the log; callers log it. The text ends with "in Downloads." so
    the status line links there to retry.
    """
    import errno
    import socket

    chain = []
    current: Optional[BaseException] = exc
    while current is not None and len(chain) < 8:
        chain.append(current)
        current = current.__cause__ or current.__context__
    text = " ".join(str(error) for error in chain).lower()

    if "canceled" in text or "cancelled" in text:
        return f"Download of '{model_name}' was canceled."
    disk_full = any(
        isinstance(error, OSError)
        and (error.errno == errno.ENOSPC or getattr(error, "winerror", None) == 112)
        for error in chain
    ) or any(marker in text for marker in _DISK_FULL_MARKERS)
    if disk_full:
        size = format_download_size(model_name)  # "~145 MB"
        needed = f" (about {size.lstrip('~')})" if size else ""
        return (
            f"Not enough disk space for '{model_name}'{needed}. "
            "Free up space, then retry in Downloads."
        )
    offline = any(
        isinstance(error, (socket.gaierror, ConnectionError, TimeoutError))
        for error in chain
    ) or any(marker in text for marker in _OFFLINE_MARKERS)
    if offline:
        return (
            f"Couldn't reach the download server for '{model_name}'. "
            "Check the internet connection, then retry in Downloads."
        )
    return (
        f"Couldn't download '{model_name}' (details in openwhisper.log). "
        "Retry in Downloads."
    )


def is_model_cached(model_name: str) -> bool:
    """Check whether a model is fully present in the local cache. No network.

    Uses ``local_files_only=True`` so huggingface_hub only inspects the local
    cache directory. Incomplete or corrupted cache entries (missing required
    files) raise and are treated as missing.

    """
    from services.local_asr.catalog import MODELS
    if model_name in MODELS:
        from services.local_asr.cache import is_cached
        return is_cached(model_name)
    from services.speech.whisper_sources import cached_model_path, is_custom_model, model_revision
    if is_custom_model(model_name) or model_revision(model_name):
        try:
            cached_model_path(model_name)
            return True
        except (OSError, ValueError):
            return False
        except Exception as e:
            logger.debug("Custom Whisper model not cached: %s", e)
            return False
    if os.path.isdir(model_name):
        return True
    try:
        from faster_whisper.utils import download_model
        download_model(model_name, local_files_only=True)
        return True
    except Exception as e:
        logger.debug(f"Model '{model_name}' not in local cache: {e}")
        return False


def _progress_tqdm_class(progress_callback: Callable[[int, int], None]):
    """Build a huggingface_hub-compatible tqdm class that reports progress.

    Must subclass real tqdm: ``snapshot_download`` / ``thread_map`` call
    ``tqdm_class.get_lock()`` and iterate the bar. A duck-typed stub raises
    ``AttributeError`` and an empty ``__iter__`` would skip every file.
    """
    from faster_whisper.utils import disabled_tqdm

    class _CallbackTqdm(disabled_tqdm):
        def __init__(self, iterable=None, *args, **kwargs):
            # huggingface_hub injects these; vanilla tqdm rejects them.
            kwargs.pop("name", None)
            kwargs.pop("lock_name", None)
            super().__init__(iterable, *args, **kwargs)
            if progress_callback is not None:
                progress_callback(int(self.n or 0), int(self.total or 0))

        def update(self, n=1):
            # disabled_tqdm sets disable=True, so tqdm.update is a no-op.
            increment = 0 if n is None else n
            self.n = (self.n or 0) + increment
            if progress_callback is not None:
                progress_callback(int(self.n), int(self.total or 0))

        def close(self):
            super().close()
            if progress_callback is not None:
                progress_callback(int(self.n or 0), int(self.total or 0))

    return _CallbackTqdm


def download_model_files(
    model_name: str,
    progress_callback: Optional[Callable[[int, int], None]] = None,
    *,
    cancel: Optional[threading.Event] = None,
) -> str:
    """Download in an isolated worker so shutdown also interrupts stalled I/O.

    Progress and cancellation belong to this attempt. The cache's incomplete
    files remain resumable; only normal verified completion marks a model
    installed. Callers still own consent and keep this call off the UI thread.
    """
    import sys
    from services.local_asr.process import SpeechProcess

    if cancel is not None and cancel.is_set():
        raise RuntimeError("Model download canceled")
    worker = SpeechProcess(sys.executable, isolated=True)
    try:
        result = worker.request("download_model", model=model_name, timeout=24 * 3600.,
                                cancel=cancel, progress=progress_callback)
        invalidate_cached_models_snapshot()
        return result["path"]
    finally:
        worker.close()


def _download_model_files_in_process(
    model_name: str,
    progress_callback: Optional[Callable[[int, int], None]] = None,
) -> str:
    """Download a model from Hugging Face into the local cache.

    Only call this after the access policy or an explicit user consent has
    permitted the download. Runs synchronously; callers are responsible for
    keeping it off the Qt thread. Uses the same allow-patterns and cache
    behavior as faster-whisper's ``download_model``.

    Failures must leave the model missing, never silently substituted.
    """
    from faster_whisper.utils import _MODELS, disabled_tqdm
    from services.local_asr.catalog import MODELS
    if model_name in MODELS:
        from services.local_asr.cache import download
        result = download(model_name, progress_callback)
        invalidate_cached_models_snapshot()
        return result
    from huggingface_hub import snapshot_download

    from services.speech.whisper_sources import model_revision, parse_source, validate_model_folder
    source = parse_source(model_name)
    if source.local_path:
        return validate_model_folder(source.local_path)
    if "/" in model_name:
        repo_id = source.repo_id
    else:
        repo_id = _MODELS.get(model_name)
        if repo_id is None:
            raise ValueError(f"Invalid model size '{model_name}'")

    allow_patterns = source.patterns
    tqdm_class = (
        _progress_tqdm_class(progress_callback)
        if progress_callback is not None
        else disabled_tqdm
    )
    kwargs = {
        "local_files_only": False,
        "revision": model_revision(model_name),
        "allow_patterns": allow_patterns,
        "tqdm_class": tqdm_class,
    }

    logger.info(f"Downloading model '{model_name}' from Hugging Face...")
    path = snapshot_download(repo_id, **kwargs)
    from services.speech.whisper_sources import is_custom_model
    if is_custom_model(model_name):
        from pathlib import Path
        path = validate_model_folder(Path(path) / source.subfolder)
    invalidate_cached_models_snapshot()
    logger.info(f"Model '{model_name}' downloaded to {path}")
    return path


@dataclass(frozen=True)
class CachedModelInfo:
    """Snapshot of one model repository present in the local HF cache."""
    repo_id: str
    size_bytes: int
    path: str
    revision_hashes: Tuple[str, ...]
    bundled: bool = False
    linked: bool = False


def get_hf_cache_dir() -> str:
    """Return the Hugging Face hub cache directory the app reads models from.

    Honors ``HF_HOME`` / ``HF_HUB_CACHE`` overrides via huggingface_hub's own
    constants, falling back to the documented default location.

    """
    try:
        from huggingface_hub.constants import HF_HUB_CACHE
        return os.path.abspath(HF_HUB_CACHE)
    except Exception:
        return os.path.abspath(
            os.path.join(os.path.expanduser("~"), ".cache", "huggingface", "hub")
        )


def peek_cached_models() -> Optional[Dict[str, CachedModelInfo]]:
    """Return the last completed cache snapshot without touching the disk."""
    with _cache_scan_lock:
        if _cached_model_snapshot is None:
            return None
        return dict(_cached_model_snapshot)


def invalidate_cached_models_snapshot() -> None:
    """Discard the cache inventory after a successful download or delete."""
    global _cache_scan_epoch, _cached_model_snapshot, _cached_model_snapshot_at
    with _cache_scan_lock:
        _cache_scan_epoch += 1
        _cached_model_snapshot = None
        _cached_model_snapshot_at = 0.0


def scan_cached_models(
    *,
    max_age_seconds: float = 0.0,
) -> Dict[str, CachedModelInfo]:
    """Enumerate model repositories in the local HF cache. No network.

    Keys are repository IDs because reverse mapping to short names is ambiguous.
    A positive ``max_age_seconds`` reuses the shared snapshot so the Settings model pages
    and Downloads do not independently traverse every cached repository.
    """
    global _cache_scan_in_progress
    global _cached_model_snapshot, _cached_model_snapshot_at
    max_age = max(0.0, float(max_age_seconds))
    while True:
        with _cache_scan_condition:
            now = time.monotonic()
            if (
                max_age > 0.0
                and _cached_model_snapshot is not None
                and now - _cached_model_snapshot_at <= max_age
            ):
                return dict(_cached_model_snapshot)
            if _cache_scan_in_progress:
                _cache_scan_condition.wait()
                if _cached_model_snapshot is not None:
                    return dict(_cached_model_snapshot)
                continue
            _cache_scan_in_progress = True
            scan_epoch = _cache_scan_epoch

        try:
            from huggingface_hub import scan_cache_dir
            cache_info = scan_cache_dir()
            cached: Dict[str, CachedModelInfo] = {}
            for repo in cache_info.repos:
                if getattr(repo, "repo_type", "model") != "model":
                    continue
                cached[repo.repo_id] = CachedModelInfo(
                    repo_id=repo.repo_id,
                    size_bytes=repo.size_on_disk,
                    path=str(repo.repo_path),
                    revision_hashes=tuple(
                        rev.commit_hash for rev in repo.revisions
                    ),
                )
        except Exception as e:
            logger.debug(f"HF cache scan unavailable: {e}")
            cached = {}
        with _cache_scan_condition:
            _cache_scan_in_progress = False
            if scan_epoch == _cache_scan_epoch:
                from services.local_asr.cache import inventory
                from services.local_asr.catalog import BUILTIN_MODELS, artifacts
                for key in BUILTIN_MODELS:
                    cached.pop(artifacts(key)["repo"], None)
                cached.update(inventory())
                _cached_model_snapshot = dict(cached)
                _cached_model_snapshot_at = time.monotonic()
                _cache_scan_condition.notify_all()
                return dict(cached)
            # A successful model mutation invalidated this scan while it was
            # walking the cache. Wake waiters and take a fresh snapshot.
            _cache_scan_condition.notify_all()


def delete_model_from_cache(model_name: str) -> None:
    """Remove all cached revisions of a model from the local HF cache.

    Uses huggingface_hub's delete strategy so snapshots, refs, and orphaned
    blobs are all cleaned up (never a manual directory removal).

    """
    from services.local_asr.catalog import MODELS
    from services.speech.whisper_sources import is_custom_model, parse_source
    if is_custom_model(model_name):
        source = parse_source(model_name)
        if source.local_path or source.subfolder:
            raise ValueError("Remove this custom model from the model list; its source files are retained.")
    if model_name in MODELS:
        from services.local_asr.cache import delete
        delete(model_name)
        invalidate_cached_models_snapshot()
        return
    from huggingface_hub import scan_cache_dir

    repo_id = resolve_model_repo(model_name)
    info = scan_cached_models().get(repo_id)
    if info is None:
        raise ValueError(f"Model '{model_name}' ({repo_id}) is not in the local cache")

    strategy = scan_cache_dir().delete_revisions(*info.revision_hashes)
    logger.info(
        f"Deleting '{repo_id}' from HF cache "
        f"({format_size_bytes(strategy.expected_freed_size)} to free)"
    )
    strategy.execute()
    invalidate_cached_models_snapshot()
    logger.info(f"Deleted '{repo_id}' from HF cache")


def custom_model_cache_info(model_name: str) -> Optional[CachedModelInfo]:
    """Inspect this source's files, rather than treating a sibling folder as cached."""
    from pathlib import Path
    from services.speech.whisper_sources import cached_model_path
    try:
        path = Path(cached_model_path(model_name))
        size = sum(file.stat().st_size for file in path.iterdir() if file.is_file())
        return CachedModelInfo(model_name, size, str(path), ())
    except Exception:
        return None


class HuggingFaceAccessCoordinator:
    """Coordinates cache detection, policy evaluation, one-time grants, and
    download deduplication for Hugging Face model access.

    Thread-safe: model loads and consent requests can originate from worker
    threads while dialogs run on the Qt main thread.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._one_time_grants: Set[str] = set()
        self._active_requests: Set[str] = set()

    def get_policy(self) -> str:
        """Return the persisted access policy (with legacy migration)."""
        return settings_manager.load_hf_access_policy()

    def set_policy(self, policy: str) -> None:
        """Persist a new access policy (takes effect immediately)."""
        settings_manager.save_hf_access_policy(policy)

    def grant_once(self, model_name: str) -> None:
        """Authorize a single download of ``model_name`` without changing the
        persisted policy. Consumed by the next ``evaluate_access`` call."""
        with self._lock:
            self._one_time_grants.add(model_name)
        logger.info(f"One-time download grant issued for '{model_name}'")

    def evaluate_access(self, model_name: str, consume_grant: bool = True) -> str:
        """Evaluate a model request against cache, environment, and policy.

        Order matters: a cached model always loads locally; the external
        ``HF_HUB_OFFLINE`` env override blocks downloads even against a
        one-time grant; then grants and the persisted policy decide.

        Advisory checks can pass ``consume_grant=False``.
        """
        if is_model_cached(model_name):
            return AccessDecision.LOAD_CACHED

        if is_hf_hub_offline_env_set():
            return AccessDecision.BLOCKED_BY_ENV

        with self._lock:
            if model_name in self._one_time_grants:
                if consume_grant:
                    self._one_time_grants.discard(model_name)
                return AccessDecision.DOWNLOAD_ALLOWED

        if self.get_policy() == HuggingFaceAccessPolicy.ALWAYS:
            return AccessDecision.DOWNLOAD_ALLOWED

        return AccessDecision.NEEDS_CONSENT

    def begin_request(self, model_name: str) -> bool:
        """Try to claim the consent/download slot for a model.

        Deduplicates concurrent requests: while a claim is held, further
        requests for the same model are rejected so only one consent dialog
        and one download can exist per model.

        """
        with self._lock:
            if model_name in self._active_requests:
                logger.debug(f"Request for '{model_name}' already in flight")
                return False
            self._active_requests.add(model_name)
            return True

    def end_request(self, model_name: str) -> None:
        """Release the consent/download slot claimed by ``begin_request``."""
        with self._lock:
            self._active_requests.discard(model_name)

    @property
    def requests_in_flight(self) -> int:
        """Number of currently claimed consent/download slots."""
        with self._lock:
            return len(self._active_requests)

    def claim_batch(self, model_names: list) -> list:
        """Claim request slots for every model a batch download may fetch.

        Skips models already fully cached (stale catalog rows), duplicates,
        and models with an in-flight request. The caller owns one claimed
        slot per returned name and must release each via ``end_request``.
        One-time grants are deliberately NOT issued here: the download
        worker grants each model immediately before fetching it so a queue
        stopped early leaves no unconsumed consents behind.
        """
        claimed = []
        for model_name in model_names:
            if model_name in claimed or is_model_cached(model_name):
                continue
            if not self.begin_request(model_name):
                continue
            claimed.append(model_name)
        return claimed

hf_access_coordinator = HuggingFaceAccessCoordinator()
