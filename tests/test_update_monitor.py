"""The shared monitor judges each source fetcher on its own."""
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location('update_monitor', Path(__file__).resolve().parents[1] / 'ci/update-monitor.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

SOURCE = '''{ fetchFromGitHub, fetchurl }: {
  version = "1.0";
  src = fetchFromGitHub { owner = "o"; repo = "main"; tag = "v${version}"; hash = "x"; };
  extra = fetchFromGitHub {
    owner = "o";
    repo = "second";
    rev = finalAttrs.version;
    hash = "y";
  };
  passthru = { inherit fetchurl fetchFromGitHub; };
}'''


class UnreadableFetchers(unittest.TestCase):
    def test_a_readable_neighbour_does_not_hide_an_unreadable_fetcher(self):
        self.assertEqual(m.unreadable(SOURCE), [{'fetcher': 'fetchFromGitHub', 'line': 4}])


if __name__ == '__main__':
    unittest.main()
