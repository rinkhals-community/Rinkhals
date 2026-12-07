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
        self.pivot = (None, None)
        self.width = 26
        self.height = 26
        self.font = None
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

    def set_style_transform_pivot_x(self, value, selector):
        self.pivot = (value, self.pivot[1])

    def set_style_transform_pivot_y(self, value, selector):
        self.pivot = (self.pivot[0], value)

    def set_style_text_font(self, font, selector):
        self.font = font

    def get_width(self):
        return self.width

    def get_height(self):
        return self.height

    def get_checked(self):
        return False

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

    def test_refresh_icon_stays_busy_until_the_latest_refresh_ends(self):
        screen = self.app.screen_ota_rinkhals
        first = BlockingFetch([rinkhals_version('20261101_01')])
        second = BlockingFetch([rinkhals_version('20261203_01')])
        fetches = iter([first, second])
        with mock.patch.object(common.Rinkhals, 'get_available_versions', lambda *a: next(fetches)(*a)):
            self.app.show_ota_rinkhals(True)
            self.assertTrue(first.wait_for_calls(1))
            self.app.show_ota_rinkhals(True)  # e.g. the test checkbox
            self.assertTrue(second.wait_for_calls(1))

            first.release.set()
            self.threads[0].join(WAIT)
            self.assertTrue(screen.icon_refresh.disabled)
            self.assertTrue(screen.spinner_refresh.spinning)

            second.release.set()
            self.join_refreshes()

        self.assertFalse(screen.icon_refresh.disabled)
        self.assertFalse(screen.spinner_refresh.spinning)
        self.assertEqual(self.row_texts(screen), ['20261203_01'])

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

    def test_failed_check_still_frees_the_icon_and_its_button(self):
        screen = self.app.screen_ota

        def fail():
            raise RuntimeError('boom')

        with mock.patch.object(common.Rinkhals, 'get_latest_version', fail), \
                mock.patch.object(common.Firmware, 'get_latest_version', lambda: None), \
                mock.patch('threading.excepthook'):
            self.app.show_ota(True)
            self.join_refreshes()

        self.assertFalse(screen.icon_refresh.disabled)
        self.assertFalse(screen.spinner_refresh.spinning)
        self.assertFalse(screen.button_rinkhals_refresh.disabled)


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

    def test_turns_around_the_objects_centre_in_pixels(self):
        # A percentage pivot turned the whole icon button off its centre.
        # LVGL rotates pixel indices, so a 37 px box turns around pixel 18
        self.obj.width, self.obj.height = 37, 37
        with lvr.lock():
            self.spinner.start()

        self.assertEqual(self.obj.pivot, (18, 18))

    def test_even_sizes_round_the_pivot_down_to_a_pixel(self):
        self.obj.width, self.obj.height = 26, 30
        with lvr.lock():
            self.spinner.start()

        self.assertEqual(self.obj.pivot, (12, 14))

    def test_pivot_offset_moves_the_pivot_up(self):
        spinner = lvr.Spinner(self.obj, pivot_offset_y=-1)
        self.obj.width, self.obj.height = 37, 37
        with lvr.lock():
            spinner.start()
            spinner.stop()

        self.assertEqual(self.obj.pivot, (18, 17))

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
    """An even sized glyph has its centre between two pixels, so no pixel
    pivot can hold it still: the spinning icon gets an odd font size."""

    def make_button(self):
        button = FakeObj()
        button.label = FakeObj(button)
        return button

    def test_icon_font_is_made_odd_sized(self):
        lv_stub.tiny_ttf_create_file.reset_mock()
        lvr._font_icon_odd = None
        with mock.patch.object(lv_stub, 'dpx', return_value=36):
            busy = lvr.busy_icon(self.make_button())

        path, size = lv_stub.tiny_ttf_create_file.call_args.args
        self.assertTrue(path.endswith('MaterialIcons-Regular.ttf'))
        self.assertEqual(size, 37)
        self.assertIsInstance(busy, lvr.BusyIcon)

    def test_odd_icon_size_is_kept(self):
        lv_stub.tiny_ttf_create_file.reset_mock()
        lvr._font_icon_odd = None
        with mock.patch.object(lv_stub, 'dpx', return_value=27):
            lvr.busy_icon(self.make_button())

        self.assertEqual(lv_stub.tiny_ttf_create_file.call_args.args[1], 27)

    def test_label_uses_the_odd_font_and_spins(self):
        lvr._font_icon_odd = None
        button = self.make_button()
        with mock.patch.object(lv_stub, 'dpx', return_value=36):
            busy = lvr.busy_icon(button)

        self.assertIs(button.label.font, lv_stub.tiny_ttf_create_file.return_value)
        self.assertIs(busy.button, button)
        self.assertIs(busy.spinner.obj, button.label)

    def test_pivot_follows_tiny_ttf_glyphs_one_pixel_high(self):
        # tiny_ttf's glyph box is one row taller than the bitmap and anchored
        # at its bottom, so the ink sits 1 px above the label's centre
        lvr._font_icon_odd = None
        button = self.make_button()
        button.label.width, button.label.height = 37, 37
        with mock.patch.object(lv_stub, 'dpx', return_value=36):
            busy = lvr.busy_icon(button)
        with lvr.lock():
            busy.spinner.start()
            busy.spinner.stop()

        self.assertEqual(button.label.pivot, (18, 17))

    def test_font_is_loaded_once(self):
        lv_stub.tiny_ttf_create_file.reset_mock()
        lvr._font_icon_odd = None
        with mock.patch.object(lv_stub, 'dpx', return_value=36):
            lvr.busy_icon(self.make_button())
            lvr.busy_icon(self.make_button())

        self.assertEqual(lv_stub.tiny_ttf_create_file.call_count, 1)


if __name__ == '__main__':
    unittest.main()
