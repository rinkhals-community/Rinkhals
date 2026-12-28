"""The shared modules in /opt/rinkhals/lib reach every program that imports
them, on every install route.

Each route gets them its own way: the UI's check_updates.py and the
collector put the folder on sys.path, Moonraker's start scripts copy
local_mqtt.py into its components, and the installer SWU copies them flat
next to the UI files. A module that misses one route imports fine in the
other tests (they put lib/ on the path themselves) and then fails on the
printer, where a component that can't import takes Moonraker down.
"""
import importlib.util
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

from anycubic_cloud_fakes import LIB_PATH, REPO, paho

FILES = REPO / 'files'
MOONRAKER_APP = FILES / '4-apps/home/rinkhals/apps/40-moonraker'
COLLECTOR_APP = FILES / '4-apps/home/rinkhals/apps/60-firmware-collector'
UI_PATH = FILES / '3-rinkhals/opt/rinkhals/ui'
BUILD_SWU = REPO / 'build/swu-tools/installer/build-swu.sh'


def lib_imports(path: Path, relative: bool = False) -> list[str]:
    """The lib modules a file imports, and the lib modules those import."""
    pattern = r'^from \.(\w+) import' if relative else r'^(?:import (\w+)|from (\w+) import)'
    names = []
    for match in re.finditer(pattern, path.read_text(encoding='utf-8-sig'), re.MULTILINE):
        name = next(group for group in match.groups() if group)
        if (LIB_PATH / f'{name}.py').is_file() and name not in names:
            names.append(name)
    for name in list(names):
        names += [n for n in lib_imports(LIB_PATH / f'{name}.py') if n not in names]
    return names


def import_alone(name: str, path: Path) -> None:
    """Import a program with only its own folder on sys.path, as on the
    printer: lib/ has to come from the program's own sys.path line."""
    stubs = {'paho': paho, 'paho.mqtt': paho.mqtt, 'paho.mqtt.client': paho.mqtt.client}
    paths = [str(path.parent)] + [p for p in sys.path if Path(p).resolve() != LIB_PATH.resolve()]
    with mock.patch.dict(sys.modules, stubs), mock.patch.object(sys, 'path', paths):
        for module in [*lib_imports(path), path.stem]:
            sys.modules.pop(module, None)
        spec = importlib.util.spec_from_file_location(name, path)
        spec.loader.exec_module(importlib.util.module_from_spec(spec))


class LibPackagingTests(unittest.TestCase):
    def test_moonraker_scripts_copy_kobras_lib_modules(self):
        modules = lib_imports(MOONRAKER_APP / 'kobra.py', relative=True)
        self.assertIn('local_mqtt', modules)
        for script in ('moonraker.sh', 'app.sh'):
            text = (MOONRAKER_APP / script).read_text()
            for module in modules:
                with self.subTest(script=script, module=module):
                    self.assertRegex(text, rf'opt/rinkhals/lib/{module}\.py\s+\S*components/{module}\.py')

    def test_installer_swu_copies_the_ui_checks_lib_modules(self):
        modules = lib_imports(UI_PATH / 'check_updates.py')
        self.assertEqual(sorted(modules), ['anycubic_cloud', 'local_mqtt'])
        text = BUILD_SWU.read_text()
        for module in modules:
            with self.subTest(module=module):
                self.assertIn(f'opt/rinkhals/lib/{module}.py', text)

    def test_programs_find_lib_on_their_own(self):
        root = FILES / '3-rinkhals'
        programs = {
            'ui check': (UI_PATH / 'check_updates.py', {}),
            # supervisor.sh runs it with tools.sh's RINKHALS_ROOT
            'collector': (COLLECTOR_APP / 'collector.py', {'RINKHALS_ROOT': str(root)}),
        }
        for name, (path, env) in programs.items():
            with self.subTest(name), mock.patch.dict(os.environ, env):
                import_alone(f'testsupport.alone.{path.stem}', path)


if __name__ == '__main__':
    unittest.main()
