import json
import os
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import unittest
from pathlib import Path
from unittest.mock import patch

from agents.watch import FileWatchManager

class WatchCacheTests(unittest.TestCase):
    def test_concurrent_jsonl_read_waits_for_complete_parse(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "fixture.jsonl")
            path.write_text('{"id": 1}\n', encoding="utf-8")
            manager = FileWatchManager()
            entered, release, second_started = threading.Event(), threading.Event(), threading.Event()

            def parse(raw):
                entered.set()
                if not release.wait(5):
                    raise AssertionError("parser release timed out")
                return json.loads(raw)

            def second_read():
                second_started.set()
                return manager.read_jsonl(str(path), parse, key="fixture")

            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(manager.read_jsonl, str(path), parse, "fixture")
                self.assertTrue(entered.wait(5))
                second = pool.submit(second_read)
                try:
                    self.assertTrue(second_started.wait(5))
                    with self.assertRaises(TimeoutError):
                        second.result(timeout=0.15)
                finally:
                    release.set()
                self.assertEqual(first.result(timeout=5), [{"id": 1}])
                self.assertEqual(second.result(timeout=5), [{"id": 1}])

    def test_jsonl_replacement_between_stat_and_open_cannot_merge_generations(self):
        import builtins
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "fixture.jsonl")
            replacement = Path(d, "replacement.jsonl")
            path.write_text('{"id": 1}\n')
            manager = FileWatchManager()
            self.assertEqual(manager.read_jsonl(str(path), json.loads, "fixture"), [{"id": 1}])
            with path.open("a") as f:
                f.write('{"id": 2}\n')
            replacement.write_text('{"id": 3}\n{"id": 4}\n')
            original_open = builtins.open
            swapped = False
            def swap_before_open(name, *args, **kwargs):
                nonlocal swapped
                if Path(name) == path and not swapped:
                    swapped = True
                    os.replace(replacement, path)
                return original_open(name, *args, **kwargs)
            with patch("builtins.open", side_effect=swap_before_open):
                self.assertEqual(manager.read_jsonl(str(path), json.loads, "fixture"), [{"id": 1}])
            self.assertTrue(swapped)
            self.assertEqual(manager.read_jsonl(str(path), json.loads, "fixture"), [{"id": 3}, {"id": 4}])

    def test_tail_replacement_between_stat_and_open_is_not_published(self):
        import builtins
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "fixture.jsonl")
            replacement = Path(d, "replacement.jsonl")
            path.write_text("old title\n")
            replacement.write_text("new title\n")
            manager = FileWatchManager()
            original_open = builtins.open
            swapped = False
            def swap_before_open(name, *args, **kwargs):
                nonlocal swapped
                if Path(name) == path and not swapped:
                    swapped = True
                    os.replace(replacement, path)
                return original_open(name, *args, **kwargs)
            with patch("builtins.open", side_effect=swap_before_open):
                self.assertIsNone(manager.read_tail_cached(str(path), lambda lines: lines[-1]))
            self.assertTrue(swapped)
            self.assertEqual(manager.read_tail_cached(str(path), lambda lines: lines[-1]), "new title")

    def test_same_inode_same_length_edit_before_read_is_not_published(self):
        import builtins
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "fixture.jsonl")
            path.write_text("old title\n")
            observed = path.stat()
            manager = FileWatchManager()
            original_open = builtins.open
            edited = False
            def edit_before_open(name, *args, **kwargs):
                nonlocal edited
                if Path(name) == path and not edited:
                    edited = True
                    path.write_text("new title\n")
                    os.utime(path, ns=(observed.st_atime_ns, observed.st_mtime_ns + 1000000000))
                return original_open(name, *args, **kwargs)
            with patch("builtins.open", side_effect=edit_before_open):
                self.assertIsNone(manager.read_tail_cached(str(path), lambda lines: lines[-1]))
            self.assertTrue(edited)
            self.assertEqual(path.stat().st_ino, observed.st_ino)
            self.assertEqual(path.stat().st_size, observed.st_size)
            self.assertEqual(manager.read_tail_cached(str(path), lambda lines: lines[-1]), "new title")

    def test_short_read_after_truncation_does_not_publish_partial_cache(self):
        import builtins
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "fixture.jsonl")
            path.write_text('{"id": 1}\n')
            manager = FileWatchManager()
            self.assertEqual(manager.read_jsonl(str(path), json.loads, "fixture"), [{"id": 1}])
            state = manager._jsonl[(str(path), "fixture")]
            original_marker = (state.identity, state.mtime_ns, state.offset)
            with path.open("a") as f:
                f.write('{"id": 2}\n')
            original_open = builtins.open
            truncated = False
            def truncate_before_open(name, *args, **kwargs):
                nonlocal truncated
                if Path(name) == path and not truncated:
                    truncated = True
                    path.write_text('{"id": 3}\n')
                return original_open(name, *args, **kwargs)
            with patch("builtins.open", side_effect=truncate_before_open):
                self.assertEqual(manager.read_jsonl(str(path), json.loads, "fixture"), [{"id": 1}])
            self.assertTrue(truncated)
            self.assertEqual((state.identity, state.mtime_ns, state.offset), original_marker)
            self.assertEqual(manager.read_jsonl(str(path), json.loads, "fixture"), [{"id": 3}])

    def test_failed_jsonl_parser_does_not_publish_offset_or_partial_records(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "fixture.jsonl")
            path.write_text('{"id": 1}\n{"id": 2}\n', encoding="utf-8")
            manager = FileWatchManager()
            def fail_second(raw):
                value = json.loads(raw)
                if value["id"] == 2:
                    raise OSError("synthetic parser failure")
                return value
            self.assertEqual(manager.read_jsonl(str(path), fail_second, key="fixture"), [])
            self.assertEqual(manager.read_jsonl(str(path), json.loads, key="fixture"), [{"id": 1}, {"id": 2}])

    def test_jsonl_metrics_are_batched_and_count_attempts_on_failure(self):
        from agents.watch import METRICS
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "fixture.jsonl")
            path.write_bytes(b'{"id":1}\n{"id":2}\r\n{"id":3}\r{"id":4}\n{"id":5}')
            manager = FileWatchManager()
            with patch.object(METRICS, "add", wraps=METRICS.add) as add:
                result = manager.read_jsonl(str(path), json.loads, key="fixture")
                self.assertEqual(result, [{"id": n} for n in range(1, 5)])
                self.assertEqual([c.args for c in add.call_args_list if c.args[0] == "jsonl_lines"],
                                 [("jsonl_lines", 4)])
                with path.open("ab") as f:
                    f.write(b'\n{"id":6}\n{"id":7}\n')
                add.reset_mock()

                def fail(raw):
                    val = json.loads(raw)
                    if val["id"] == 6:
                        raise OSError("synthetic failure")
                    return val

                self.assertEqual(manager.read_jsonl(str(path), fail, key="fixture"),
                                 [{"id": n} for n in range(1, 5)])
                self.assertEqual([c.args for c in add.call_args_list if c.args[0] == "jsonl_lines"],
                                 [("jsonl_lines", 2)])
                self.assertEqual(manager.read_jsonl(str(path), json.loads, key="fixture"),
                                 [{"id": n} for n in range(1, 8)])

    def test_codex_context_skips_malformed_records_and_accepts_zero_usage(self):
        from agents import codex

        def record(used, limit):
            return {"payload": {"type": "token_count", "info": {
                "last_token_usage": {"input_tokens": used},
                "model_context_window": limit,
            }}}

        invalid = [
            ["token_count"], {"payload": "token_count"},
            {"payload": {"type": "token_count", "info": []}},
            {"payload": {"type": "token_count", "info": {"last_token_usage": "bad"}}},
            record(-1, 100), record(1, 0), record(1, -100),
            record(float("nan"), 100), record(1, float("inf")),
            record(True, 100), record("10", 100),
            {"payload": {"type": "other", "info": record(80, 100)["payload"]["info"],
                         "note": "token_count"}},
        ]
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "context.jsonl")
            with patch.object(codex, "WATCH", FileWatchManager(), create=True):
                for i, bad in enumerate(invalid):
                    with self.subTest(record=i):
                        fixture = Path(d, f"context-{i}.jsonl")
                        fixture.write_text(json.dumps(record(20, 100)) + "\n" + json.dumps(bad) + "\n")
                        self.assertEqual(codex._context(str(fixture)), 0.2)
                path.write_text(json.dumps(record(20, 100)) + "\n" + json.dumps(record(0, 100)) + "\n")
                self.assertEqual(codex._context(str(path)), 0.0)

    def test_codex_context_cache_reloads_equal_size_edits(self):
        from agents import codex
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "context.jsonl")
            first = '{"payload":{"type":"token_count","info":{"last_token_usage":{"input_tokens":20},"model_context_window":100}}}\n'
            second = first.replace('20', '80')
            self.assertEqual(len(first), len(second))
            with patch.object(codex, "WATCH", FileWatchManager(), create=True):
                path.write_text(first)
                self.assertEqual(codex._context(str(path)), 0.2)
                stamp = path.stat()
                path.write_text(second)
                os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1000000000))
                self.assertEqual(codex._context(str(path)), 0.8)

    def test_claude_context_skips_malformed_records_and_accepts_zero_usage(self):
        from agents import claude

        def record(used, **extra):
            return {"type": "assistant", "gitBranch": "fixture", "message": {
                "role": "assistant", "model": "claude-sonnet-5",
                "usage": {"input_tokens": used, **extra},
            }}

        invalid = [
            ["assistant", "usage"], {"type": "assistant", "message": "usage"},
            {"type": "assistant", "message": {"usage": "bad"}},
            {"type": "assistant", "message": {"usage": {}}},
            record(-1), record(float("nan")), record(float("inf")), record(True), record("5"),
            record(50, cache_read_input_tokens=-2),
            {"type": "user", "message": record(90000)["message"]},
        ]
        with tempfile.TemporaryDirectory() as d:
            manager = FileWatchManager()
            with patch.object(claude, "_path_cache", {}), patch.object(claude, "WATCH", manager, create=True), \
                 patch.object(claude.glob, "glob", side_effect=AssertionError("must not search real sessions")):
                for i, bad in enumerate(invalid):
                    with self.subTest(record=i):
                        path = Path(d, f"context-{i}.jsonl")
                        claude._path_cache[str(i)] = str(path)
                        path.write_text(json.dumps(record(20000)) + "\n" + json.dumps(bad) + "\n")
                        self.assertEqual(claude._context(str(i)), ("Sonnet-5.0", "fixture", 0.1))
                path = Path(d, "zero.jsonl")
                claude._path_cache["zero"] = str(path)
                path.write_text(json.dumps(record(20000)) + "\n" + json.dumps(record(0)) + "\n")
                self.assertEqual(claude._context("zero"), ("Sonnet-5.0", "fixture", 0.0))
                path = Path(d, "cached.jsonl")
                claude._path_cache["cached"] = str(path)
                path.write_text(json.dumps(record(50000, cache_creation_input_tokens=30000,
                                                  cache_read_input_tokens=20000)) + "\n")
                self.assertEqual(claude._context("cached"), ("Sonnet-5.0", "fixture", 0.5))

    def test_claude_context_cache_refreshes_equal_size_and_isolates_parser(self):
        from agents import claude, codex
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "synthetic.jsonl")
            first = '{"type":"assistant","gitBranch":"fixture","message":{"model":"claude-sonnet-5","usage":{"input_tokens":20000}}}\n'
            later = first.replace('20000', '80000')
            token = '{"payload":{"type":"token_count","info":{"last_token_usage":{"input_tokens":20},"model_context_window":100}}}\n'
            manager = FileWatchManager()
            with patch.object(claude, "_path_cache", {"fixture": str(path)}), \
                 patch.object(claude, "WATCH", manager, create=True), patch.object(codex, "WATCH", manager), \
                 patch.object(claude.glob, "glob", side_effect=AssertionError("must not search real sessions")):
                path.write_text(first + token)
                self.assertEqual(claude._context("fixture"), ("Sonnet-5.0", "fixture", 0.1))
                self.assertEqual(codex._context(str(path)), 0.2)
                stamp = path.stat()
                path.write_text(later + token)
                os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1000000000))
                self.assertEqual(claude._context("fixture"), ("Sonnet-5.0", "fixture", 0.4))
                self.assertEqual(codex._context(str(path)), 0.2)

    def test_named_tail_readers_do_not_share_incompatible_cached_values(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "fixture.jsonl")
            path.write_text("synthetic\n")
            manager = FileWatchManager()
            self.assertEqual(manager.read_tail_cached(str(path), lambda lines: lines[-1],
                                                       reader_key="title"), "synthetic")
            self.assertEqual(manager.read_tail_cached(str(path), lambda lines: len(lines),
                                                       reader_key="count"), 1)
            self.assertEqual(manager.read_tail_cached(str(path), lambda lines: "unexpected",
                                                       reader_key="title"), "synthetic")

    def test_tail_hits_do_not_create_unused_cache_states_or_locks(self):
        from agents import watch
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "fixture.jsonl")
            path.write_text("synthetic title\n")
            manager = FileWatchManager()
            with patch.object(watch, "_Jsonl", wraps=watch._Jsonl) as create:
                for _ in range(20):
                    self.assertEqual(manager.read_tail_cached(str(path), lambda lines: lines[-1]), "synthetic title")
            self.assertEqual(create.call_count, 1)

    def test_concurrent_tail_reader_reuses_completed_value(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "fixture.jsonl")
            path.write_text("synthetic title\n", encoding="utf-8")
            manager = FileWatchManager()
            entered, release, second_started = threading.Event(), threading.Event(), threading.Event()
            calls = []
            def reader(lines):
                calls.append(1)
                entered.set()
                if not release.wait(5):
                    raise AssertionError("tail release timed out")
                return lines[-1]
            def second_read():
                second_started.set()
                return manager.read_tail_cached(str(path), reader)
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(manager.read_tail_cached, str(path), reader)
                self.assertTrue(entered.wait(5))
                second = pool.submit(second_read)
                try:
                    self.assertTrue(second_started.wait(5))
                    with self.assertRaises(TimeoutError):
                        second.result(timeout=0.15)
                finally:
                    release.set()
                self.assertEqual(first.result(timeout=5), "synthetic title")
                self.assertEqual(second.result(timeout=5), "synthetic title")
                self.assertEqual(calls, [1])

    def test_recursive_pattern_includes_direct_and_nested_sessions(self):
        with tempfile.TemporaryDirectory() as d:
            manager = FileWatchManager()
            pattern = os.path.join(d, '**', '*.jsonl')
            direct, nested = Path(d, 'direct.jsonl'), Path(d, 'project', 'nested.jsonl')
            nested.parent.mkdir()
            direct.touch()
            nested.touch()
            with patch.object(manager, '_start_watcher'):
                self.assertEqual(manager.files(pattern), sorted([str(direct), str(nested)]))
                newer = Path(d, 'new.jsonl')
                newer.touch()
                manager._apply(d, 'add', newer.name)
                self.assertEqual(manager.files(pattern), sorted([str(direct), str(nested), str(newer)]))

    def test_parent_scan_keeps_independently_registered_nested_sessions(self):
        with tempfile.TemporaryDirectory() as d:
            manager = FileWatchManager()
            parent = os.path.join(d, '*.jsonl')
            child = os.path.join(d, 'nested', '*.jsonl')
            nested = Path(d, 'nested', 'session.jsonl')
            nested.parent.mkdir()
            nested.touch()
            direct = Path(d, 'direct.jsonl')
            direct.touch()
            with patch.object(manager, '_start_watcher'):
                manager.register(child)
                self.assertEqual(manager.files(child), [str(nested)])
                manager.register(parent)
                self.assertEqual(manager.files(parent), [str(direct)])
                self.assertEqual(manager.files(child), [str(nested)])
                # The scheduled parent scan must not prune a different watch pattern.
                direct.unlink()
                manager._scan_root(d, {parent})
                self.assertEqual(manager.files(parent), [])
                self.assertEqual(manager.files(child), [str(nested)])
                nested.unlink()
                manager._scan_root(str(nested.parent), {child})
                self.assertEqual(manager.files(child), [])

    def test_scan_with_no_patterns_does_not_erase_registered_sessions(self):
        with tempfile.TemporaryDirectory() as d:
            manager = FileWatchManager()
            pattern = os.path.join(d, '*.jsonl')
            item = Path(d, 'session.jsonl')
            item.touch()
            with patch.object(manager, '_start_watcher'):
                manager.register(pattern)
                manager._scan_root(d, set())
                self.assertEqual(manager.files(pattern), [str(item)])

    def test_plain_star_never_indexes_nested_files_from_native_events(self):
        with tempfile.TemporaryDirectory() as d:
            manager = FileWatchManager()
            pattern = os.path.join(d, '*.jsonl')
            direct, nested = Path(d, 'direct.jsonl'), Path(d, 'project', 'nested.jsonl')
            direct.touch()
            nested.parent.mkdir()
            with patch.object(manager, '_start_watcher'):
                manager.register(pattern)
                nested.touch()
                manager._apply(d, 'add', os.path.join('project', 'nested.jsonl'))
                self.assertEqual(manager.files(pattern), [str(direct)])

    def test_cursor_double_recursive_segments_match_zero_or_many_directories(self):
        with tempfile.TemporaryDirectory() as d:
            manager = FileWatchManager()
            pattern = os.path.join(d, '**', 'agent-transcripts', '**', '*.jsonl')
            paths = [Path(d, 'agent-transcripts', 'a.jsonl'),
                     Path(d, 'work', 'agent-transcripts', 'b.jsonl'),
                     Path(d, 'work', 'agent-transcripts', 'deep', 'c.jsonl')]
            unrelated = Path(d, 'other', 'd.jsonl')
            with patch.object(manager, '_start_watcher'):
                manager.register(pattern)
                for path in [*paths, unrelated]:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.touch()
                    manager._apply(d, 'add', os.path.relpath(path, d))
                self.assertEqual(manager.files(pattern), sorted(map(str, paths)))

    def test_recursive_events_ignore_hidden_paths_like_initial_glob_scan(self):
        with tempfile.TemporaryDirectory() as d:
            manager = FileWatchManager()
            pattern = os.path.join(d, '**', '*.jsonl')
            hidden = Path(d, 'project', '.hidden.jsonl')
            hidden_dir = Path(d, '.hidden', 'nested.jsonl')
            visible = Path(d, 'project', 'visible.jsonl')
            with patch.object(manager, '_start_watcher'):
                manager.register(pattern)
                for path in [hidden, hidden_dir, visible]:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.touch()
                    manager._apply(d, 'add', os.path.relpath(path, d))
                self.assertEqual(manager.files(pattern), [str(visible)])

    def test_index_matches_initial_glob_for_nested_and_bracket_patterns(self):
        import glob
        with tempfile.TemporaryDirectory() as d:
            paths = ['a1.jsonl', 'b2.jsonl', 'nested/a1.jsonl',
                     'nested/b2.jsonl', '.hidden/a1.jsonl', 'nested/.hidden.jsonl',
                     'agent-transcripts/a1.jsonl', 'x/agent-transcripts/deep/b2.jsonl']
            for relative in paths:
                path = Path(d, relative)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            for relative in ['*.jsonl', '**/*.jsonl', '**/[ab]?.jsonl',
                             '.hidden/*.jsonl', '**/agent-transcripts/**/*.jsonl']:
                pattern = os.path.join(d, relative)
                manager = FileWatchManager()
                with patch.object(manager, '_start_watcher'):
                    self.assertEqual(manager.files(pattern), sorted(glob.glob(pattern, recursive=True)))

    def test_recursive_bracket_glob_failure_does_not_revisit_equivalent_states(self):
        from agents import watch
        pattern = "/synthetic/" + "**/[a]*/" * 5 + "missing.jsonl"
        candidate = "/synthetic/" + "alpha/" * 14 + "other.jsonl"
        with patch.object(watch.fnmatch, "fnmatchcase", wraps=watch.fnmatch.fnmatchcase) as match:
            self.assertFalse(FileWatchManager._matches(candidate, pattern))
            # A path/pattern state can be evaluated once despite multiple
            # recursive wildcard decompositions reaching the same state.
            self.assertLessEqual(match.call_count, 300)

    def test_many_recursive_bracket_glob_components_do_not_overflow_call_stack(self):
        pattern = "/synthetic/" + "**/" * 1200 + "[a]*"
        self.assertTrue(FileWatchManager._matches("/synthetic/alpha", pattern))

    def test_recursive_bracket_glob_randomized_reference_parity(self):
        import fnmatch
        import random
        rng = random.Random(21)
        parts_pool = ["alpha", "beta", "c", ".hidden", "a.jsonl", "b.txt", ""]
        token_pool = ["**", "[ab]*", "*.jsonl", ".hidden", "*", "a?", "[!b]*"]
        def reference(parts,tokens):
            if not tokens:return not parts
            token=tokens[0]
            if token=="**":
                return reference(parts,tokens[1:]) or (bool(parts) and not parts[0].startswith(".") and reference(parts[1:],tokens))
            return bool(parts) and (not parts[0].startswith(".") or token.startswith(".")) and fnmatch.fnmatchcase(parts[0],token) and reference(parts[1:],tokens[1:])
        for _ in range(1000):
            parts=["","synthetic"]+[rng.choice(parts_pool) for _ in range(rng.randrange(7))]
            tokens=["","synthetic","**","[ab]*","**"]+[rng.choice(token_pool) for _ in range(rng.randrange(5))]
            self.assertEqual(FileWatchManager._matches("/".join(parts),"/".join(tokens)),reference(parts,tokens),(parts,tokens))

    def test_recursive_bracket_glob_retains_hidden_and_zero_depth_semantics(self):
        patterns = [
            "/synthetic/**/[ab]*/**/*.jsonl",
            "/synthetic/**/[a]*",
            "/synthetic/**/**/[b]*/**",
            "/synthetic/**/.hidden/**/[ab]*.jsonl",
        ]
        cases = [
            "/synthetic/alpha/test.jsonl", "/synthetic/beta/test.jsonl",
            "/synthetic/nested/alpha/deep/a.jsonl", "/synthetic/alpha/.hidden/a.jsonl",
            "/synthetic/.hidden/a.jsonl", "/synthetic/a/b", "/synthetic/beta",
            "/synthetic/alpha", "/synthetic/alpha/subdir/not-json",
        ]
        import fnmatch
        def reference(path, pattern):
            parts, tokens = path.lower().split("/"), pattern.lower().split("/")
            def visit(i,j):
                if j == len(tokens):
                    return i == len(parts)
                token = tokens[j]
                if token == "**":
                    return visit(i,j+1) or (i<len(parts) and not parts[i].startswith(".") and visit(i+1,j))
                return (i<len(parts) and (not parts[i].startswith(".") or token.startswith("."))
                        and fnmatch.fnmatchcase(parts[i],token) and visit(i+1,j+1))
            return visit(0,0)
        for pattern in patterns:
            for candidate in cases:
                self.assertEqual(FileWatchManager._matches(candidate, pattern),reference(candidate,pattern),(candidate,pattern))

    def test_events_for_unrelated_files_do_not_fill_index(self):
        with tempfile.TemporaryDirectory() as d:
            manager = FileWatchManager()
            pattern = os.path.join(d, '*.jsonl')
            with patch.object(manager, '_start_watcher'):
                manager.register(pattern)
            valid = Path(d, 'session.jsonl')
            valid.write_text('{"id":1}\n')
            manager._apply(d, 'add', valid.name)
            for i in range(6):
                name = f'noise-{i}.txt'
                Path(d, name).touch()
                manager._apply(d, 'add', name)
            self.assertEqual(set(manager._files), {str(valid)})
            self.assertEqual(manager.files(pattern), [str(valid)])

    def test_unrelated_activity_cannot_evict_valid_session(self):
        with tempfile.TemporaryDirectory() as d:
            manager = FileWatchManager()
            manager._MAX_FILES = 2
            with patch.object(manager, '_start_watcher'):
                manager.register(os.path.join(d, '*.jsonl'))
            path = Path(d, 'session.jsonl')
            path.touch()
            import time
            earlier = time.time() - 60
            os.utime(path, (earlier, earlier))
            manager._apply(d, 'add', path.name)
            for i in range(5):
                noise = Path(d, f'{i}.txt')
                noise.touch()
                manager._apply(d, 'add', noise.name)
            with manager._lock:
                manager._prune_locked(time.time())
            self.assertEqual(manager.files(os.path.join(d, '*.jsonl')), [str(path)])

    def test_removed_cached_generation_is_pruned_with_its_cache(self):
        import time
        with tempfile.TemporaryDirectory() as d:
            manager = FileWatchManager()
            manager._MAX_CONTENT_CACHE = 0
            with patch.object(manager, '_start_watcher'):
                manager.register(os.path.join(d, '*.jsonl'))
            path = Path(d, 'session.jsonl')
            path.write_text('{"id":1}\n')
            manager._apply(d, 'add', path.name)
            manager.read_jsonl(str(path), json.loads)
            path.unlink()
            manager._apply(d, 'remove', path.name)
            with manager._lock:
                manager._prune_locked(time.time())
            self.assertEqual(manager._jsonl, {})
            self.assertEqual(manager._generation, {})

    def test_matching_directory_is_not_indexed_as_file(self):
        with tempfile.TemporaryDirectory() as d:
            manager = FileWatchManager()
            pattern = os.path.join(d, '*.jsonl')
            with patch.object(manager, '_start_watcher'):
                manager.register(pattern)
            path = Path(d, 'not-file.jsonl')
            path.mkdir()
            manager._apply(d, 'add', path.name)
            self.assertEqual(manager.files(pattern), [])

    def test_unread_matching_file_churn_has_no_generation_retention(self):
        with tempfile.TemporaryDirectory() as d:
            manager = FileWatchManager()
            with patch.object(manager, '_start_watcher'):
                manager.register(os.path.join(d, '*.jsonl'))
            for i in range(20):
                path = Path(d, f'{i}.jsonl')
                path.touch()
                manager._apply(d, 'add', path.name)
                path.unlink()
                manager._apply(d, 'remove', path.name)
            self.assertEqual(manager._files, {})
            self.assertEqual(manager._generation, {})

    def test_cached_file_replaced_same_size_and_mtime_is_reparsed(self):
        with tempfile.TemporaryDirectory() as d:
            manager = FileWatchManager()
            with patch.object(manager, '_start_watcher'):
                manager.register(os.path.join(d, '*.jsonl'))
            path = Path(d, 'session.jsonl')
            path.write_text('{"id":1}\n')
            manager._apply(d, 'add', path.name)
            self.assertEqual(manager.read_jsonl(str(path), json.loads), [{'id': 1}])
            st = path.stat()
            path.write_text('{"id":2}\n')
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
            manager._apply(d, 'rename_new', path.name)
            self.assertEqual(manager.read_jsonl(str(path), json.loads), [{'id': 2}])

    def test_tail_reader_reparses_same_size_and_mtime_replacement_event(self):
        import time
        with tempfile.TemporaryDirectory() as d:
            manager = FileWatchManager()
            path = Path(d, "fixture.jsonl")
            path.write_text("old title\n", encoding="utf-8")
            parsed = []
            def parse(lines):
                parsed.append(tuple(lines))
                return lines[-1]
            self.assertEqual(manager.read_tail_cached(str(path), parse), "old title")
            self.assertEqual(manager.read_tail_cached(str(path), parse), "old title")
            self.assertEqual(len(parsed), 1)
            st = path.stat()
            path.write_text("new title\n", encoding="utf-8")
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
            self.assertEqual(path.stat().st_size, st.st_size)
            self.assertEqual(path.stat().st_mtime_ns, st.st_mtime_ns)
            # Simulate only the already-supported watcher replacement event;
            # the path need not be in the index for a cached reader.
            manager._apply(d, "rename_new", path.name)
            self.assertEqual(manager.read_tail_cached(str(path), parse), "new title")
            self.assertEqual(manager.read_tail_cached(str(path), parse), "new title")
            self.assertEqual(len(parsed), 2)
            path.unlink()
            manager._apply(d, "remove", path.name)
            self.assertIsNone(manager.read_tail_cached(str(path), parse))
            with manager._lock:
                manager._prune_locked(time.time())
            self.assertNotIn(str(path), manager._generation)

    def test_tail_read_stays_within_observed_budget_during_append(self):
        with tempfile.TemporaryDirectory() as d:
            manager = FileWatchManager()
            path = Path(d, "fixture.jsonl")
            path.write_text("old title\n", encoding="utf-8")
            original_open = open
            lengths = []
            def append_before_read(name, mode):
                with original_open(name, "ab") as stream:
                    stream.write(b"x" * (1024 * 1024) + b"\nnew title\n")
                return original_open(name, mode)
            def parse(lines):
                lengths.append(sum(map(len, lines)))
                return lines[-1]
            with patch("builtins.open", side_effect=append_before_read):
                self.assertEqual(manager.read_tail_cached(str(path), parse, size=16), "old title")
            self.assertLessEqual(lengths[0], 16)
            self.assertEqual(manager.read_tail_cached(str(path), parse, size=16), "new title")
            self.assertLessEqual(lengths[1], 16)

    def test_tail_replacement_during_parse_invalidates_next_read(self):
        with tempfile.TemporaryDirectory() as d:
            manager = FileWatchManager()
            path = Path(d, "fixture.jsonl")
            path.write_text("old title\n", encoding="utf-8")
            entered, release = threading.Event(), threading.Event()
            def parse(lines):
                entered.set()
                if not release.wait(5):
                    self.fail("reader was not released")
                return lines[-1]
            with ThreadPoolExecutor(max_workers=1) as pool:
                first = pool.submit(manager.read_tail_cached, str(path), parse)
                try:
                    self.assertTrue(entered.wait(5))
                    st = path.stat()
                    path.write_text("new title\n", encoding="utf-8")
                    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
                    manager._apply(d, "rename_new", path.name)
                finally:
                    release.set()
                self.assertEqual(first.result(timeout=5), "old title")
            self.assertEqual(manager.read_tail_cached(str(path), parse), "new title")

    def test_deleted_cached_jsonl_is_released_below_capacity(self):
        import time
        with tempfile.TemporaryDirectory() as d:
            manager = FileWatchManager()
            manager._MAX_CONTENT_CACHE = 4096
            pattern = os.path.join(d, '*.jsonl')
            gone = Path(d, 'gone.jsonl')
            kept = Path(d, 'kept.jsonl')
            gone.write_text('{"id":1}\n')
            kept.write_text('{"id":2}\n')
            with patch.object(manager, '_start_watcher'):
                manager.files(pattern)
                self.assertEqual(manager.read_jsonl(str(gone), json.loads), [{'id': 1}])
                self.assertEqual(manager.read_jsonl(str(kept), json.loads), [{'id': 2}])
                gone.unlink()
                manager._apply(d, 'remove', gone.name)
                manager._last_rescan = time.monotonic() - manager._RESCAN_SEC - 1
                self.assertEqual(manager.files(pattern), [str(kept)])
                self.assertEqual({k[0] for k in manager._jsonl}, {str(kept)})
                self.assertNotIn(str(gone), manager._generation)
                self.assertEqual(manager.read_jsonl(str(kept), json.loads), [{'id': 2}])

    def test_cursor_title_skips_malformed_tail_records(self):
        from agents import cursor
        valid = {"role": "user", "message": {"content": [{"text": "synthetic prior title"}]}}
        malformed = [
            None, [], 7,
            {"role": "user", "message": None},
            {"role": "user", "message": {"content": None}},
            {"role": "user", "message": {"content": [{"text": 42}]}},
            {"role": "user", "message": {"content": [{"text": "\n"}]}},
        ]
        with tempfile.TemporaryDirectory() as d:
            with patch.object(cursor, 'WATCH', FileWatchManager()):
                for i, bad in enumerate(malformed):
                    with self.subTest(record=bad):
                        path = Path(d, str(i) + '.jsonl')
                        path.write_text(json.dumps(valid) + '\n' + json.dumps(bad) + '\n', encoding='utf-8')
                        self.assertEqual(cursor._title(str(path)), "synthetic prior title")

    def test_cursor_title_prefers_latest_meaningful_line_after_blank_prefix(self):
        from agents import cursor
        def record(*texts):
            return json.dumps({"role":"user","message":{"content":[{"text":t} for t in texts]}})
        for prefix in ("\n", "  \r\n\t", "\u2028 \u2029", "\x85\r"):
            with self.subTest(prefix=prefix):
                lines=[record("Older prompt"), record(prefix+"    한글 latest title\nmore details")]
                with patch.object(cursor.WATCH,"read_tail_cached",side_effect=lambda path,reader,**kwargs:reader(lines)):
                    self.assertEqual(cursor._title("synthetic.jsonl"),"한글 latest title")

    def test_cursor_title_skips_deeply_nested_malformed_tail_record(self):
        from agents import cursor
        record=json.dumps({"role":"user","message":{"content":[{"text":"synthetic previous title"}]}})
        malformed = "["*2000+"0"+"]"*2000
        lines=[record,malformed]
        original = json.loads
        def decode(line):
            if line == malformed:
                raise RecursionError("synthetic decoder nesting limit")
            return original(line)
        with patch.object(cursor.json,"loads",side_effect=decode), \
             patch.object(cursor.WATCH,"read_tail_cached",side_effect=lambda path,reader,**kwargs:reader(lines)):
            self.assertEqual(cursor._title("synthetic.jsonl"),"synthetic previous title")

    def test_cursor_title_preserves_timestamp_filter_and_bounded_visible_line(self):
        from agents import cursor
        text="  "+("한글🙂"*20)+"\nother"
        lines=[json.dumps({"role":"user","message":{"content":[{"text":" \n<timestamp>fixture</timestamp>"},{"text":text}]}})]
        with patch.object(cursor.WATCH,"read_tail_cached",side_effect=lambda path,reader,**kwargs:reader(lines)):
            self.assertEqual(cursor._title("synthetic.jsonl"),("한글🙂"*20)[:48])

    def test_cursor_title_uses_valid_item_after_invalid_item(self):
        from agents import cursor
        record = {"role": "user", "message": {"content": [{"text": 42}, {"text": "synthetic latest title\nsecond line"}]}}
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, 'session.jsonl')
            path.write_text(json.dumps(record) + '\n', encoding='utf-8')
            with patch.object(cursor, 'WATCH', FileWatchManager()):
                self.assertEqual(cursor._title(str(path)), "synthetic latest title")

    def test_cursor_title_reader_does_not_share_an_unnamed_tail_interpretation(self):
        from agents import cursor
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "fixture.jsonl")
            path.write_text(json.dumps({"role":"user","message":{"content":[{"text":"synthetic title"}]}}))
            manager = FileWatchManager()
            self.assertEqual(manager.read_tail_cached(str(path),lambda lines:"other interpretation"),"other interpretation")
            with patch.object(cursor,"WATCH",manager):
                self.assertEqual(cursor._title(str(path)),"synthetic title")

    def test_cursor_visible_line_matches_splitlines_reference(self):
        from agents import cursor
        import random
        rng=random.Random(22)
        pool=["a","한","🙂"," ","\n","\r","\t","\v","\f","\x1c","\x1d","\x1e","\x85","\u2028","\u2029","\u200d"]
        for _ in range(1000):
            text="".join(rng.choices(pool,k=rng.randrange(160)))
            if rng.randrange(5)==0:text=" \n<timestamp>fixture</timestamp>\n"+text
            visible=next((line.strip() for line in text.splitlines() if line.strip()),"")
            expected="" if visible.startswith("<timestamp>") else visible[:48].rstrip()
            self.assertEqual(cursor._first_title_line(text),expected)

    def test_cursor_tail_titles_release_expired_and_deleted_records_below_capacity(self):
        import time
        from agents import base, cursor
        with tempfile.TemporaryDirectory() as d:
            manager = FileWatchManager()
            pattern = os.path.join(d, '*.jsonl')
            files = {name: Path(d, name + '.jsonl') for name in ('fresh', 'expired', 'old', 'gone')}
            for name, path in files.items():
                path.write_text(json.dumps({"role": "user", "message": {"content": [{"text": "synthetic-" + name}]}}) + '\n')
            with patch.object(manager, '_start_watcher'), patch.object(cursor, 'WATCH', manager):
                manager.files(pattern)
                for name, path in files.items():
                    self.assertEqual(cursor._title(str(path)), "synthetic-" + name)
                for name, days in (('expired', base.LOOKBACK_DAYS + 1), ('old', manager._CACHE_DAYS + 1)):
                    earlier = time.time() - days * 86400
                    os.utime(files[name], (earlier, earlier))
                files['gone'].unlink()
                manager._apply(d, 'remove', files['gone'].name)
                manager._last_rescan = time.monotonic() - manager._RESCAN_SEC - 1
                manager.files(pattern)
                self.assertEqual({k[0] for k in manager._jsonl}, {str(files['fresh'])})
                self.assertEqual(cursor._title(str(files['fresh'])), "synthetic-fresh")

    def test_deleted_tail_cache_is_released_on_read_and_transient_error_is_not_deletion(self):
        import time
        from agents import cursor
        with tempfile.TemporaryDirectory() as d:
            manager = FileWatchManager()
            path = Path(d, 'fixture.jsonl')
            path.write_text('{"role":"user","message":{"content":[{"text":"synthetic"}]}}\n')
            with patch.object(cursor, 'WATCH', manager):
                self.assertEqual(cursor._title(str(path)), 'synthetic')
                with patch('agents.watch.os.stat', side_effect=PermissionError('synthetic')):
                    manager._prune_locked(time.time())
                self.assertEqual({k[0] for k in manager._jsonl}, {str(path)})
                path.unlink()
                self.assertEqual(cursor._title(str(path)), '')
                self.assertFalse(manager._jsonl)

    def test_cutoff_filters_outdated_files_before_pattern_matching(self):
        from agents.watch import _File
        manager = FileWatchManager()
        root = os.path.abspath("synthetic")
        pattern = os.path.join(root, "**", "*.[j]sonl")
        names = ("expired.jsonl", "boundary.jsonl", "fresh.jsonl", "fresh.txt")
        times = (999_999_999, 1_000_000_000, 1_000_000_001, 1_000_000_001)
        for name, stamp in zip(names, times):
            path = os.path.join(root, name)
            manager._files[path] = _File(path, 1, stamp)
        with patch.object(manager, 'register'), patch.object(manager, '_rescan_if_due'), \
             patch.object(manager, '_matches', wraps=manager._matches) as match:
            result = manager.files(pattern, cutoff=1.0)
            self.assertEqual(result, sorted(os.path.join(root, n) for n in names[1:3]))
            self.assertEqual([call.args[0] for call in match.call_args_list],
                             [os.path.join(root, n) for n in names[1:]])
            match.reset_mock()
            self.assertEqual(manager.files(pattern),
                             sorted(os.path.join(root, n) for n in names[:3]))
            self.assertEqual(match.call_count, 4)

    def test_common_pattern_compiled_once_per_index_query(self):
        from agents.watch import _File
        manager = FileWatchManager()
        root = os.path.abspath("synthetic")
        pattern = os.path.join(root, "**", "*.jsonl")
        for i in range(10):
            path = os.path.join(root, str(i), "fixture.jsonl")
            manager._files[path] = _File(path, 1, 1_000_000_000)
        with patch.object(manager, 'register'), patch.object(manager, '_rescan_if_due'), \
             patch.object(manager, '_pattern_regex', wraps=manager._pattern_regex) as compile_pattern:
            self.assertEqual(manager.files(pattern, cutoff=1.0), sorted(manager._files))
            self.assertEqual(compile_pattern.call_count, 1)

    def test_usage_reader_expires_only_files_outside_lookback(self):
        import time
        from agents import base
        with tempfile.TemporaryDirectory() as d:
            manager = FileWatchManager()
            pattern = os.path.join(d, '*.jsonl')
            old, active = Path(d, 'old.jsonl'), Path(d, 'active.jsonl')
            old.write_text('{"id":1}\n')
            active.write_text('{"id":2}\n')
            parsed = []
            def parse(line):
                parsed.append(line)
                return json.loads(line)
            with patch.object(manager, '_start_watcher'), patch.object(base, 'WATCH', manager):
                for path in base.recent_files(pattern):
                    base.incremental_jsonl(path, parse, 'usage')
                self.assertEqual(len(parsed), 2)
                earlier = time.time() - (base.LOOKBACK_DAYS + 1) * 86400
                os.utime(old, (earlier, earlier))
                manager._last_rescan = time.monotonic() - manager._RESCAN_SEC - 1
                self.assertEqual(base.recent_files(pattern), [str(active)])
                self.assertEqual(base.incremental_jsonl(str(active), parse, 'usage'), [{'id': 2}])
                self.assertEqual(len(parsed), 2)
                self.assertEqual({k[0] for k in manager._jsonl}, {str(active)})
                self.assertNotIn(str(old), manager._generation)
                old.write_text('{"id":3}\n')
                manager._apply(d, 'modify', old.name)
                self.assertEqual(base.recent_files(pattern), sorted([str(old), str(active)]))
                self.assertEqual(base.incremental_jsonl(str(old), parse, 'usage'), [{'id': 3}])

    def test_antigravity_cli_context_validates_local_records_and_zero(self):
        from agents import antigravity as agy

        def record(used, **extra):
            return {"source": "MODEL", "model": "claude-sonnet-high",
                    "input_tokens": used, **extra}

        invalid = [["MODEL"], record(-1), record(float("nan")), record(float("inf")),
                   record(True), record("5"), record(5000, cache_read_tokens=-5),
                   record(5, model=["claude"]), {"source":"MODEL", "model":"claude-sonnet-high"},
                   record(5, model=False), record(5, model=[]),
                   {"source":"USER", "model":"claude-sonnet-high", "input_tokens":90000,
                    "note":"MODEL"}]
        with tempfile.TemporaryDirectory() as d, patch.object(agy, "_CLI_BRAIN", d), \
             patch.object(agy, "WATCH", FileWatchManager(), create=True):
            def fixture(cid, records):
                path = Path(d, cid, ".system_generated", "logs", "transcript.jsonl")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
                return path
            for i, bad in enumerate(invalid):
                with self.subTest(record=i):
                    fixture(str(i), [record(20000), bad])
                    self.assertEqual(agy._cli_context(str(i)), ("Claude Sonnet", 0.1))
            fixture("zero", [record(20000), record(0)])
            self.assertEqual(agy._cli_context("zero"), ("Claude Sonnet", 0.0))
            fixture("cache", [record(100000, cache_read_tokens=50000)])
            self.assertEqual(agy._cli_context("cache"), ("Claude Sonnet", 0.75))
            fixture("large", [record(500000, cache_read_tokens=0)])
            self.assertEqual(agy._cli_context("large"), ("Claude Sonnet", 0.5))
            fixture("no-measurement", [invalid[8]])
            self.assertEqual(agy._cli_context("no-measurement"), ("Claude Sonnet", None))

    def test_antigravity_cli_context_refreshes_same_size_replaced_inode(self):
        from agents import antigravity as agy
        with tempfile.TemporaryDirectory() as d, patch.object(agy, "_CLI_BRAIN", d), \
             patch.object(agy, "WATCH", FileWatchManager(), create=True):
            path = Path(d, "fixture", ".system_generated","logs","transcript.jsonl")
            path.parent.mkdir(parents=True)
            first = '{"source":"MODEL","model":"claude-sonnet-high","input_tokens":20000}\n'
            path.write_text(first)
            self.assertEqual(agy._cli_context("fixture"), ("Claude Sonnet", 0.1))
            stamp = path.stat()
            replacement = path.with_suffix(".new")
            replacement.write_text(first.replace("20000","80000"))
            os.utime(replacement, ns=(stamp.st_atime_ns,stamp.st_mtime_ns))
            os.replace(replacement,path)
            self.assertEqual(agy._cli_context("fixture"), ("Claude Sonnet", 0.4))

    def test_antigravity_cli_retention_prunes_only_expired_synthetic_labels(self):
        from agents import antigravity as agy
        import time
        manager = FileWatchManager()
        with tempfile.TemporaryDirectory() as d, patch.object(agy, "_CLI_BRAIN", d), \
             patch.object(agy, "WATCH", manager):
            now = time.time()
            for i in range(20):
                path = Path(d, str(i), ".system_generated", "logs", "transcript.jsonl")
                path.parent.mkdir(parents=True)
                path.write_text('{"source":"MODEL","model":"gemini-pro","input_tokens":100000}\n')
                if i < 19:
                    os.utime(path, (now - 172800, now - 172800))
                self.assertEqual(agy._cli_context(str(i)), ("Gemini Pro", 0.1))
            self.assertEqual(len(manager._jsonl), 20)
            with manager._lock:
                manager._prune_locked(now)
            self.assertEqual(len(manager._jsonl), 1)
            self.assertEqual(agy._cli_context("19"), ("Gemini Pro", 0.1))

if __name__ == '__main__':
    unittest.main()
