#!/usr/bin/env python3
"""
Voice Assistant Gateway - Main Entry Point (Klara + Hermes)

Connects 3CX PBX to Google Gemini 3.8 Live for real-time voice AI interactions,
delegating calendar/email/memory/task actions to Hermes Agent.
Supports inbound auto-answer, outbound calls via local HTTP API, and live hold+consult calls.
"""

import asyncio
from dataclasses import dataclass, field
import logging
import re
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
from tools import ask_hermes, configure_hangup_callback, configure_hermes, report_call_summary

logger = logging.getLogger(__name__)

# Retry configuration
MAX_REGISTRATION_RETRIES = 0  # 0 = infinite retries
RETRY_DELAY_SECONDS = 10


@dataclass
class CallSession:
    """State for a single active SIP <-> Gemini Live call."""
    call: SipCall
    audio_bridge: AudioBridge
    gemini_client: GeminiVoiceClient
    gemini_task: asyncio.Future
    playback_task: asyncio.Future
    direction: str = "inbound"
    peer: str = ""
    goal: Optional[str] = None
    is_consult: bool = False
    skip_async_report: bool = False
    started_at: float = field(default_factory=time.time)
    done_event: Optional[asyncio.Event] = None


class VoiceAssistantGateway:
    """Main application class that orchestrates SIP, Gemini Live, and the local Control API."""

    def __init__(self, config: Config):
        self.config = config
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)

        configure_hermes(config.hermes)
        configure_hangup_callback(self._hangup_active_call)

        self.audio_bridge = self._new_audio_bridge()
        self.sip_client: Optional[SipClient] = None
        self._sessions: dict[int, CallSession] = {}
        self._control_runner: Optional[web.AppRunner] = None

        # Pending outbound primary call metadata
        self._pending_call_context: Optional[str] = None
        self._pending_initial_prompt: Optional[str] = None
        self._pending_call_target: Optional[str] = None
        self._pending_done_event: Optional[asyncio.Event] = None
        self._pending_skip_async_report: bool = False
        self._last_call_result: Optional[dict] = None

        # Pending consultation call metadata (while primary caller is on hold)
        self._pending_consult_context: Optional[str] = None
        self._pending_consult_prompt: Optional[str] = None
        self._pending_consult_target: Optional[str] = None
        self._pending_consult_done_event: Optional[asyncio.Event] = None
        self._last_consult_result: Optional[dict] = None

        self._running = False
        self._shutdown_requested = False

        logger.info("VoiceAssistantGateway initialized")

    def _new_audio_bridge(self) -> AudioBridge:
        return AudioBridge(
            sip_sample_rate=16000,  # Matches 16kHz wideband conference bridge & Gemini Live input (no resampling loss)
            gemini_input_rate=self.config.gemini.send_sample_rate,
            gemini_output_rate=self.config.gemini.receive_sample_rate,
        )

    def _hangup_active_call(self) -> None:
        if self.sip_client:
            self.sip_client.hangup_current_call()

    async def _wait_for_audio_drain(
        self,
        call: SipCall,
        bridge: AudioBridge,
        min_wait: float = 1.2,
        quiet_for: float = 0.8,
        max_wait: float = 15.0,
    ) -> None:
        """Wait until Klara finishes speaking all queued audio before hanging up or holding."""
        start = time.time()
        quiet_since: Optional[float] = None
        while time.time() - start < max_wait:
            if id(call) not in self._sessions:
                return
            pending_sip = call.audio_port.buffered_bytes() if call.audio_port else 0
            pending_q = bridge.gemini_to_sip_queue.qsize()
            elapsed = time.time() - start
            if pending_sip == 0 and pending_q == 0 and elapsed >= min_wait:
                if quiet_since is None:
                    quiet_since = time.time()
                elif time.time() - quiet_since >= quiet_for:
                    return
            else:
                quiet_since = None
            await asyncio.sleep(0.1)

    def _schedule_hangup(self, call: SipCall, reason: str) -> None:
        logger.info(f"Scheduling hangup for call {id(call)} ({reason}) after audio finishes")

        async def _drain_and_hangup() -> None:
            session = self._sessions.get(id(call))
            if session:
                await self._wait_for_audio_drain(call, session.audio_bridge)
            if self.sip_client and id(call) in self._sessions:
                self.sip_client.hangup_call(call)

        asyncio.run_coroutine_threadsafe(_drain_and_hangup(), self.loop)

    def _create_sip_client(self) -> SipClient:
        return SipClient(
            config=self.config.sip,
            audio_bridge=self.audio_bridge,
            loop=self.loop,
        )

    def _on_call_started(self, call: SipCall) -> None:
        """Callback when a SIP call's audio media becomes active (connect or unhold)."""
        call_key = id(call)
        if call_key in self._sessions:
            logger.info(f"Media updated/resumed for existing call {call_key} - reusing Gemini session")
            return

        logger.info(f"Call connected ({'consult' if call.is_consult else 'primary'}) - starting Gemini Live session")
        bridge = call.audio_bridge
        bridge.reset_state()

        if call.is_consult:
            direction = "outbound-consult"
            call_context = self._pending_consult_context
            initial_prompt = self._pending_consult_prompt
            peer = self._pending_consult_target or "unknown"
            done_event = self._pending_consult_done_event
            skip_async_report = True
            self._pending_consult_context = None
            self._pending_consult_prompt = None
            self._pending_consult_target = None
            self._pending_consult_done_event = None
        else:
            call_context = self._pending_call_context
            initial_prompt = self._pending_initial_prompt
            direction = "outbound" if self._pending_call_target else "inbound"
            done_event = self._pending_done_event
            skip_async_report = self._pending_skip_async_report
            try:
                remote_uri = call.getInfo().remoteUri
                peer = self._pending_call_target or remote_uri
            except Exception:
                remote_uri = ""
                peer = self._pending_call_target or "unknown"
            if direction == "inbound" and remote_uri:
                caller_note = (
                    f"Bejövő hívás innen: {remote_uri}. "
                    "Mindig a 'Szia, Klára vagyok a recepciós!' mondattal kezdj, és nyugodtan szólítsd a hívót név szerint."
                )
                call_context = f"{caller_note}\n{call_context}" if call_context else caller_note
            self._pending_call_context = None
            self._pending_initial_prompt = None
            self._pending_call_target = None
            self._pending_done_event = None
            self._pending_skip_async_report = False

        def handle_interrupted() -> None:
            if call.audio_port:
                call.audio_port.clear_playback_buffer()

        def handle_hangup(reason: str) -> None:
            self._schedule_hangup(call, reason)

        async def handle_consult(target: str, goal: str) -> str:
            return await self._run_consult_call(call, target, goal)

        gemini_client = GeminiVoiceClient(
            config=self.config.gemini,
            audio_bridge=bridge,
            on_interrupted=handle_interrupted,
            on_hangup=handle_hangup,
            on_consult=None if call.is_consult else handle_consult,
            allow_consult=not call.is_consult,
            call_context=call_context,
            initial_prompt=initial_prompt,
        )

        gemini_task = asyncio.run_coroutine_threadsafe(
            gemini_client.start_session(),
            self.loop,
        )
        playback_task = asyncio.run_coroutine_threadsafe(
            self._playback_loop(call, bridge),
            self.loop,
        )

        self._sessions[call_key] = CallSession(
            call=call,
            audio_bridge=bridge,
            gemini_client=gemini_client,
            gemini_task=gemini_task,
            playback_task=playback_task,
            direction=direction,
            peer=peer,
            goal=call_context,
            is_consult=call.is_consult,
            skip_async_report=skip_async_report,
            done_event=done_event,
        )
        logger.info(f"Gemini Live session started for {'consult' if call.is_consult else 'primary'} call")

    def _on_call_ended(self, call: SipCall) -> None:
        """Callback when a SIP call ends (whether answered or unanswered)."""
        call_key = id(call)
        session = self._sessions.pop(call_key, None)

        if session:
            logger.info(f"Call ended ({session.direction}) - stopping Gemini session")
            transcript = list(session.gemini_client.transcript)
            asyncio.run_coroutine_threadsafe(session.gemini_client.stop_session(), self.loop)
            session.gemini_task.cancel()
            session.playback_task.cancel()

            result = {
                "status": "ended",
                "direction": session.direction,
                "target": session.peer,
                "goal": session.goal,
                "duration_sec": round(time.time() - session.started_at, 1),
                "transcript": transcript,
            }

            if session.is_consult:
                self._last_consult_result = result
            else:
                self._last_call_result = result

            if session.done_event:
                self.loop.call_soon_threadsafe(session.done_event.set)

            if transcript and self.config.hermes.enabled and not session.skip_async_report:
                threading.Thread(
                    target=report_call_summary,
                    args=(session.direction, session.peer, session.goal, transcript),
                    daemon=True,
                ).start()
        else:
            # Call disconnected before media ever became active (e.g., busy / no answer)
            logger.info("Call disconnected before media connected")
            if call.is_consult:
                self._last_consult_result = {
                    "status": "no_answer",
                    "target": self._pending_consult_target or "unknown",
                    "duration_sec": 0.0,
                    "transcript": [],
                }
                if self._pending_consult_done_event:
                    ev = self._pending_consult_done_event
                    self._pending_consult_done_event = None
                    self.loop.call_soon_threadsafe(ev.set)
                self._pending_consult_context = None
                self._pending_consult_prompt = None
                self._pending_consult_target = None
            else:
                self._last_call_result = {
                    "status": "no_answer",
                    "target": self._pending_call_target or "unknown",
                    "duration_sec": 0.0,
                    "transcript": [],
                }
                if self._pending_done_event:
                    ev = self._pending_done_event
                    self._pending_done_event = None
                    self.loop.call_soon_threadsafe(ev.set)
                self._pending_call_context = None
                self._pending_initial_prompt = None
                self._pending_call_target = None
                self._pending_skip_async_report = False

        logger.info("Call cleanup complete")

    async def _run_consult_call(self, primary_call: SipCall, target: str, goal: str) -> str:
        """Put primary_call on hold, dial target with goal, wait for completion, then resume primary_call."""
        if not self.sip_client or not self.sip_client.is_registered:
            return "SIP client is not registered, cannot place the second call."

        # Resolve name -> extension/number via Hermes if target doesn't contain digits
        dial_target = target.strip()
        if not re.search(r"\d{2,}", dial_target):
            if self.config.hermes.enabled:
                logger.info(f"Resolving contact name '{dial_target}' via Hermes...")
                lookup = await asyncio.to_thread(
                    ask_hermes,
                    f"What is the 3CX extension or phone number for '{dial_target}'? "
                    "Reply with ONLY the digits/number (for example 37210 or +36...), or UNKNOWN if not found.",
                )
                match = re.search(r"\+?\d{2,}", lookup)
                if match:
                    dial_target = match.group(0)
                    logger.info(f"Resolved '{target}' -> {dial_target}")
                else:
                    return f"I couldn't find a 3CX extension or phone number for {target}."
            else:
                return f"Please provide an extension or phone number for {target}."

        # Wait for Klara to finish saying "Putting you on hold..." before 3CX switches to hold music
        primary_session = self._sessions.get(id(primary_call))
        if primary_session:
            await self._wait_for_audio_drain(
                primary_call, primary_session.audio_bridge, min_wait=1.0, quiet_for=0.5, max_wait=8.0
            )

        if id(primary_call) not in self._sessions:
            return "Primary call already ended."

        logger.info(f"Putting primary call on hold to consult {dial_target} ({target})")
        self.sip_client.hold_call(primary_call)

        consult_bridge = self._new_audio_bridge()
        consult_done = asyncio.Event()
        self._last_consult_result = None
        self._pending_consult_target = dial_target
        self._pending_consult_context = (
            f"You are calling {target} ({dial_target}) on behalf of the user while they wait on hold. "
            f"Goal: {goal}. Keep it concise, get their answer, thank them, and call end_call immediately when done."
        )
        self._pending_consult_prompt = (
            f"The call just connected. Politely introduce yourself as the user's assistant and ask: {goal}"
        )
        self._pending_consult_done_event = consult_done

        try:
            self.sip_client.make_call(dial_target, audio_bridge=consult_bridge, is_consult=True)
            await asyncio.wait_for(consult_done.wait(), timeout=180)
            result = self._last_consult_result or {"status": "ended", "transcript": []}
        except asyncio.TimeoutError:
            logger.warning("Consult call timed out after 180s")
            # Hang up any active consult call
            for sess in list(self._sessions.values()):
                if sess.is_consult:
                    self.sip_client.hangup_call(sess.call)
            result = {"status": "timeout", "transcript": []}
        except Exception as e:
            logger.error(f"Consult call failed: {e}")
            result = {"status": "error", "error": str(e), "transcript": []}
        finally:
            if id(primary_call) in self._sessions:
                logger.info("Resuming primary call from hold")
                self.sip_client.unhold_call(primary_call)
                await asyncio.sleep(0.6)

        transcript = result.get("transcript") or []
        if result.get("status") == "no_answer":
            return f"{target} ({dial_target}) did not answer the call."
        if result.get("status") == "error":
            return f"Failed to reach {target}: {result.get('error')}"
        if not transcript:
            return f"The call to {target} ended without any conversation."

        joined = "\n".join(transcript)
        return f"I finished calling {target}. Here is what was said:\n{joined}\nNow summarize their response for the user."

    async def _playback_loop(self, call: SipCall, bridge: AudioBridge) -> None:
        """Background task to feed audio from Gemini to a specific SIP call."""
        logger.debug(f"Starting playback loop for call {id(call)}")

        while call._connected or id(call) in self._sessions:
            try:
                audio_data = await asyncio.wait_for(
                    bridge.get_for_sip(),
                    timeout=0.1,
                )
                if audio_data and call.audio_port and call._connected:
                    call.audio_port.add_playback_audio(audio_data)
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Playback loop error: {e}")
                await asyncio.sleep(0.1)

        logger.debug(f"Playback loop ended for call {id(call)}")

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
        return web.json_response(
            {
                "status": "ok",
                "sip_registered": bool(self.sip_client and self.sip_client.is_registered),
                "active_calls": len(self._sessions),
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
        wait = bool(body.get("wait", True))
        timeout = float(body.get("timeout", 300))

        if not target:
            return web.json_response({"error": "'target' phone number or extension is required"}, status=400)
        if not self.sip_client or not self.sip_client.is_registered:
            return web.json_response({"error": "SIP client is not registered"}, status=503)

        done_event: Optional[asyncio.Event] = None
        if wait:
            done_event = asyncio.Event()
            self._last_call_result = None

        self._pending_call_target = target
        self._pending_call_context = goal or None
        self._pending_initial_prompt = greeting or (
            f"The outbound call just connected. Introduce yourself politely as the user's assistant and accomplish this goal: {goal}"
            if goal
            else None
        )
        self._pending_done_event = done_event
        self._pending_skip_async_report = wait

        try:
            self.sip_client.make_call(target, audio_bridge=self._new_audio_bridge(), is_consult=False)
        except Exception as e:
            self._pending_call_target = None
            self._pending_call_context = None
            self._pending_initial_prompt = None
            self._pending_done_event = None
            self._pending_skip_async_report = False
            return web.json_response({"error": str(e)}, status=409)

        if not wait or not done_event:
            return web.json_response({"status": "dialing", "target": target})

        try:
            await asyncio.wait_for(done_event.wait(), timeout=timeout)
            return web.json_response(
                self._last_call_result or {"status": "ended", "target": target, "transcript": []}
            )
        except asyncio.TimeoutError:
            self._pending_done_event = None
            return web.json_response({"status": "timeout", "target": target, "transcript": []}, status=504)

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
