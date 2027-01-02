"""Windows 네이티브 파일 변경 감시와 파일 내용 캐시."""

from __future__ import annotations

import ctypes
import fnmatch
import glob
import os
import re
from functools import lru_cache
import stat
import threading
import time
from dataclasses import dataclass, field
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
    generation: int = 0
    mtime_ns: int = 0
    retention_days: int | None = None
    offset: int = 0
    pending: bytes = b""
    records: list = None
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self) -> None:
        if self.records is None:
            self.records = []


def _read_observed_bytes(stream, length: int, observed: os.stat_result) -> bytes | None:
    """Reject a short read or different file generation before parsing."""
    data = stream.read(length)
    if len(data) != length:
        return None
    opened = os.fstat(stream.fileno())
    if (opened.st_dev != observed.st_dev or opened.st_ino != observed.st_ino
            or opened.st_size < observed.st_size
            or (opened.st_size == observed.st_size and opened.st_mtime_ns != observed.st_mtime_ns)):
        return None
    # Growth on the same descriptor is allowed: only the observed prefix
    # was read, and the next call will process the appended bytes.
    return data


class _GlobSearchBudgetExceeded(Exception):
    pass


def _match_glob_states(parts: list[str], tokens: list[str]) -> bool:
    """Bound backtracking and avoid recursion for deep or ambiguous globs."""
    pending = [(0, 0)]
    visited: set[tuple[int, int]] = set()
    while pending:
        p, t = pending.pop()
        state = (p, t)
        if state in visited:
            continue
        visited.add(state)
        if t == len(tokens):
            if p == len(parts):
                return True
            continue
        token = tokens[t]
        if token == "**":
            if p < len(parts) and not parts[p].startswith("."):
                pending.append((p + 1, t))
            pending.append((p, t + 1))
        elif (p < len(parts)
              and (not parts[p].startswith(".") or token.startswith("."))
              and fnmatch.fnmatchcase(parts[p], token)):
            pending.append((p + 1, t + 1))
    return False


class FileWatchManager:
    """ReadDirectoryChangesW 기반 공통 파일 인덱스.

    이벤트는 인덱스에 즉시 병합하고, 5분마다 재색인으로 유실을 보완한다.
    """

    _NOTIFY = 0x00000001 | 0x00000002 | 0x00000004 | 0x00000008 | 0x00000010
    _ACTIONS = {1: "add", 2: "remove", 3: "modify", 4: "rename_old", 5: "rename_new"}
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
        self._generation: dict[str, int] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._last_rescan = time.monotonic()

    @staticmethod
    def _root(pattern: str) -> str:
        normalized = os.path.abspath(pattern).replace("/", os.sep)
        wildcard = min((i for i in (normalized.find("*"), normalized.find("?")) if i >= 0), default=-1)
        prefix = normalized[:wildcard] if wildcard >= 0 else normalized
        root = prefix[:prefix.rfind(os.sep)] if wildcard >= 0 else os.path.dirname(prefix)
        return root.rstrip(os.sep) or os.path.abspath(os.sep)

    @staticmethod
    @lru_cache(maxsize=128)
    def _pattern_regex(pattern: str) -> re.Pattern[str] | None:
        """Compile common session globs into a separator-aware matcher."""
        parts = pattern.replace("\\", "/").lower().split("/")
        # Bracket classes use the component matcher below rather than a
        # second implementation of fnmatch's character-class syntax.
        if any("[" in part for part in parts) or parts[-1] == "**":
            return None
        expression = []
        for index, part in enumerate(parts):
            if part == "**":
                expression.append(r"(?:[^./][^/]*/)*")
            else:
                if part and not part.startswith("."):
                    expression.append(r"(?!\.)")
                expression.extend("[^/]*" if char == "*" else "[^/]" if char == "?" else re.escape(char)
                                  for char in part)
                if index < len(parts) - 1:
                    expression.append("/")
        return re.compile("".join(expression))

    @classmethod
    def _matches(cls, path: str, pattern: str) -> bool:
        """Match recursive glob components without letting '*' cross directories."""
        normalized = path.replace("\\", "/").lower()
        if (compiled := cls._pattern_regex(pattern)) is not None:
            return compiled.fullmatch(normalized) is not None

        # Uncommon bracket-class patterns still use fnmatch on single
        # components, preserving standard glob behavior without '/' matches.
        tokens = pattern.replace("\\", "/").lower().split("/")
        parts = normalized.split("/")

        recursive = tokens.count("**")
        if recursive > 128:
            return _match_glob_states(parts, tokens)
        budget = 128 if recursive > 1 else None

        def match(p: int, t: int) -> bool:
            nonlocal budget
            while t < len(tokens):
                token = tokens[t]
                if token == "**":
                    while p <= len(parts):
                        if budget is not None:
                            if budget == 0:
                                raise _GlobSearchBudgetExceeded
                            budget -= 1
                        if match(p, t + 1):
                            return True
                        if p == len(parts) or parts[p].startswith("."):
                            return False
                        p += 1
                    return False
                if p == len(parts) or (parts[p].startswith(".") and not token.startswith(".")):
                    return False
                if not fnmatch.fnmatchcase(parts[p], token):
                    return False
                p += 1
                t += 1
            return p == len(parts)

        try:
            return match(0, 0)
        except _GlobSearchBudgetExceeded:
            # The usual greedy path is cheap. Ambiguous recurring patterns
            # switch to a unique-state search before backtracking explodes.
            return _match_glob_states(parts, tokens)

    def register(self, pattern: str) -> None:
        pattern = os.path.abspath(pattern).replace("/", os.sep)
        root = self._root(pattern)
        with self._lock:
            if pattern in self._patterns:
                return
            self._patterns.add(pattern)
            self._roots.setdefault(root, set()).add(pattern)
            self._scan_root(root, self._roots[root])
            self._start_watcher(root)

    def _start_watcher(self, root: str) -> None:
        watcher = self._threads.get(root)
        if watcher is not None and watcher.is_alive():
            return
        if os.path.isdir(root):
            watcher = threading.Thread(target=self._watch_root, args=(root,),
                                       name="agentmon-file-watch", daemon=True)
            self._threads[root] = watcher
            watcher.start()

    def _scan_root(self, root: str, patterns: set[str] | None = None) -> None:
        METRICS.add("file_scans")
        if not patterns or not os.path.isdir(root):
            return
        seen: set[str] = set()
        paths = (path for pattern in patterns
                 for path in glob.iglob(pattern, recursive=True))
        for raw_path in paths:
            path = os.path.abspath(raw_path)
            try:
                st = os.stat(path)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            seen.add(path)
            self._files[path] = _File(path, st.st_size, st.st_mtime_ns)
        # Different registrations can share a parent directory. This scan
        # only knows the files matching its own complete set of patterns;
        # unrelated nested indexes must survive until their own scan.
        for path in [p for p in self._files if p not in seen
                     and any(self._matches(p, pattern) for pattern in patterns)]:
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
                self._start_watcher(root)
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
        # Usage readers only scan logs modified within their declared window.
        # Retire expired parsed results without evicting any active working set.
        missing: set[str] = set()
        unindexed_mtime: dict[str, int] = {}
        # Tail readers also hold cached text but have no incremental generation
        # entry. Check every unindexed cached path once, including aged-out files.
        cached_paths = {key[0] for key in self._jsonl}
        for path in cached_paths - self._files.keys():
            try:
                unindexed_mtime[path] = os.stat(path).st_mtime_ns
            except FileNotFoundError:
                missing.add(path)
            except OSError:
                pass  # a transient access error is not proof of deletion
        for key, state in list(self._jsonl.items()):
            item = self._files.get(key[0])
            modified = item.mtime_ns if item is not None else unindexed_mtime.get(key[0])
            if key[0] in missing or (
                modified is not None and state.retention_days is not None
                and modified < int((now - state.retention_days * 86400) * 1_000_000_000)
            ):
                self._jsonl.pop(key, None)
        if len(self._jsonl) > self._MAX_CONTENT_CACHE:
            keep = set(self._files)
            for key in list(self._jsonl):
                if key[0] not in keep:
                    self._jsonl.pop(key, None)
        cached_paths = {key[0] for key in self._jsonl}
        for path in self._generation.keys() - cached_paths:
            del self._generation[path]

    def _apply(self, root: str, action: str, name: str) -> None:
        METRICS.add("file_events")
        path = os.path.abspath(os.path.join(root, name))
        with self._lock:
            if action in ("remove", "rename_old"):
                self._files.pop(path, None)
                if path in self._generation:
                    self._generation[path] += 1
                return
            # Only indexed session patterns compete for the file budget. Cached
            # readers still need replacement notifications even outside the patterns.
            replaced = action in ("add", "rename_new")
            if replaced and path in self._generation:
                self._generation[path] += 1
            if not any(self._matches(path, pattern) for pattern in self._roots.get(root, ())):
                return
            try:
                st = os.stat(path)
            except OSError:
                return
            if not stat.S_ISREG(st.st_mode):
                return
            old = self._files.get(path)
            self._files[path] = _File(path, st.st_size, st.st_mtime_ns)
            if path in self._generation and (
                not replaced and old and st.st_size < old.size
            ):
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
        pattern = os.path.abspath(pattern)
        with self._lock:
            compiled = self._pattern_regex(pattern)
            if compiled is None:
                matches = lambda path: self._matches(path, pattern)
            else:
                # Resolve the cached regex once per query rather than for
                # every candidate path; same separator/case normalization.
                matches = lambda path: compiled.fullmatch(path.replace("\\", "/").lower()) is not None
            if cutoff is None:
                return sorted(path for path in self._files if matches(path))
            # Usage queries only consider recent logs. Avoid matching
            # expired index entries against the recursive glob.
            return sorted(
                path for path, item in self._files.items()
                if item.mtime_ns / 1_000_000_000 >= cutoff and matches(path)
            )

    def read_jsonl(self, path: str, parser: Callable[[str], object], key: str = "",
                   retention_days: int | None = None) -> list:
        path = os.path.abspath(path)
        cache_key = (path, key or getattr(parser, "__qualname__", repr(parser)))
        with self._lock:
            state = self._jsonl.get(cache_key)
            if state is None:
                state = self._jsonl[cache_key] = _Jsonl()
            state.retention_days = retention_days
        with state.lock:
            with self._lock:
                generation = self._generation.setdefault(path, 0)
            try:
                st = os.stat(path)
                identity = (st.st_dev, st.st_ino)
                replaced = (
                    state.identity != identity or state.generation != generation
                    or st.st_size < state.offset
                    or (st.st_size == state.offset and state.mtime_ns != st.st_mtime_ns)
                )
                offset = 0 if replaced else state.offset
                if not replaced and st.st_size == offset:
                    return state.records
                with open(path, "rb") as fp:
                    METRICS.add("file_reads")
                    fp.seek(offset)
                    data = _read_observed_bytes(fp, st.st_size - offset, st)
                    if data is None:
                        return state.records
                    next_offset = fp.tell()
                data = (b"" if replaced else state.pending) + data
                lines = data.splitlines(keepends=True)
                pending = lines.pop() if lines and not lines[-1].endswith((b"\n", b"\r")) else b""
                additions = []
                attempted = 0
                try:
                    for raw in lines:
                        attempted += 1
                        try:
                            value = parser(raw.decode("utf-8", "ignore"))
                        except (ValueError, TypeError, UnicodeError):
                            continue
                        if value is not None:
                            additions.extend(value if isinstance(value, list) else [value])
                finally:
                    # Publish the same attempted-record count once per read.
                    # Avoid acquiring the global metrics lock for each line,
                    # including parser failures and skipped malformed records.
                    if attempted:
                        METRICS.add("jsonl_lines", attempted)
                # Publish only after all records are parsed. A failed read or
                # parser leaves the previous offset and complete records intact.
                if replaced:
                    state.records = additions
                else:
                    state.records.extend(additions)
                state.offset = next_offset
                state.pending = pending
                state.identity = identity
                state.generation = generation
                state.mtime_ns = st.st_mtime_ns
                return state.records
            except OSError:
                return state.records

    def read_tail_cached(self, path: str, reader: Callable[[list[str]], object], size: int = 131072,
                         retention_days: int | None = None, *, reader_key: str = ""):
        # Readers may interpret the same tail bytes differently.
        key = (os.path.abspath(path), f"tail:{size}:{reader_key}" if reader_key else f"tail:{size}")
        with self._lock:
            state = self._jsonl.get(key)
            if state is None:
                state = self._jsonl[key] = _Jsonl()
            state.retention_days = retention_days
        with state.lock:
            with self._lock:
                generation = self._generation.setdefault(key[0], 0)
            try:
                st = os.stat(path)
                marker = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
                # Like incremental JSONL readers, tail caches invalidate
                # on replacement events even when filesystem metadata matches.
                if state.identity == marker and state.generation == generation:
                    return state.records[0] if state.records else None
                with open(path, "rb") as fp:
                    METRICS.add("file_reads")
                    # Honor the observed tail budget even if a writer appends
                    # a large batch after stat. A changed marker triggers the
                    # next read rather than expanding this snapshot.
                    length = min(max(0, size), st.st_size)
                    fp.seek(st.st_size - length)
                    data = _read_observed_bytes(fp, length, st)
                    if data is None:
                        return None
                    lines = data.decode("utf-8", "ignore").splitlines()
                value = reader(lines)
                state.identity = marker
                state.generation = generation
                state.records[:] = [value]
                return value
            except FileNotFoundError:
                with self._lock:
                    if self._jsonl.get(key) is state:
                        self._jsonl.pop(key, None)
                return None
            except OSError:
                return None



WATCH = FileWatchManager()
