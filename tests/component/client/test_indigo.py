import json
import logging
import socket
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from crac_server.component.client.indigo import (
    IndigoClient,
    KEEPALIVE_INTERVAL,
    KEEPALIVE_SCRIPT,
    get_indigo_client,
    _clients,
)

RealThread = threading.Thread


class TestIndigoClient(unittest.TestCase):

    def setUp(self):
        patcher = patch("crac_server.component.client.indigo.threading.Thread")
        self.addCleanup(patcher.stop)
        self.thread_cls = patcher.start()
        self.client = IndigoClient(hostname="test-host", port=1234)
        self.client._socket = MagicMock()
        self.sent = []
        self.client._socket.sendall.side_effect = self.sent.append

    def test_init_starts_the_read_and_keepalive_threads(self):
        self.assertEqual(self.thread_cls.call_count, 2)
        targets = {c.kwargs["target"] for c in self.thread_cls.call_args_list}
        self.assertEqual(targets, {self.client._read_loop, self.client._keepalive_loop})
        for c in self.thread_cls.call_args_list:
            self.assertTrue(c.kwargs["daemon"])
        self.assertEqual(self.thread_cls.return_value.start.call_count, 2)

    def _sleep_then_stop_after(self, sleeps, n):
        def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= n:
                self.client._running = False
        return fake_sleep

    def test_is_device_connected_reads_the_cache_without_asking_indigo(self):
        self.client._handle_message({
            "defSwitchVector": {"device": "Dev", "name": "CONNECTION",
                                "items": [{"name": "CONNECTED", "value": True}]}
        })
        self.assertTrue(self.client.is_device_connected("Dev"))
        self.assertEqual(self.sent, [])

    def test_is_device_connected_asks_once_when_the_cache_is_empty(self):
        self.assertFalse(self.client.is_device_connected("Dev", timeout=0))
        self.assertEqual(len(self.sent), 1)
        self.assertIn(b'"CONNECTION"', self.sent[0])

    def test_connect_clears_read_timeout_after_connecting(self):
        # regressione: create_connection(timeout=5) lascia il timeout attivo
        # anche sulle recv() successive, facendo scadere il thread di lettura
        # ogni volta che INDIGO resta silenzioso per 5s e causando reconnect
        # continui scambiati per errori di connessione.
        mock_socket = MagicMock()
        with patch("crac_server.component.client.indigo.socket.create_connection", return_value=mock_socket):
            self.client._connect()
        mock_socket.settimeout.assert_called_once_with(None)

    def test_connect_clears_the_properties_cache(self):
        self.client._handle_message({"defSwitchVector": {"device": "Dev", "name": "CONNECTION", "items": []}})
        with patch("crac_server.component.client.indigo.socket.create_connection", return_value=MagicMock()):
            self.client._connect()
        self.assertIsNone(self.client.get_property("Dev", "CONNECTION", timeout=0))

    def test_reconnect_closes_the_socket_and_clears_the_cache(self):
        self.client._handle_message({
            "defSwitchVector": {"device": "Dev", "name": "CONNECTION",
                                "items": [{"name": "CONNECTED", "value": True}]}
        })
        stale_socket = self.client._socket
        self.client._connected_devices.add("Dev")

        self.client.reconnect()

        # shutdown() before close(): a thread blocked in recv() with no
        # timeout on this socket isn't guaranteed to wake up from close()
        # alone (unspecified by POSIX, often a no-op on Linux for a fd
        # closed from a different thread) - shutdown() reliably does.
        stale_socket.shutdown.assert_called_once_with(socket.SHUT_RDWR)
        stale_socket.close.assert_called_once()
        call_order = [c[0] for c in stale_socket.method_calls]
        self.assertEqual(call_order, ["shutdown", "close"])
        self.assertIsNone(self.client._socket)
        self.assertIsNone(self.client.get_property("Dev", "CONNECTION", timeout=0))
        self.assertEqual(self.client._connected_devices, set())
        self.assertEqual(self.client.seconds_since_last_message("Dev"), float("inf"))

    def test_seconds_since_last_message_can_be_asked_about_one_device(self):
        self.client._handle_message({
            "defSwitchVector": {"device": "Dev", "name": "P", "items": []}
        })
        self.assertLess(self.client.seconds_since_last_message("Dev"), 1.0)
        self.assertEqual(self.client.seconds_since_last_message("OtherDev"), float("inf"))

    def test_seconds_since_last_message_is_infinite_before_anything_arrives(self):
        self.assertEqual(self.client.seconds_since_last_message(), float("inf"))

    def test_seconds_since_last_message_resets_on_any_message_from_any_device(self):
        self.client._handle_message({"defSwitchVector": {"device": "Dev", "name": "P", "items": []}})
        self.assertLess(self.client.seconds_since_last_message(), 1.0)

    def test_handle_message_caches_def_vector(self):
        self.client._handle_message({
            "defSwitchVector": {"device": "Dev", "name": "AUX_COVER", "items": [{"name": "OPEN", "value": True}]}
        })
        prop = self.client.get_property("Dev", "AUX_COVER", timeout=0)
        self.assertEqual(prop["items"][0]["name"], "OPEN")

    def test_handle_message_updates_on_set_vector(self):
        self.client._handle_message({"defSwitchVector": {"device": "Dev", "name": "P", "items": []}})
        self.client._handle_message({"setSwitchVector": {"device": "Dev", "name": "P", "items": [{"name": "X", "value": 1}]}})
        prop = self.client.get_property("Dev", "P", timeout=0)
        self.assertEqual(prop["items"], [{"name": "X", "value": 1}])

    def test_partial_set_vector_preserves_previously_known_items(self):
        # regressione: INDIGO manda spesso solo l'item cambiato (es. un
        # setNumberVector con solo RA, senza DEC) - sostituire di netto la
        # proprietà in cache perdeva i valori non toccati da quell'update.
        self.client._handle_message({
            "defNumberVector": {"device": "Dev", "name": "COORDS", "state": "Ok",
                                 "items": [{"name": "RA", "value": 1.0}, {"name": "DEC", "value": 2.0}]}
        })
        self.client._handle_message({
            "setNumberVector": {"device": "Dev", "name": "COORDS", "state": "Ok",
                                 "items": [{"name": "RA", "value": 1.5}]}
        })
        prop = self.client.get_property("Dev", "COORDS", timeout=0)
        items = {i["name"]: i["value"] for i in prop["items"]}
        self.assertEqual(items, {"RA": 1.5, "DEC": 2.0})

    def test_handle_message_ignores_unrelated_keys(self):
        self.client._handle_message({"getProperties": {"device": "Dev", "name": "P"}})
        self.assertIsNone(self.client.get_property("Dev", "P", timeout=0))

    def test_handle_message_ignores_a_plain_string_message_key(self):
        # regressione: INDIGO manda anche {"message": "testo"}, un valore
        # stringa e non un vector - _handle_message() non deve crashare
        # provando a fare .get("device") su una stringa.
        self.client._handle_message({"message": "Server started."})

    def test_delete_property_with_name_removes_only_that_property(self):
        self.client._handle_message({"defSwitchVector": {"device": "Dev", "name": "CONNECTION", "items": []}})
        self.client._handle_message({"defSwitchVector": {"device": "Dev", "name": "AUX_COVER", "items": []}})
        self.client._handle_message({"deleteProperty": {"device": "Dev", "name": "CONNECTION"}})
        self.assertIsNone(self.client.get_property("Dev", "CONNECTION", timeout=0))
        self.assertIsNotNone(self.client.get_property("Dev", "AUX_COVER", timeout=0))

    def test_delete_property_without_name_removes_the_whole_device(self):
        self.client._handle_message({"defSwitchVector": {"device": "Dev", "name": "CONNECTION", "items": []}})
        self.client._handle_message({"defSwitchVector": {"device": "Dev", "name": "AUX_COVER", "items": []}})
        self.client._handle_message({"defSwitchVector": {"device": "OtherDev", "name": "CONNECTION", "items": []}})
        self.client._handle_message({"deleteProperty": {"device": "Dev"}})
        self.assertIsNone(self.client.get_property("Dev", "CONNECTION", timeout=0))
        self.assertIsNone(self.client.get_property("Dev", "AUX_COVER", timeout=0))
        self.assertIsNotNone(self.client.get_property("OtherDev", "CONNECTION", timeout=0))

    def test_get_property_missing_returns_none_after_timeout(self):
        result = self.client.get_property("Dev", "Missing", timeout=0.05)
        self.assertIsNone(result)

    def test_send_writes_json_with_trailing_newline(self):
        self.client.send({"newSwitchVector": {"device": "Dev"}})
        sent = self.client._socket.sendall.call_args[0][0]
        self.assertIn(b'"device": "Dev"', sent)
        self.assertTrue(sent.endswith(b"\n"))

    def test_send_logs_every_call_to_indigo_at_info(self):
        with self.assertLogs("crac_server.component.client.indigo", level="INFO") as logs:
            self.client.send({"getProperties": {"version": 512, "device": "Dev", "name": "CONNECTION"}})
        self.assertIn("getProperties Dev CONNECTION", logs.output[0])

    def test_send_returns_false_and_drops_socket_on_error(self):
        self.client._socket.sendall.side_effect = OSError("boom")
        result = self.client.send({"foo": "bar"})
        self.assertFalse(result)
        self.assertIsNone(self.client._socket)

    def test_send_without_connection_returns_false(self):
        self.client._socket = None
        self.assertFalse(self.client.send({"foo": "bar"}))

    def test_send_with_log_false_and_no_socket_logs_nothing_at_any_level(self):
        self.client._socket = None
        with self.assertNoLogs("crac_server.component.client.indigo", level=logging.NOTSET):
            self.assertFalse(self.client.send({"foo": "bar"}, log=False))

    def test_send_with_log_false_does_not_log_send_errors(self):
        self.client._socket.sendall.side_effect = OSError("boom")
        with self.assertNoLogs("crac_server.component.client.indigo", level=logging.NOTSET):
            self.assertFalse(self.client.send({"foo": "bar"}, log=False))
        self.assertIsNone(self.client._socket)

    def test_send_holds_the_send_lock_while_writing_to_the_socket(self):
        lock_states = []

        def check_locked(payload):
            lock_states.append(self.client._send_lock.locked())

        self.client._socket.sendall.side_effect = check_locked
        self.assertTrue(self.client.send({"foo": "bar"}))
        self.assertEqual(lock_states, [True])

    def test_concurrent_sends_do_not_interleave_payloads(self):
        wire = bytearray()
        barrier = threading.Barrier(8)

        def chunked_sendall(payload):
            half = len(payload) // 2
            wire.extend(payload[:half])
            time.sleep(0)
            wire.extend(payload[half:])

        def send_n(i):
            barrier.wait()
            self.client.send({"n": i})

        self.client._socket.sendall.side_effect = chunked_sendall
        threads = [RealThread(target=send_n, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        lines = bytes(wire).split(b"\n")
        self.assertEqual(lines[-1], b"")
        payloads = [json.loads(line) for line in lines[:-1]]
        self.assertEqual(sorted(p["n"] for p in payloads), list(range(8)))

    def test_a_command_dropped_for_lack_of_connection_is_logged(self):
        self.client._socket = None
        with self.assertLogs("crac_server.component.client.indigo", level="WARNING") as logs:
            self.client.send({"newSwitchVector": {"device": "Dev", "name": "MOUNT_PARK"}})
        self.assertIn("newSwitchVector Dev MOUNT_PARK", logs.output[0])

    def test_connect_device_sends_connection_and_get_properties_once(self):
        # deve inviare entrambe: il solo CONNECTION non basta se il device
        # risultava già connesso lato INDIGO (indigo_ignore_connection_change
        # lo tratta da no-op e non ri-espone le proprietà al nuovo client).
        self.client.connect_device("Dev")
        self.client.connect_device("Dev")
        self.assertEqual(self.client._socket.sendall.call_count, 2)
        sent_messages = [c.args[0] for c in self.client._socket.sendall.call_args_list]
        self.assertTrue(any(b'"CONNECTED"' in m for m in sent_messages))
        self.assertTrue(any(b'"getProperties"' in m for m in sent_messages))

    def test_connect_device_not_marked_connected_if_send_fails(self):
        self.client._socket.sendall.side_effect = OSError("boom")
        self.client.connect_device("Dev")
        self.assertNotIn("Dev", self.client._connected_devices)
        # un tentativo successivo (es. dopo una riconnessione) deve ritentare,
        # non restare bloccato per sempre
        self.client._socket = MagicMock()
        self.client.connect_device("Dev")
        self.assertIn("Dev", self.client._connected_devices)

    def test_keepalive_targets_a_nonexistent_device(self):
        self.assertEqual(KEEPALIVE_SCRIPT, {"getProperties": {"version": 512, "device": "CRAC-KEEPALIVE"}})
        with self.assertNoLogs("crac_server.component.client.indigo", level=logging.NOTSET):
            self.assertTrue(self.client._send_keepalive())
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(json.loads(self.sent[0].decode("utf-8")), KEEPALIVE_SCRIPT)
        self.assertTrue(self.sent[0].endswith(b"\n"))

    def test_keepalive_without_a_server_reply_does_not_reset_seconds_since_last_message(self):
        self.client._handle_message({
            "defSwitchVector": {"device": "Mount", "name": "P", "items": []}
        })
        with self.client._lock:
            old = time.monotonic() - 300.0
            self.client._last_message_at = old
            self.client._last_message_at_by_device["Mount"] = old

        with patch.object(self.client, "_handle_message") as handle:
            self.assertTrue(self.client._send_keepalive())
        handle.assert_not_called()
        self.assertGreaterEqual(self.client.seconds_since_last_message(), 300.0)
        self.assertGreaterEqual(self.client.seconds_since_last_message("Mount"), 300.0)

    def test_keepalive_is_skipped_silently_when_not_connected(self):
        self.client._socket = None
        with self.assertNoLogs("crac_server.component.client.indigo", level=logging.NOTSET):
            self.assertFalse(self.client._send_keepalive())
        self.assertEqual(self.sent, [])

    def test_keepalive_loop_sends_at_the_keepalive_interval_until_stopped(self):
        sleeps = []
        with patch("crac_server.component.client.indigo.time.sleep",
                   side_effect=self._sleep_then_stop_after(sleeps, 3)):
            self.client._keepalive_loop()

        self.assertEqual(sleeps, [2.5] * 3)
        self.assertLess(KEEPALIVE_INTERVAL, 5.0)
        keepalives = [m for m in self.sent if b"getProperties" in m]
        self.assertEqual(len(keepalives), 2)
        for payload in keepalives:
            self.assertEqual(json.loads(payload.decode("utf-8")), KEEPALIVE_SCRIPT)

    def test_keepalive_loop_survives_a_keepalive_exception(self):
        sleeps = []
        calls = []

        def flaky_keepalive():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("boom")

        with patch("crac_server.component.client.indigo.time.sleep",
                   side_effect=self._sleep_then_stop_after(sleeps, 3)), \
                patch.object(self.client, "_send_keepalive", side_effect=flaky_keepalive):
            with self.assertLogs("crac_server.component.client.indigo", level="ERROR") as logs:
                self.client._keepalive_loop()

        self.assertEqual(len(calls), 2)
        self.assertIn("Keepalive round failed", logs.output[0])
        self.assertIsNotNone(logs.records[0].exc_info)

    def test_read_loop_reconnects_after_the_server_closes_the_connection(self):
        closed_socket = MagicMock()
        closed_socket.recv.return_value = b""
        self.client._socket = closed_socket
        self.client._running = True
        new_socket = MagicMock()
        reconnects = []

        def fake_connect():
            reconnects.append(True)
            with self.client._socket_lock:
                self.client._socket = new_socket
            self.client._running = False

        with patch.object(self.client, "_connect", side_effect=fake_connect), \
                patch("crac_server.component.client.indigo.time.sleep"):
            self.client._read_loop()

        self.assertEqual(len(reconnects), 1)
        self.assertIs(self.client._socket, new_socket)

    def test_keepalive_loop_resumes_on_the_new_socket_after_a_reconnect(self):
        first_socket = self.client._socket
        new_socket = MagicMock()
        new_socket.sendall.side_effect = self.sent.append
        sleeps = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 2:
                with self.client._socket_lock:
                    self.client._socket = None
            elif len(sleeps) == 3:
                with self.client._socket_lock:
                    self.client._socket = new_socket
            elif len(sleeps) >= 4:
                self.client._running = False

        with patch("crac_server.component.client.indigo.time.sleep", side_effect=fake_sleep):
            self.client._keepalive_loop()

        self.assertEqual(first_socket.sendall.call_count, 1)
        self.assertEqual(new_socket.sendall.call_count, 1)
        self.assertEqual(len(self.sent), 2)
        for payload in self.sent:
            self.assertEqual(json.loads(payload.decode("utf-8")), KEEPALIVE_SCRIPT)


class TestGetIndigoClient(unittest.TestCase):

    def setUp(self):
        patcher = patch("crac_server.component.client.indigo.threading.Thread")
        self.addCleanup(patcher.stop)
        patcher.start()
        _clients.clear()

    def test_returns_singleton_per_host_and_port(self):
        first = get_indigo_client("host", 1)
        second = get_indigo_client("host", 1)
        third = get_indigo_client("host", 2)
        self.assertIs(first, second)
        self.assertIsNot(first, third)


class TestIndigoClientConnectionLogging(unittest.TestCase):

    LOGGER = "crac_server.component.client.indigo"

    def setUp(self):
        patcher = patch("crac_server.component.client.indigo.threading.Thread")
        self.addCleanup(patcher.stop)
        patcher.start()
        self.client = IndigoClient(hostname="test-host", port=1234)

    def _connection_refused(self):
        return patch(
            "crac_server.component.client.indigo.socket.create_connection",
            side_effect=OSError("connection refused"),
        )

    def test_a_failure_retried_every_second_is_logged_once(self):
        with self._connection_refused():
            with self.assertLogs(self.LOGGER, level="ERROR") as captured:
                for _ in range(30):
                    self.client._connect()
        self.assertEqual(len(captured.records), 1)
        message = captured.records[0].getMessage()
        self.assertIn("[IndigoClient]", message)
        self.assertIn("device_unreachable", message)
        self.assertIn("connection refused", message)

    def test_reconnection_after_a_failure_is_logged(self):
        with self._connection_refused():
            self.client._connect()
        with patch("crac_server.component.client.indigo.socket.create_connection"):
            with self.assertLogs(self.LOGGER, level="INFO") as captured:
                self.client._connect()
        self.assertTrue(any("recovered" in r.getMessage() for r in captured.records))

    def test_a_new_failure_after_a_reconnection_is_logged_again(self):
        with self._connection_refused():
            self.client._connect()
        with patch("crac_server.component.client.indigo.socket.create_connection"):
            self.client._connect()
        with self._connection_refused():
            with self.assertLogs(self.LOGGER, level="ERROR") as captured:
                self.client._connect()
        self.assertEqual(len(captured.records), 1)

    def test_a_dropped_connection_and_the_failed_retries_are_one_transition(self):
        with self.assertLogs(self.LOGGER, level="ERROR") as captured:
            self.client._on_read_failure(ConnectionError("connection closed by peer"))
            with self._connection_refused():
                for _ in range(10):
                    self.client._connect()
        self.assertEqual(len(captured.records), 1)
        message = captured.records[0].getMessage()
        self.assertIn("device_unreachable", message)
        self.assertIn("connection closed by peer", message)
