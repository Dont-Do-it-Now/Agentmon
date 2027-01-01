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

if __name__ == '__main__':
    unittest.main()
