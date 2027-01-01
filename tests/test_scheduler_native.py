from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from crac_protobuf.scheduler_pb2 import AinSequence, IndigoTask

from crac_server.scheduler.native import (
    tasks_for, NativeSession, AinError, START, TASKS, CURRENT, STATE, PROGRESS, HOOKS, ROLES, ADD)

SOURCE = """// @task Test
// @target 00:42:44.28 +41:16:08.76
var sequence = new Sequence(scheduler_task.name);
sequence.slew(scheduler_task.ra, scheduler_task.dec);
sequence.repeat(2, function() {
sequence.capture_batch(1, 1);
});
sequence.start();"""


def prop(state='Ok', **items):
    return dict(state=state,items=[dict(name=k,value=v) for k,v in items.items()])


class TestNative(IsolatedAsyncioTestCase):
    def setUp(self):
        self.item = AinSequence(tasks=[IndigoTask(filename='test.task',source=SOURCE)])
        self.session = NativeSession(Mock(), self.item)

    def test_repeat(self):
        self.assertEqual(tasks_for(self.item)[0].count('capture_batch'),2)
        self.assertTrue(self.session.uses_mount)
        self.assertIn("sequence.slew(scheduler_task.ra, scheduler_task.dec);", tasks_for(self.item)[0])

    def test_invalid(self):
        texts = ('eval("x");', 'sequence.wait(alert());', 'sequence.park();')
        for text in texts:
            self.item.tasks[0].source = SOURCE.replace('sequence.capture_batch(1, 1);',text)
            with self.assertRaises(ValueError):
                tasks_for(self.item)

    def test_repeat_count_limit(self):
        self.item.tasks[0].source = SOURCE.replace(
            'sequence.repeat(2, function() {',
            'sequence.repeat(999, function() {')
        with self.assertRaisesRegex(ValueError,'Troppe ripetizioni'):
            tasks_for(self.item)

    def test_nested_repeat(self):
        self.item.tasks[0].source = SOURCE.replace(
            'sequence.capture_batch(1, 1);',
            'sequence.repeat(3, function() {\n'
            'sequence.capture_batch(1, 1);\n});')
        with self.assertRaises(ValueError):
            tasks_for(self.item)

    def test_duplicate(self):
        self.item.tasks.add(filename='other.task',source=SOURCE)
        with self.assertRaisesRegex(ValueError,'duplicato'):
            tasks_for(self.item)

    async def test_preserve_existing_queue(self):
        s=self.session
        s.snapshot=AsyncMock(return_value={START:prop(), CURRENT:prop(STATE='IDLE'),
            TASKS:prop(**{'1':'existing'}), ADD:prop(), HOOKS:prop(),
            ROLES:prop(SCRIPTING='Scripting Agent',IMAGER='Imager Agent',MOUNT='Mount Agent')})
        s.write=AsyncMock()
        with self.assertRaisesRegex(AinError,'queue'):
            await s.start(AsyncMock())
        s.write.assert_not_called()

    async def test_results(self):
        s=self.session
        s.ids={'1'}
        data={START:prop('Busy'),TASKS:prop(**{'1':'test'}),STATE:prop(TOTAL=1,DONE=0,FAILED=0),
              CURRENT:prop(STATE='RUNNING'),PROGRESS:prop(PROGRESS=50)}
        s.snapshot=AsyncMock(return_value=data)
        self.assertFalse((await s.read_progress())[0])
        self.assertEqual(s.fraction,.5)
        data.update({START:prop(),CURRENT:prop(STATE='IDLE')})
        with self.assertRaises(AinError):
            await s.read_progress()
        data[STATE]=prop(TOTAL=1,DONE=0,FAILED=1)
        with self.assertRaises(AinError):
            await s.read_progress()
        data[STATE]=prop(TOTAL=1,DONE=1,FAILED=0)
        self.assertTrue((await s.read_progress())[0])
