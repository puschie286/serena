# SPDX-License-Identifier: GPL-3.0-or-later

import logging
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, suppress
from importlib import import_module
from typing import Any, Self, cast

if sys.platform == "win32":
    try:
        # pywin32 exposes its native bindings dynamically and may be absent from the installation
        pywintypes = cast(Any, import_module("pywintypes"))
        win32api: Any = import_module("win32api")
        win32con: Any = import_module("win32con")
        win32event: Any = import_module("win32event")
        win32file: Any = import_module("win32file")
        winerror: Any = import_module("winerror")
        ntsecuritycon: Any = import_module("ntsecuritycon")
    except ImportError:
        _AVAILABLE = False
    else:
        _AVAILABLE = True
else:
    _AVAILABLE = False

log = logging.getLogger(__name__)


class WindowsFileChangeSource:
    """Nonblocking directory change notifications from local NTFS.

    Use :meth:`try_create` to open a source. The caller serializes :meth:`drain` and :meth:`close`.
    """

    def __init__(self, project_root: str) -> None:
        # retain the directory identity because the watcher does not report moves of the root itself
        self._project_root = project_root
        self._root_stat = os.stat(project_root)
        self._buffer = win32file.AllocateReadBuffer(64 * 1024)
        self._overlapped = pywintypes.OVERLAPPED()
        self._closed = False
        self._read_pending = False

        # keep the native read's issuing thread alive between calls
        with ExitStack() as cleanup:
            self._issuer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="WindowsFileChangeSource")
            cleanup.callback(self._issuer.shutdown)
            self._event = win32event.CreateEvent(None, True, False, None)
            cleanup.callback(self._event.Close)
            self._overlapped.hEvent = self._event
            self._handle = win32file.CreateFile(
                project_root,
                ntsecuritycon.FILE_LIST_DIRECTORY,
                win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE,
                None,
                win32con.OPEN_EXISTING,
                win32con.FILE_FLAG_BACKUP_SEMANTICS | win32con.FILE_FLAG_OVERLAPPED,
                None,
            )
            cleanup.callback(self._handle.Close)
            cleanup.callback(self._cancel_pending_read)
            self._arm()
            self._cleanup = cleanup.pop_all()

    @classmethod
    def try_create(cls, project_root: str) -> Self | None:
        """Open a watch on a local fixed NTFS volume, if available."""
        if not _AVAILABLE:
            return None
        try:
            volume = win32file.GetVolumePathName(project_root)
            if win32file.GetDriveType(volume) != win32con.DRIVE_FIXED or win32api.GetVolumeInformation(volume)[-1] != "NTFS":
                return None
            return cls(project_root)
        except (OSError, pywintypes.error):
            log.debug("Unable to watch directory %s", project_root, exc_info=True)
            return None

    def _arm(self) -> None:
        self._issuer.submit(self._issue_read).result()

    def _issue_read(self) -> None:
        watch_filter = (
            win32con.FILE_NOTIFY_CHANGE_FILE_NAME
            | win32con.FILE_NOTIFY_CHANGE_DIR_NAME
            | win32con.FILE_NOTIFY_CHANGE_LAST_WRITE
            | win32con.FILE_NOTIFY_CHANGE_SIZE
        )
        win32file.ReadDirectoryChangesW(self._handle, self._buffer, True, watch_filter, self._overlapped)
        self._read_pending = True

    def drain(self) -> list[str] | None:
        """Read queued project-relative paths, or return ``None`` if a full scan is needed."""
        if self._closed:
            return None

        # discard detached watches, which can still be active on a directory's former identity
        try:
            root_unchanged = os.path.samestat(self._root_stat, os.stat(self._project_root))
        except OSError:
            root_unchanged = False
        if not root_unchanged:
            self.close()
            return None

        paths: list[str] = []
        overflowed = False
        while True:
            try:
                byte_count = win32file.GetOverlappedResult(self._handle, self._overlapped, False)
            except pywintypes.error as exc:
                if exc.winerror == winerror.ERROR_IO_INCOMPLETE:
                    return None if overflowed else paths
                self._read_pending = False
                if exc.winerror != winerror.ERROR_NOTIFY_ENUM_DIR:
                    log.debug("Directory watch failed for %s", self._project_root, exc_info=True)
                    self.close()
                    return None
                byte_count = 0

            # re-arm on the same handle, which retains changes between reads
            self._read_pending = False
            if byte_count:
                paths.extend(path for _, path in win32file.FILE_NOTIFY_INFORMATION(self._buffer, byte_count))
            else:
                overflowed = True
            try:
                self._arm()
            except pywintypes.error:
                log.debug("Unable to re-arm directory watch for %s", self._project_root, exc_info=True)
                self.close()
                return None

    def close(self) -> None:
        """Cancel any outstanding read and release its handles after completion."""
        if self._closed:
            return
        self._closed = True
        self._cleanup.close()

    def _cancel_pending_read(self) -> None:
        self._issuer.submit(self._cancel_read_on_issuer).result()

    def _cancel_read_on_issuer(self) -> None:
        # CancelIo only cancels requests made by the calling thread.
        if not self._read_pending:
            return
        try:
            win32file.CancelIo(self._handle)
        except pywintypes.error:
            log.debug("Unable to cancel directory watch for %s", self._project_root, exc_info=True)
        with suppress(pywintypes.error):
            win32file.GetOverlappedResult(self._handle, self._overlapped, True)
