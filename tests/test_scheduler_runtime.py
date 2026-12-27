import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from crac_server.scheduler.agents import AgentDevices
from crac_server.scheduler.devices import Observatory
from crac_server.scheduler.engine import Engine
from crac_server.scheduler.runtime import ManualService, register
from crac_server.service.scheduler_service import SchedulerService


class RegisterWiringTests(TestCase):
    """register() binds the engine to the same components the manual
    controls use, and wraps every service to serialize writes with runs."""

    def test_register_binds_engine_agents_and_manual_services(self):
        with TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.ini"
            services = {key: Mock() for key in ("button", "curtains", "roof", "mount", "mirror")}
            emergency = Mock(max_reading_age=5)
            with patch("crac_server.config.Config") as config_cls, \
                    patch("crac_server.config.config_path", return_value=config), \
                    patch("crac_server.component.telescope.telescope"), \
                    patch("crac_server.component.roof.roof"), \
                    patch("crac_server.component.button_control.switches"), \
                    patch("crac_server.component.curtains.factory_curtain.curtain_east"), \
                    patch("crac_server.component.curtains.factory_curtain.curtain_west"), \
                    patch("crac_server.component.cover_mirror.cover_mirror"), \
                    patch("crac_server.component.cover_mirror.mock_without_mirror", return_value=True), \
                    patch("crac_server.component.client.indigo.get_indigo_client"), \
                    patch("crac_server.service.emergency_closure.emergency_closure", return_value=emergency), \
                    patch("crac_server.service.external_conditions.external_conditions"), \
                    patch("crac_server.scheduler.runtime.add_SchedulerServicer_to_server") as add:
                config_cls.getValue.side_effect = lambda key, section: {
                    ("driver", "telescope"): "simulator",
                    ("hostname", "telescope"): "localhost",
                    ("name", "indigo"): "indigo",
                }[key, section]
                config_cls.getInt.return_value = 7624
                config_cls.getFloat.return_value = 30.0
                server = Mock()
                engine, wrapped = register(server, services)

            self.assertIsInstance(engine, Engine)
            self.assertIsInstance(engine.devices, Observatory)
            self.assertIsInstance(engine.agents, AgentDevices)
            self.assertIsNone(engine.devices.mirror)
            self.assertEqual(engine.history_path, config.with_name("scheduler_history.json"))
            self.assertEqual(set(wrapped), set(services))
            for key, service in services.items():
                self.assertIsInstance(wrapped[key], ManualService)
                self.assertIs(wrapped[key].engine, engine)
                self.assertIs(wrapped[key].service, service)
            add.assert_called_once()
            servicer, bound_server = add.call_args.args
            self.assertIsInstance(servicer, SchedulerService)
            self.assertIs(servicer.engine, engine)
            self.assertIs(bound_server, server)
            self.assertTrue(callable(emergency.on_critical))
            emergency.on_critical()
            self.assertEqual(engine.run.state, 0)


class SchedulerGateTests(IsolatedAsyncioTestCase):
    """serve() registers the scheduler only when CRAC_SCHEDULER_ENABLED is
    on, and closes the engine on shutdown."""

    def patches(self, register_mock):
        server = Mock()
        server.add_insecure_port = Mock()

        async def wait():
            await asyncio.sleep(0.01)

        server.start = AsyncMock()
        server.wait_for_termination = wait
        weather = Mock()
        weather.watch = AsyncMock()
        ups = Mock()
        ups.watch = AsyncMock()
        return [
            patch("crac_server.app.build_components"),
            patch("crac_server.app.grpc.aio.server", return_value=server),
            patch("crac_server.app.WeatherService", return_value=weather),
            patch("crac_server.app.ups_service", return_value=ups),
            patch("crac_server.app.ButtonService"), patch("crac_server.app.CurtainsService"),
            patch("crac_server.app.RoofService"), patch("crac_server.app.TelescopeService"),
            patch("crac_server.app.CoverMirrorService"), patch("crac_server.app.GeographicServicer"),
            patch("crac_server.app.ImageConfigServicer"),
            patch("crac_server.app.add_WeatherServicer_to_server"),
            patch("crac_server.app.add_TelescopeServicer_to_server"),
            patch("crac_server.app.add_RoofServicer_to_server"),
            patch("crac_server.app.add_CurtainServicer_to_server"),
            patch("crac_server.app.add_ButtonServicer_to_server") ,
            patch("crac_server.app.add_CoverMirrorServicer_to_server"),
            patch("crac_server.app.add_UpsServicer_to_server"),
            patch("crac_server.app.add_GeographicServiceServicer_to_server"),
            patch("crac_server.app.add_ImageConfigServiceServicer_to_server"),
            patch("crac_server.app.Config"),
            patch("crac_server.scheduler.runtime.register", register_mock),
        ], server

    async def run_serve(self, env):
        from crac_server import app
        register_mock = Mock()
        scheduler = Mock()
        scheduler.close = AsyncMock()
        wrapped = {key: Mock() for key in ("button", "curtains", "roof", "mount", "mirror")}
        register_mock.return_value = (scheduler, wrapped)
        patches, server = self.patches(register_mock)
        for entry in patches:
            self.enterContext(entry)
        with patch.dict(os.environ, env):
            await app.serve()
        return register_mock, scheduler, wrapped

    async def test_scheduler_not_registered_when_the_gate_is_off(self):
        register_mock, scheduler, _ = await self.run_serve({"CRAC_SCHEDULER_ENABLED": ""})
        register_mock.assert_not_called()
        scheduler.close.assert_not_awaited()

    async def test_scheduler_registered_and_closed_when_the_gate_is_on(self):
        register_mock, scheduler, wrapped = await self.run_serve({"CRAC_SCHEDULER_ENABLED": "on"})
        register_mock.assert_called_once()
        server, services = register_mock.call_args.args
        self.assertEqual(set(services), set(wrapped))
        scheduler.close.assert_awaited_once()
        from crac_server import app
        add_button = app.add_ButtonServicer_to_server
        self.assertIs(add_button.call_args.args[0], wrapped["button"])
