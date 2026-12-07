"""Rinkhals UI: OTA version lists (Rinkhals and Anycubic firmware).

The UI talks to LVGL through a cffi binding that can't load off the printer,
so `lvgl` is replaced with a stub and the widgets with small fakes that record
what the screen would show. Fetches are controlled with events so overlapping
and hung refreshes can be staged deterministically.
"""
import importlib.util
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

UI_PATH = Path(__file__).resolve().parents[1] / 'files/3-rinkhals/opt/rinkhals/ui'

# LVGL calls must go through a real lock so the tests see the same
# serialisation the printer does
_lv_lock = threading.RLock()
lv_stub = mock.MagicMock(name='lvgl')
lv_stub.lock = _lv_lock.acquire
lv_stub.unlock = _lv_lock.release


def _load_ui_modules():
    saved = {name: sys.modules.get(name) for name in ('lvgl', 'lvgl_rinkhals')}
    sys.modules['lvgl'] = lv_stub
    sys.path.insert(0, str(UI_PATH))
    try:
        spec = importlib.util.spec_from_file_location('testsupport.ui_common', UI_PATH / 'common.py')
        module = importlib.util.module_from_spec(spec)
        with mock.patch('logging.basicConfig'):
            spec.loader.exec_module(module)
        return module, sys.modules['lvgl_rinkhals']
    finally:
        sys.path.remove(str(UI_PATH))
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous


common, lvr = _load_ui_modules()

WAIT = 5  # Upper bound for anything a test waits on, so a regression fails instead of hanging


class FakeObj:
    """Stands in for an LVGL object: keeps children, text and disabled state."""

    def __init__(self, parent=None):
        self.children = []
        self.text = None
        self.disabled = False
        if parent is not None:
            parent.children.append(self)

    def clean(self):
        self.children.clear()

    def set_text(self, text):
        self.text = text

    def set_state(self, state, enabled):
        if state is lv_stub.STATE.DISABLED:
            self.disabled = enabled

    def get_checked(self):
        return False

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


class BlockingFetch:
    """A fetch that holds every caller until released, counting the callers."""

    def __init__(self, result):
        self.result = result
        self.calls = 0
        self.called = threading.Condition()
        self.release = threading.Event()

    def __call__(self, *args, **kwargs):
        with self.called:
            self.calls += 1
            self.called.notify_all()
        self.release.wait(WAIT)
        return list(self.result)

    def wait_for_calls(self, count):
        with self.called:
            return self.called.wait_for(lambda: self.calls >= count, WAIT)


def rinkhals_version(version, test=False):
    v = common.RinkhalsVersion()
    v.version = version
    v.test = test
    v.path = None
    v.url = f'https://example.invalid/{version}.swu'
    v.changes = ''
    return v


def firmware_version(version):
    v = common.FirmwareVersion()
    v.version = version
    v.date = None
    v.changes = None
    v.url = f'https://example.invalid/{version}.swu'
    return v


def make_screen():
    screen = FakeObj()
    screen.panel_versions = FakeObj()
    screen.icon_refresh = FakeObj()
    screen.checkbox_include_test = FakeObj()
    return screen


class OtaScreenTestCase(unittest.TestCase):
    def setUp(self):
        # A BaseApp without __init__: no display, just the OTA methods and state
        self.app = object.__new__(common.BaseApp)
        self.app.screen_ota_rinkhals = make_screen()
        self.app.screen_ota_firmware = make_screen()

        self.threads = []

        def run_async(callback):
            thread = threading.Thread(target=callback, daemon=True)
            self.threads.append(thread)
            thread.start()

        for patcher in (
            mock.patch.object(common, 'run_async', run_async),
            mock.patch.object(lvr, 'panel', FakeObj),
            mock.patch.object(lvr, 'label', FakeObj),
            mock.patch.object(lvr, 'subtitle', FakeObj),
            mock.patch.object(lvr, 'tag', FakeObj),
            mock.patch.object(common.Rinkhals, 'get_current_version', lambda: None),
            mock.patch.object(common.Rinkhals, 'get_installed_versions', lambda: []),
            mock.patch.object(common.Firmware, 'get_current_version', lambda: None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def join_refreshes(self):
        for thread in self.threads:
            thread.join(WAIT)
            self.assertFalse(thread.is_alive(), 'refresh still running')

    def row_texts(self, screen):
        return [row.children[0].text for row in screen.panel_versions.children if row.children]


class RinkhalsVersionListTests(OtaScreenTestCase):
    def test_overlapping_refreshes_list_each_version_once(self):
        fetch = BlockingFetch([rinkhals_version('20261203_01'), rinkhals_version('20261101_01')])
        with mock.patch.object(common.Rinkhals, 'get_available_versions', fetch):
            # Screen opens, then refresh is tapped while the first fetch is still out
            self.app.show_ota_rinkhals(True)
            self.assertTrue(fetch.wait_for_calls(1))
            self.app.show_ota_rinkhals(True)
            self.assertTrue(fetch.wait_for_calls(2))
            fetch.release.set()
            self.join_refreshes()

        self.assertEqual(self.row_texts(self.app.screen_ota_rinkhals), ['20261203_01', '20261101_01'])

    def test_overlapping_refreshes_dont_add_current_version_to_cache_twice(self):
        current = rinkhals_version('dev')
        fetch = BlockingFetch([rinkhals_version('20261203_01')])
        with mock.patch.object(common.Rinkhals, 'get_available_versions', fetch), \
                mock.patch.object(common.Rinkhals, 'get_current_version', lambda: current):
            self.app.cache_rinkhals_available = fetch.result
            fetch.release.set()
            self.app.show_ota_rinkhals(False)
            self.app.show_ota_rinkhals(False)
            self.join_refreshes()

        self.assertEqual([v.version for v in self.app.cache_rinkhals_available], ['20261203_01'])
        self.assertEqual(self.row_texts(self.app.screen_ota_rinkhals), ['dev', '20261203_01'])

    def test_refresh_overtaken_before_it_starts_leaves_the_newer_list_alone(self):
        # The first refresh is held at its first LVGL lock, after it took its
        # id; the second one runs to the end meanwhile. When the first resumes
        # it must not clear the list the newer one filled
        screen = self.app.screen_ota_rinkhals
        self.app.cache_rinkhals_available = [rinkhals_version('20261203_01')]
        resume_first = threading.Event()
        first_held = threading.Event()

        def lock():
            if self.threads and threading.current_thread() is self.threads[0] and not resume_first.is_set():
                first_held.set()
                resume_first.wait(WAIT)
            _lv_lock.acquire()

        with mock.patch.object(lv_stub, 'lock', lock):
            self.app.show_ota_rinkhals(False)
            self.assertTrue(first_held.wait(WAIT))
            self.app.show_ota_rinkhals(False)
            self.threads[1].join(WAIT)
            resume_first.set()
            self.join_refreshes()

        self.assertEqual(self.row_texts(screen), ['20261203_01'])


class FirmwareVersionListTests(OtaScreenTestCase):
    def test_overlapping_refreshes_list_each_version_once(self):
        fetch = BlockingFetch([firmware_version('1.2.3'), firmware_version('1.2.2')])
        with mock.patch.object(common.Firmware, 'get_available_versions', fetch), \
                mock.patch.object(common.Firmware, 'get_latest_version', lambda: None):
            self.app.show_ota_firmware()
            self.assertTrue(fetch.wait_for_calls(1))
            self.app.show_ota_firmware()
            self.assertTrue(fetch.wait_for_calls(2))
            fetch.release.set()
            self.join_refreshes()

        self.assertEqual(self.row_texts(self.app.screen_ota_firmware), ['1.2.3', '1.2.2'])


if __name__ == '__main__':
    unittest.main()
