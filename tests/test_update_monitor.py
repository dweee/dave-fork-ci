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

    def test_a_wrapper_pin_is_read(self):
        text = 'mkGithubComponent {\n  owner = "o";\n  repo = "c";\n  version = "1.0";\n}'
        self.assertEqual(m.wrapped(text), [{'fetcher': 'wrapper', 'line': 2, 'repo': 'o/c', 'ref': 'v1.0'}])

    def test_a_new_pin_beneath_a_directory_declaration_shows_up(self):
        items = [{'kind': 'held', 'file': 'pkgs/d/', 'reason': 'r', 'pins': 1}]
        report = {'updates': [], 'errors': [], 'manualReview': [], 'unreadable': [],
                  'readPins': [('pkgs/d/a.nix', 'o/a', 'v1'), ('pkgs/d/b.nix', 'o/new', 'v1')]}
        self.assertEqual(m.classify(report, items, {}, {})['unclassified'], ['pkgs/d/'])

    def test_raw_file_pins_count_for_their_directory(self):
        url = 'https://raw.githubusercontent.com/o/r/abc/a.yaml'
        findings, manual, raw, opaque = {}, [], [], []
        m.collect('pkgs/d/a.nix', f'url = "{url}";\n hash = "sha256-old=";', findings, manual, raw, opaque)
        report = {'updates': [], 'errors': [], 'manualReview': manual, 'unreadable': opaque,
                  'readPins': m.read_pins(findings, raw)}
        items = [{'kind': 'held', 'file': 'pkgs/d/', 'reason': 'r', 'pins': 0}]
        self.assertEqual(m.classify(report, items, {}, {})['unclassified'], ['pkgs/d/'])


if __name__ == '__main__':
    unittest.main()
