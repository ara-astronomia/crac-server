from unittest import TestCase

from crac_server.scheduler.indigo_methods import METHODS, Status, compile_calls


class CatalogCoverageTests(TestCase):
    def test_reserved_methods_are_not_literal_calls(self):
        for name, spec in METHODS.items():
            for task in (True, False):
                if spec.status == Status.SUPPORTED and (not task or spec.task):
                    continue
                with self.subTest(name=name, task=task), self.assertRaises(ValueError) as exc:
                    compile_calls([f'sequence.{name}();'], task=task)
                self.assertIn(spec.reason, str(exc.exception))

    def test_unknown_method_is_not_enabled(self):
        for task in (True, False):
            with self.assertRaises(ValueError):
                compile_calls(['sequence.future_method();'], task=task)
