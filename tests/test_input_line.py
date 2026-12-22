"""Runs the JavaScript tests for the code that finds Claude's input line on the terminal screen."""

import shutil
import subprocess
import unittest
from pathlib import Path


class InputLineTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_input_line(self):
        run = subprocess.run(["node", "--test", str(Path(__file__).with_name("input_line.cjs"))], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_term_links(self):
        run = subprocess.run(["node", "--test", str(Path(__file__).with_name("term_links.cjs"))], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
