#!/usr/bin/env python3
"""
Voice Assistant Gateway - Main Entry Point (Klara + Hermes)

Connects 3CX PBX to Google Gemini 3.8 Live for real-time voice AI interactions,
delegating calendar/email/memory/task actions to Hermes Agent.
Supports both auto-answered inbound calls and outbound calls via local HTTP API.
"""

import asyncio
import logging
import signal
import sys
import threading
import time
from typing import Optional

from aiohttp import web

from audio_bridge import AudioBridge
from config import Config, get_config
from gemini_client import GeminiVoiceClient
from sip_client import SipCall, SipClient
from tools import configure_hangup_callback, configure_hermes, report_call_summary

logger = logging.getLogger(__name__)

# Retry configuration
MAX_REGISTRATION_RETRIES = 0  # 0 = infinite retries
RETRY_DELAY_SECONDS = 10


class VoiceAssistantGateway:
    """Main application class that orchestrates SIP, Gemini Live, and the local Control API."""

    def __init__(self, config: Config):
        self.config = config
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)

        configure_hermes(config.hermes)
        configure_hangup_callback(self._hangup_active_call)

        self.audio_bridge = AudioBridge(
            sip_sample_rate=8000,  # G.711 default
            gemini_input_rate=config.gemini.send_sample_rate,
            gemini_output_rate=config.gemini.receive_sample_rate,
        )

        self.sip_client: Optional[SipClient] = None
        self.gemini_client: Optional[GeminiVoiceClient] = None
        self._gemini_task: Optional[asyncio.Future] = None
        self._playback_task: Optional[asyncio.Future] = None
        self._control_runner: Optional[web.AppRunner] = None
        self._pending_call_context: Optional[str] = None
        self._pending_initial_prompt: Optional[str] = None
        self._pending_call_target: Optional[str] = None
        self._active_call_direction: str = "inbound"
        self._active_call_peer: str = ""
        self._active_call_goal: Optional[str] = None
        self._running = False
        self._shutdown_requested = False

        logger.info("VoiceAssistantGateway initialized")

    def _hangup_active_call(self) -> None:
        if self.sip_client:
            self.sip_client.hangup_current_call()

    def _create_sip_client(self) -> SipClient:
        return SipClient(
            config=self.config.sip,
            audio_bridge=self.audio_bridge,
            loop=self.loop,
        )

    def _on_call_started(self, call: SipCall) -> None:
        """Callback when a SIP call is connected (inbound or outbound)."""
        if self.gemini_client or self._gemini_task:
            logger.info("Call started event received, but Gemini session already active - skipping")
            return

        logger.info("Call connected - starting Gemini Live session")
        self.audio_bridge.reset_state()

        call_context = self._pending_call_context
        initial_prompt = self._pending_initial_prompt
        self._active_call_direction = "outbound" if self._pending_call_target else "inbound"
        self._active_call_goal = call_context
        try:
            remote_uri = call.getInfo().remoteUri
            self._active_call_peer = self._pending_call_target or remote_uri
        except Exception:
            remote_uri = ""
            self._active_call_peer = self._pending_call_target or "unknown"
        if self._active_call_direction == "inbound" and remote_uri:
            caller_note = f"Incoming call from: {remote_uri}. If a display name is shown, greet them naturally by name."
            call_context = f"{caller_note}\n{call_context}" if call_context else caller_note
        self._pending_call_context = None
        self._pending_initial_prompt = None
        self._pending_call_target = None

        def handle_interrupted() -> None:
            if call.audio_port:
                call.audio_port.clear_playback_buffer()

        self.gemini_client = GeminiVoiceClient(
            config=self.config.gemini,
            audio_bridge=self.audio_bridge,
            on_interrupted=handle_interrupted,
            call_context=call_context,
            initial_prompt=initial_prompt,
        )

        self._gemini_task = asyncio.run_coroutine_threadsafe(
            self.gemini_client.start_session(),
            self.loop,
        )
        self._playback_task = asyncio.run_coroutine_threadsafe(
            self._playback_loop(call),
            self.loop,
        )

        logger.info("Gemini Live session started for call")

    def _on_call_ended(self, call: SipCall) -> None:
        """Callback when a SIP call ends."""
        logger.info("Call ended - stopping Gemini session")
        self._pending_call_context = None
        self._pending_initial_prompt = None
        self._pending_call_target = None

        transcript: list[str] = []
        if self.gemini_client:
            transcript = list(self.gemini_client.transcript)
            asyncio.run_coroutine_threadsafe(
                self.gemini_client.stop_session(),
                self.loop,
            )
            self.gemini_client = None

        if self._gemini_task:
            self._gemini_task.cancel()
            self._gemini_task = None

        if self._playback_task:
            self._playback_task.cancel()
            self._playback_task = None

        if transcript and self.config.hermes.enabled:
            direction = self._active_call_direction
            peer = self._active_call_peer
            goal = self._active_call_goal
            threading.Thread(
                target=report_call_summary,
                args=(direction, peer, goal, transcript),
                daemon=True,
            ).start()

        self._active_call_direction = "inbound"
        self._active_call_peer = ""
        self._active_call_goal = None
        logger.info("Gemini session stopped")

    async def _playback_loop(self, call: SipCall) -> None:
        """Background task to feed audio from Gemini to the SIP call."""
        logger.debug("Starting playback loop")

        while call._connected and call.audio_port:
            try:
                audio_data = await asyncio.wait_for(
                    self.audio_bridge.get_for_sip(),
                    timeout=0.1,
                )
                if audio_data and call.audio_port:
                    call.audio_port.add_playback_audio(audio_data)
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Playback loop error: {e}")
                await asyncio.sleep(0.1)

        logger.debug("Playback loop ended")

    def _check_control_auth(self, request: web.Request) -> Optional[web.Response]:
        """Verify Bearer auth on control endpoints."""
        expected = self.config.control_api.api_key
        if not expected:
            if self.config.control_api.host not in ("127.0.0.1", "localhost"):
                return web.json_response(
                    {"error": "KLARA_API_KEY must be set when binding beyond localhost"},
                    status=403,
                )
            return None

        auth = request.headers.get("Authorization", "")
        if auth != f"Bearer {expected}":
            return web.json_response({"error": "Unauthorized"}, status=401)
        return None

    async def _handle_health(self, request: web.Request) -> web.Response:
        in_call = bool(self.gemini_client is not None)
        return web.json_response(
            {
                "status": "ok",
                "sip_registered": bool(self.sip_client and self.sip_client.is_registered),
                "in_call": in_call,
                "hermes_connected": self.config.hermes.enabled,
            }
        )

    async def _handle_outbound_call(self, request: web.Request) -> web.Response:
        auth_err = self._check_control_auth(request)
        if auth_err:
            return auth_err

        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)

        target = str(body.get("target", "")).strip()
        goal = str(body.get("goal", "")).strip()
        greeting = str(body.get("initial_prompt", "")).strip()

        if not target:
            return web.json_response({"error": "'target' phone number or extension is required"}, status=400)
        if not self.sip_client or not self.sip_client.is_registered:
            return web.json_response({"error": "SIP client is not registered"}, status=503)

        self._pending_call_target = target
        self._pending_call_context = goal or None
        self._pending_initial_prompt = greeting or (
            f"The outbound call just connected. Introduce yourself politely as the user's assistant and accomplish this goal: {goal}"
            if goal
            else None
        )

        try:
            self.sip_client.make_call(target)
        except Exception as e:
            self._pending_call_target = None
            self._pending_call_context = None
            self._pending_initial_prompt = None
            return web.json_response({"error": str(e)}, status=409)

        return web.json_response({"status": "dialing", "target": target})

    async def _handle_hangup(self, request: web.Request) -> web.Response:
        auth_err = self._check_control_auth(request)
        if auth_err:
            return auth_err

        if self.sip_client:
            self.sip_client.hangup_current_call()
        return web.json_response({"status": "hangup_requested"})

    async def _start_control_api(self) -> None:
        if not self.config.control_api.enabled:
            return
        app = web.Application()
        app.router.add_get("/health", self._handle_health)
        app.router.add_post("/call", self._handle_outbound_call)
        app.router.add_post("/hangup", self._handle_hangup)

        self._control_runner = web.AppRunner(app)
        await self._control_runner.setup()
        site = web.TCPSite(
            self._control_runner,
            self.config.control_api.host,
            self.config.control_api.port,
        )
        await site.start()
        logger.info(
            f"Control API listening on http://{self.config.control_api.host}:{self.config.control_api.port}"
        )

    def _try_register(self) -> bool:
        try:
            if self.sip_client:
                try:
                    self.sip_client.stop()
                except Exception as e:
                    logger.debug(f"Cleanup error: {e}")

            self.sip_client = self._create_sip_client()
            self.sip_client.start(
                on_call_started=self._on_call_started,
                on_call_ended=self._on_call_ended,
            )

            max_wait = 10
            for _ in range(max_wait * 10):
                if self._shutdown_requested:
                    return False
                if self.sip_client.is_registered:
                    return True
                time.sleep(0.1)

            return self.sip_client.is_registered

        except Exception as e:
            logger.error(f"Registration attempt failed: {e}")
            return False

    def start(self) -> None:
        """Start the Voice Assistant Gateway with retry logic."""
        if self._running:
            logger.warning("Gateway already running")
            return

        logger.info("Starting Voice Assistant Gateway...")
        self._running = True
        retry_count = 0

        while not self._shutdown_requested:
            retry_count += 1
            if MAX_REGISTRATION_RETRIES > 0 and retry_count > MAX_REGISTRATION_RETRIES:
                logger.error(f"Max registration retries ({MAX_REGISTRATION_RETRIES}) exceeded")
                break

            if retry_count > 1:
                logger.info(f"Registration attempt {retry_count}...")

            if self._try_register():
                logger.info("=" * 60)
                logger.info("Voice Assistant Gateway is READY")
                logger.info(f"Extension: {self.config.sip.extension}")
                logger.info(f"Server: {self.config.sip.server}:{self.config.sip.port}")
                logger.info(f"Gemini Model: {self.config.gemini.model}")
                logger.info(f"Hermes Bridge: {'enabled' if self.config.hermes.enabled else 'disabled'}")
                logger.info("Waiting for incoming or outbound calls...")
                logger.info("=" * 60)
                return

            if self._shutdown_requested:
                break

            logger.warning(f"Registration failed. Retrying in {RETRY_DELAY_SECONDS} seconds...")
            for _ in range(RETRY_DELAY_SECONDS * 10):
                if self._shutdown_requested:
                    break
                time.sleep(0.1)

        self._running = False

    def stop(self) -> None:
        """Stop the Voice Assistant Gateway."""
        if self._shutdown_requested:
            return

        logger.info("Stopping Voice Assistant Gateway...")
        self._shutdown_requested = True
        self._running = False

        if self.sip_client:
            try:
                self.sip_client.stop()
            except Exception as e:
                logger.debug(f"SIP client stop error: {e}")

        logger.info("Voice Assistant Gateway stopped")

    def run_forever(self) -> None:
        """Run the gateway until interrupted."""
        self.start()

        if not self._running:
            logger.error("Failed to start gateway")
            return

        self.loop.run_until_complete(self._start_control_api())

        try:
            while self._running and not self._shutdown_requested:
                self.loop.run_until_complete(asyncio.sleep(1))

                if self.sip_client and not self.sip_client.is_registered:
                    logger.warning("Lost SIP registration, attempting to reconnect...")
                    self._running = False
                    self.start()

        except KeyboardInterrupt:
            logger.info("Interrupted by user")
        finally:
            if self._control_runner:
                self.loop.run_until_complete(self._control_runner.cleanup())
            self.stop()


def setup_signal_handlers(gateway: VoiceAssistantGateway) -> None:
    def signal_handler(signum, frame):
        logger.info(f"Received signal {signum}")
        gateway.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)


def main() -> None:
    print("""
╔═══════════════════════════════════════════════════════════╗
║      Voice Assistant Gateway - Klara ↔ Hermes             ║
║      3CX SIP ↔ Gemini 3.8 Live ↔ Hermes Agent             ║
╚═══════════════════════════════════════════════════════════╝
    """)

    try:
        config = get_config()
        logger.info(f"Configuration loaded:\n{config}")

        gateway = VoiceAssistantGateway(config)
        setup_signal_handlers(gateway)
        gateway.run_forever()

    except ValueError as e:
        logger.error(f"Configuration error: {e}")
        logger.info(f"Retrying in {RETRY_DELAY_SECONDS} seconds...")
        time.sleep(RETRY_DELAY_SECONDS)
        main()
    except ImportError as e:
        logger.error(f"Import error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        logger.info("Interrupted by user")
        sys.exit(0)
    except Exception as e:
        logger.exception(f"Unexpected error: {e}")
        logger.info(f"Retrying in {RETRY_DELAY_SECONDS} seconds...")
        time.sleep(RETRY_DELAY_SECONDS)
        main()


if __name__ == "__main__":
    main()
