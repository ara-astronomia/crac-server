import asyncio
from unittest import TestCase, IsolatedAsyncioTestCase
from unittest.mock import Mock, AsyncMock, patch

from crac_protobuf import button_pb2 as b
from crac_protobuf.scheduler_pb2 import (
    AinSequence, DeviceCommand, Plan, Step, Wait, StartRequest, Run, ControlRequest)

from crac_server.scheduler.ain import Session, AinError, compile_ain
from crac_server.scheduler.engine import Engine, validate


def sequence(line='sequence.capture_batch(2, 3);', background=False):
    return AinSequence(filename='test.js', background=background,
                       source=f'var sequence = new Sequence();\n{line}\nsequence.start();')


class AinTests(TestCase):
    def test_mount_calls_and_coordinate_bounds(self):
        for call in ('unpark()', 'park()', 'enable_tracking()', 'disable_tracking()',
                     'slew(0, -90)', 'precise_goto(1, 0.7123, 41.2691)'):
            session = Session(Mock(), sequence(f'sequence.{call};'))
            self.assertTrue(session.uses_mount)
            self.assertEqual(session.uses_camera, call.startswith('precise_goto'))
        for call in ('unpark(1)', 'slew(24, 0)', 'slew(-1, 1)', 'slew(1, 91)',
                     'precise_goto(0, 1, 2)', 'precise_goto(1, 0, -91)'):
            with self.assertRaises(ValueError):
                compile_ain(sequence(f'sequence.{call};'), 'test')

    def test_literal_only(self):
        for line in ('sequence.evaluate("test");', 'sequence.wait(foo());',
                     'sequence.select_filter("x"); sequence.park();',
                     'sequence.wait(true);', 'sequence.wait(1e309);',
                     'sequence.capture_batch(-1, 0);', 'sequence.dome_open();',
                     'sequence.set_directory("/tmp");', 'sequence.set_object_name("x\\";");'):
            with self.subTest(line=line), self.assertRaises(ValueError):
                compile_ain(sequence(line), 'test')

    def test_compiles_fresh_name_and_preserves_input(self):
        item = sequence('sequence.set_object_name("test crac");\nsequence.select_filter("Filter #1");')
        script = compile_ain(item, 'fresh')
        self.assertIn('new Sequence("fresh")', script)
        self.assertIn('sequence.select_filter("Filter #1");', script)
        self.assertIn('new Sequence()', item.source)

    def test_background_requires_matching_wait_before_other_commands(self):
        action = Step(ain=sequence(background=True))
        finish = Step(wait=Wait(condition=Wait.AIN_FINISHED,timeout_seconds=30))
        delay = Step(wait=Wait(delay_seconds=1))
        power = Step(command=DeviceCommand(
            button=b.ButtonRequest(type=b.CCD_SWITCH, action=b.TURN_OFF)))
        for steps in ([action], [finish], [action, power, finish], [action, action, finish]):
            self.assertFalse(validate(Plan(name='test',steps=steps)).valid)
        self.assertTrue(validate(Plan(name='test',steps=[action,delay,finish,power])).valid)

    def test_previous_or_incomplete_ok_is_not_success(self):
        session = Session(Mock(), sequence())
        data = {'SEQUENCE_NAME': {'items':[dict(name='NAME', value='another')]},
                'SEQUENCE_STATE': {'state':'Ok','items':[dict(name='PROGRESS_TOTAL',value=2),
                                                        dict(name='PROGRESS',value=1)]}}
        session.agents.get.side_effect = lambda agent,name: data[name]
        with self.assertRaises(AinError):
            session.progress()
        data['SEQUENCE_NAME']['items'][0]['value'] = session.tag
        with self.assertRaises(AinError):
            session.progress()
        data['SEQUENCE_STATE']['items'][1]['value'] = 2
        self.assertTrue(session.progress()[0])


class RecoveryTests(IsolatedAsyncioTestCase):
    async def test_resume_requeries_without_replaying_or_accepting_another_run(self):
        agents = Mock(saving=False)
        engine = Engine(Mock(), agents=agents, interval=.002)
        self.addAsyncCleanup(engine.close)
        session = Session(agents, sequence())
        session.sent = session.started = True
        session.start = AsyncMock()
        cache = {}
        agents.get.side_effect = lambda device,name: cache.get(name,{})
        names = iter(['other', 'other', session.tag])

        async def refresh(pairs):
            cache['SEQUENCE_NAME'] = {'items':[dict(name='NAME',value=next(names))]}
            cache['SEQUENCE_STATE'] = {'state':'Ok','items':[
                dict(name='PROGRESS',value=9),dict(name='PROGRESS_TOTAL',value=9)]}
            return {(d,k):cache[k] for d,k in pairs}

        agents.refresh = AsyncMock(side_effect=refresh)
        with patch('crac_server.scheduler.engine.Session', return_value=session):
            engine.start(StartRequest(request_id='once',plan=Plan(name='test',steps=[Step(ain=session.item)])))
            async with asyncio.timeout(2):
                for _ in range(2):
                    while engine.run.state == Run.RUNNING:
                        await asyncio.sleep(.005)
                    self.assertEqual(engine.run.state,Run.PAUSED)
                    self.assertIn('different',engine.run.detail)
                    engine.control(ControlRequest(run_id=engine.run.run_id,action=ControlRequest.RESUME))
                await engine.task
        self.assertEqual(engine.run.state,Run.COMPLETED)
        session.start.assert_awaited_once()
        agents.client.send.assert_not_called()
