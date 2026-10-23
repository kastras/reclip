import asyncio
import importlib
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from runtime_health import TelegramHealth
from tools import runtime


class TelegramHealthTests(unittest.TestCase):
    def setUp(self):
        self.clock = mock.patch("runtime_health.time.monotonic", return_value=1000)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)
        self.health = TelegramHealth()
        self.thread = mock.Mock()
        self.thread.is_alive.return_value = True

    def ready(self):
        self.health.tick(True)
        self.health.polled()

    def status(self):
        return self.health.status(True, self.thread)

    def test_disabled_and_dead_thread(self):
        self.assertEqual(self.health.status(False, None), ("disabled", True))
        self.assertEqual(self.health.status(True, None), ("thread_stopped", False))
        self.thread.is_alive.return_value = False
        self.assertEqual(self.status(), ("thread_stopped", False))

    def test_startup_and_healthy_idle_polling(self):
        self.assertEqual(self.status(), ("starting", False))
        self.ready()
        self.now.return_value = 1050
        self.assertEqual(self.status(), ("ok", True))

    def test_stalled_event_loop_and_stopped_updater(self):
        self.ready()
        self.now.return_value = 1061
        self.assertEqual(self.status(), ("loop_stalled", False))
        self.health.tick(False)
        self.assertEqual(self.status(), ("polling_stopped", False))

    def test_polling_hang_despite_live_loop(self):
        self.ready()
        self.now.return_value = 1121
        self.health.tick(True)
        self.assertEqual(self.status(), ("polling_stalled", False))

    def test_network_failures_do_not_trigger_restart_but_conflicts_do(self):
        self.ready()
        self.health.polled("connection_error")
        self.assertEqual(self.status(), ("connection_error", True))
        self.health.polled("polling_error")
        self.assertEqual(self.status(), ("polling_error", False))
        self.health.polled()
        self.assertEqual(self.status(), ("ok", True))

    def test_long_download_allowed_but_stuck_handler_detected(self):
        self.ready()
        self.health.handling(True)
        self.now.return_value = 1500
        self.ready()
        self.assertEqual(self.status(), ("ok", True))
        self.now.return_value = 1901
        self.ready()
        self.assertEqual(self.status(), ("handler_stalled", False))
        self.health.handling(False)
        self.assertEqual(self.status(), ("ok", True))


class RuntimeTests(unittest.TestCase):
    def test_supervisor_exits_and_stops_child_after_failed_probes(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
        self.addCleanup(runtime.stop_child, child)
        with mock.patch.object(runtime.subprocess, "Popen", return_value=child), mock.patch.object(
            runtime, "probe", return_value=(False, "loop_stalled")
        ) as probe:
            self.assertEqual(runtime.supervise([], interval=0, grace=0, max_failures=3), 1)
        self.assertEqual(probe.call_count, 3)
        self.assertIsNotNone(child.poll())

    def test_transient_failure_resets_counter(self):
        child = mock.Mock()
        child.poll.side_effect = [None, None, None, None, 0, 0]
        with mock.patch.object(runtime.subprocess, "Popen", return_value=child), mock.patch.object(
            runtime, "probe", side_effect=[(False, "unhealthy"), (True, "ok"), (False, "unhealthy"), (True, "ok")]
        ):
            self.assertEqual(runtime.supervise([], interval=0, grace=0, max_failures=2), 0)

    def test_sigterm_stops_supervised_process(self):
        process = subprocess.Popen([sys.executable, str(ROOT / "tools/runtime.py"), sys.executable,
                                    "-c", "import time; time.sleep(60)"])
        try:
            time.sleep(0.5)
            process.send_signal(signal.SIGTERM)
            self.assertEqual(process.wait(timeout=15), 0)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()

    def test_probe_rejects_redirect_login_page_and_connection_failure(self):
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.read.return_value = b"<html>login</html>"
        with mock.patch.object(runtime.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value = response
            self.assertEqual(runtime.probe(), (False, "web_unreachable"))
            opener.return_value.open.side_effect = OSError("connection refused")
            self.assertEqual(runtime.probe(), (False, "web_unreachable"))


class HealthEndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": ""}):
            cls.module = importlib.import_module("app")

    def test_health_is_public_and_fails_when_bot_thread_dies(self):
        client = self.module.app.test_client()
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": ""}):
            response = client.get("/health")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json["telegram"], "disabled")
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "test"}), mock.patch.object(self.module, "telegram_thread", None):
            response = client.get("/health")
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json["telegram"], "thread_stopped")

    def test_handler_tracking_clears_on_exception(self):
        async def failing(update, context):
            self.assertIsNotNone(self.module.telegram_health.handling_since)
            raise RuntimeError("handler failed")
        with self.assertRaises(RuntimeError):
            asyncio.run(self.module.monitored_telegram_handler(failing)(None, None))
        self.assertIsNone(self.module.telegram_health.handling_since)

    def test_polling_instrumentation_handles_empty_updates_and_network_errors(self):
        if not self.module.TELEGRAM_LIB_AVAILABLE:
            self.skipTest("Telegram library unavailable")
        from telegram.error import Conflict, NetworkError
        bot = self.module.MonitoredTelegramBot(token="123:test")
        with mock.patch.object(self.module.ExtBot, "get_updates", new_callable=mock.AsyncMock) as poll:
            poll.return_value = ()
            self.assertEqual(asyncio.run(bot.get_updates()), ())
            self.assertIsNotNone(self.module.telegram_health.poll_activity)
            self.assertIsNone(self.module.telegram_health.poll_error)
            for error, expected in [(NetworkError("offline"), "connection_error"), (Conflict("duplicate"), "polling_error")]:
                poll.side_effect = error
                with self.assertRaises(type(error)):
                    asyncio.run(bot.get_updates())
                self.assertEqual(self.module.telegram_health.poll_error, expected)
