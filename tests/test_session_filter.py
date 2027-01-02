"""Exercise real deck input and page rendering with synthetic sessions, no HID."""
import threading
import io
import json
import tempfile
from pathlib import Path
import unittest
from unittest.mock import MagicMock, patch

import dashboard
from agents import AgentSession, MODULES, merge_sessions
from d200 import InputEvent


class SessionFilterTests(unittest.TestCase):
    def setUp(self):
        self.deck = MagicMock()
        self.deck.disconnected = threading.Event()
        self.deck.busy.return_value = False
        self.deck.screen_timed_out.return_value = False
        self.buttons = {}

        def send(buttons, *, partial, small_png, on_ack):
            self.buttons.update(buttons)
            on_ack()
            return True

        self.deck.set_buttons.side_effect = send
        with (patch.object(dashboard, 'D200', return_value=self.deck),
              patch.object(dashboard, '_load_state', return_value=({}, 0.0)),
              patch.object(dashboard, '_save_state')):
            self.dash = dashboard.Dashboard()
        self.addCleanup(self.dash.pool.shutdown)
        self.addCleanup(self.dash.session_pool.shutdown)
        self.addCleanup(self.dash.focus_pool.shutdown)
        self.dash.loaded = True
        self.dash.sessions = [AgentSession(MODULES[0].KEY, str(i), 'project', i, state='running')
                              for i in range(11)] + [AgentSession(MODULES[1].KEY, 'one', 'project', 0, state='running')]

    def next(self, length=0.1):
        with patch.object(dashboard.time, 'monotonic', side_effect=[10.0, 10.0 + length]):
            self.dash.on_event(InputEvent(dashboard.NEXT_BUTTON, 'button', 'press', 1))
            self.dash.on_event(InputEvent(dashboard.NEXT_BUTTON, 'button', 'release', 0))

    def draw(self):
        with (patch.object(dashboard, 'render_usage_panel_wide', return_value=b'panel'),
              patch.object(self.dash.aquarium, 'buttons', return_value={i: dashboard.Button(title='Fish') for i in range(10)})):
            self.dash._render_session_page()

    def test_button_hold_does_not_acknowledge_new_completion(self):
        with patch('agents._herdr.statuses', return_value=None), patch('agents.time.time', return_value=110.0):
            for state in ('running', 'needs_input', 'done'):
                with self.subTest(state=state):
                    pressed = AgentSession(MODULES[0].KEY, state, 'project', 100.0, state=state)
                    finished = AgentSession(MODULES[0].KEY, state, 'project', 105.0, state='done')
                    self.dash.acks.clear()
                    self.dash.sessions = [pressed]
                    self.dash._visible_sessions = [pressed]
                    self.dash.on_event(InputEvent(0, 'button', 'press', 1))
                    self.dash.sessions = [finished]
                    with patch.object(self.dash.focus_pool, 'submit') as focus:
                        self.dash.on_event(InputEvent(0, 'button', 'release', 0))
                        focus.assert_called_once()
                    self.assertFalse(finished.seen)
                    merged = merge_sessions([finished], self.dash.acks)
                    self.assertEqual([x.key for x in merged], [finished.key])
                    self.assertFalse(merged[0].seen)

    def test_done_tile_acknowledges_only_visible_version_and_still_focuses(self):
        done = AgentSession(MODULES[0].KEY, 'done', 'project', 100.0, state='done')
        self.dash.sessions = [done]
        self.dash._visible_sessions = [done]
        with patch('agents._herdr.statuses', return_value=None), patch('agents.time.time', return_value=110.0), \
             patch.object(self.dash.focus_pool, 'submit') as focus:
            self.dash.on_event(InputEvent(0, 'button', 'press', 1))
            self.dash.on_event(InputEvent(0, 'button', 'release', 0))
            focus.assert_called_once()
            self.assertEqual(self.dash.acks[done.key], done.mtime)
            self.assertTrue(done.seen)
            self.assertEqual(merge_sessions([done], self.dash.acks), [])

    def test_ack_version_retained_for_older_available_session_after_restart(self):
        now = 10 * 86400.0
        older = now - 3 * 86400.0
        expired = now - 9 * 86400.0
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'state.json')
            with patch.object(dashboard, 'STATE_PATH', path), \
                 patch.object(dashboard.time, 'time', return_value=now):
                dashboard._save_state({'older': older, 'expired': expired}, 0.0)
                self.assertEqual(dashboard._load_state(), ({'older': older}, 0.0))

    def test_local_state_loader_preserves_valid_ack_fields_when_one_is_malformed(self):
        payload = {"baseline": 0, "acks": {"known": 123, "legacy": "45.5", "invalid": "bad",
                                            "nan": float("nan"), "inf": float("inf"),
                                            "negative": -1, "boolean": True, "huge": 10 ** 1000}}
        stream = io.StringIO(json.dumps(payload))
        with patch.object(dashboard, "open", return_value=stream, create=True), \
             patch.object(dashboard.time, "time", return_value=999.0):
            self.assertEqual(dashboard._load_state(), ({"known": 123.0, "legacy": 45.5}, 0.0))
        self.assertTrue(stream.closed)

    def test_invalid_local_baseline_keeps_valid_ack_and_uses_existing_fallback(self):
        for baseline in (None, -1, True, float("nan"), float("inf"), 10 ** 1000):
            with self.subTest(baseline=type(baseline).__name__):
                stream = io.StringIO(json.dumps({"baseline": baseline, "acks": {"known": 123}}))
                with patch.object(dashboard, "open", return_value=stream, create=True), \
                     patch.object(dashboard.time, "time", return_value=999.0):
                    self.assertEqual(dashboard._load_state(), ({"known": 123.0}, 999.0))
                self.assertTrue(stream.closed)

    def test_local_state_file_is_closed_on_success_and_parse_failure(self):
        for text, expected in [('{"baseline":0,"acks":{"key":2}}', ({"key": 2.0}, 0.0)),
                               ("invalid JSON", ({}, 999.0))]:
            stream = io.StringIO(text)
            with patch.object(dashboard, "open", return_value=stream, create=True), \
                 patch.object(dashboard.time, "time", return_value=999.0):
                self.assertEqual(dashboard._load_state(), expected)
            self.assertTrue(stream.closed)

    def test_long_press_cycles_filter_and_short_press_pages_only_filtered_sessions(self):
        self.next()
        self.assertEqual(self.dash.page, 1)
        self.next(0.9)
        self.assertEqual(self.dash.page, 0)
        self.draw()
        self.assertEqual(self.buttons[9].sub, f'{MODULES[0].SHORT} 1/2')
        self.assertEqual({s.agent for s in self.dash._visible_sessions}, {MODULES[0].KEY})
        self.next()
        self.draw()
        self.assertEqual(self.buttons[9].sub, f'{MODULES[0].SHORT} 2/2')
        self.assertEqual(len(self.dash._visible_sessions), 2)
        self.next(0.9)
        self.draw()
        self.assertEqual(self.buttons[9].sub, f'{MODULES[1].SHORT} 1/1')
        self.assertEqual([s.agent for s in self.dash._visible_sessions], [MODULES[1].KEY])
        self.assertEqual(len(self.dash.sessions), 12)

    def test_empty_filtered_view_stays_named_and_can_return_to_all(self):
        self.dash.sessions = []
        self.dash.idle = True
        self.next(0.9)
        self.draw()
        self.assertEqual(self.buttons[0].title, 'No sessions')
        self.assertEqual(self.buttons[9].sub, f'{MODULES[0].SHORT} 1/1')
        self.assertEqual(self.dash._visible_sessions, [])
        for _ in MODULES:
            self.next(0.9)
        self.assertIsNone(self.dash.session_filter)
        self.assertEqual(self.dash.page, 0)

    def test_hidden_provider_activity_does_not_reset_filtered_page(self):
        self.next(0.9)
        self.next()
        self.assertEqual(self.dash.page, 1)
        self.dash._states = {s.key: (s.state, s.agent, s.project, s.seen) for s in self.dash.sessions}
        self.dash._apply_sessions(self.dash.sessions + [AgentSession(MODULES[1].KEY, 'new', 'project', 1, state='running')], True)
        self.assertEqual(self.dash.page, 1)

    def test_provider_filter_can_show_sessions_beyond_global_cap(self):
        now = 2_000_000_000
        first = [AgentSession(MODULES[0].KEY, str(i), 'project', now - i, state='running') for i in range(65)]
        second = AgentSession(MODULES[1].KEY, 'older', 'project', now - 100, state='running')
        with patch('agents._herdr.statuses', return_value=None), patch('agents.time.time', return_value=now):
            self.assertEqual(len(merge_sessions(first + [second])), 50)
            # Trigger the actual collection/merge stage with fixture-only data.
            self.dash._session_due = {m.KEY: float('inf') for m in MODULES}
            self.dash._module_sessions = {MODULES[0].KEY: first, MODULES[1].KEY: [second]}
            self.dash._merge_dirty = True
            self.dash.fetch_sessions()
            self.dash._merge_future[0].result(timeout=2)
            self.dash.fetch_sessions()
        self.assertEqual(self.dash.total_session_pages, 6)
        self.next(0.9)
        self.assertEqual(self.dash.total_session_pages, 6)
        self.next(0.9)
        self.draw()
        self.assertEqual(self.dash._visible_sessions, [second])

    def test_passive_removals_keep_the_previous_page_sessions_visible(self):
        for provider in (None, MODULES[0].KEY):
            with self.subTest(provider=provider):
                original = [AgentSession(MODULES[0].KEY, str(i), 'project', i, state='running')
                            for i in range(45)]
                if provider:
                    original += [AgentSession(MODULES[1].KEY, 'other', 'project', 1, state='running')]
                self.dash.session_filter = provider
                self.dash.sessions = original
                self.dash._states = {s.key: (s.state, s.agent, s.project, s.seen) for s in original}
                self.dash.page = 2
                self.draw()
                viewed = [s.key for s in self.dash._visible_sessions]
                self.assertEqual(len(viewed), dashboard.SESSIONS_PER_PAGE)
                # A preceding page disappears during a passive list refresh.
                self.dash._apply_sessions(original[9:], True)
                self.draw()
                self.assertEqual(self.dash.page, 1)
                self.assertEqual([s.key for s in self.dash._visible_sessions], viewed)

    def test_small_passive_shift_preserves_majority_and_new_attention_resets_page(self):
        original = [AgentSession(MODULES[0].KEY, str(i), 'project', i, state='running')
                    for i in range(45)]
        self.dash.sessions = original
        self.dash._states = {s.key: (s.state, s.agent, s.project, s.seen) for s in original}
        self.dash.page = 2
        self.draw()
        viewed = {s.key for s in self.dash._visible_sessions}
        self.dash._apply_sessions(original[1:], True)
        self.draw()
        self.assertEqual(self.dash.page, 2)
        self.assertEqual(len(viewed & {s.key for s in self.dash._visible_sessions}), 8)

        needs_input = AgentSession(MODULES[0].KEY, 'new', 'project', 50, state='needs_input')
        self.dash._apply_sessions([needs_input] + original[10:], True)
        self.draw()
        self.assertEqual(self.dash.page, 0)
        self.assertEqual(self.dash._visible_sessions[0].key, needs_input.key)

    def test_activity_beyond_all_view_cap_does_not_reset_visible_page(self):
        self.dash.sessions = [AgentSession(MODULES[0].KEY, str(i), 'project', i, state='running')
                              for i in range(50)]
        self.dash._states = {s.key: (s.state, s.agent, s.project, s.seen) for s in self.dash.sessions}
        self.next()
        self.assertEqual(self.dash.page, 1)
        self.dash._apply_sessions(self.dash.sessions + [AgentSession(MODULES[1].KEY, 'hidden', 'project', -1, state='running')], True)
        self.assertEqual(self.dash.page, 1)
