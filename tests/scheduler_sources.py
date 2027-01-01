from unittest.mock import Mock

from crac_protobuf.scheduler_pb2 import AinSequence, IndigoTask

from crac_server.scheduler.native import NativeSession


def ain_sequence(body, filename='test.js'):
    return AinSequence(filename=filename, source=(
        f'var sequence = new Sequence();\n{body}\nsequence.start();'))


def indigo_task(body, target=True, filename='test.task'):
    header = '// @task Test\n'
    if target:
        header += '// @target 12:00:00 +30:00:00\n'
    return IndigoTask(filename=filename, source=(
        header + 'var sequence = new Sequence(scheduler_task.name);\n'
        f'{body}\nsequence.start();'))


def native_session(body, target=True):
    item = AinSequence(tasks=[indigo_task(body, target)])
    return NativeSession(Mock(), item)
