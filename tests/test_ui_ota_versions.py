"""Rinkhals UI: OTA version lists (Rinkhals and Anycubic firmware).

The UI talks to LVGL through a cffi binding that can't load off the printer,
so `lvgl` is replaced with a stub and the widgets with small fakes that record
what the screen would show. Fetches are controlled with events so overlapping
and hung refreshes can be staged deterministically.
"""
import importlib.util
import sys
import threading
import time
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
        self.rotations = []
        self.callbacks = []
        self.width = 26
        self.height = 26
        if parent is not None:
            parent.children.append(self)

    def clean(self):
        self.children.clear()

    def set_text(self, text):
        self.text = text

    def set_state(self, state, enabled):
        if state is lv_stub.STATE.DISABLED:
            self.disabled = enabled

    def set_style_transform_rotation(self, angle, selector):
        self.rotations.append(angle)

    def get_width(self):
        return self.width

    def get_height(self):
        return self.height

    def get_checked(self):
        return False

    def add_event_cb(self, callback, code, user_data):
        self.callbacks.append(callback)

    def clear_event_cb(self):
        self.callbacks.clear()

    def click(self):
        for callback in list(self.callbacks):
            callback(None)

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


class FakeSpinner:
    def __init__(self):
        self.spinning = False
        self.started = 0

    def start(self):
        self.spinning = True
        self.started += 1

    def stop(self):
        self.spinning = False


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
        return list(self.result) if isinstance(self.result, list) else self.result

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
    screen.spinner_refresh = FakeSpinner()
    screen.busy_refresh = lvr.BusyIcon(screen.icon_refresh, screen.spinner_refresh)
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
        # it must neither clear the filled list nor take the refresh icon back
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
        self.assertFalse(screen.icon_refresh.disabled)
        self.assertFalse(screen.spinner_refresh.spinning)

    def test_refresh_icon_spins_and_is_disabled_while_loading(self):
        screen = self.app.screen_ota_rinkhals
        fetch = BlockingFetch([rinkhals_version('20261203_01')])
        with mock.patch.object(common.Rinkhals, 'get_available_versions', fetch):
            self.app.show_ota_rinkhals(True)
            self.assertTrue(fetch.wait_for_calls(1))

            self.assertTrue(screen.icon_refresh.disabled)
            self.assertTrue(screen.spinner_refresh.spinning)

            fetch.release.set()
            self.join_refreshes()

        self.assertFalse(screen.icon_refresh.disabled)
        self.assertFalse(screen.spinner_refresh.spinning)

    def test_refresh_icon_stays_busy_while_a_superseded_refresh_still_runs(self):
        screen = self.app.screen_ota_rinkhals
        first = BlockingFetch([rinkhals_version('20261101_01')])
        second = BlockingFetch([rinkhals_version('20261203_01')])
        fetches = iter([first, second])
        with mock.patch.object(common.Rinkhals, 'get_available_versions', lambda *a: next(fetches)(*a)):
            self.app.show_ota_rinkhals(True)
            self.assertTrue(first.wait_for_calls(1))
            self.app.show_ota_rinkhals(True)
            self.assertTrue(second.wait_for_calls(1))

            second.release.set()
            self.threads[1].join(WAIT)
            self.assertEqual(self.row_texts(screen), ['20261203_01'])
            self.assertTrue(screen.icon_refresh.disabled)
            self.assertTrue(screen.spinner_refresh.spinning)

            first.release.set()
            self.join_refreshes()

        self.assertFalse(screen.icon_refresh.disabled)
        self.assertFalse(screen.spinner_refresh.spinning)
        self.assertEqual(self.row_texts(screen), ['20261203_01'])

    def test_hung_fetch_times_out_and_frees_the_refresh_icon(self):
        screen = self.app.screen_ota_rinkhals
        self.app.OTA_REFRESH_TIMEOUT = 0.2
        fetch = BlockingFetch([rinkhals_version('20261203_01')])
        self.addCleanup(fetch.release.set)
        with mock.patch.object(common.Rinkhals, 'get_available_versions', fetch):
            self.app.show_ota_rinkhals(True)
            self.join_refreshes()

            self.assertFalse(screen.icon_refresh.disabled)
            self.assertFalse(screen.spinner_refresh.spinning)
            self.assertEqual([c.text for c in screen.panel_versions.children], ['Timed out, tap refresh to try again'])

            # The fetch answering late must not replace the message or fill the cache
            fetch.release.set()
            time.sleep(0.2)

        self.assertEqual([c.text for c in screen.panel_versions.children], ['Timed out, tap refresh to try again'])
        self.assertIsNone(self.app.cache_rinkhals_available)


    def test_failed_load_says_so_and_frees_the_refresh_icon(self):
        screen = self.app.screen_ota_rinkhals

        def fail(*args):
            raise RuntimeError('rate limited')

        with mock.patch.object(common.Rinkhals, 'get_available_versions', fail), mock.patch('logging.exception'):
            self.app.show_ota_rinkhals(True)
            self.join_refreshes()

        self.assertFalse(screen.icon_refresh.disabled)
        self.assertEqual([c.text for c in screen.panel_versions.children], ['Failed to load, tap refresh to try again'])

    def test_row_that_fails_to_build_releases_the_lvgl_lock(self):
        screen = self.app.screen_ota_rinkhals

        def broken_panel(*args):
            raise RuntimeError('bad row')

        with mock.patch.object(common.Rinkhals, 'get_available_versions', lambda *a: [rinkhals_version('20261203_01')]), \
                mock.patch.object(lvr, 'panel', broken_panel), mock.patch('logging.exception'):
            self.app.show_ota_rinkhals(True)
            self.join_refreshes()

        # Another thread must be able to take the lock, or the screen is frozen
        taken = []
        thread = threading.Thread(target=lambda: taken.append(_lv_lock.acquire(timeout=1) and _lv_lock.release() is None))
        thread.start()
        thread.join(WAIT)
        self.assertEqual(taken, [True])
        self.assertFalse(screen.icon_refresh.disabled)
        self.assertEqual([c.text for c in screen.panel_versions.children], ['Failed to load, tap refresh to try again'])


class NetworkDown:
    """Stands in for `requests`: every request fails like a printer with no network."""

    def __init__(self, status_code=None):
        self.status_code = status_code

    def get(self, *args, **kwargs):
        if self.status_code is None:
            raise ConnectionError('Name or service not known')
        return mock.Mock(status_code=self.status_code, text='', json=lambda: {})


def printer(model_code='KS1'):
    info = common.PrinterInfo()
    info.model_code = model_code
    return info


class NetworkFailureTests(OtaScreenTestCase):
    """The real fetchers run; only `requests` fails, as in LAN mode (#287)."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(common.PrinterInfo, 'get', lambda: printer())
        patcher.start()
        self.addCleanup(patcher.stop)

    def show(self, requests, show):
        with mock.patch.dict(sys.modules, {'requests': requests}), \
                mock.patch('logging.exception'), mock.patch('logging.error'), mock.patch('logging.warning'):
            show()
            self.join_refreshes()

    def messages(self, screen):
        return [c.text for c in screen.panel_versions.children]

    def test_rinkhals_list_says_failed_with_no_network(self):
        for requests in (NetworkDown(), NetworkDown(status_code=403)):
            with self.subTest(status_code=requests.status_code):
                self.show(requests, lambda: self.app.show_ota_rinkhals(True))

                self.assertEqual(self.messages(self.app.screen_ota_rinkhals), ['Failed to load, tap refresh to try again'])

    def test_rinkhals_list_still_shows_the_current_version_with_no_network(self):
        with mock.patch.object(common.Rinkhals, 'get_current_version', lambda: rinkhals_version('20261101_01')):
            self.show(NetworkDown(), lambda: self.app.show_ota_rinkhals(True))

        screen = self.app.screen_ota_rinkhals
        self.assertEqual(self.row_texts(screen), ['20261101_01'])
        self.assertEqual(self.messages(screen)[-1], 'Failed to load, tap refresh to try again')

    def test_firmware_list_keeps_anycubics_latest_when_the_manifest_fails(self):
        with mock.patch.object(common.Firmware, 'get_latest_version', lambda: firmware_version('2.5.4.0')), \
                mock.patch.object(common.Firmware, 'get_current_version', lambda: '2.5.3.5'):
            self.show(NetworkDown(status_code=503), self.app.show_ota_firmware)

        screen = self.app.screen_ota_firmware
        self.assertEqual(self.row_texts(screen), ['2.5.4.0', '2.5.3.5'])
        self.assertEqual(self.messages(screen)[-1], 'Failed to load, tap refresh to try again')

    def test_firmware_list_says_failed_when_the_manifest_cant_be_fetched(self):
        # The Anycubic check (MQTT) is a separate path; here it found nothing
        for requests in (NetworkDown(), NetworkDown(status_code=503)):
            with self.subTest(status_code=requests.status_code), \
                    mock.patch.object(common.Firmware, 'get_latest_version', lambda: None):
                self.show(requests, self.app.show_ota_firmware)

                self.assertEqual(self.messages(self.app.screen_ota_firmware), ['Failed to load, tap refresh to try again'])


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

    def test_hung_latest_check_times_out_and_frees_the_refresh_icon(self):
        # The Anycubic latest check waits on MQTT with no timeout of its own
        screen = self.app.screen_ota_firmware
        self.app.OTA_REFRESH_TIMEOUT = 0.2
        hung = threading.Event()
        self.addCleanup(hung.set)
        with mock.patch.object(common.Firmware, 'get_latest_version', lambda: hung.wait(WAIT) and None), \
                mock.patch.object(common.Firmware, 'get_available_versions', lambda: [firmware_version('1.2.3')]):
            self.app.show_ota_firmware()
            self.join_refreshes()

            self.assertFalse(screen.icon_refresh.disabled)
            self.assertFalse(screen.spinner_refresh.spinning)
            self.assertEqual([c.text for c in screen.panel_versions.children], ['Timed out, tap refresh to try again'])

            # Let the stale load finish while the fetches are still patched
            hung.set()
            time.sleep(0.2)


class InstallAndUpdatesScreenTests(OtaScreenTestCase):
    """Main menu > Install & Updates: Rinkhals and firmware checked side by side."""

    def setUp(self):
        super().setUp()
        screen = FakeObj()
        for name in ('button_rinkhals_refresh', 'button_firmware_refresh', 'icon_refresh',
                     'label_rinkhals_current_value', 'label_rinkhals_latest_value',
                     'label_firmware_current_value', 'label_firmware_latest_value'):
            setattr(screen, name, FakeObj())
        screen.spinner_refresh = FakeSpinner()
        screen.busy_refresh = lvr.BusyIcon(screen.icon_refresh, screen.spinner_refresh)
        self.app.screen_ota = screen

    def test_refresh_icon_spins_until_both_checks_end(self):
        screen = self.app.screen_ota
        rinkhals_latest = BlockingFetch(None)
        firmware_latest = BlockingFetch(None)
        with mock.patch.object(common.Rinkhals, 'get_latest_version', rinkhals_latest), \
                mock.patch.object(common.Firmware, 'get_latest_version', firmware_latest):
            self.app.show_ota(True)
            self.assertTrue(rinkhals_latest.wait_for_calls(1))
            self.assertTrue(firmware_latest.wait_for_calls(1))
            self.assertTrue(screen.icon_refresh.disabled)
            self.assertTrue(screen.spinner_refresh.spinning)

            rinkhals_latest.release.set()
            self.threads[0].join(WAIT)
            self.assertTrue(screen.icon_refresh.disabled)
            self.assertTrue(screen.spinner_refresh.spinning)

            firmware_latest.release.set()
            self.join_refreshes()

        self.assertFalse(screen.icon_refresh.disabled)
        self.assertFalse(screen.spinner_refresh.spinning)
        self.assertEqual(screen.spinner_refresh.started, 1)

    def test_hung_check_times_out_and_frees_the_icon_and_its_button(self):
        screen = self.app.screen_ota
        self.app.OTA_REFRESH_TIMEOUT = 0.2
        hung = threading.Event()
        self.addCleanup(hung.set)
        with mock.patch.object(common.Rinkhals, 'get_latest_version', lambda: None), \
                mock.patch.object(common.Firmware, 'get_latest_version', lambda: hung.wait(WAIT) and None):
            self.app.show_ota(True)
            self.join_refreshes()

            self.assertFalse(screen.icon_refresh.disabled)
            self.assertFalse(screen.spinner_refresh.spinning)
            self.assertFalse(screen.button_firmware_refresh.disabled)
            self.assertEqual(screen.label_firmware_latest_value.text, 'Timed out')

            # Let the hung check finish while the fetches are still patched
            hung.set()
            time.sleep(0.2)

    def test_tapping_refresh_checks_the_firmware_once(self):
        # Build the real screen, so the tap goes through its own handler
        self.app.root_screen = FakeObj()
        self.app.screen_main = FakeObj()
        self.app.screen_current = None
        self.app.screen_info = mock.Mock(width=800, height=480)
        self.app.cache_rinkhals_latest = None
        self.app.cache_firmware_latest = None
        firmware_latest = BlockingFetch(None)
        firmware_latest.release.set()
        widget = lambda parent=None, *args, **kwargs: FakeObj(parent)
        with mock.patch.object(lvr, 'panel', widget), mock.patch.object(lvr, 'title_bar', widget), \
                mock.patch.object(lvr, 'title', widget), mock.patch.object(lvr, 'label', widget), \
                mock.patch.object(lvr, 'button', widget), mock.patch.object(lvr, 'button_icon', widget), \
                mock.patch.object(lvr, 'busy_icon', lambda button: lvr.BusyIcon(button, FakeSpinner())), \
                mock.patch.object(common.Rinkhals, 'get_latest_version', lambda: None), \
                mock.patch.object(common.Firmware, 'get_latest_version', firmware_latest):
            self.app.layout_ota()
            self.app.screen_ota.icon_refresh.click()
            self.join_refreshes()

        self.assertEqual(firmware_latest.calls, 1)

    def show_ota_with(self, requests):
        with mock.patch.dict(sys.modules, {'requests': requests}), \
                mock.patch.object(common.PrinterInfo, 'get', lambda: printer()), \
                mock.patch.object(common.Firmware, 'get_latest_version', lambda: None), \
                mock.patch('logging.error'), mock.patch('threading.excepthook'):
            self.app.show_ota(True)
            self.join_refreshes()

    def test_no_network_shows_latest_rinkhals_as_error_like_anycubic(self):
        screen = self.app.screen_ota
        self.show_ota_with(NetworkDown())

        self.assertEqual(screen.label_rinkhals_latest_value.text, 'Error')
        self.assertEqual(screen.label_firmware_latest_value.text, 'Error')
        self.assertFalse(screen.button_rinkhals_refresh.disabled)

    def test_no_release_for_this_model_shows_latest_rinkhals_as_unknown(self):
        # GitHub answers, but no release has an update for this printer
        no_releases = mock.Mock(get=lambda *a, **k: mock.Mock(status_code=200, json=lambda: []))
        self.show_ota_with(no_releases)

        self.assertEqual(self.app.screen_ota.label_rinkhals_latest_value.text, '?')

    def test_failed_check_still_frees_the_icon_and_its_button(self):
        # Fails at the first step, so everything after it is skipped too
        screen = self.app.screen_ota

        def fail():
            raise RuntimeError('unreadable .version')

        with mock.patch.object(common.Rinkhals, 'get_current_version', fail), \
                mock.patch.object(common.Rinkhals, 'get_latest_version', lambda: None), \
                mock.patch.object(common.Firmware, 'get_latest_version', lambda: None), \
                mock.patch('threading.excepthook'):
            self.app.show_ota(True)
            self.join_refreshes()

        self.assertFalse(screen.icon_refresh.disabled)
        self.assertFalse(screen.spinner_refresh.spinning)
        self.assertFalse(screen.button_rinkhals_refresh.disabled)


    def test_error_while_showing_a_version_releases_the_lvgl_lock(self):
        # #291: a version without .version raised while the lock was held, the
        # thread died holding it and the whole screen froze
        screen = self.app.screen_ota

        def broken_set_text(text):
            if text != '-':
                raise AttributeError("'RinkhalsVersion' object has no attribute 'version'")

        screen.label_rinkhals_current_value.set_text = broken_set_text
        with mock.patch.object(common.Rinkhals, 'get_current_version', lambda: rinkhals_version('20261203_01')), \
                mock.patch.object(common.Rinkhals, 'get_latest_version', lambda: None), \
                mock.patch.object(common.Firmware, 'get_latest_version', lambda: None), \
                mock.patch('threading.excepthook'):
            self.app.show_ota(True)
            self.join_refreshes()

        # Another thread must be able to take the lock, or the screen is frozen
        taken = []
        thread = threading.Thread(target=lambda: taken.append(_lv_lock.acquire(timeout=1) and _lv_lock.release() is None))
        thread.start()
        thread.join(WAIT)
        self.assertEqual(taken, [True])
        self.assertFalse(screen.button_rinkhals_refresh.disabled)


class CurrentRinkhalsVersionTests(unittest.TestCase):
    """Rinkhals.get_current_version() reads /useremain/rinkhals/.version and the
    .version inside the folder it names."""

    def setUp(self):
        import tempfile
        self.base = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__('shutil').rmtree(self.base, ignore_errors=True))
        for patcher in (
            mock.patch.object(common, 'RINKHALS_BASE', str(self.base)),
            mock.patch.object(common, 'USING_SIMULATOR', False),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def point_at(self, name):
        (self.base / '.version').write_text(name + '\n')

    def test_not_installed(self):
        self.assertIsNone(common.Rinkhals.get_current_version())

    def test_folder_that_isnt_there_is_not_installed(self):
        # Left behind by an install that didn't finish (#291)
        self.point_at('20261211_01_test')
        self.assertIsNone(common.Rinkhals.get_current_version())

    def test_folder_without_its_own_version_file_uses_the_folder_name(self):
        self.point_at('20261211_01_test')
        (self.base / '20261211_01_test').mkdir()
        current = common.Rinkhals.get_current_version()
        self.assertEqual(current.version, '20261211_01_test')
        self.assertEqual(current.path, str(self.base / '20261211_01_test'))

    def test_folder_with_its_own_version_file(self):
        self.point_at('20261211_01_test')
        (self.base / '20261211_01_test').mkdir()
        (self.base / '20261211_01_test' / '.version').write_text('20261211_01_test-custom\n')
        self.assertEqual(common.Rinkhals.get_current_version().version, '20261211_01_test-custom')


class BusyIconTests(unittest.TestCase):
    def setUp(self):
        self.button = FakeObj()
        self.spinner = FakeSpinner()
        self.busy = lvr.BusyIcon(self.button, self.spinner)

    def test_busy_until_every_hold_is_released(self):
        with lvr.lock():
            self.busy.begin()
            self.busy.begin()
            self.busy.end()
        self.assertTrue(self.button.disabled)
        self.assertTrue(self.spinner.spinning)

        with lvr.lock():
            self.busy.end()
        self.assertFalse(self.button.disabled)
        self.assertFalse(self.spinner.spinning)
        self.assertEqual(self.spinner.started, 1)

    def test_extra_end_does_not_go_negative(self):
        with lvr.lock():
            self.busy.end()
            self.busy.begin()
        self.assertTrue(self.button.disabled)

    def test_run_holds_the_icon_for_the_job(self):
        seen = []
        finished = self.busy.run(lambda: seen.append((self.button.disabled, self.spinner.spinning)), timeout=WAIT)

        self.assertTrue(finished)
        self.assertEqual(seen, [(True, True)])
        self.assertFalse(self.button.disabled)

    def test_run_releases_a_hung_job_at_the_timeout(self):
        hung = threading.Event()
        self.addCleanup(hung.set)

        finished = self.busy.run(lambda: hung.wait(WAIT), timeout=0.1)

        self.assertFalse(finished)
        self.assertFalse(self.button.disabled)
        self.assertFalse(self.spinner.spinning)

    def test_run_releases_after_a_failing_job(self):
        def fail():
            raise RuntimeError('boom')

        with mock.patch('threading.excepthook'):
            finished = self.busy.run(fail, timeout=WAIT)

        self.assertTrue(finished)
        self.assertFalse(self.button.disabled)


class SpinnerTests(unittest.TestCase):
    def setUp(self):
        self.obj = FakeObj()
        self.spinner = lvr.Spinner(self.obj, step=150, interval=0.01)
        self.addCleanup(self.stop)

    def stop(self):
        with lvr.lock():
            self.spinner.stop()

    def wait_for_rotations(self, count):
        deadline = time.monotonic() + WAIT
        while len(self.obj.rotations) < count and time.monotonic() < deadline:
            time.sleep(0.01)
        return len(self.obj.rotations) >= count

    def test_rotates_while_started(self):
        with lvr.lock():
            self.spinner.start()
        self.assertTrue(self.wait_for_rotations(3))
        self.assertEqual(self.obj.rotations[:3], [150, 300, 450])

    def test_stop_resets_rotation_and_stops_the_thread(self):
        with lvr.lock():
            self.spinner.start()
        self.assertTrue(self.wait_for_rotations(1))
        self.stop()

        self.assertEqual(self.obj.rotations[-1], 0)
        count = len(self.obj.rotations)
        time.sleep(0.1)
        self.assertEqual(len(self.obj.rotations), count)

    def test_restart_runs_a_single_rotation_thread(self):
        with lvr.lock():
            self.spinner.start()
            self.spinner.start()
            self.spinner.stop()
            self.spinner.start()
        self.assertTrue(self.wait_for_rotations(6))
        self.stop()

        # One thread steps 150 at a time from 0; two would interleave repeats
        angles = [a for a in self.obj.rotations if a != 0]
        self.assertEqual(angles, [150 * (i + 1) for i in range(len(angles))])


class BusyIconFactoryTests(unittest.TestCase):
    def test_spins_the_buttons_glyph(self):
        lvr._font_icon_odd = None
        button = FakeObj()
        button.label = FakeObj(button)
        with mock.patch.object(lv_stub, 'dpx', return_value=36):
            busy = lvr.busy_icon(button)

        self.assertIsInstance(busy, lvr.BusyIcon)
        self.assertIs(busy.button, button)
        self.assertIs(busy.spinner.obj, button.label)


if __name__ == '__main__':
    unittest.main()
