from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from crac_server.scheduler.ain import AGENT, RUN, AinError, Session, compile_ain
from crac_server.scheduler.native import NativeSession, parse_task


def task(body, target=True):
    header = '// @task Test\n'
    if target:
        header += '// @target 12:00:00 +30:00:00\n'
    return SimpleNamespace(filename='test.task', source=(
        header + f'var sequence = new Sequence(scheduler_task.name);\n{body}\nsequence.start();'))


def ain(body):
    return SimpleNamespace(filename='test.js', source=(
        f'var sequence = new Sequence();\n{body}\nsequence.start();'))


def native(body):
    return NativeSession(Mock(), SimpleNamespace(tasks=[task(body)], source='', background=False))


class CatalogTests(IsolatedAsyncioTestCase):
    def test_shared_calls(self):
        body = """sequence.enable_cooler(-35);
sequence.select_frame_type("Bias");
sequence.capture_batch(7, 0);
sequence.wait_until("2027-01-20 19:20:00");
sequence.unpark();
sequence.select_filter("V");
sequence.focus(8);"""
        self.assertIn(body, compile_ain(ain(body), 'test'))
        self.assertIn(body, parse_task(task(body))[1])
        self.assertTrue(native('sequence.unpark();').uses_mount)
        self.assertTrue(Session(Mock(), ain('sequence.focus(8);')).uses_camera)

    def test_repeat(self):
        for coords in ('scheduler_task.ra, scheduler_task.dec', '12, 30'):
            call = f'sequence.precise_goto(15, {coords});'
            body = 'sequence.repeat(8, function() {\n' + call + '\nsequence.wait(15);\n});'
            session = native(body)
            self.assertTrue(session.uses_mount)
            self.assertEqual(session.scripts[0].count(call), 8)
            if coords == '12, 30':
                self.assertEqual(compile_ain(ain(body), 'test').count(call), 8)
            else:
                with self.assertRaises(ValueError):
                    compile_ain(ain(body), 'test')
                with self.assertRaises(ValueError):
                    parse_task(task(body, target=False))

    def test_reject_invalid(self):
        for body in ('sequence.focus(0);', 'sequence.focus(true);', 'sequence.evaluate("x");',
                     'sequence.capture_batch(1, 0);', 'sequence.wait_until("2027-02-29 12:00:00");',
                     'sequence.select_frame_type("Bias");\nsequence.capture_batch(0, 0);',
                     'sequence.select_frame_type("Bias");\nsequence.select_frame_type("Light");\n'
                     'sequence.capture_batch(1, 0);', 'sequence.precise_goto(1, 24, 0);',
                     'sequence.precise_goto(0, scheduler_task.ra, scheduler_task.dec);',
                     'sequence.precise_goto(foo(), scheduler_task.ra, scheduler_task.dec);',
                     'sequence.slew(scheduler_task.ra, scheduler_task.dec + 1);',
                     'sequence.repeat(501, function() {\nsequence.wait(1);\n});'):
            with self.subTest(body=body):
                with self.assertRaises(ValueError):
                    parse_task(task(body))
                with self.assertRaises(ValueError):
                    compile_ain(ain(body), 'test')

    async def test_device_checks_before_upload(self):
        for call, reason in [('focus(5)', 'FILTER_FOCUSER_LIST'),
                             ('precise_goto(5, scheduler_task.ra, scheduler_task.dec)', 'solver')]:
            session = native(f'sequence.{call};')
            session.agents.names = {}
            session.agents.refresh = AsyncMock(return_value={
                (AGENT, RUN): {'state': 'Idle'},
                ('Imager Agent', 'AGENT_START_PROCESS'): {'state': 'Ok'},
                ('Imager Agent', 'FILTER_CCD_LIST'): {
                    'state': 'Ok', 'items': [{'name': 'CCD', 'value': True}]}})
            with self.assertRaisesRegex(AinError, reason):
                await session.prepare(AsyncMock(), native=True)
            session.agents.client.send.assert_not_called()
