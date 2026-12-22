"""Settings that used to be fixed values: address, port, public URL, projects folder, user name."""

import getpass
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import settings  # noqa: E402

NAMES = ("BIND_ADDR", "PORT", "PUBLIC_URL", "TERMINAL_URL", "TERMINAL_SOCKET", "PROJECTS_DIR", "BOARD_USER", "XDG_RUNTIME_DIR")


def env(**values):
    """os.environ with none of the settings set, plus the given ones."""
    clean = {k: v for k, v in os.environ.items() if k not in NAMES}
    return mock.patch.dict(os.environ, {**clean, **values}, clear=True)


class Defaults(unittest.TestCase):
    def test_loopback_and_8101(self):
        with env():
            self.assertEqual(settings.public_url(), "http://127.0.0.1:8101")
            self.assertEqual(settings.public_host(), "127.0.0.1")

    def test_projects_dir_is_home_code(self):
        with env():
            self.assertEqual(settings.projects_dir(), Path.home() / "code")

    def test_board_user_is_the_current_user(self):
        with env():
            self.assertEqual(settings.board_user(), getpass.getuser())


class FromBindAndPort(unittest.TestCase):
    def test_public_url_follows_bind_and_port(self):
        with env(BIND_ADDR="192.0.2.10", PORT="9001"):
            self.assertEqual(settings.public_url(), "http://192.0.2.10:9001")

    def test_all_interfaces_is_not_an_address(self):
        """0.0.0.0 is where to listen, not where to send people: links fall back to loopback."""
        with env(BIND_ADDR="0.0.0.0"):
            self.assertEqual(settings.public_url(), "http://127.0.0.1:8101")


class Explicit(unittest.TestCase):
    def test_public_url_wins_and_loses_its_trailing_slash(self):
        with env(BIND_ADDR="127.0.0.1", PUBLIC_URL="https://board.example.test/"):
            self.assertEqual(settings.public_url(), "https://board.example.test")
            self.assertEqual(settings.public_host(), "board.example.test")

    def test_projects_dir_expands_home(self):
        with env(PROJECTS_DIR="~/work"):
            self.assertEqual(settings.projects_dir(), Path.home() / "work")

    def test_board_user(self):
        with env(BOARD_USER="someone"):
            self.assertEqual(settings.board_user(), "someone")

    def test_terminal_is_a_private_socket_reached_through_the_board(self):
        with env(PUBLIC_URL="http://192.0.2.10:8101", XDG_RUNTIME_DIR="/run/user/1234"):
            self.assertEqual(settings.terminal_target(), "unix:/run/user/1234/claude-sessions/ttyd.sock")
            self.assertEqual(settings.terminal_link_base(), "http://192.0.2.10:8101/term")
            self.assertIsNone(settings.terminal_url())
        with env(TERMINAL_SOCKET="/srv/t.sock"):
            self.assertEqual(settings.terminal_target(), "unix:/srv/t.sock")

    def test_terminal_url_keeps_ttyd_on_its_own_port(self):
        with env(PUBLIC_URL="http://192.0.2.10:8101", TERMINAL_URL="http://192.0.2.20:7000/"):
            self.assertEqual(settings.terminal_url(), "http://192.0.2.20:7000")
            self.assertEqual(settings.terminal_target(), "http://192.0.2.20:7000")
            self.assertEqual(settings.terminal_link_base(), "http://192.0.2.20:7000")


class ProjectsDirReachesTheApp(unittest.TestCase):
    """The modules read PROJECTS_DIR at import, as the app does after load_env. A fresh interpreter each time."""

    def run_py(self, code, **values):
        import subprocess
        clean = {k: v for k, v in os.environ.items() if k not in NAMES}
        out = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parent.parent,
                             env={**clean, **values}, capture_output=True, text=True, check=True)
        return out.stdout.strip()

    def test_board_and_shown_follow_projects_dir(self):
        code = "import board, shown; print(board.CODE_ROOT); print(shown.ROOTS[0])"
        self.assertEqual(self.run_py(code, PROJECTS_DIR="/srv/work").splitlines(), ["/srv/work", "/srv/work"])

    def test_sessions_group_under_projects_dir(self):
        code = ("import board, workspace; print(workspace.project_of('/srv/work/alpha/src', board.CODE_ROOT)[0]); "
                "print(workspace.project_of(str(__import__('pathlib').Path.home() / 'code' / 'alpha'), board.CODE_ROOT)[0])")
        first, second = self.run_py(code, PROJECTS_DIR="/srv/work").splitlines()
        self.assertEqual(first, "alpha")
        self.assertNotEqual(second, "alpha")


class LoadEnvReadsTheAppsOwnFolder(unittest.TestCase):
    def test_env_next_to_the_script_is_read(self):
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / ".env").write_text("PROJECTS_DIR=/srv/from-dot-env\n")
            code = ("import sys; from svc import config; config.load_env('x', sys.argv[1]); "
                    "import settings; print(settings.projects_dir())")
            clean = {k: v for k, v in os.environ.items() if k not in NAMES}
            out = subprocess.run([sys.executable, "-c", code, str(Path(d) / "app.py")], env={**clean, "XDG_CONFIG_HOME": d},
                                 cwd=Path(__file__).resolve().parent.parent, capture_output=True, text=True, check=True)
        self.assertEqual(out.stdout.strip(), "/srv/from-dot-env")


if __name__ == "__main__":
    unittest.main()
