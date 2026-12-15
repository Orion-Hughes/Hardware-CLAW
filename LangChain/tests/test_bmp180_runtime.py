"""Native fault injection uses the production bundle; Wire transport is fake."""
import os
from pathlib import Path
import shutil
import subprocess
import unittest
import uuid

from hardware_claw.catalog import KnowledgeCatalog
from hardware_claw.catalog.driver_bundles import bundle_bytes, project_driver_bundles

ROOT = Path(__file__).resolve().parents[2]


class BMP180RuntimeTests(unittest.TestCase):
    def test_manifest_uses_checked_local_driver(self):
        profile = KnowledgeCatalog().get('bmp180')['profile']
        dependencies = profile['driver_profile']['dependencies']
        self.assertEqual([(d['name'], d['resolution']) for d in dependencies],
                         [('HwClawBMP180', 'local_bundle')])
        self.assertIn('HwClawBMP180.h', profile['driver_profile']['headers'])
        bundle, = project_driver_bundles({'hardware': {'baro': {'profile': profile}}})
        self.assertIn('lib/HwClawBMP180/src/HwClawBMP180.cpp', bundle_bytes(bundle))

    def test_reference_vector_and_injected_round_trip_failures(self):
        compiler = shutil.which('g++') or shutil.which('clang++')
        if not compiler:
            self.skipTest('Native C++ compiler missing')
        fixture = Path(__file__).parent / 'fixtures/bmp180_host'
        source = ROOT / 'LangChain/knowledge/drivers/HwClawBMP180/src'
        folder = ROOT / 'temp/bmp180-native-tests' / uuid.uuid4().hex
        folder.mkdir(parents=True)
        binary = folder / ('probe.exe' if os.name == 'nt' else 'probe')
        built = subprocess.run(
            [compiler, '-std=c++11', '-Wall', '-Wextra', '-Werror',
             '-I' + str(fixture), '-I' + str(source), str(fixture / 'probe.cpp'),
             str(source / 'HwClawBMP180.cpp'), '-o', str(binary)],
            capture_output=True, text=True, timeout=40)
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        result = subprocess.run([str(binary)], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('PASS: BMP180 reference vector', result.stdout)
