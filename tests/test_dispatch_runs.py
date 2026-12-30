"""A run that checked nothing is not the head's check."""
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('forge', Path(__file__).resolve().parents[1] / 'ci/automation-forge.py')
forge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(forge)


class DispatchRuns(unittest.TestCase):
    def test_a_run_that_never_ran_does_not_suppress_the_dispatch(self):
        for conclusion, dispatched in [('cancelled', True), ('startup_failure', True),
                                       ('failure', False), ('success', False), (None, False)]:
            posted = []

            def api(rules, method, endpoint, data=None):
                if method == 'POST':
                    posted.append(endpoint)
                    return {}
                return {'workflow_runs': [{'id': 1, 'conclusion': conclusion}]}

            with self.subTest(conclusion), patch.object(forge, 'api', side_effect=api):
                forge.dispatch_input_checks({'forge': 'github'}, '/repos/o/r', {'head': {'ref': 'b', 'sha': 'a' * 40}})
                self.assertEqual(bool(posted), dispatched)


if __name__ == '__main__':
    unittest.main()
