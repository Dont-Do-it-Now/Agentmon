import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agents.watch import FileWatchManager

class WatchCacheTests(unittest.TestCase):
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

if __name__ == '__main__':
    unittest.main()
