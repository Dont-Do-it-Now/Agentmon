"""Windows 네이티브 파일 변경 감시와 파일 내용 캐시."""

from __future__ import annotations

import ctypes
import fnmatch
import glob
import os
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from ctypes import wintypes

from .metrics import METRICS


@dataclass
class _File:
    path: str
    size: int
    mtime_ns: int


@dataclass
class _Jsonl:
    identity: tuple[int, int] | None = None
    offset: int = 0
    pending: bytes = b""
    records: list = None

    def __post_init__(self) -> None:
        if self.records is None:
            self.records = []


class FileWatchManager:
    """ReadDirectoryChangesW 기반 공통 파일 인덱스.

    이벤트는 인덱스에 즉시 병합하고, 30초마다 저빈도 재색인으로 유실을 보완한다.
    """

    _NOTIFY = 0x00000001 | 0x00000002 | 0x00000004 | 0x00000010
    _ACTIONS = {1: "add", 2: "remove", 3: "replace", 4: "rename_old", 5: "rename_new"}
    _INVALID = ctypes.c_void_p(-1).value
    _MAX_FILES = 10000
    _MAX_CONTENT_CACHE = 4096
    _CACHE_DAYS = 30
    _RESCAN_SEC = 300

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._files: dict[str, _File] = {}
        self._roots: dict[str, set[str]] = {}
        self._patterns: set[str] = set()
        self._jsonl: dict[tuple[str, str], _Jsonl] = {}
        self._generation: dict[str, int] = defaultdict(int)
        self._threads: list[threading.Thread] = []
        self._started = False
        self._last_rescan = 0.0

    @staticmethod
    def _root(pattern: str) -> str:
        normalized = os.path.abspath(pattern).replace("/", os.sep)
        wildcard = min((i for i in (normalized.find("*"), normalized.find("?")) if i >= 0), default=-1)
        prefix = normalized[:wildcard] if wildcard >= 0 else normalized
        root = prefix[:prefix.rfind(os.sep)] if wildcard >= 0 else os.path.dirname(prefix)
        return root.rstrip(os.sep) or os.path.abspath(os.sep)

    def register(self, pattern: str) -> None:
        pattern = os.path.abspath(pattern).replace("/", os.sep)
        root = self._root(pattern)
        with self._lock:
            if pattern in self._patterns:
                return
            self._patterns.add(pattern)
            self._roots.setdefault(root, set()).add(pattern)
            self._scan_root(root, {pattern})
            if not self._started:
                self._started = True
                for watched_root in self._roots:
                    t = threading.Thread(target=self._watch_root, args=(watched_root,),
                                         name=f"agentmon-watch-{len(self._threads)}", daemon=True)
                    self._threads.append(t)
                    t.start()

    def _scan_root(self, root: str, patterns: set[str] | None = None) -> None:
        METRICS.add("file_scans")
        if not os.path.isdir(root):
            return
        seen: set[str] = set()
        paths = (path for pattern in (patterns or set())
                 for path in glob.iglob(pattern, recursive=True))
        for raw_path in paths:
            path = os.path.abspath(raw_path)
            if not os.path.isfile(path):
                continue
            try:
                st = os.stat(path)
            except OSError:
                continue
            seen.add(path)
            self._files[path] = _File(path, st.st_size, st.st_mtime_ns)
        for path in [p for p in self._files if p.startswith(root + os.sep) and p not in seen]:
            self._files.pop(path, None)

    def _rescan_if_due(self) -> None:
        now = time.monotonic()
        if now - self._last_rescan < self._RESCAN_SEC:
            return
        with self._lock:
            if now - self._last_rescan < self._RESCAN_SEC:
                return
            for root, patterns in self._roots.items():
                self._scan_root(root, patterns)
            self._prune_locked(time.time())
            self._last_rescan = now

    def _prune_locked(self, now: float) -> None:
        cutoff_ns = int((now - self._CACHE_DAYS * 86400) * 1_000_000_000)
        stale = [p for p, item in self._files.items()
                 if item.mtime_ns < cutoff_ns]
        for path in stale:
            self._files.pop(path, None)
        if len(self._files) > self._MAX_FILES:
            old = sorted(self._files.values(), key=lambda item: item.mtime_ns)
            for item in old[:len(self._files) - self._MAX_FILES]:
                self._files.pop(item.path, None)
        if len(self._jsonl) > self._MAX_CONTENT_CACHE:
            keep = set(self._files)
            for key in list(self._jsonl):
                if key[0] not in keep:
                    self._jsonl.pop(key, None)

    def _apply(self, root: str, action: str, name: str) -> None:
        METRICS.add("file_events")
        path = os.path.abspath(os.path.join(root, name))
        with self._lock:
            if action in ("remove", "rename_old"):
                self._files.pop(path, None)
                self._generation[path] += 1
                return
            try:
                st = os.stat(path)
            except OSError:
                return
            old = self._files.get(path)
            self._files[path] = _File(path, st.st_size, st.st_mtime_ns)
            if action in ("add", "replace", "rename_new") or (old and st.st_size < old.size):
                self._generation[path] += 1

    def _watch_root(self, root: str) -> None:
        kernel = ctypes.windll.kernel32
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.ReadDirectoryChangesW.argtypes = [
            wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, wintypes.BOOL,
            wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID, wintypes.LPVOID,
        ]
        kernel.ReadDirectoryChangesW.restype = wintypes.BOOL
        handle = kernel.CreateFileW(root, 0x0001, 0x00000007, None, 3, 0x02000000, None)
        if not handle or handle == self._INVALID:
            return
        buf = ctypes.create_string_buffer(64 * 1024)
        try:
            while True:
                returned = wintypes.DWORD()
                ok = kernel.ReadDirectoryChangesW(handle, buf, len(buf), True, self._NOTIFY,
                                                  ctypes.byref(returned), None, None)
                if not ok:
                    return
                offset = 0
                while offset < returned.value:
                    next_offset = int.from_bytes(buf[offset:offset + 4], "little")
                    action = int.from_bytes(buf[offset + 4:offset + 8], "little")
                    length = int.from_bytes(buf[offset + 8:offset + 12], "little")
                    name = bytes(buf[offset + 12:offset + 12 + length]).decode("utf-16-le", "ignore")
                    self._apply(root, self._ACTIONS.get(action, ""), name)
                    if not next_offset:
                        break
                    offset += next_offset
        finally:
            kernel.CloseHandle(handle)

    def files(self, pattern: str, cutoff: float | None = None) -> list[str]:
        self.register(pattern)
        self._rescan_if_due()
        normalized = os.path.abspath(pattern).replace("\\", "/").lower()
        with self._lock:
            out = []
            for path, item in self._files.items():
                if fnmatch.fnmatch(path.replace("\\", "/").lower(), normalized):
                    if cutoff is None or item.mtime_ns / 1_000_000_000 >= cutoff:
                        out.append(path)
            return sorted(out)

    def read_jsonl(self, path: str, parser: Callable[[str], object], key: str = "") -> list:
        cache_key = (os.path.abspath(path), key or getattr(parser, "__qualname__", repr(parser)))
        with self._lock:
            state = self._jsonl.setdefault(cache_key, _Jsonl())
            generation = self._generation[path]
        try:
            st = os.stat(path)
            identity = (st.st_dev, st.st_ino)
            if state.identity != identity or st.st_size < state.offset or generation:
                state.identity = identity
                state.offset = 0
                state.pending = b""
                state.records.clear()
                self._generation[path] = 0
            with open(path, "rb") as fp:
                METRICS.add("file_reads")
                fp.seek(state.offset)
                data = state.pending + fp.read()
                state.offset = fp.tell()
            lines = data.splitlines(keepends=True)
            state.pending = lines.pop() if lines and not lines[-1].endswith((b"\n", b"\r")) else b""
            for raw in lines:
                METRICS.add("jsonl_lines")
                try:
                    value = parser(raw.decode("utf-8", "ignore"))
                except (ValueError, TypeError, UnicodeError):
                    continue
                if value is not None:
                    state.records.extend(value if isinstance(value, list) else [value])
            return state.records
        except OSError:
            return state.records

    def read_tail_cached(self, path: str, reader: Callable[[list[str]], object], size: int = 131072):
        key = (os.path.abspath(path), f"tail:{size}")
        with self._lock:
            state = self._jsonl.setdefault(key, _Jsonl())
        try:
            st = os.stat(path)
            marker = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
            if state.identity == marker:
                return state.records[0] if state.records else None
            with open(path, "rb") as fp:
                METRICS.add("file_reads")
                fp.seek(max(0, st.st_size - size))
                lines = fp.read().decode("utf-8", "ignore").splitlines()
            value = reader(lines)
            state.identity = marker
            state.records[:] = [value]
            return value
        except OSError:
            return None


WATCH = FileWatchManager()
