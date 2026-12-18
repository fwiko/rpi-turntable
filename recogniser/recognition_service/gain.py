import asyncio
import logging
import math

log = logging.getLogger(__name__)

MIN_GAIN_DB = 0.0
MAX_GAIN_DB = 24.0


class GainError(RuntimeError):
    """The Liquidsoap input-gain control could not be reached or refused a command."""


class InputGainController:
    """Control the software preamplifier running inside Liquidsoap.

    Liquidsoap exposes its ``input_gain`` interactive variable on a telnet-style
    socket. Compose publishes that socket only on the Docker host's loopback
    interface; this controller runs in the host-networked recogniser container.
    """

    def __init__(self, config, host: str = "127.0.0.1", timeout: float = 2.5):
        self.host = host
        self.port = int(config.input_gain_control_port)
        self.timeout = timeout

    async def _command(self, command: str) -> str:
        writer = None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), timeout=self.timeout
            )
            writer.write((command + "\r\n").encode("ascii"))
            await writer.drain()
            response = await asyncio.wait_for(reader.readuntil(b"END\r\n"), timeout=self.timeout)
        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError) as exc:
            raise GainError(
                "Liquidsoap gain control is unavailable; check that source-stream is running and its control port is published on host loopback"
            ) from exc
        finally:
            if writer is not None:
                writer.close()
                try:
                    await writer.wait_closed()
                except OSError:
                    pass
        return response.decode("utf-8", "replace")

    @staticmethod
    def _lines(response: str) -> list[str]:
        return [line.strip() for line in response.replace("\r", "").splitlines() if line.strip() and line.strip() != "END"]

    async def status(self) -> dict:
        lines = self._lines(await self._command("var.get input_gain"))
        if not lines:
            raise GainError("Liquidsoap returned no input-gain value")
        if lines[0].lower().startswith(("error", "variable not found", "syntax error", "usage")):
            raise GainError(f"Liquidsoap rejected the gain query: {lines[0]}")
        try:
            linear = float(lines[0])
        except ValueError as exc:
            raise GainError(f"Liquidsoap returned an invalid input-gain value: {lines[0]}") from exc
        if not math.isfinite(linear) or linear <= 0:
            raise GainError("Liquidsoap returned an out-of-range input-gain value")
        return {
            "gain_db": round(20.0 * math.log10(linear), 2),
            "linear": round(linear, 6),
            "min_db": MIN_GAIN_DB,
            "max_db": MAX_GAIN_DB,
        }

    async def set_gain_db(self, gain_db: float) -> dict:
        if isinstance(gain_db, bool):
            raise ValueError("gain_db must be a number")
        try:
            db = float(gain_db)
        except (TypeError, ValueError) as exc:
            raise ValueError("gain_db must be a number") from exc
        if not math.isfinite(db) or db < MIN_GAIN_DB or db > MAX_GAIN_DB:
            raise ValueError(f"gain_db must be between {MIN_GAIN_DB:g} and {MAX_GAIN_DB:g}")

        linear = 10.0 ** (db / 20.0)
        # Liquidsoap 2.1's var.set parser rejects spaces around "=" for floats.
        lines = self._lines(await self._command(f"var.set input_gain={linear:.8f}"))
        if lines and lines[0].lower().startswith(("error", "variable not found", "syntax error", "usage")):
            raise GainError(f"Liquidsoap rejected the gain change: {lines[0]}")
        state = await self.status()
        log.info("Turntable input gain set to %.2f dB (linear %.6f)", state["gain_db"], state["linear"])
        return state
