"""A phone is connected only while its computer is linked and that computer's newest reading has it online. Otherwise it
is offline, is never idle or picked by model, and every page says 离线 with when a reading last had it online, a time its
computer keeps across a restart."""
import json
import os
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import test_multi_node_jobs as multi_node
from node_fleet import FleetState


def reading(*serials):
    devices = [{'serial': serial, 'model': 'NX809J', 'online': True} for serial in serials]
    return subprocess.CompletedProcess([], 0 if devices else 1, json.dumps({'schema': 'phonefarm/fleet@1', 'devices': devices}), '')


class LastSeenTests(unittest.TestCase):
    def sample(self, state, *serials):
        with state._condition:
            state._next_at = 0
        with patch('node_fleet.subprocess.run', return_value=reading(*serials)):
            return state.request(wait=5)

    def test_a_reading_updates_only_the_phones_online_in_it_and_the_times_survive_a_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            log = os.path.join(directory, '_fleet', 'seen.json')
            os.makedirs(os.path.dirname(log))
            with open(log, 'w') as f:
                json.dump({'B': 1000, 'C': 2000}, f)
            state = FleetState(directory, directory, os.path.join(directory, 'shots'), seen_log=log)
            try:
                self.assertEqual(state.snapshot()['last_seen'], {'B': 1000, 'C': 2000})
                first = self.sample(state, 'A')
                self.assertEqual(first['last_seen'], {'A': int(first['sampled_at']), 'B': 1000, 'C': 2000})
                second = self.sample(state, 'B')
                self.assertEqual(second['last_seen'], {'A': int(first['sampled_at']), 'B': int(second['sampled_at']), 'C': 2000})
            finally:
                state.close()
            again = FleetState(directory, directory, os.path.join(directory, 'shots'), seen_log=log)
            self.assertEqual(again.snapshot()['last_seen'], second['last_seen'])


class OfflinePhoneTests(unittest.TestCase):
    setUp = multi_node.MultiNodeJobTests.setUp
    start_worker = multi_node.MultiNodeJobTests.start_worker
    submit = multi_node.MultiNodeJobTests.submit
    phone = multi_node.MultiNodeJobTests.phone

    def test_a_phone_its_computer_no_longer_sees_is_offline_everywhere_with_when_it_was_last_online(self):
        # As omv-lan's OnePlus phones: registered and clear, the computer linked and sampling, the phone not on adb.
        self.phone(self.worker, 'USB-B', 'clear')
        fleet, last = self.worker.jobs.fleet, int(time.time()) - 3 * 3600
        fleet._fleet, fleet._last_seen = {'devices': []}, {'USB-B': last}
        connector = self.start_worker()
        ref = self.worker.jobs.node_id + '/phone'
        code, response = self.center.call('GET', '/phones')
        self.assertEqual(code, 200)
        phone = next(item for item in response['items'] if item['ref'] == ref)
        self.assertEqual((phone['connected'], phone['online'], phone['idle'], phone.get('last_seen')), (False, False, False, last))

        class Goals:
            def list(self):
                return []

            def harness_support(self):
                return {'ok': False}
        board, base = self.center.board, self.center.url
        board.goals = Goals()
        # The structure page also reads the center's own registry, which this fixture has none of.
        empty = {'schema': 'phonefarm/device-registry@1', 'revision': 1, 'updated_at': '2026-12-03T00:00:00Z', 'devices': []}
        registry = patch('device_registry.DeviceRegistry.read', return_value=empty)
        registry.start()
        self.addCleanup(registry.stop)
        with multi_node_browser(self) as context:
            context.add_cookies([{'name': 'hg_dash', 'value': board._cookie_val('test-view'), 'url': base}])
            page = context.new_page()
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(base + '/dash')
            card = f'#phones .phone-card[data-ref="{ref}"]'
            page.wait_for_selector(card)
            self.assertEqual(page.text_content(card + ' .tag'), '离线')
            self.assertIn('最后在线 3 小时前', page.text_content(card))
            self.assertIn('1 台离线', page.text_content('#phones-more'))
            self.assertNotIn('空闲', page.text_content('#phones-more'))
            page.goto(base + '/dash/fleet')
            row = f'#all-phones-list li[data-ref="{ref}"]'
            page.wait_for_selector(row)
            self.assertEqual(page.text_content(row + ' .phone-state'), '离线最后在线 3 小时前')
            page.goto(base + '/dash/structure')
            note = f'[data-id="p:{ref}"] .st-note'
            page.wait_for_selector(note)
            self.assertEqual(page.text_content(note), '离线 · 最后在线 3 小时前')
            self.assertEqual(errors, [])

        # Read but not online (adb lists it offline): still not a phone a model picks.
        fleet._fleet = {'devices': [{'serial': 'USB-B', 'model': 'NX809J', 'online': False}]}
        connector._json('/node-connect/report', connector.backend.snapshot())
        connector.backend.acknowledge()
        spec = {'bin': 'fixture', 'argv': ['probe.py', '--serial', '@serial'], 'device_access': 'write', 'device_model': 'NX809J'}
        code, error = self.submit(spec, 'offline-model')
        self.assertEqual(code, 400, error)
        self.assertIn(ref + ' NX809J (offline)', error['error'])


class multi_node_browser:
    """A Chromium context, skipped where playwright or a browser is missing outside CI."""
    def __init__(self, test):
        self.test = test

    def __enter__(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            if os.environ.get('CI'):
                raise
            self.test.skipTest('playwright is not installed')
        self.playwright = sync_playwright().start()
        try:
            self.browser = self.playwright.chromium.launch(args=['--no-proxy-server'])
        except Exception as error:
            self.playwright.stop()
            if os.environ.get('CI'):
                raise
            self.test.skipTest(f'no browser for playwright: {error}')
        return self.browser.new_context(viewport={'width': 1440, 'height': 1000})

    def __exit__(self, *exc):
        self.browser.close()
        self.playwright.stop()


if __name__ == '__main__':
    unittest.main()
