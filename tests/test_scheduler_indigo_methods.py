from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from crac_server.scheduler.ain import (
    AGENT, RUN, AinError, Session, compile_ain)
from crac_server.scheduler.indigo_methods import (
    MAX_EXPANDED_BYTES, compile_calls)
from crac_server.scheduler.native import parse_task
from tests.scheduler_sources import (
    ain_sequence, indigo_task, native_session)


class CatalogTests(IsolatedAsyncioTestCase):
    def test_shared_calls(self):
        body = """sequence.enable_cooler(-35);
sequence.select_frame_type("Bias");
sequence.capture_batch(7, 0);
sequence.wait_until("2027-01-20 19:20:00");
sequence.unpark();
sequence.select_filter("V");
sequence.focus(8);"""
        self.assertIn(body, compile_ain(ain_sequence(body), 'test'))
        self.assertIn(body, parse_task(indigo_task(body))[1])
        self.assertTrue(native_session('sequence.unpark();').uses_mount)
        session = Session(Mock(), ain_sequence('sequence.focus(8);'))
        self.assertTrue(session.uses_camera)

    def test_repeat(self):
        for coords in ('scheduler_task.ra, scheduler_task.dec', '12, 30'):
            call = f'sequence.precise_goto(15, {coords});'
            body = ('sequence.repeat(8, function() {\n'
                    + call + '\nsequence.wait(15);\n});')
            session = native_session(body)
            self.assertTrue(session.uses_mount)
            self.assertEqual(session.scripts[0].count(call), 8)
            if coords == '12, 30':
                compiled = compile_ain(ain_sequence(body), 'test')
                self.assertEqual(compiled.count(call), 8)
            else:
                with self.assertRaises(ValueError):
                    compile_ain(ain_sequence(body), 'test')
                with self.assertRaises(ValueError):
                    parse_task(indigo_task(body, target=False))

    def test_reject_invalid(self):
        bodies = (
            'sequence.focus(0);',
            'sequence.focus(true);',
            'sequence.evaluate("x");',
            'sequence.capture_batch(1, 0);',
            'sequence.wait_until("2027-02-29 12:00:00");',
            'sequence.select_frame_type("Bias");\n'
            'sequence.capture_batch(0, 0);',
            'sequence.select_frame_type("Bias");\n'
            'sequence.select_frame_type("Light");\n'
            'sequence.capture_batch(1, 0);',
            'sequence.precise_goto(1, 24, 0);',
            'sequence.precise_goto(0, scheduler_task.ra, scheduler_task.dec);',
            'sequence.precise_goto(foo(), scheduler_task.ra, '
            'scheduler_task.dec);',
            'sequence.slew(scheduler_task.ra, scheduler_task.dec + 1);',
            'sequence.repeat(501, function() {\nsequence.wait(1);\n});',
        )
        for body in bodies:
            with self.subTest(body=body):
                with self.assertRaises(ValueError):
                    parse_task(indigo_task(body))
                with self.assertRaises(ValueError):
                    compile_ain(ain_sequence(body), 'test')

    def test_wait_until_strict_format(self):
        for body in ('sequence.wait_until("2027-1-5 3:4:5");',
                     'sequence.wait_until("2027-01-20 19:20");',
                     'sequence.wait_until("19:20:00");'):
            with self.subTest(body=body):
                with self.assertRaises(ValueError) as exc:
                    compile_ain(ain_sequence(body), 'test')
                self.assertIn('YYYY-MM-DD HH:MM:SS', str(exc.exception))
                with self.assertRaises(ValueError):
                    parse_task(indigo_task(body))

    def test_repeat_edges(self):
        bodies = (
            'sequence.repeat(2, function() {\n});',
            'sequence.repeat(2, function() {\nsequence.wait(1);',
            'sequence.repeat(2, function() {\n'
            'sequence.repeat(3, function() {\nsequence.wait(1);\n});\n});',
        )
        for body in bodies:
            with self.subTest(body=body):
                with self.assertRaises(ValueError):
                    parse_task(indigo_task(body))
                with self.assertRaises(ValueError):
                    compile_ain(ain_sequence(body), 'test')
        boundary = 'sequence.repeat(500, function() {\nsequence.wait(1);\n});'
        parse_task(indigo_task(boundary))
        compile_ain(ain_sequence(boundary), 'test')
        too_many = '\n'.join(['sequence.wait(1);'] * 501)
        with self.assertRaises(ValueError):
            parse_task(indigo_task(too_many))
        with self.assertRaises(ValueError):
            compile_ain(ain_sequence(too_many), 'test')

    def test_expanded_size_limit(self):
        call = f'sequence.set_object_name("{"x" * 120}");'
        per_call = len(call.encode()) + 1
        fitting = MAX_EXPANDED_BYTES // per_call
        self.assertLess(fitting, 500)
        self.assertEqual(compile_calls([call] * fitting), [call] * fitting)
        with self.assertRaisesRegex(ValueError, '64 KiB'):
            compile_calls([call] * (fitting + 1))

    def test_source_size_limit(self):
        padding = '\n//' + 'x' * 70000
        item = ain_sequence('sequence.wait(1);')
        item.source += padding
        with self.assertRaisesRegex(ValueError, '64 KiB'):
            compile_ain(item, 'test')
        task = indigo_task('sequence.wait(1);')
        task.source += padding
        with self.assertRaisesRegex(ValueError, '64 KiB'):
            parse_task(task)

    async def test_device_checks_before_upload(self):
        cases = (
            ('focus(5)', 'FILTER_FOCUSER_LIST'),
            ('select_filter("V")', 'FILTER_WHEEL_LIST'),
            ('precise_goto(5, scheduler_task.ra, scheduler_task.dec)',
             'solver'),
        )
        for call, reason in cases:
            session = native_session(f'sequence.{call};')
            session.agents.names = {}
            session.agents.refresh = AsyncMock(return_value={
                (AGENT, RUN): {'state': 'Idle'},
                ('Imager Agent', 'AGENT_START_PROCESS'): {'state': 'Ok'},
                ('Imager Agent', 'FILTER_CCD_LIST'): {
                    'state': 'Ok', 'items': [{'name': 'CCD', 'value': True}]}})
            with self.assertRaisesRegex(AinError, reason):
                await session.prepare(AsyncMock(), native=True)
            session.agents.client.send.assert_not_called()

    async def test_device_checks_happy_path(self):
        session = native_session(
            'sequence.select_filter("V");\nsequence.focus(5);\n'
            'sequence.precise_goto(5, scheduler_task.ra, scheduler_task.dec);')
        session.agents.names = {}
        session.agents.mount_name = 'Mount Simulator'
        session.agents.get = Mock(return_value={'state': 'Idle', 'items': []})
        ok = {'state': 'Ok'}
        session.agents.refresh = AsyncMock(return_value={
            (AGENT, RUN): {'state': 'Idle'},
            ('Imager Agent', 'AGENT_START_PROCESS'): ok,
            ('Imager Agent', 'FILTER_CCD_LIST'): {
                'state': 'Ok', 'items': [{'name': 'CCD', 'value': True}]},
            ('Imager Agent', 'FILTER_FOCUSER_LIST'): {
                'state': 'Ok', 'items': [{'name': 'Focuser', 'value': True}]},
            ('Imager Agent', 'FILTER_WHEEL_LIST'): {
                'state': 'Ok', 'items': [{'name': 'Wheel', 'value': True}]},
            ('Mount Agent', 'FILTER_MOUNT_LIST'): {
                'state': 'Ok',
                'items': [{'name': 'Mount Simulator', 'value': True}]},
            ('Mount Agent', 'AGENT_START_PROCESS'): dict(ok, items=[]),
            ('Mount Simulator', 'CONNECTION'): {
                'state': 'Ok',
                'items': [{'name': 'CONNECTED', 'value': True}]},
            ('Platesolver Agent', 'AGENT_START_PROCESS'): {
                'state': 'Ok',
                'items': [{'name': 'PRECISE_GOTO', 'value': True}]},
            ('Platesolver Agent', 'FILTER_RELATED_AGENT_LIST'): {
                'state': 'Ok',
                'items': [{'name': 'Mount Agent', 'value': True},
                          {'name': 'Imager Agent', 'value': True}]},
        })
        await session.prepare(AsyncMock(), native=True)
        session.agents.client.send.assert_not_called()
