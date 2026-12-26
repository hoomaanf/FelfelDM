# core/data_store.py

import os
import json
import secrets
import shutil
import threading
import uuid
import time
from copy import deepcopy
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Any

try:
    from platformdirs import user_config_dir

    PLATFORMDIRS_AVAILABLE = True
except ImportError:
    PLATFORMDIRS_AVAILABLE = False
    print("⚠️ platformdirs not installed, falling back to manual path detection")

    def user_config_dir(appname: str) -> str:
        """Fallback manual implementation when platformdirs is not available"""

        xdg_config = os.environ.get("XDG_CONFIG_HOME")
        if xdg_config:
            return os.path.join(xdg_config, appname)

        home = os.path.expanduser("~")
        config_path = os.path.join(home, ".config", appname)
        if os.name != "nt":
            return config_path


try:
    import keyring

    KEYRING_AVAILABLE = True
except ImportError:
    KEYRING_AVAILABLE = False

from core.proxy_manager import ProxyConfig
from core.rule_engine import Rule, RuleEngine

KEYRING_SERVICE = "felfelDM"
KEYRING_KEY = "aria2_secret"

YT_FLUSH_INTERVAL = 1.5
MAX_CORRUPTED_BACKUPS = 5

DATA_VERSION = 2

_PERSISTED_DOWNLOAD_FIELDS = (
    "id",
    "aria2_gid",
    "url",
    "name",
    "status",
    "totalLength",
    "completedLength",
    "files",
    "category",
    "download_type",
    "error_count",
    "errorMessage",
    "error_history",
    "size_fetch_attempts",
    "real_path",
    "yt_options",
    "save_path",
    "speed_limit",
    "proxy_url",
    "is_torrent",
    "torrent_path",
    "info_hash",
)


def _atomic_write_json(path: Path, payload: Any, indent: Optional[int] = 2) -> None:
    """
    Write JSON to `path` atomically and durably: write to a temp file in
    the same directory, fsync it, rename over the destination, then
    best-effort fsync the containing directory so the rename survives a
    crash too.
    """
    tmp = path.with_suffix(path.suffix + f".tmp-{os.getpid()}-{threading.get_ident()}")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=indent, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    try:
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except (OSError, AttributeError):
        pass


def _safe_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Queue:
    def __init__(
        self,
        name,
        max_concurrent=3,
        save_path="",
        schedule_enabled=False,
        schedule_start=None,
        schedule_end=None,
        days=None,
        paused=True,
        proxy_config=None,
        speed_limit=0,
        manually_paused=False,
    ):
        self.name = name
        self.max_concurrent = max_concurrent
        self.save_path = save_path or os.path.expanduser("~/Downloads")
        self.schedule_enabled = schedule_enabled
        self.schedule_start = schedule_start or dtime(0, 0)
        self.schedule_end = schedule_end or dtime(23, 59)
        self.days = days or [0, 1, 2, 3, 4, 5, 6]
        self.downloads: List[str] = []
        self.downloads_info: Dict[str, Dict] = {}
        self.paused = paused
        self.proxy_config = proxy_config
        self.speed_limit = speed_limit
        self.error_count = 0
        self.manually_paused = manually_paused

    def to_dict(self) -> Dict:
        proxy_dict = None
        if self.proxy_config:
            if isinstance(self.proxy_config, ProxyConfig):
                proxy_dict = self.proxy_config.to_dict()
            else:
                proxy_dict = self.proxy_config

        downloads_info = {}
        for download_id in self.downloads:
            info = self.downloads_info.get(download_id)
            if info is None:
                continue
            downloads_info[download_id] = {
                field: info[field]
                for field in _PERSISTED_DOWNLOAD_FIELDS
                if field in info
            }
            downloads_info[download_id].setdefault(
                "status", info.get("status", "waiting")
            )
            downloads_info[download_id].setdefault("id", download_id)

        return {
            "name": self.name,
            "max_concurrent": self.max_concurrent,
            "save_path": self.save_path,
            "schedule_enabled": self.schedule_enabled,
            "schedule_start": self.schedule_start.strftime("%H:%M"),
            "schedule_end": self.schedule_end.strftime("%H:%M"),
            "days": self.days,
            "downloads": self.downloads,
            "downloads_info": downloads_info,
            "paused": self.paused,
            "manually_paused": self.manually_paused,
            "proxy_config": proxy_dict,
            "speed_limit": self.speed_limit,
            "error_count": self.error_count,
        }

    @classmethod
    def from_dict(cls, d: Dict) -> "Queue":
        name = d.get("name", "Default")
        q = cls(name)
        q.max_concurrent = max(1, _safe_int(d.get("max_concurrent"), 3))
        q.save_path = d.get("save_path") or os.path.expanduser("~/Downloads")
        q.schedule_enabled = bool(d.get("schedule_enabled", False))
        q.paused = bool(d.get("paused", True))
        
        q.manually_paused = bool(d.get("manually_paused", False))

        st = str(d.get("schedule_start", "00:00")).split(":")
        en = str(d.get("schedule_end", "23:59")).split(":")
        try:
            q.schedule_start = dtime(int(st[0]), int(st[1]))
            q.schedule_end = dtime(int(en[0]), int(en[1]))
        except (ValueError, IndexError):
            q.schedule_start = dtime(0, 0)
            q.schedule_end = dtime(23, 59)

        days = d.get("days", [0, 1, 2, 3, 4, 5, 6])
        q.days = [x for x in days if isinstance(x, int) and 0 <= x <= 6] or [
            0,
            1,
            2,
            3,
            4,
            5,
            6,
        ]
        q.downloads = list(d.get("downloads", []))
        q.downloads_info = dict(d.get("downloads_info", {}))
        q.speed_limit = max(0, _safe_int(d.get("speed_limit"), 0))
        q.error_count = max(0, _safe_int(d.get("error_count"), 0))

        proxy_config = d.get("proxy_config")
        if proxy_config:
            try:
                q.proxy_config = ProxyConfig.from_dict(proxy_config)
            except Exception as e:
                print(f"⚠️ Error loading proxy config for queue {name}: {e}")
                q.proxy_config = None
        else:
            q.proxy_config = None
        return q

    def is_scheduled_now(self) -> bool:
        # Same shared definition the scheduler thread uses, so the sidebar
        # and the actual scheduling can never disagree.
        from core.schedule_manager import is_within_window

        return is_within_window(
            self.schedule_start,
            self.schedule_end,
            self.days,
            datetime.now(),
            enabled=self.schedule_enabled,
        )

    def get_next_schedule_time(self) -> Optional[datetime]:
        if not self.schedule_enabled:
            return None
        if self.is_scheduled_now():
            return None

        now = datetime.now()
        weekday = now.weekday()
        t = now.time().replace(second=0, microsecond=0)

        if weekday in self.days and t < self.schedule_start:
            return datetime.combine(now.date(), self.schedule_start)

        for i in range(0, 8):
            candidate_day = (weekday + i) % 7
            if candidate_day in self.days:
                candidate_date = now.date() + timedelta(days=i)
                candidate_dt = datetime.combine(candidate_date, self.schedule_start)
                if candidate_dt > now:
                    return candidate_dt
        return None


def _normalize_legacy_video_record(d) -> bool:
    """Rewrite the pre-rename "youtube" markers of one stored download.

    Returns True if the record was changed.
    """
    if not isinstance(d, dict):
        return False
    changed = False
    if d.get("download_type") == "youtube":
        d["download_type"] = "video"
        changed = True
    if d.get("category") == "🎬 YouTube":
        d["category"] = "🎬 Video"
        changed = True
    return changed


class DataStore:
    def __init__(self):

        self.config_dir = Path(user_config_dir("felfelDM"))

        self.config_dir.mkdir(parents=True, exist_ok=True)

        self.data_file = self.config_dir / "data.json"
        self.backup_dir = self.config_dir / "backups"
        self.backup_dir.mkdir(exist_ok=True)
        self.video_downloads_file = self.config_dir / "video_downloads.json"
        # Name used before the YouTube -> Video rename; still read once.
        self._legacy_video_downloads_file = self.config_dir / "youtube_downloads.json"

        # RLock: _mark_main_dirty() is called from inside `with self._lock:`
        # blocks (see load()), so a plain Lock would deadlock the same thread.
        self._lock = threading.RLock()
        self._yt_lock = threading.RLock()

        self.queues: List[Queue] = []
        self.settings = self._get_default_settings()
        self.download_proxies: Dict[str, Any] = {}
        self.video_downloads: Dict[str, dict] = {}
        self.rule_engine = RuleEngine()

        self._main_dirty = False
        self._yt_dirty = threading.Event()
        self._yt_stop = threading.Event()

        # Debounced-save infra for high-frequency updates (e.g. progress ticks).
        # Event-driven callers keep calling save() directly for an immediate,
        # synchronous write; mark_dirty() lets a caller defer that write to
        # this background loop instead, coalescing rapid updates.
        self._main_stop = threading.Event()
        self._main_flush_interval = 3.0  # seconds

        self.load()

        self._yt_thread = threading.Thread(
            target=self._yt_flush_loop, name="felfelDM-yt-writer", daemon=True
        )
        self._yt_thread.start()

        self._main_thread = threading.Thread(
            target=self._main_flush_loop, name="felfelDM-main-writer", daemon=True
        )
        self._main_thread.start()

    def _get_default_settings(self) -> Dict:
        return {
            "aria2_host": "http://localhost",
            "aria2_port": 6800,
            "aria2_secret": "",
            "connections": 8,
            # Comma-separated NIC names for aria2's --multiple-interface.
            # Empty means "use the system default route".
            "multiple_interface": "",
            "max_tries": 5,
            "max_retry_attempts": 5,
            "max_concurrent": 5,
            "shutdown_after_finish": False,
            "speed_limit": 0,
            "auto_clear_completed": False,
            "theme": "auto",
            "run_as_service": False,
            "start_minimized": False,
            "run_on_startup": False,
            "retry_delay": 5.0,
            "retry_reset_after": 60,
            "proxy_settings": {"global": None, "queues": {}},
            "sound_enabled": True,
            "sound_path": "",
            "disable_ssl_verify": False,
        }

    @staticmethod
    def _migrate_gid_to_download_id(data: dict) -> dict:
        """
        v1 → v2 migration.

        v1: downloads = [gid1, gid2]
            downloads_info = {gid1: {...}, gid2: {...}}

        v2: downloads = [download_id1, download_id2]
            downloads_info = {download_id1: {id: ..., aria2_gid: gid1, ...}}
        """
        migrated_count = 0

        for q_data in data.get("queues", []):
            if not isinstance(q_data, dict):
                continue

            old_downloads = q_data.get("downloads", [])
            old_info = q_data.get("downloads_info", {})

            new_downloads = []
            new_info = {}

            for old_gid in old_downloads:
                info = old_info.get(old_gid, {})

                download_id = info.get("id")
                if not download_id:
                    download_id = uuid.uuid4().hex[:16]
                    migrated_count += 1

                info["id"] = download_id
                info["aria2_gid"] = old_gid

                info.setdefault("status", "paused")
                info.setdefault("error_count", 0)
                info.setdefault("errorMessage", "")

                new_downloads.append(download_id)
                new_info[download_id] = info

            q_data["downloads"] = new_downloads
            q_data["downloads_info"] = new_info

        print(f"✅ [Migration] v1 → v2: {migrated_count} downloads migrated")
        return data

    def _mark_main_dirty(self) -> None:
        with self._lock:
            self._main_dirty = True
            
    def mark_dirty(self) -> None:
        """
        Record that in-memory state changed without writing to disk yet.

        Use this for high-frequency, non-critical updates (progress/speed
        ticks). The background flush loop persists the change within
        ``_main_flush_interval`` seconds, coalescing many rapid updates
        into a single atomic write instead of one write per tick.

        Critical actions (add/remove/pause/resume/complete/fail/retry,
        queue create/edit/delete, shutdown) should keep calling save()
        directly for an immediate, synchronous write.
        """
        self._mark_main_dirty()

    def _mark_yt_dirty(self) -> None:
        self._yt_dirty.set()

    def load(self) -> None:
        # False when there was nothing trustworthy to load (fresh install,
        # corrupt file, unreadable). Callers that reconcile against external
        # state — notably the aria2 orphan cleanup in worker.py — must not
        # treat "we know nothing" as "nothing exists".
        self.loaded_from_disk = False
        if not self.data_file.exists():
            print("📁 No config file found, using defaults")
            self.queues = [Queue("Default", paused=True)]
            self._mark_main_dirty()
            self.save()
        else:
            try:
                with open(self.data_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.loaded_from_disk = True

                current_version = data.get("version", 1)
                needs_save_after_migration = False

                if current_version < DATA_VERSION:
                    print(
                        f"🔄 [Migration] Upgrading data.json "
                        f"from v{current_version} to v{DATA_VERSION}"
                    )
                    data = self._migrate_gid_to_download_id(data)
                    data["version"] = DATA_VERSION
                    needs_save_after_migration = True

                queues = []
                for q_data in data.get("queues", []):
                    if not isinstance(q_data, dict):
                        continue
                    # Downloads saved before the YouTube -> Video rename.
                    info_map = q_data.get("downloads_info")
                    if isinstance(info_map, dict):
                        for rec in info_map.values():
                            if _normalize_legacy_video_record(rec):
                                needs_save_after_migration = True
                    try:
                        queues.append(Queue.from_dict(q_data))
                    except Exception as e:
                        print(f"⚠️ Error loading queue, skipping it: {e}")

                settings = self._get_default_settings()
                settings.update(data.get("settings", {}))

                with self._lock:
                    self.queues = queues
                    self.settings = settings
                    self.download_proxies = data.get("download_proxies", {})
                    self._main_dirty = needs_save_after_migration
                self.rule_engine.load(data.get("rules", []))

                if needs_save_after_migration:
                    print("💾 [Migration] Saving migrated data.json...")
                    self.save()

            except json.JSONDecodeError as e:
                print(f"⚠️ Config file corrupted: {e}")
                self._backup_corrupted_file()
                with self._lock:
                    self.queues = [Queue("Default", paused=True)]
                    self.settings = self._get_default_settings()
                    self.download_proxies = {}
                    self._mark_main_dirty()
                self.save()

            except Exception as e:
                print(f"⚠️ Error loading data: {e}")
                self._backup_corrupted_file()
                with self._lock:
                    if not self.queues:
                        self.queues = [Queue("Default", paused=True)]
                    self.download_proxies = {}

        self._load_secret()

        with self._lock:
            if not self.queues:
                self.queues = [Queue("Default", paused=True)]
                self._mark_main_dirty()

        self._load_video_downloads()

    def _load_secret(self) -> None:
        # Fast path first: the 0600 secret.txt. It holds the same secret that
        # aria2.conf (also 0600) already embeds, so reading it is not a
        # security downgrade — and it skips `keyring`, whose backend probe
        # (KWallet/SecretService/...) costs ~0.2-0.7s at startup.
        secret_file = self.config_dir / "secret.txt"
        if secret_file.exists():
            try:
                with open(secret_file, "r", encoding="utf-8") as f:
                    secret = f.read().strip()
                if secret:
                    with self._lock:
                        self.settings["aria2_secret"] = secret
                    self._persisted_secret = secret
                    return
            except Exception as e:
                print(f"⚠️ Could not read fallback secret file: {e}")

        # Slow path: keyring (first run after install/upgrade, or no file yet).
        if KEYRING_AVAILABLE:
            try:
                secret = keyring.get_password(KEYRING_SERVICE, KEYRING_KEY)
                if secret:
                    with self._lock:
                        self.settings["aria2_secret"] = secret
                    # Mirror to the 0600 file so later starts take the fast path.
                    self._write_secret_file(secret)
                    self._persisted_secret = secret
                    return
            except Exception as e:
                print(f"⚠️ Could not load secret from keyring: {e}")

        # No secret found anywhere (fresh install, or keyring/file both
        # empty): aria2's RPC interface must never run without one, so
        # generate a fresh, unguessable secret now and persist it.
        secret = secrets.token_urlsafe(32)
        with self._lock:
            self.settings["aria2_secret"] = secret
        if self._save_secret(secret):
            print("🔐 Generated new aria2 RPC secret")
        else:
            print("⚠️ Generated aria2 RPC secret but could not persist it")

    def _write_secret_file(self, secret: str) -> bool:
        try:
            secret_file = self.config_dir / "secret.txt"
            # Skip the write when the file already holds the same secret
            # (called on every persist, which would otherwise rewrite it).
            if secret_file.exists():
                try:
                    with open(secret_file, "r", encoding="utf-8") as f:
                        if f.read().strip() == secret:
                            return True
                except Exception:
                    pass
            with open(secret_file, "w", encoding="utf-8") as f:
                f.write(secret)
            os.chmod(secret_file, 0o600)
            return True
        except Exception as e:
            print(f"⚠️ Could not persist secret to fallback file: {e}")
            return False

    def _save_secret(self, secret: str) -> bool:
        if not secret:
            return False

        # _persist() calls this on every save. Skip when nothing changed,
        # otherwise every save would re-touch keyring (which triggers the
        # slow backend probe) and rewrite the file.
        if secret == getattr(self, "_persisted_secret", None):
            return True

        ok = False
        if KEYRING_AVAILABLE:
            try:
                keyring.set_password(KEYRING_SERVICE, KEYRING_KEY, secret)
                ok = True
            except Exception as e:
                print(f"⚠️ Could not save secret to keyring: {e}")

        # Always mirror to the 0600 file too, so the next start is fast.
        if self._write_secret_file(secret):
            ok = True
        if ok:
            self._persisted_secret = secret
        return ok

    def _backup_corrupted_file(self) -> None:
        if not self.data_file.exists():
            return
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_file = self.backup_dir / f"felfeldm_corrupted_{timestamp}.json"
        try:
            shutil.copy2(self.data_file, backup_file)
            print(f"📁 Corrupted file backed up to: {backup_file}")
            self._prune_old_backups()
        except Exception as e:
            print(f"⚠️ Could not backup corrupted file: {e}")

    def _prune_old_backups(self) -> None:
        try:
            backups = sorted(self.backup_dir.glob("felfeldm_corrupted_*.json"))
            excess = len(backups) - MAX_CORRUPTED_BACKUPS
            for old in backups[: max(0, excess)]:
                old.unlink(missing_ok=True)
        except Exception as e:
            print(f"⚠️ Could not prune old corrupted backups: {e}")

    def _persist(self, *, require_dirty: bool) -> None:
        """Persist the current state atomically.

        Thread-safety:
        - We never run to_dict() on a live downloads_info dict inside
          the lock. We take a snapshot of queues under the lock, then
          serialize outside the lock.
        - aria2_secret is temporarily removed from settings before
          serialization and restored in a finally block.
        - On write failure we re-mark dirty so the next flush retries.
        """
        # ── 1. Take a consistent snapshot under the lock ──
        with self._lock:
            if require_dirty and not self._main_dirty:
                return

            queues_snapshot = list(self.queues)
            secret = self.settings.pop("aria2_secret", "")
            settings_snapshot = deepcopy(self.settings)
            proxies_snapshot = deepcopy(self.download_proxies)
            rules_snapshot = self.rule_engine.to_dict_list()

            # Mark clean NOW, so any change during serialization will
            # re-set the flag and be picked up by the next flush.
            self._main_dirty = False

        try:
            # ── 2. Serialize outside the lock ──
            payload = {
                "version": DATA_VERSION,
                "queues": [q.to_dict() for q in queues_snapshot],
                "settings": settings_snapshot,
                "download_proxies": proxies_snapshot,
                "rules": rules_snapshot,
            }
        finally:
            # Always restore the secret, even if serialization raised.
            with self._lock:
                self.settings["aria2_secret"] = secret

        if secret:
            self._save_secret(secret)

        # ── 3. Write to disk ──
        try:
            _atomic_write_json(self.data_file, payload)
        except Exception as e:
            with self._lock:
                self._main_dirty = True
            print(
                f"⚠️ Error saving data (previous config on disk is "
                f"unchanged): {e}"
            )

    def remove_torrent_copy(self, info: Optional[Dict]) -> None:
        """Delete the app's private copy of a .torrent file, if any.

        Only files inside ``<config_dir>/torrents`` are ever touched so a
        crafted/stale ``torrent_path`` can never delete a user file.
        """
        if not isinstance(info, dict):
            return
        path = info.get("torrent_path")
        if not path:
            return
        try:
            torrents_dir = os.path.abspath(os.path.join(str(self.config_dir), "torrents"))
            resolved = os.path.abspath(path)
            if os.path.dirname(resolved) != torrents_dir:
                return
            if os.path.isfile(resolved):
                os.remove(resolved)
        except OSError as e:
            print(f"⚠️ [Torrent] Could not remove stored torrent copy: {e}")

    def save(self) -> None:
        """
        Persist current state immediately (synchronous, atomic write).

        Calling save() is an explicit "something changed, write it now"
        signal — use it for event-driven/critical actions (add, remove,
        pause, resume, complete, fail, retry, queue create/edit/delete,
        shutdown, app exit). For high-frequency progress-only updates
        (e.g. a stats-poll tick), call mark_dirty() instead so the
        background flush loop can coalesce rapid updates into a single
        write every ``_main_flush_interval`` seconds.
        """
        self._persist(require_dirty=False)

    def force_save(self) -> None:
        self.save()

    def _flush_if_dirty(self) -> None:
        """Background-loop write: only persists if mark_dirty() was called since the last flush."""
        self._persist(require_dirty=True)

    def _main_flush_loop(self) -> None:
        """Background writer loop.

        Catches all exceptions so a single bad serialization cannot
        kill the thread and silently stop all persistence.
        """
        while True:
            try:
                stop_requested = self._main_stop.wait(self._main_flush_interval)
                self._flush_if_dirty()
                if stop_requested:
                    break
            except Exception as e:
                print(f"⚠️ [DataStore] Flush loop error (continuing): {e}")
                import traceback
                traceback.print_exc()
                time.sleep(1.0)

    def _load_video_downloads(self) -> None:
        source = self.video_downloads_file
        migrating = False
        if not source.exists() and self._legacy_video_downloads_file.exists():
            # First start after the rename: read the old file. The old file
            # is left in place; the next flush writes video_downloads.json.
            source = self._legacy_video_downloads_file
            migrating = True
        if not source.exists():
            print("📁 No Video downloads file found")
            self.video_downloads = {}
            return
        try:
            with open(source, "r", encoding="utf-8") as f:
                data = json.load(f)
            downloads = data.get("downloads", {})
            for rec in downloads.values():
                _normalize_legacy_video_record(rec)
            with self._yt_lock:
                self.video_downloads = downloads
            if migrating:
                print("🔄 [Migration] Imported youtube_downloads.json")
                self._mark_yt_dirty()
            print(f"📁 Loaded {len(self.video_downloads)} Video downloads")
        except Exception as e:
            print(f"⚠️ Error loading Video downloads: {e}")
            self.video_downloads = {}

    def _flush_video_downloads(self) -> None:
        """Write video_downloads.json if dirty.

        Clears the dirty flag BEFORE the snapshot and write, so any
        update that lands during the write re-sets the flag and is
        picked up by the next flush.
        """
        self._yt_dirty.clear()

        with self._yt_lock:
            snapshot = deepcopy(self.video_downloads)

        try:
            _atomic_write_json(
                self.video_downloads_file,
                {"downloads": snapshot},
                indent=None,
            )
        except Exception as e:
            self._yt_dirty.set()
            print(f"⚠️ Error saving Video downloads: {e}")

    def _yt_flush_loop(self) -> None:
        while True:
            stop_requested = self._yt_stop.wait(YT_FLUSH_INTERVAL)
            self._flush_video_downloads()
            if stop_requested:
                break

    def flush(self) -> None:
        """Force a synchronous flush of both stores."""
        self._persist(require_dirty=False)
        self._flush_video_downloads()

    def shutdown(self, timeout: float = 5.0) -> None:
        self._main_stop.set()
        self._yt_stop.set()
        self._main_thread.join(timeout=timeout)
        self._yt_thread.join(timeout=timeout)
        self.force_save()
        self._flush_video_downloads()

    def add_video_download(self, download_data: dict) -> str:
        download_id = download_data.get("id") or str(uuid.uuid4())
        record = deepcopy(download_data)
        record["id"] = download_id
        with self._yt_lock:
            self.video_downloads[download_id] = record
        self._mark_yt_dirty()
        self._flush_video_downloads()
        return download_id

    def _start_video_download(self, download_id: str):
        print(f"🎬🎬🎬 _start_video_download CALLED for: {download_id}")
        with self.video_lock:
            if download_id not in self.video_downloads:
                return
            item = self.video_downloads[download_id]
            total_size = item.get("total_size", 0)
            if total_size == 0:
                pass
            else:
                if item.get("status") in ["downloading", "completed"]:
                    return
                url = item["url"]
                save_path = item["save_path"]
                format_type = item.get("yt_options", {}).get("format", "mp4")
                cookie_file = item.get("yt_options", {}).get("cookies_path")
                proxy_url = item.get("proxy")

    def get_video_download(self, download_id: str) -> Optional[dict]:
        with self._yt_lock:
            d = self.video_downloads.get(download_id)
            return deepcopy(d) if d is not None else None

    def get_all_video_downloads(self) -> List[dict]:
        with self._yt_lock:
            return [deepcopy(d) for d in self.video_downloads.values()]

    def get_video_downloads_by_status(self, status: str) -> List[dict]:
        with self._yt_lock:
            return [
                deepcopy(d)
                for d in self.video_downloads.values()
                if d.get("status") == status
            ]

    def get_video_downloads_by_queue(self, queue_id: str) -> List[dict]:
        with self._yt_lock:
            return [
                deepcopy(d)
                for d in self.video_downloads.values()
                if d.get("queue_id") == queue_id
            ]

    def update_video_download(
        self, download_id: str, updates: dict, flush: bool = True
    ) -> bool:
        with self._yt_lock:
            if download_id not in self.video_downloads:
                return False
            self.video_downloads[download_id].update(deepcopy(updates))
        if flush:
            self._mark_yt_dirty()
            self._flush_video_downloads()
        else:
            self._mark_yt_dirty()
        return True

    def update_video_status(self, download_id: str, status: str) -> bool:
        return self.update_video_download(download_id, {"status": status}, flush=True)

    def update_video_progress(self, download_id: str, progress: int) -> bool:
        return self.update_video_download(
            download_id, {"progress": progress}, flush=False
        )

    def delete_video_download(self, download_id: str) -> bool:
        with self._yt_lock:
            if download_id not in self.video_downloads:
                return False
            del self.video_downloads[download_id]
        self._mark_yt_dirty()
        self._flush_video_downloads()
        return True

    def clear_completed_video_downloads(self) -> int:
        with self._yt_lock:
            completed_ids = [
                d_id
                for d_id, d in self.video_downloads.items()
                if d.get("status") in ("completed", "cancelled")
            ]
            for d_id in completed_ids:
                del self.video_downloads[d_id]
        if completed_ids:
            self._mark_yt_dirty()
            self._flush_video_downloads()
        return len(completed_ids)

    def get_video_downloads_count(self) -> int:
        with self._yt_lock:
            return len(self.video_downloads)

    def get_video_downloads_count_by_status(self, status: str) -> int:
        with self._yt_lock:
            return sum(
                1 for d in self.video_downloads.values() if d.get("status") == status
            )

    def get_video_downloads_info_for_display(self) -> List[dict]:
        with self._yt_lock:
            items = list(self.video_downloads.items())

        display_list = []
        for d_id, d in items:
            yt_options = d.get("yt_options", {})
            display_list.append(
                {
                    "id": d_id,
                    "url": d.get("url", ""),
                    "title": yt_options.get("title", d.get("url", "")),
                    "status": d.get("status", "pending"),
                    "progress": d.get("progress", 0),
                    "speed": d.get("speed", ""),
                    "eta": d.get("eta", ""),
                    "save_path": d.get("save_path", ""),
                    "queue_id": d.get("queue_id", ""),
                    "created_at": d.get("created_at", ""),
                    "completed_at": d.get("completed_at"),
                    "error_message": d.get("error_message", ""),
                    "quality": yt_options.get("quality", "best"),
                    "format": yt_options.get("format", "video"),
                    "download_type": "video",
                }
            )
        return display_list
