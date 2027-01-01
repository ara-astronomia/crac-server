from unittest import TestCase

from crac_server.scheduler.indigo_methods import (
    INDIGO_VERSION, METHODS, Method, Status, compile_calls)

MINIMAL_CALLS = {
    'wait_until': 'sequence.wait_until("2027-01-20 19:20:00");',
    'capture_batch': 'sequence.capture_batch(1, 1);',
    'slew': 'sequence.slew(1, 1);',
    'precise_goto': 'sequence.precise_goto(1, 1, 1);',
    'focus': 'sequence.focus(1);',
}


def minimal_call(name, spec):
    if name in MINIMAL_CALLS:
        return MINIMAL_CALLS[name]
    kinds = {'n': '1', 'i': '1', 's': '"x"'}
    params = ', '.join(kinds[kind] for kind in spec.signature)
    return f'sequence.{name}({params});'


class CatalogCoverageTests(TestCase):
    def test_reserved_methods_are_not_literal_calls(self):
        for name, spec in METHODS.items():
            for task in (True, False):
                if spec.status == Status.SUPPORTED and (not task or spec.task):
                    continue
                with self.subTest(name=name, task=task):
                    with self.assertRaises(ValueError) as exc:
                        compile_calls([f'sequence.{name}();'], task=task)
                    self.assertIn(spec.reason, str(exc.exception))

    def test_unknown_method_is_not_enabled(self):
        for task in (True, False):
            kind = 'Task' if task else 'Ain'
            with self.subTest(task=task), self.assertRaises(ValueError) as exc:
                compile_calls(['sequence.future_method();'], task=task)
            self.assertEqual(
                str(exc.exception),
                f'Istruzione {kind} non supportata: sequence.future_method();')

    def test_supported_methods_are_accepted(self):
        for name, spec in METHODS.items():
            if spec.status != Status.SUPPORTED:
                continue
            call = minimal_call(name, spec)
            for task in (True, False):
                if task and not spec.task:
                    continue
                with self.subTest(name=name, task=task):
                    self.assertEqual(compile_calls([call], task=task), [call])

    def test_method_invariants(self):
        for kwargs in (
                dict(signature=None),
                dict(signature='n', status=Status.PENDING, reason='r'),
                dict(signature=None, status=Status.EXCLUDED),
                dict(signature='', task=False),
                dict(signature='x'),
                dict(signature='n', coordinates=True)):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                Method('', **kwargs)
        Method('', '')

    def test_indigo_version_format(self):
        self.assertRegex(INDIGO_VERSION, r'^\d+\.\d+-\d+$')
