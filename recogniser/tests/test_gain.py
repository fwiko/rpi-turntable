import asyncio
import math
import unittest
from unittest.mock import AsyncMock, patch

from recognition_service import Config
from recognition_service.gain import GainError, InputGainController


class InputGainTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.controller = InputGainController(Config(input_gain_control_port=12345), timeout=0.2)
        self.controller._command = AsyncMock()

    async def test_status_reads_and_converts_linear_gain(self):
        self.controller._command.return_value = "1.995262\r\nEND\r\n"
        state = await self.controller.status()
        self.assertAlmostEqual(state["gain_db"], 6.0, places=2)
        self.assertAlmostEqual(state["linear"], 1.995262)
        self.assertEqual(state["min_db"], 0.0)
        self.assertEqual(state["max_db"], 24.0)
        self.controller._command.assert_awaited_once_with("var.get input_gain")

    async def test_set_sends_linear_factor_then_verifies_value(self):
        self.controller._command.side_effect = ["OK\r\nEND\r\n", "3.98107171\r\nEND\r\n"]
        state = await self.controller.set_gain_db(12)
        self.assertAlmostEqual(state["gain_db"], 12.0, places=2)
        set_command = self.controller._command.await_args_list[0].args[0]
        self.assertTrue(set_command.startswith("var.set input_gain="))
        factor = float(set_command.rsplit("=", 1)[1].strip())
        self.assertAlmostEqual(factor, 10 ** (12 / 20), places=6)
        self.assertEqual(self.controller._command.await_args_list[1].args, ("var.get input_gain",))

    async def test_rejects_values_outside_supported_range(self):
        for invalid in (-0.1, 24.1, math.nan, math.inf, "loud", None, True):
            with self.assertRaises(ValueError):
                await self.controller.set_gain_db(invalid)
        self.controller._command.assert_not_awaited()

    async def test_liquidsoap_errors_become_gain_errors(self):
        for response in ("Variable not found.\r\nEND\r\n", "Syntax error or variable not found.\r\nEND\r\n", "garbage\r\nEND\r\n", "END\r\n"):
            self.controller._command = AsyncMock(return_value=response)
            with self.assertRaises(GainError):
                await self.controller.status()
        self.controller._command = AsyncMock(return_value="Variable not found.\r\nEND\r\n")
        with self.assertRaises(GainError):
            await self.controller.set_gain_db(6)

    async def test_unreachable_socket_becomes_gain_error(self):
        controller = InputGainController(Config(input_gain_control_port=12345), timeout=0.2)
        with patch("recognition_service.gain.asyncio.open_connection", AsyncMock(side_effect=OSError("refused"))):
            with self.assertRaisesRegex(GainError, "unavailable"):
                await controller.status()

    async def test_timeout_becomes_gain_error(self):
        # A listener that accepts but never sends END exercises the read timeout.
        async def stall(reader, writer):
            try:
                await reader.read(100)
                await asyncio.sleep(0.4)
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(stall, "127.0.0.1", 0)
        async def stop_server():
            server.close()
            await server.wait_closed()

        self.addAsyncCleanup(stop_server)
        port = server.sockets[0].getsockname()[1]
        controller = InputGainController(Config(input_gain_control_port=port), timeout=0.15)
        with self.assertRaisesRegex(GainError, "unavailable"):
            await controller.status()


if __name__ == "__main__":
    unittest.main()
