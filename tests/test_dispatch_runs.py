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

    def test_the_policy_can_name_the_workflow_that_holds_the_test_job(self):
        for rules, workflow in [({}, 'pr-checks.yml'), ({'testWorkflow': 'checks.yml'}, 'checks.yml')]:
            posted = []

            def api(rules, method, endpoint, data=None):
                if method == 'POST':
                    posted.append(endpoint)
                return {'workflow_runs': []}

            with self.subTest(workflow), patch.object(forge, 'api', side_effect=api):
                # True tells the caller to copy the result of `test` to a commit status.
                self.assertTrue(forge.dispatch_input_checks(
                    {'forge': 'github', 'inputCheckWorkflows': ['checks.yml'], **rules},
                    '/repos/o/r', {'head': {'ref': 'b', 'sha': 'a' * 40}}))
                self.assertIn('/repos/o/r/actions/workflows/' + workflow + '/dispatches', posted)
                self.assertEqual(len(posted), len({'checks.yml', workflow}))
        with self.assertRaises(ValueError):
            forge.pr_checks_workflow({'testWorkflow': '../x.yml'})


if __name__ == '__main__':
    unittest.main()
