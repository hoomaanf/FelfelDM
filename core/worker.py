# core/worker.py

from pathlib import Path

from PyQt6.QtCore import QThread, pyqtSignal, pyqtSlot, Qt
from typing import Dict, Optional, List, Set
from concurrent.futures import ThreadPoolExecutor
import threading
import uuid
from datetime import datetime
import os
import re
import glob
import time

from core.video_worker import VideoWorker
from core.data_store import DataStore


def _redact_proxy_url(url: str) -> str:
    """Strip credentials from a proxy URL before it reaches the log.

    A proxy URL can embed user:password@, and the log is both written to
    disk and displayed in the log viewer.
    """
    if not url or "@" not in url:
        return url
    try:
        scheme, rest = url.split("://", 1) if "://" in url else ("", url)
        _creds, host = rest.rsplit("@", 1)
        prefix = f"{scheme}://" if scheme else ""
        return f"{prefix}***:***@{host}"
    except Exception:
        return "***"


class BackendWorker(QThread):

    stats_updated = pyqtSignal(dict)
    aria2_error = pyqtSignal(str)
    size_fetched = pyqtSignal(str, object, str)
    # Emitted when a size fetch finished without a usable size, so the UI can
    # show "Unknown" instead of "Getting size..." forever.
    size_failed = pyqtSignal(str)
    remove_multi_requested = pyqtSignal(list)

    resume_requested = pyqtSignal(str)
    pause_requested = pyqtSignal(str)
    pause_multi_requested = pyqtSignal(list)
    resume_multi_requested = pyqtSignal(list)
    remove_requested = pyqtSignal(str)
    add_url_requested = pyqtSignal(str, dict)
    re_add_requested = pyqtSignal(str)
    set_speed_limit_requested = pyqtSignal(str, int)
    set_speed_limit_multi_requested = pyqtSignal(list, int)
    save_session_requested = pyqtSignal()
    shutdown_requested = pyqtSignal()

    operation_result = pyqtSignal(str, object)

    # Fallback cap for Video downloads that do not belong to a real queue
    # (Direct Downloads). Queue downloads use their queue's Max Concurrent.
    MAX_PARALLEL_VIDEO_DOWNLOADS = 3
    MAX_PARALLEL_SIZE_FETCHES = 3

    video_progress = pyqtSignal(str, int)
    video_progress_details = pyqtSignal(str, object, object, int)
    video_status = pyqtSignal(str, str)
    video_speed = pyqtSignal(str, str, str)
    video_finished = pyqtSignal(str, bool, str)
    video_size_fetched = pyqtSignal(str, int)

    def __init__(self, aria2, store: DataStore, proxy_manager=None):
        super().__init__()
        self.aria2 = aria2
        self.store = store
        self.proxy_manager = proxy_manager
        self.running = True

        self._fetching_sizes: Set[str] = set()
        self._fetched_sizes: Set[str] = set()
        self._failed_sizes: Dict[str, float] = {}

        self._size_executor = ThreadPoolExecutor(
            max_workers=5, thread_name_prefix="SizeFetch"
        )

        self.remove_multi_requested.connect(
            self._on_remove_multi_requested, Qt.ConnectionType.QueuedConnection
        )
        self.video_workers: Dict[str, VideoWorker] = {}
        self.video_downloads: Dict[str, dict] = {}
        self.video_lock = threading.Lock()
        self.video_gids: Set[str] = set()
        self._size_workers: Dict[str, VideoWorker] = {}
        # Playlists add many items at once: only a few yt-dlp processes may
        # run at the same time, the rest wait here for a free slot.
        self._video_pending: List[str] = []
        self._size_pending: List[str] = []
        # Size-fetch threads that already reported their result but may still
        # be returning from run(); kept alive (never waited on from the UI
        # thread) until they are really finished.
        self._size_finishing: List[VideoWorker] = []

        self.resume_requested.connect(
            self._on_resume_requested, Qt.ConnectionType.QueuedConnection
        )
        self.pause_requested.connect(
            self._on_pause_requested, Qt.ConnectionType.QueuedConnection
        )
        self.pause_multi_requested.connect(
            self._on_pause_multi_requested, Qt.ConnectionType.QueuedConnection
        )
        self.resume_multi_requested.connect(
            self._on_resume_multi_requested, Qt.ConnectionType.QueuedConnection
        )
        self.remove_requested.connect(
            self._on_remove_requested, Qt.ConnectionType.QueuedConnection
        )
        self.add_url_requested.connect(
            self._on_add_url_requested, Qt.ConnectionType.QueuedConnection
        )
        self.re_add_requested.connect(
            self._on_re_add_requested, Qt.ConnectionType.QueuedConnection
        )
        self.set_speed_limit_requested.connect(
            self._on_set_speed_limit, Qt.ConnectionType.QueuedConnection
        )
        self.set_speed_limit_multi_requested.connect(
            self._on_set_speed_limit_multi, Qt.ConnectionType.QueuedConnection
        )
        self.save_session_requested.connect(
            self._on_save_session, Qt.ConnectionType.QueuedConnection
        )
        self.shutdown_requested.connect(
            self._on_shutdown, Qt.ConnectionType.QueuedConnection
        )

        self._load_video_downloads()

    def _yt_verify_ssl(self) -> bool:
        """Certificate verification for yt-dlp, following the user setting.

        Defaults to verifying; only the explicit "disable SSL verify"
        setting turns it off.
        """
        try:
            return not self.store.settings.get("disable_ssl_verify", False)
        except Exception:
            return True

    def _load_video_downloads(self):
        """Load Video downloads from datastore"""
        try:
            video_items = self.store.get_all_video_downloads()
            for item in video_items:
                download_id = item.get("id")
                if download_id:
                    self.video_downloads[download_id] = item
                    self.video_gids.add(download_id)

                    status = item.get("status", "")
                    print(
                        f"📁 Loading Video download: {download_id} - status: {status}"
                    )

                    if status in ["completed", "cancelled"]:
                        self.store.delete_video_download(download_id)
                        if download_id in self.video_downloads:
                            del self.video_downloads[download_id]
                        self.video_gids.discard(download_id)
                        print(f"🗑️ Removed completed/cancelled download: {download_id}")
                        continue

                    if status in ["downloading", "paused"]:
                        self.video_downloads[download_id]["status"] = "paused"
                        self.store.update_video_status(download_id, "paused")
                        print(f"⏸️ Set download to paused: {download_id}")

            self._cleanup_completed_downloads()
            print(f"📁 Loaded {len(self.video_downloads)} active Video downloads")

        except Exception as e:
            print(f"Error loading Video downloads: {e}")
            import traceback

            traceback.print_exc()

    def _cleanup_completed_downloads(self):
        """Clean up completed and cancelled downloads from datastore"""
        try:
            all_downloads = self.store.get_all_video_downloads()
            for item in all_downloads:
                download_id = item.get("id")
                status = item.get("status", "")
                if status in ["completed", "cancelled"]:
                    self.store.delete_video_download(download_id)
                    print(f"🗑️ Cleaned up completed/cancelled: {download_id}")
        except Exception as e:
            print(f"Error cleaning up downloads: {e}")

    def run(self):
        """Main polling loop - builds complete runtime snapshot of all downloads"""
        while self.running:
            try:
                if not self.aria2.is_connected():
                    if not self.aria2.start_aria2():
                        self.stats_updated.emit({"connected": False})
                        self.msleep(300)
                        continue

                snapshot = self._build_runtime_snapshot()
                self.stats_updated.emit(snapshot)

            except Exception as e:
                self.aria2_error.emit(str(e))
                self.stats_updated.emit({"connected": False})

            self.msleep(300)

    def stop(self):
        """Stop the worker loop and all child threads.

        This is called from the UI thread during quit_app, so it must
        return in a bounded amount of time — otherwise the shutdown
        splash freezes on screen.
        """
        self.running = False

        # Cancel Video workers (bounded: each has a 3s wait timeout).
        try:
            self._stop_all_video_downloads()
        except Exception as e:
            print(f"⚠️ Error stopping Video workers: {e}")

        # Stop size-fetcher workers (bounded: 1s per worker).
        try:
            self._stop_all_size_workers()
        except Exception as e:
            print(f"⚠️ Error stopping size workers: {e}")

        # Shut down the size-fetch thread pool. cancel_futures drops
        # queued tasks immediately; running tasks finish within their
        # own timeout (FileSizeFetcher uses a 30s timeout, so this is
        # the worst case — but in practice most fetches complete or
        # fail fast).
        try:
            self._size_executor.shutdown(wait=True, cancel_futures=True)
        except TypeError:
            # Python < 3.9 fallback (no cancel_futures).
            self._size_executor.shutdown(wait=True)
        except Exception as e:
            print(f"⚠️ Error shutting down size executor: {e}")

        # Wait for the run() loop to notice running=False and exit.
        if not self.wait(3000):
            print("⚠️ [BackendWorker] stop: thread didn't exit in 3s, " "terminating")
            self.terminate()
            self.wait(1000)

    def _build_gid_to_download_id_map(self) -> Dict[str, str]:

        mapping: Dict[str, str] = {}
        for q in self.store.queues:
            for download_id, info in q.downloads_info.items():
                aria2_gid = info.get("aria2_gid")
                if aria2_gid:
                    mapping[aria2_gid] = download_id
        return mapping

    def _cleanup_orphans(self, gids: List[str]) -> None:
        """Drop aria2 downloads that our own model does not track.

        These are normally leftovers: a replaced gid after a retry, or a
        download removed from the list but never from aria2. The dangerous
        case is a lost or corrupt data.json — aria2 is started with
        ``--input-file=<session>``, so it re-queues its downloads while our
        list is empty. Removing them then would destroy downloads the user
        is still running.

        So cleanup only happens when the persisted state was actually read.
        Anything else is left alone and reported.
        """
        if not gids:
            return

        if not getattr(self.store, "loaded_from_disk", False):
            print(
                f"⚠️ [Worker] aria2 reports {len(gids)} download(s) missing from "
                "the local list, but data.json did not load — leaving them alone "
                "(possibly a lost or reset data.json)"
            )
            return

        for gid in gids:
            try:
                self.aria2.remove(gid)
                print(f"🧹 [Worker] removed untracked aria2 download {gid[:12]}")
            except Exception as e:
                print(f"⚠️ [Worker] could not remove untracked download {gid[:12]}: {e}")
            # A completed/stopped download can't be removed with `remove`
            # (aria2 reports "not found"), so purge its stopped result
            # independently; otherwise it stays in tellStopped forever.
            try:
                self.aria2._call("aria2.removeDownloadResult", [gid])
            except Exception as e:
                print(f"⚠️ [Worker] removeDownloadResult failed for {gid[:12]}: {e}")

    def _build_runtime_snapshot(self) -> dict:
        active = self.aria2.tell_active() or []
        waiting = self.aria2.tell_waiting() or []
        stopped = self.aria2.tell_stopped(0, 300) or []

        all_downloads = active + waiting + stopped

        downloads_snapshot = []
        seen_gids = set()

        gid_to_download_id = self._build_gid_to_download_id_map()
        valid_gids = set(gid_to_download_id.keys())

        for q in self.store.queues:
            for item in q.downloads:
                valid_gids.add(item)
                if item in q.downloads_info:
                    info = q.downloads_info[item]
                    aria2_gid = info.get("aria2_gid")
                    if aria2_gid:
                        valid_gids.add(aria2_gid)

        # Magnet links resolve metadata under one gid and then aria2 creates
        # a new gid for the actual torrent download, exposed via `followedBy`
        # on the metadata download. Tell the UI about the hand-off and keep
        # the new gid alive until it has been adopted, otherwise orphan
        # cleanup would remove the real download as "untracked".
        followed_events = []
        for dl in all_downloads:
            old_gid = dl.get("gid")
            if not old_gid:
                continue
            download_id = gid_to_download_id.get(old_gid)
            if not download_id:
                continue
            for new_gid in dl.get("followedBy") or []:
                if not isinstance(new_gid, str) or not new_gid:
                    continue
                valid_gids.add(new_gid)
                followed_events.append(
                    {
                        "old_gid": old_gid,
                        "new_gid": new_gid,
                        "download_id": download_id,
                    }
                )

        orphans: List[str] = []

        for download in all_downloads:
            gid = download.get("gid")
            if not gid or gid in seen_gids:
                continue
            seen_gids.add(gid)

            if gid not in valid_gids:
                if gid in self._fetching_sizes or gid in self._fetched_sizes:
                    continue
                # Decided after the loop, once we know whether our own state
                # can be trusted — see _cleanup_orphans().
                orphans.append(gid)
                continue

            complete_info = self._get_complete_download_info(gid, download)
            if complete_info:
                complete_info["download_id"] = gid_to_download_id.get(gid)
                downloads_snapshot.append(complete_info)

        self._cleanup_orphans(orphans)

        try:
            video_status = self._get_video_status()
            if not isinstance(video_status, list):
                video_status = []
        except Exception as e:
            print(f"⚠️ [Worker] Error getting video status: {e}")
            video_status = []

        snapshot = {
            "connected": True,
            "stat": self.aria2.get_global_stat() or {},
            "downloads": downloads_snapshot,
            "followed": followed_events,
            "active": active,
            "waiting": waiting,
            "stopped": stopped,
            "video_downloads": video_status,
        }

        return snapshot

    def _get_complete_download_info(
        self, gid: str, partial_info: dict
    ) -> Optional[dict]:

        try:
            full_info = partial_info
            complete_info = {
                "gid": gid,
                "status": full_info.get("status", "unknown"),
                "totalLength": full_info.get("totalLength", "0"),
                "completedLength": full_info.get("completedLength", "0"),
                "downloadSpeed": full_info.get("downloadSpeed", "0"),
                "files": full_info.get("files", []),
                "connections": full_info.get("connections", "0"),
                "errorMessage": full_info.get("errorMessage", ""),
                "errorCode": full_info.get("errorCode", None),
            }
            optional_fields = [
                "uploadLength",
                "uploadSpeed",
                "bitfield",
                "bittorrent",
                "verifiedLength",
                "verifyIntegrityPending",
                "seeder",
                "numSeeders",
                "pieceLength",
                "totalPieces",
                "dir",
                "infoHash",
                "numPieces",
                "followedBy",
            ]
            for field in optional_fields:
                if field in full_info:
                    complete_info[field] = full_info[field]

            # BitTorrent downloads: expose the real torrent name instead of
            # the .torrent filename / magnet placeholder, and mark them with
            # the Torrent category so the UI is consistent everywhere.
            bt = complete_info.get("bittorrent")
            if isinstance(bt, dict) and bt:
                complete_info["is_torrent"] = True
                complete_info["category"] = "🧲 Torrent"
                bt_info = bt.get("info")
                if isinstance(bt_info, dict):
                    bt_name = bt_info.get("name")
                    if isinstance(bt_name, str) and bt_name.strip():
                        complete_info["name"] = bt_name.strip()
            if complete_info.get("infoHash"):
                complete_info["info_hash"] = complete_info.get("infoHash")

            # aria2's downloadSpeed/uploadSpeed are exponentially smoothed
            # averages, so they keep decaying for a while after a download is
            # paused (or has already finished/failed).  The UI treats status
            # as aria2's single source of truth, so force the reported speed
            # to 0 for every non-running state instead of showing a phantom
            # speed on a paused torrent.
            status = complete_info.get("status")
            if status not in ("active", "downloading"):
                complete_info["downloadSpeed"] = "0"
                if "uploadSpeed" in complete_info and status in (
                    "paused",
                    "waiting",
                    "error",
                    "removed",
                ):
                    complete_info["uploadSpeed"] = "0"

            if complete_info.get("totalLength") == "0" and complete_info.get(
                "status"
            ) in ("active", "waiting", "paused"):
                if (
                    gid not in self.video_gids
                    and gid not in self._fetching_sizes
                    and gid not in self._fetched_sizes
                ):
                    files = complete_info.get("files", [])
                    url = None
                    if files and files[0].get("uris"):
                        uris = files[0].get("uris", [])
                        if uris and uris[0].get("uri"):
                            url = uris[0].get("uri")
                    is_torrent = bool(complete_info.get("is_torrent")) or bool(
                        self._is_torrent_gid(gid)
                    )
                    if url:
                        lower_url = url.lower()
                        if (
                            lower_url.startswith("magnet:")
                            or "is_torrent" in complete_info
                            or lower_url.split("?")[0].endswith(".torrent")
                        ):
                            is_torrent = True
                    if url and not is_torrent:
                        # _fetch_size_for_gid handles adding to
                        # _fetching_sizes and cleaning up on every exit
                        # path. Adding here would leak the gid if that
                        # function returns early for any reason.
                        self._fetch_size_for_gid(gid, url)

            return complete_info

        except Exception as e:
            print(f"⚠️ Error getting complete info for {gid}: {e}")
            return {
                "gid": gid,
                "status": partial_info.get("status", "unknown"),
                "totalLength": partial_info.get("totalLength", "0"),
                "completedLength": partial_info.get("completedLength", "0"),
                "downloadSpeed": partial_info.get("downloadSpeed", "0"),
                "files": partial_info.get("files", []),
                "connections": partial_info.get("connections", "0"),
                "errorMessage": partial_info.get("errorMessage", ""),
                "errorCode": partial_info.get("errorCode", None),
            }

    def _is_torrent_gid(self, gid: str) -> bool:
        """True when our persisted record marks this aria2 gid as torrent."""
        if not gid:
            return False
        try:
            for q in self.store.queues:
                for dl_id, info in q.downloads_info.items():
                    if info.get("aria2_gid") == gid or dl_id == gid:
                        return bool(info.get("is_torrent")) or bool(
                            info.get("torrent_path")
                        )
        except Exception:
            pass
        return False

    def _get_video_status(self) -> List[dict]:
        status_list = []
        try:
            with self.video_lock:
                for download_id, info in self.video_downloads.items():
                    status_list.append(
                        {
                            "id": download_id,
                            "url": info.get("url", ""),
                            "title": info.get("yt_options", {}).get("title", ""),
                            "status": info.get("status", "pending"),
                            "progress": info.get("progress", 0),
                            "speed": info.get("speed", ""),
                            "eta": info.get("eta", ""),
                            "total_size": info.get("total_size", 0),
                            "completed_bytes": info.get("completed_bytes", 0),
                            "size_checked": bool(info.get("size_checked", False)),
                        }
                    )
        except Exception as e:
            print(f"⚠️ [Worker] Error getting video status: {e}")
            return []
        return status_list

    def _fetch_size_for_gid(self, gid: str, url: str):
        """
        Queue a size-fetch task to the parallel executor.
        The actual work is done in _fetch_size_worker (runs in a thread pool).

        Resolves the owning download_id + queue_name so the worker can pick
        the correct proxy (download > queue > global) when fetching the size.

        C24 fix:
        - The gid is claimed in _fetching_sizes BEFORE any early-return
          check, so a poll that races with a previous fetch cannot
          re-submit the same gid.
        - A try/finally releases the claim on every exit path EXCEPT the
          successful submit. When submit succeeds, _fetch_size_worker's
          own finally is responsible for the release, so the claim stays
          held for the full lifetime of the fetch.
        """
        # Atomically claim the gid. If someone else already claimed it
        # (or already fetched it), do nothing.
        if gid in self._fetching_sizes or gid in self._fetched_sizes:
            return
        self._fetching_sizes.add(gid)

        submitted = False
        try:
            # Skip recently-failed gids (5-minute cooldown).
            failed_at = self._failed_sizes.get(gid)
            if failed_at is not None:
                if time.time() - failed_at < 300.0:
                    return
                # Cooldown expired: forget the previous failure and retry.
                del self._failed_sizes[gid]

            if gid in self.video_gids:
                return

            # Resolve the download_id and queue_name that own this gid.
            download_id = None
            queue_name = None
            for q in self.store.queues:
                for dl_id, info in q.downloads_info.items():
                    if dl_id == gid or info.get("aria2_gid") == gid:
                        download_id = dl_id
                        queue_name = q.name
                        break
                if download_id:
                    break

            # If we already know the size in storage, emit it and skip.
            if download_id and queue_name:
                for q in self.store.queues:
                    if q.name != queue_name:
                        continue
                    existing_size = q.downloads_info.get(download_id, {}).get(
                        "totalLength", 0
                    )
                    if existing_size > 0:
                        self._fetched_sizes.add(gid)
                        print(
                            f"⏭️ [Worker] Size exists in storage for {gid}: "
                            f"{existing_size}, skipping fetch"
                        )
                        from utils.helpers import get_category_from_filename

                        filename = q.downloads_info[download_id].get("name", "")
                        if not filename:
                            filename = url.split("/")[-1].split("?")[0]
                        category = get_category_from_filename(filename)
                        self.size_fetched.emit(gid, existing_size, category)
                        return
                    break

            # Submit to executor. On success, _fetch_size_worker will
            # release the claim in its own finally.
            self._size_executor.submit(
                self._fetch_size_worker,
                gid,
                url,
                download_id,
                queue_name,
            )
            submitted = True

        except RuntimeError as e:
            print(f"⚠️ [Worker] Size executor is shut down: {e}")
        except Exception as e:
            print(f"⚠️ [Worker] _fetch_size_for_gid failed for {gid}: {e}")
        finally:
            if not submitted:
                # Early return or submit failure: release the claim so a
                # future call (after the cooldown) can retry.
                self._fetching_sizes.discard(gid)
    def _fetch_size_worker(
        self,
        gid: str,
        url: str,
        download_id: str = None,
        queue_name: str = None,
    ):
        """
        Runs in a thread pool. Fetches the size for one URL using
        FileSizeFetcher (HEAD -> RANGE -> STREAM -> yt-dlp).

        Uses the effective proxy for this download (download > queue > global)
        so that size fetching works on servers only reachable via proxy.
        """
        try:
            from core.file_size_fetcher import FileSizeFetcher
            from utils.helpers import get_category_from_filename

            # Resolve proxy for this fetch.
            proxy_dict = None
            if self.proxy_manager is not None:
                try:
                    proxy_dict = self.proxy_manager.get_effective_proxy_dict(
                        download_id=download_id,
                        queue_name=queue_name,
                    )
                except Exception as e:
                    print(f"⚠️ [Worker] Could not resolve proxy for {gid}: {e}")
                    proxy_dict = None

            print(
                f"📏 [Worker] Fetching size for {gid}: {url} "
                f"(proxy={'yes' if proxy_dict else 'no'})"
            )

            fetcher = FileSizeFetcher(timeout=30, proxy=proxy_dict)
            try:
                size = fetcher.get_size(url)
            finally:
                fetcher.close()

            if size is not None and size < 0:
                size = size & 0xFFFFFFFF
                print(f"🔄 [Size] Converted negative to unsigned: {size}")

            if size and size > 0:
                self._fetched_sizes.add(gid)
                self._failed_sizes.pop(gid, None)

                filename = None
                for q in self.store.queues:
                    if download_id and download_id in q.downloads_info:
                        filename = q.downloads_info[download_id].get("name", "")
                        break
                    if gid in q.downloads_info:
                        filename = q.downloads_info[gid].get("name", "")
                        break
                if not filename:
                    filename = url.split("/")[-1].split("?")[0]
                category = get_category_from_filename(filename)

                self.size_fetched.emit(gid, size, category)
                print(
                    f"✅ [BackendWorker] Size fetched for {gid}: "
                    f"{size} bytes ({size/1024/1024/1024:.2f} GB)"
                )
            else:
                print(f"⚠️ [Worker] Could not fetch size for {gid}")
                self._failed_sizes[gid] = time.time()
                self.size_failed.emit(gid)

        except Exception as e:
            import traceback

            traceback.print_exc()
            self._failed_sizes[gid] = time.time()
            self.size_failed.emit(gid)
        finally:
            self._fetching_sizes.discard(gid)

    @pyqtSlot(str)
    def _on_resume_requested(self, gid: str):
        try:
            self.aria2.resume(gid)
            print(f"▶️ [Worker] Resumed {gid}")
        except Exception as e:
            print(f"⚠️ [Worker] Resume failed for {gid}: {e}")

    @pyqtSlot(str)
    def _on_pause_requested(self, gid: str):
        try:
            if self.aria2.pause(gid):
                print(f"⏸️ [Worker] Paused {gid}")
            else:
                print(f"⚠️ [Worker] Pause rejected by aria2 for {gid}")
        except Exception as e:
            print(f"⚠️ [Worker] Pause failed for {gid}: {e}")

    @pyqtSlot(list)
    def _on_remove_multi_requested(self, gids: list):
        """Remove multiple downloads in one batch (best-effort)."""
        try:
            if hasattr(self.aria2, "remove_multi"):
                self.aria2.remove_multi(gids)
                print(f"🗑️ [Worker] Removed {len(gids)} download(s) in one round trip")
            else:
                for gid in gids:
                    try:
                        self.aria2.remove(gid)
                    except Exception:
                        pass
                print(f"🗑️ [Worker] Removed {len(gids)} download(s) individually")

            try:
                if hasattr(self.aria2, "purge_download_result"):
                    self.aria2.purge_download_result()
                else:
                    for gid in gids:
                        try:
                            self.aria2._call("aria2.removeDownloadResult", [gid])
                        except Exception:
                            pass
            except Exception:
                pass

        except Exception as e:
            print(f"⚠️ [Worker] Bulk remove failed: {e}")

    @pyqtSlot(list)
    def _on_pause_multi_requested(self, gids: list):
        try:
            self.aria2.pause_multi(gids)
            print(f"⏸️ [Worker] Paused {len(gids)} download(s) in one round trip")
        except Exception as e:
            print(f"⚠️ [Worker] Bulk pause failed: {e}")

    @pyqtSlot(list)
    def _on_resume_multi_requested(self, gids: list):
        try:
            self.aria2.resume_multi(gids)
            print(f"▶️ [Worker] Resumed {len(gids)} download(s) in one round trip")
        except Exception as e:
            print(f"⚠️ [Worker] Bulk resume failed: {e}")

    @pyqtSlot(str)
    def _on_remove_requested(self, gid: str):
        try:
            self.aria2.remove(gid)
            print(f"🗑️ [Worker] Removed {gid}")
        except Exception as e:
            print(f"⚠️ [Worker] Remove failed for {gid}: {e}")

    @pyqtSlot(str, dict)
    def _on_add_url_requested(self, url: str, options: dict):
        try:
            new_gid = self.aria2.add_url(url, options)
            self.operation_result.emit("add_url", new_gid)
            print(f"➕ [Worker] Added URL: {url} -> {new_gid}")
        except Exception as e:
            print(f"⚠️ [Worker] Add URL failed: {e}")
            self.operation_result.emit("add_url", None)

    @pyqtSlot(str)
    def _on_re_add_requested(self, download_id_or_gid: str):
        """Re-add a download to aria2 after a failure.

        C5 fix: read every option the user originally configured from
        downloads_info, instead of hardcoding split=8 / conn=8 and
        losing the header, connections, speed limit, matched rule,
        proxy, etc. The goal is for the re-added download to look
        identical to the original add.
        """
        try:
            url = None
            save_path = None
            matched_id = None
            info = None
            owning_queue = None

            def _report(new_gid=None, error=None):
                # Always tell the UI WHICH download this result is for, so
                # concurrent retries can't be attributed to the wrong one.
                self.operation_result.emit(
                    "re_add",
                    {
                        "id": matched_id or download_id_or_gid,
                        "new": new_gid,
                        "success": new_gid is not None,
                        "error": error,
                    },
                )

            # ── 1. Locate the download in any queue ──
            # First try as a download_id, then fall back to matching
            # aria2_gid. This covers both modern and legacy ids.
            for q in self.store.queues:
                if download_id_or_gid in q.downloads_info:
                    info = q.downloads_info[download_id_or_gid]
                    matched_id = download_id_or_gid
                    owning_queue = q
                    break

            if info is None:
                for q in self.store.queues:
                    for dl_id, d_info in q.downloads_info.items():
                        if d_info.get("aria2_gid") == download_id_or_gid:
                            info = d_info
                            matched_id = dl_id
                            owning_queue = q
                            break
                    if info is not None:
                        break

            if info is None:
                print(
                    f"❌ [Worker] Cannot re-add: no info for "
                    f"{download_id_or_gid}"
                )
                _report(error="missing download info")
                return

            torrent_path = info.get("torrent_path") or ""
            is_torrent = bool(info.get("is_torrent")) or bool(torrent_path)
            url = info.get("url")
            save_path = info.get("save_path") or (
                owning_queue.save_path if owning_queue else None
            )

            if is_torrent and url and (
                str(url).lower().startswith("magnet:")
                or str(url).lower().startswith(("http://", "https://"))
            ):
                pass  # remote/magnet source can be re-added from url
            elif (
                is_torrent
                and not torrent_path
                and not url
            ):
                print(
                    f"❌ [Worker] Cannot re-add torrent {download_id_or_gid}: "
                    "missing source"
                )
                _report(error="missing torrent source")
                return

            if (not url and not torrent_path) or not save_path:
                print(
                    f"❌ [Worker] Cannot re-add: missing url or save_path "
                    f"for {download_id_or_gid}"
                )
                _report(error="missing url or save_path")
                return

            if is_torrent and not torrent_path:
                from utils.helpers import local_torrent_path

                fallback_path = local_torrent_path(url or "")
                if fallback_path:
                    torrent_path = fallback_path

            # ── 2. Rebuild options from the persisted settings ──
            # Every field below was stored by _process_add_download_common
            # at add time. Defaults are chosen to match the add path so
            # old entries without these fields behave the same.
            connections = int(info.get("connections") or 8)
            min_split_size = info.get("min_split_size") or "1M"
            stream_piece_selector = info.get("stream_piece_selector") or "geom"
            header = info.get("header") or []

            options = {
                "dir": save_path,
                "split": str(connections),
                "max-connection-per-server": str(connections),
                "min-split-size": min_split_size,
                "stream-piece-selector": stream_piece_selector,
                "continue": "true",
                "always-resume": "true",
                # If a previous attempt already wrote the whole file but
                # aria2's .aria2 control file is gone (e.g. app restarted
                # after completion), aria2 otherwise refuses with "file
                # exists, but a control file does not exist". The user
                # explicitly asked to retry, so allow a fresh download.
                "allow-overwrite": "true",
                "pause": "false",
            }
            if is_torrent:
                options["follow-torrent"] = "mem"
                options["seed-time"] = "0"
                options["enable-dht"] = "true"
                # BitTorrent doesn't use HTTP split/stream options.
                options.pop("split", None)
                options.pop("max-connection-per-server", None)
                options.pop("min-split-size", None)
                options.pop("stream-piece-selector", None)

            # Re-apply the original header (User-Agent, cookies, referer…)
            if header:
                options["header"] = list(header)

            # Per-download speed limit (overrides queue speed limit).
            # If absent, fall back to the queue's speed limit.
            per_download_speed = int(info.get("speed_limit") or 0)
            queue_speed = getattr(owning_queue, "speed_limit", 0) if owning_queue else 0
            effective_speed = per_download_speed or queue_speed
            if effective_speed > 0:
                options["max-download-limit"] = f"{effective_speed}K"

            # ── 3. Re-apply the proxy (download > queue > global) ──
            if self.proxy_manager is not None and matched_id:
                queue_name_for_proxy = owning_queue.name if owning_queue else None
                proxy_dict = None
                try:
                    proxy_dict = self.proxy_manager.get_effective_proxy_dict(
                        download_id=matched_id,
                        queue_name=queue_name_for_proxy,
                    )
                except Exception as e:
                    print(
                        f"⚠️ [Worker] Could not resolve proxy for re-add "
                        f"{matched_id[:12]}: {e}"
                    )
                    proxy_dict = None

                if proxy_dict:
                    proxy_url = proxy_dict.get("https") or proxy_dict.get("http")
                    if proxy_url:
                        options["all-proxy"] = proxy_url
                        # Never log verbatim: may embed user:password@.
                        print(
                            "🌐 [Worker] Re-add with proxy: "
                            f"{_redact_proxy_url(proxy_url)}"
                        )
                else:
                    print(
                        f"🌐 [Worker] Re-add without proxy for "
                        f"{matched_id[:12]}"
                    )

            # ── 4. Submit ──
            if is_torrent and torrent_path and os.path.isfile(torrent_path):
                new_gid = self.aria2.add_torrent(torrent_path, options)
                add_method = "add_torrent"
            else:
                new_gid = self.aria2.add_url(url, options)
                add_method = "add_url"
            if new_gid:
                id_short = (
                    matched_id[:12] if matched_id else download_id_or_gid[:12]
                )
                print(
                    f"🔄 [Worker] Re-added id={id_short} -> gid={new_gid} "
                    f"via {add_method} (conn={connections}, "
                    f"speed={effective_speed}K, "
                    f"proxy={'yes' if 'all-proxy' in options else 'no'}, "
                    f"header={'yes' if header else 'no'})"
                )
                _report(new_gid=new_gid)
            else:
                _report(error="aria2 rejected re-add")
        except Exception as e:
            print(f"⚠️ [Worker] Re-add failed: {e}")
            _report(error=str(e))
    @pyqtSlot(str, int)
    def _on_set_speed_limit(self, gid: str, speed_kb: int):
        try:
            limit = "0" if speed_kb <= 0 else f"{speed_kb}K"
            self.aria2.change_option(gid, {"max-download-limit": limit})
            print(f"⚡ [Worker] Speed limit set for {gid}: {limit}")
        except Exception as e:
            print(f"⚠️ [Worker] Set speed limit failed: {e}")

    @pyqtSlot(list, int)
    def _on_set_speed_limit_multi(self, gids: list, speed_kb: int):
        try:
            self.aria2.set_speed_limit_multi(gids, speed_kb)
            print(f"⚡ [Worker] Speed limit set for {len(gids)} download(s)")
        except Exception as e:
            print(f"⚠️ [Worker] Bulk set speed limit failed: {e}")

    @pyqtSlot()
    def _on_save_session(self):
        try:
            self.aria2.save_session()
            print(f"💾 [Worker] Session saved")
        except Exception as e:
            print(f"⚠️ [Worker] Save session failed: {e}")

    @pyqtSlot()
    def _on_shutdown(self):
        try:
            self.aria2.shutdown()
            print(f"🛑 [Worker] aria2 shutdown")
        except Exception as e:
            print(f"⚠️ [Worker] Shutdown failed: {e}")

    def add_video_download(self, download_data: dict) -> str:
        download_id = download_data.get("id") or str(uuid.uuid4())
        requested_status = download_data.get("status")
        existing = self.store.get_video_download(download_id)
        if existing:
            print(f"📦 [ADD] Download already exists: {download_id}")
            with self.video_lock:
                # Merge the persisted record into memory, but never let a
                # stale persisted status override an explicit one from the
                # caller. A queue Start re-adds an item that the store still
                # has marked "paused" (it was only flipped in the UI), so
                # copying that status verbatim made _start_video_download
                # bail out and the download never actually began.
                runtime_item = self.video_downloads.get(download_id) or {}
                merged = dict(existing)
                if requested_status:
                    if (
                        existing.get("status") == "completed"
                        and requested_status != "completed"
                    ):
                        # A completed download must not be silently revived,
                        # which would bypass the completed guards.
                        merged["status"] = "completed"
                    else:
                        merged["status"] = requested_status
                # Keep live-only fields that the store doesn't persist.
                for key in ("speed", "eta", "status_text"):
                    if runtime_item.get(key) and not merged.get(key):
                        merged[key] = runtime_item[key]
                self.video_downloads[download_id] = merged
                self.video_gids.add(download_id)
                total_size = int(merged.get("total_size", 0) or 0)
                status = merged.get("status", "paused")
                size_known = total_size > 0 or bool(merged.get("size_checked"))

            if existing.get("status") != status:
                self.store.update_video_status(download_id, status)

            # A start request must actually enter the scheduler. Paused queue
            # items still get their size resolved so the table stops showing
            # "Getting size...", but stay out of the runnable list.
            if status == "downloading":
                self._start_video_download(download_id)
            elif status == "paused" and not size_known:
                self._fetch_video_size(download_id)
            return download_id

        initial_status = requested_status or "paused"
        if initial_status not in ("paused", "downloading"):
            initial_status = "paused"
        download_item = {
            "id": download_id,
            "url": download_data["url"],
            "save_path": download_data["save_path"],
            "download_type": "video",
            "status": initial_status,
            "progress": 0,
            "speed": "",
            "eta": "",
            "total_size": 0,
            "completed_bytes": 0,
            "size_checked": False,
            "yt_options": download_data.get("yt_options", {}),
            "proxy": download_data.get("proxy"),
            "queue_id": download_data.get("queue_id"),
            "created_at": datetime.now().isoformat(),
            "completed_at": None,
            "error_message": "",
        }
        self.store.add_video_download(download_item)
        with self.video_lock:
            self.video_downloads[download_id] = download_item
            self.video_gids.add(download_id)
        if initial_status == "downloading":
            self._start_video_download(download_id)
        else:
            self._fetch_video_size(download_id)
        return download_id

    def _fetch_video_size(self, download_id: str):
        size_worker = None
        with self.video_lock:
            if download_id not in self.video_downloads:
                return
            item = self.video_downloads[download_id]
            if (
                int(item.get("total_size", 0) or 0) > 0
                or item.get("size_checked")
            ):
                return

            # One size fetch per download. The map entry is inserted before
            # the thread starts and removed only when its result arrives, so
            # two callers cannot start duplicate metadata processes.
            if download_id in self._size_workers:
                print(f"⏭️ [SIZE] Already fetching size for {download_id}")
                return
            if download_id in self._size_pending:
                print(f"⏭️ [SIZE] Already queued for size fetch: {download_id}")
                return

            if len(self._size_workers) >= self.MAX_PARALLEL_SIZE_FETCHES:
                self._size_pending.append(download_id)
                return

            yt_opts = item.get("yt_options", {})
            size_worker = VideoWorker(
                url=item["url"],
                output_path=item["save_path"],
                format_type=yt_opts.get("format", "mp4"),
                cookie_file=yt_opts.get("cookies_path"),
                proxy_url=item.get("proxy"),
                format_id=yt_opts.get("format_id"),
                quality=yt_opts.get("quality", "best"),
                format_spec=yt_opts.get("format_spec"),
                title=yt_opts.get("title"),
                download_id=download_id,
                verify_ssl=self._yt_verify_ssl(),
            )
            size_worker.size_fetched.connect(
                lambda size, w=size_worker: self._on_video_size_fetched(
                    download_id, size, w
                )
            )
            size_worker.is_fetching_size = True
            # Reserve the slot while still holding the lock, before start().
            self._size_workers[download_id] = size_worker

        try:
            size_worker.start()
            print(f"📏 [SIZE] Worker started for: {download_id}")
        except Exception as e:
            with self.video_lock:
                if self._size_workers.get(download_id) is size_worker:
                    self._size_workers.pop(download_id, None)
                # Do not leave the queue head stuck forever waiting for a
                # metadata worker that never started.
                item = self.video_downloads.get(download_id)
                if item is not None:
                    item["size_checked"] = True
                    self.store.update_video_download(
                        download_id, {"size_checked": True}
                    )
            print(f"❌ [SIZE] Could not start size worker for {download_id}: {e}")
            self._drain_size_pending()
            self._schedule_video_downloads()

    def _on_video_size_fetched(self, download_id: str, size: int, source=None):
        print(f"📏 [SIZE] Received size for {download_id}: {size} bytes")

        # The size fetcher reports 0 on failure and 1 when yt-dlp answered
        # but gave no size. Neither is a real size: normalise to 0 so the UI
        # shows "Unknown" instead of "1 B".
        try:
            size = int(size)
        except (TypeError, ValueError):
            size = 0
        if size <= 1:
            size = 0

        effective_size = size
        with self.video_lock:
            if download_id in self.video_downloads:
                item = self.video_downloads[download_id]
                old_total = int(item.get("total_size", 0) or 0)
                # Progress details may already have revealed the authoritative
                # total while this metadata fetch was in flight. Only fill an
                # unknown size; never overwrite a known total with the
                # metadata estimate (which can be approximate) or erase it.
                if old_total <= 0:
                    item["total_size"] = size
                    updates = {"total_size": size, "size_checked": True}
                else:
                    updates = {"size_checked": True}
                item["size_checked"] = True

                # The size was asked for once. A result of 0 means "unknown"
                # (failed, or the site gives no size), NOT "ask again":
                # without this flag a failing fetch looped forever, because
                # starting a download with total_size == 0 fetches the size.
                effective_size = int(item.get("total_size", 0) or 0)
                if effective_size > 0:
                    completed = int(item.get("completed_bytes", 0) or 0)
                    if completed > 0:
                        completed = min(completed, effective_size)
                        percent = max(
                            0, min(100, int(completed * 100 / effective_size))
                        )
                        item["completed_bytes"] = completed
                        item["progress"] = percent
                        updates["completed_bytes"] = completed
                        updates["progress"] = percent
                if old_total != effective_size or "size_checked" in updates:
                    updates["total_size"] = effective_size
                self.store.update_video_download(download_id, updates)
            # If the download was cancelled while the fetch was in flight,
            # nothing to update; still release the worker below.

        self.video_size_fetched.emit(download_id, effective_size)

        # Release the worker that produced this result. Never wait() for it
        # here: this runs on the UI thread and the thread is only a moment
        # from finishing. (Earlier code called stop_for_removal(), which
        # blocks up to 3 s, and it did so on whatever worker was registered
        # for this id -- including a *new* fetch started just above.)
        if source is None or self._size_workers.get(download_id) is source:
            old = self._size_workers.pop(download_id, None)
        else:
            old = source
        if old is not None:
            self._size_finishing.append(old)
        self._size_finishing = [w for w in self._size_finishing if w.isRunning()]

        self._drain_size_pending()
        # Resolve the queue head that was waiting for this size, fill any
        # slot that just became usable, or continue after an unknown size.
        self._schedule_video_downloads()

    def _create_video_worker(self, download_id: str, item: dict) -> VideoWorker:
        yt_opts = item.get("yt_options", {}) or {}
        worker = VideoWorker(
            url=item["url"],
            output_path=item["save_path"],
            format_type=yt_opts.get("format", "mp4"),
            cookie_file=yt_opts.get("cookies_path"),
            proxy_url=item.get("proxy"),
            format_id=yt_opts.get("format_id"),
            quality=yt_opts.get("quality", "best"),
            format_spec=yt_opts.get("format_spec"),
            title=yt_opts.get("title"),
            download_id=download_id,
            verify_ssl=self._yt_verify_ssl(),
        )
        worker.progress.connect(
            lambda p, d=download_id: self._on_video_progress(d, p)
        )
        worker.progress_details.connect(
            lambda total, completed, pct, d=download_id: self._on_video_progress_details(
                d, total, completed, pct
            )
        )
        worker.status.connect(
            lambda s, d=download_id: self._on_video_status(d, s)
        )
        worker.speed_eta.connect(
            lambda s, e, d=download_id: self._on_video_speed(d, s, e)
        )
        worker.finished.connect(
            lambda success, msg, d=download_id, w=worker: self._on_video_finished(
                d, success, msg, w
            )
        )
        return worker

    def _start_video_download(self, download_id: str):
        """Mark a Video download as desired-running and enter the scheduler."""
        worker = None
        with self.video_lock:
            item = self.video_downloads.get(download_id)
            if item is None:
                print("❌ [START] download_id not in video_downloads")
                return
            if item.get("status") == "completed":
                print("⏭️ [START] Status is completed, skipping")
                return

            worker = self.video_workers.get(download_id)
            if worker is not None and worker.isFinished():
                # A worker whose thread already exited but whose finished
                # signal has not been handled yet: drop it rather than
                # blocking a fresh start forever.
                self.video_workers.pop(download_id, None)
                worker = None
            if item.get("status") != "downloading":
                item["status"] = "downloading"
                self.store.update_video_status(download_id, "downloading")
            if item.get("error_message"):
                item["error_message"] = ""
                self.store.update_video_download(
                    download_id, {"error_message": ""}, flush=False
                )
            was_paused = bool(getattr(worker, "is_paused", False)) if worker else False

        if worker is not None:
            # A paused process still owns its slot. Resuming it is the same
            # download and must not create a second worker.
            if was_paused:
                try:
                    worker.resume()
                except Exception as e:
                    print(f"⚠️ [RESUME] Could not resume {download_id}: {e}")
            self.video_status.emit(download_id, "downloading")
            return

        self._schedule_video_downloads()

    def pause_video_download(self, download_id: str):
        print(f"⏸️ [Worker] Pausing: {download_id}")
        worker = None
        exists = False
        with self.video_lock:
            if download_id in self._video_pending:
                self._video_pending.remove(download_id)
            item = self.video_downloads.get(download_id)
            if item is None:
                return
            if item.get("status") in ("completed", "error"):
                # A late UI pause must not revert a terminal state (and there
                # is no running worker left to pause anyway).
                return
            exists = True
            item["status"] = "paused"
            self.store.update_video_status(download_id, "paused")
            worker = self.video_workers.get(download_id)
            if worker is not None and not worker.isRunning():
                # Reserved by the scheduler but not started yet (or already
                # finished). Remove the reservation so it is not counted.
                self.video_workers.pop(download_id, None)
                worker = None

        if worker is not None:
            worker.pause()
        if exists:
            self.video_status.emit(download_id, "paused")
        # If a waiting item was paused, a later chronological item may now
        # be eligible for the freed slot.
        self._schedule_video_downloads()

    def resume_video_download(self, download_id: str):
        print(f"▶️ [Worker] Resuming: {download_id}")
        worker = None
        with self.video_lock:
            item = self.video_downloads.get(download_id)
            if item is None:
                return
            if item.get("status") == "completed":
                return
            if item.get("status") != "downloading":
                item["status"] = "downloading"
                self.store.update_video_status(download_id, "downloading")
            worker = self.video_workers.get(download_id)
            if worker is not None and worker.isFinished():
                self.video_workers.pop(download_id, None)
                worker = None

        if worker is not None:
            if worker.is_running():
                was_paused = bool(getattr(worker, "is_paused", False))
                if was_paused:
                    try:
                        worker.resume()
                    except Exception as e:
                        print(f"⚠️ [RESUME] Could not resume {download_id}: {e}")
                self.video_status.emit(download_id, "downloading")
                return
            # Registered but not started yet: the scheduler will start it.
            self._schedule_video_downloads()
            return

        self._schedule_video_downloads()

    def cancel_video_download(self, download_id: str):
        """Cancel a Video download and safely remove only its own files.

        C29 fix: the previous implementation unconditionally called
        os.remove(file_path) where file_path was derived from the stored
        title. If a completed download with the same title existed on disk
        (e.g. the user re-added the same video), that file was deleted.
        It also built glob patterns from the title, which are unsafe if the
        title contains glob metacharacters.

        Now: we only ask the VideoWorker to clean up (it knows exactly
        which files it produced), and we only remove the final target file
        if we can prove it was created by THIS run — i.e. its mtime is not
        older than the moment this download was started, and it lives
        directly inside save_path.
        """
        print(f"🗑️ [Worker] Cancelling Video download: {download_id}")
        worker = None
        save_path = None
        expected_final_path = None
        download_started_at = None

        with self.video_lock:
            if download_id in self._video_pending:
                self._video_pending.remove(download_id)
            if download_id in self._size_pending:
                self._size_pending.remove(download_id)
            if download_id in self.video_workers:
                worker = self.video_workers[download_id]
                del self.video_workers[download_id]
            if download_id in self.video_downloads:
                item = self.video_downloads[download_id]
                yt_options = item.get("yt_options", {})
                title = yt_options.get("title", "Unknown")
                format_type = yt_options.get("format", "video")
                ext = "mp4" if format_type == "video" else "mp3"
                # Sanitize the same way yt-dlp does when it builds filenames.
                safe_title = re.sub(r'[<>:"/\\|?*]', "_", title)
                filename = f"{safe_title}.{ext}"
                save_path = item.get("save_path", "")
                if save_path:
                    expected_final_path = os.path.join(save_path, filename)
                # If we have a creation timestamp, use it to prove the file
                # is from this run.
                created_at = item.get("created_at")
                if created_at:
                    try:
                        from datetime import datetime as _dt

                        download_started_at = _dt.fromisoformat(created_at).timestamp()
                    except Exception:
                        download_started_at = None

        # 1. Let the worker clean up files it produced. This is the
        #    authoritative cleanup — it uses _produced_paths plus a safe
        #    fallback scan anchored to the exact title.
        if worker and worker.is_running():
            worker.cancel()
            worker.wait(1000)

        # 2. If the worker wasn't running (e.g. it had already exited but
        #    the download wasn't marked finished yet), clean up via the
        #    worker's safe routines directly. But we need a reference to
        #    the worker object; if it's gone, fall back to a minimal,
        #    provably-safe check on the expected final path.
        if worker is None and expected_final_path and save_path:
            self._safe_delete_final_file(
                expected_final_path, save_path, download_started_at
            )

        with self.video_lock:
            if download_id in self._video_pending:
                self._video_pending.remove(download_id)
            if download_id in self._size_pending:
                self._size_pending.remove(download_id)
            if download_id in self.video_downloads:
                del self.video_downloads[download_id]
            self.video_gids.discard(download_id)
            if download_id in self._size_workers:
                try:
                    size_worker = self._size_workers.pop(download_id, None)
                    if size_worker is not None and size_worker.isRunning():
                        size_worker.stop_for_removal()
                except Exception as e:
                    print(f"⚠️ [Worker] Could not stop size worker: {e}")

        self._drain_size_pending()
        self._schedule_video_downloads()
        print(
            f"🗑️ [Worker] Video download cancelled and its files deleted: "
            f"{download_id}"
        )

    def _safe_delete_final_file(
        self,
        file_path: str,
        save_path: str,
        download_started_at: Optional[float],
    ):
        """Delete a single final-output file, but only if it's safe.

        Safety rules (C29):
        - Must be a regular file directly inside save_path.
        - If we know when the download started, the file's mtime must not
        predate that by more than a small grace window (5s) — this
        prevents deleting a pre-existing file with the same name.
        """
        try:
            real_save = Path(save_path).resolve()
            real_file = Path(file_path).resolve()
        except (OSError, RuntimeError) as e:
            print(f"⚠️ [Worker] Cannot resolve paths for delete: {e}")
            return

        if real_file.parent != real_save:
            print(f"⚠️ [Worker] Refusing to delete outside save_path: {real_file}")
            return
        if not real_file.exists():
            return
        if real_file.is_dir():
            print(f"⚠️ [Worker] Refusing to rmtree directory: {real_file}")
            return

        if download_started_at is not None:
            try:
                mtime = real_file.stat().st_mtime
            except OSError:
                return
            # Grace window: yt-dlp may write the final file a few seconds
            # before we recorded 'created_at' (clock skew, save).
            if mtime < download_started_at - 5.0:
                print(
                    f"⚠️ [Worker] Refusing to delete older file "
                    f"(mtime={mtime:.0f} < start={download_started_at:.0f}): "
                    f"{real_file.name}"
                )
                return

        try:
            real_file.unlink()
            print(f"🗑️ [Worker] Deleted: {real_file.name}")
        except OSError as e:
            print(f"⚠️ [Worker] Could not delete {real_file}: {e}")

    def cancel_video_download_without_delete(self, download_id: str):
        print(f"🗑️ [Worker] Cancelling Video download without delete: {download_id}")
        worker = None
        with self.video_lock:
            if download_id in self._video_pending:
                self._video_pending.remove(download_id)
            if download_id in self._size_pending:
                self._size_pending.remove(download_id)
            if download_id in self.video_workers:
                worker = self.video_workers[download_id]
                del self.video_workers[download_id]

        if worker and worker.is_running():
            worker.cancel()
            worker.wait(1000)

        with self.video_lock:
            if download_id in self.video_downloads:
                del self.video_downloads[download_id]
            self.video_gids.discard(download_id)
            if download_id in self._size_workers:
                try:
                    size_worker = self._size_workers.pop(download_id, None)
                    if size_worker is not None and size_worker.isRunning():
                        size_worker.stop_for_removal()
                except Exception as e:
                    print(f"⚠️ [Worker] Could not stop size worker: {e}")

        self._drain_size_pending()
        self._schedule_video_downloads()
        print(f"🗑️ [Worker] Video download cancelled (files kept): {download_id}")

    def _on_video_progress(self, download_id: str, progress: int):
        try:
            progress = max(0, min(100, int(progress)))
        except (TypeError, ValueError):
            progress = 0
        with self.video_lock:
            if download_id in self.video_downloads:
                item = self.video_downloads[download_id]
                item["progress"] = progress
                total_size = int(item.get("total_size", 0) or 0)
                updates = {"progress": progress}
                if total_size > 0:
                    # A progress_details update normally ran just before this
                    # legacy signal with the exact byte count. Never replace
                    # it with the lossy percentage-derived estimate.
                    completed = max(
                        int(item.get("completed_bytes", 0) or 0),
                        int(total_size * progress / 100),
                    )
                    completed = min(completed, total_size)
                    item["completed_bytes"] = completed
                    updates["completed_bytes"] = completed
                self.store.update_video_download(download_id, updates, flush=False)
        self.video_progress.emit(download_id, progress)

    def _on_video_progress_details(
        self,
        download_id: str,
        total_bytes,
        completed_bytes,
        percent,
    ):
        try:
            total = int(total_bytes or 0)
        except (TypeError, ValueError):
            total = 0
        try:
            completed = int(completed_bytes or 0)
        except (TypeError, ValueError):
            completed = 0
        try:
            percent = max(0, min(100, int(percent or 0)))
        except (TypeError, ValueError):
            percent = 0

        size_changed = False
        updated = False
        with self.video_lock:
            item = self.video_downloads.get(download_id)
            if item is not None:
                updates = {}
                old_total = int(item.get("total_size", 0) or 0)
                if total > 0:
                    if total != old_total:
                        item["total_size"] = total
                        updates["total_size"] = total
                        size_changed = True
                    if not item.get("size_checked"):
                        item["size_checked"] = True
                        updates["size_checked"] = True
                elif old_total > 0:
                    total = old_total

                if total > 0:
                    completed = max(0, min(completed, total))
                    percent = max(0, min(100, int(completed * 100 / total)))
                    item["completed_bytes"] = completed
                    updates["completed_bytes"] = completed
                item["progress"] = percent
                updates["progress"] = percent
                self.store.update_video_download(
                    download_id, updates, flush=size_changed
                )
                updated = True

        if updated:
            self.video_progress_details.emit(
                download_id, total, completed, percent
            )

    def _on_video_status(self, download_id: str, status: str):
        with self.video_lock:
            if download_id in self.video_downloads:
                self.video_downloads[download_id]["status_text"] = status
        self.video_status.emit(download_id, status)

    def _on_video_speed(self, download_id: str, speed: str, eta: str):
        with self.video_lock:
            if download_id in self.video_downloads:
                self.video_downloads[download_id]["speed"] = speed
                self.video_downloads[download_id]["eta"] = eta
        self.video_speed.emit(download_id, speed, eta)

    def _on_video_finished(
        self,
        download_id: str,
        success: bool,
        message: str,
        source=None,
    ):
        print(
            f"🎬 [Worker] Video download finished: {download_id} - Success: {success} - Message: {message}"
        )
        is_cancel = "cancel" in (message or "").lower()
        stale = False
        with self.video_lock:
            current = self.video_workers.get(download_id)
            if source is not None and current is not None and current is not source:
                # A newer worker owns this download now; an old worker's
                # late finished signal must not overwrite its state.
                stale = True
            else:
                if download_id in self._video_pending:
                    self._video_pending.remove(download_id)
                if download_id in self._size_pending:
                    self._size_pending.remove(download_id)
                if current is source or source is None:
                    if download_id in self.video_workers:
                        del self.video_workers[download_id]
                if is_cancel:
                    if download_id in self.video_downloads:
                        del self.video_downloads[download_id]
                    self.video_gids.discard(download_id)
                else:
                    item = self.video_downloads.get(download_id)
                    if item is not None:
                        if success:
                            item["status"] = "completed"
                            item["progress"] = 100
                            total = int(item.get("total_size", 0) or 0)
                            completed = int(item.get("completed_bytes", 0) or 0)
                            if total <= 0:
                                worker_size = int(
                                    getattr(source, "final_size", 0) or 0
                                )
                                if worker_size > 0:
                                    total = worker_size
                                    item["total_size"] = total
                            if total <= 0 and completed > 0:
                                total = completed
                                item["total_size"] = total
                            if total > 0:
                                item["completed_bytes"] = total
                            item["completed_at"] = datetime.now().isoformat()
                            item["error_message"] = ""
                            self.store.update_video_download(
                                download_id,
                                {
                                    "status": "completed",
                                    "progress": 100,
                                    "total_size": item.get("total_size", 0),
                                    "completed_bytes": item.get("completed_bytes", 0),
                                    "completed_at": item["completed_at"],
                                    "error_message": "",
                                },
                            )
                        else:
                            item["status"] = "error"
                            item["error_message"] = message
                            self.store.update_video_download(
                                download_id,
                                {
                                    "status": "error",
                                    "error_message": message,
                                },
                            )
                    self.video_gids.discard(download_id)

        if stale:
            return
        if is_cancel:
            self._schedule_video_downloads()
            return

        self.video_finished.emit(download_id, success, message)
        # Free-slot scheduling: start the next eligible item automatically.
        self._schedule_video_downloads()

    def _video_slot_limit(self, item: dict) -> int:
        """Max simultaneous Video downloads for the queue `item` belongs to.

        Follows the queue's own "Max Concurrent" setting, the same rule aria2
        applies to normal downloads. Direct Downloads (no real queue) keep
        the fixed fallback cap.
        """
        queue_name = (item or {}).get("queue_id")
        if queue_name and queue_name != "__direct__":
            for q in self.store.queues:
                if q.name == queue_name:
                    if q.max_concurrent > 0:
                        return q.max_concurrent
                    break
        return self.MAX_PARALLEL_VIDEO_DOWNLOADS

    def _video_slot_free(self, download_id: str) -> bool:
        """True if `download_id` may start now. Caller must hold video_lock.

        A registered worker reserves its queue slot even if its thread has
        not entered run() yet, which prevents two near-simultaneous starts
        from both seeing a free slot. Only downloads of the same queue
        compete for its slots, so a busy queue never blocks another one.
        """
        item = self.video_downloads.get(download_id) or {}
        queue_name = item.get("queue_id")
        active = sum(
            1
            for wid in self.video_workers
            if (self.video_downloads.get(wid) or {}).get("queue_id") == queue_name
        )
        return active < self._video_slot_limit(item)

    def _ordered_video_download_ids(self):
        """All Video download ids in queue/chronological insertion order."""
        ordered = []
        seen = set()
        for q in self.store.queues:
            for did in q.downloads:
                if did in self.video_downloads and did not in seen:
                    ordered.append(did)
                    seen.add(did)
        for did in list(self.video_downloads.keys()):
            if did not in seen:
                ordered.append(did)
                seen.add(did)
        return ordered

    def _schedule_video_downloads(self):
        """Fill every queue's free Video slots in insertion order.

        Safe to call repeatedly and concurrently: candidates are reserved in
        ``video_workers`` while holding ``video_lock`` before any worker is
        started. Newly added active items, finished/errored/cancelled workers
        and size-fetch completions all funnel through here, so no full-queue
        restart is ever needed.
        """
        fetch_sizes = []
        workers_to_start = []
        error_finishes = []

        with self.video_lock:
            # Drop stale pending entries and preserve insertion order.
            clean_pending = []
            for did in self._video_pending:
                item = self.video_downloads.get(did)
                if (
                    item is not None
                    and item.get("status") == "downloading"
                    and did not in self.video_workers
                    and did not in clean_pending
                ):
                    clean_pending.append(did)
            self._video_pending = clean_pending

            active_by_queue = {}
            for wid in self.video_workers:
                qname = (self.video_downloads.get(wid) or {}).get("queue_id")
                active_by_queue[qname] = active_by_queue.get(qname, 0) + 1

            blocked_queues = set()
            for did in self._ordered_video_download_ids():
                item = self.video_downloads.get(did)
                if item is None or item.get("status") != "downloading":
                    continue
                if did in self.video_workers:
                    continue

                qname = item.get("queue_id")
                limit = self._video_slot_limit(item)
                active = active_by_queue.get(qname, 0)

                total_size = int(item.get("total_size", 0) or 0)
                size_ready = total_size > 0 or bool(item.get("size_checked"))
                if not size_ready and (
                    did not in self._size_workers
                    and did not in self._size_pending
                    and did not in fetch_sizes
                ):
                    # Metadata fetching has its own bounded pool, so resolve
                    # sizes for waiting queue items too instead of showing
                    # "Getting size..." until a download slot frees up.
                    fetch_sizes.append(did)

                if active >= limit or qname in blocked_queues:
                    if did not in self._video_pending:
                        self._video_pending.append(did)
                    continue

                if not size_ready:
                    # Keep strict queue order: later items in this queue wait
                    # until this item's metadata resolves.
                    if did not in self._video_pending:
                        self._video_pending.append(did)
                    blocked_queues.add(qname)
                    continue

                try:
                    worker = self._create_video_worker(did, item)
                except Exception as e:
                    item["status"] = "error"
                    item["error_message"] = str(e)
                    self.store.update_video_download(
                        did,
                        {"status": "error", "error_message": str(e)},
                    )
                    error_finishes.append((did, False, str(e)))
                    continue

                # Reserve before releasing the lock so a concurrent scheduler
                # cannot start a duplicate worker.
                self.video_workers[did] = worker
                if did in self._video_pending:
                    self._video_pending.remove(did)
                item["status"] = "downloading"
                self.store.update_video_status(did, "downloading")
                active_by_queue[qname] = active + 1
                workers_to_start.append((did, worker))

        for did in fetch_sizes:
            self._fetch_video_size(did)

        for did, worker in workers_to_start:
            # It may have been paused/cancelled between reservation and
            # start. Never launch a worker that no longer owns the item.
            with self.video_lock:
                item = self.video_downloads.get(did)
                if (
                    self.video_workers.get(did) is not worker
                    or item is None
                    or item.get("status") != "downloading"
                ):
                    if self.video_workers.get(did) is worker:
                        self.video_workers.pop(did, None)
                    continue
            self.video_status.emit(did, "downloading")
            try:
                print(f"▶️ [START] Calling worker.start() for {did}")
                worker.start()
            except Exception as e:
                with self.video_lock:
                    if self.video_workers.get(did) is worker:
                        self.video_workers.pop(did, None)
                self._on_video_finished(did, False, f"Could not start: {e}", worker)

        for did, success, message in error_finishes:
            self.video_finished.emit(did, success, message)

    def _start_next_pending_video(self):
        """Compatibility entry point: fill free queue slots now."""
        self._schedule_video_downloads()

    def _drain_size_pending(self):
        """Start waiting size/metadata fetches while there are free slots."""
        while True:
            nxt = None
            with self.video_lock:
                while self._size_pending:
                    cand = self._size_pending.pop(0)
                    item = self.video_downloads.get(cand)
                    if (
                        item is None
                        or int(item.get("total_size", 0) or 0) > 0
                        or item.get("size_checked")
                        or cand in self._size_workers
                    ):
                        continue
                    if len(self._size_workers) >= self.MAX_PARALLEL_SIZE_FETCHES:
                        self._size_pending.insert(0, cand)
                        return
                    nxt = cand
                    break
                if nxt is None:
                    return
            self._fetch_video_size(nxt)

    def _stop_all_video_downloads(self):
        # Take a snapshot of the workers under the lock, then cancel them
        # OUTSIDE the lock. cancel() calls self.wait() internally, so
        # holding video_lock across it would block any other thread that
        # needs the lock (and, since this is called from the UI thread via
        # quit_app -> worker.stop(), it would freeze the whole UI).
        with self.video_lock:
            workers_snapshot = list(self.video_workers.items())
            self.video_workers.clear()
            self._video_pending.clear()
            self._size_pending.clear()
            self._size_finishing.clear()

        for download_id, worker in workers_snapshot:
            try:
                if worker.is_running():
                    worker.cancel()
            except Exception as e:
                print(f"⚠️ Error cancelling Video worker {download_id[:8]}: {e}")
            with self.video_lock:
                if download_id in self.video_downloads:
                    self.video_downloads[download_id]["status"] = "paused"
                    self.store.update_video_status(download_id, "paused")

    def _stop_all_size_workers(self):
        for download_id, worker in list(self._size_workers.items()):
            try:
                if worker.isRunning():
                    worker.stop_for_removal()
            except Exception as e:
                print(f"⚠️ [Worker] Could not stop size worker {download_id[:8]}: {e}")
        self._size_workers.clear()
