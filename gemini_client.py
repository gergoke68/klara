"""
Gemini Live API client for real-time voice interaction (Gemini 3.8 Live).
Uses WebSocket-based bidirectional streaming with non-blocking async tool execution.
"""

import asyncio
import datetime
import logging
from typing import Any, Callable, Optional

from google import genai
from google.genai import types

from audio_bridge import AudioBridge
from config import GeminiConfig
from tools import execute_tool, format_local_now, get_tool_declarations

logger = logging.getLogger(__name__)


class GeminiVoiceClient:
    """
    Client for Gemini Live API with real-time audio streaming and async function calling.
    """

    def __init__(
        self,
        config: GeminiConfig,
        audio_bridge: AudioBridge,
        on_interrupted: Optional[Callable[[], None]] = None,
        on_hangup: Optional[Callable[[str], None]] = None,
        on_consult: Optional[Callable[[str, str], Any]] = None,
        allow_consult: bool = True,
        call_context: Optional[str] = None,
        initial_prompt: Optional[str] = None,
    ):
        self.config = config
        self.audio_bridge = audio_bridge
        self.on_interrupted = on_interrupted
        self.on_hangup = on_hangup
        self.on_consult = on_consult
        self.allow_consult = allow_consult
        self.call_context = call_context
        self.initial_prompt = initial_prompt
        self._client: Optional[genai.Client] = None
        self._session = None
        self._running = False
        self._tool_tasks: set[asyncio.Task] = set()
        self.transcript: list[str] = []

        logger.info(f"GeminiVoiceClient initialized with model: {config.model}")

    def _create_client(self) -> genai.Client:
        """Create and return a Gemini client configured for Live API (v1beta)."""
        return genai.Client(
            api_key=self.config.api_key,
            http_options={"api_version": "v1beta"},
        )

    def _is_extended_thinking(self) -> bool:
        return "extended-thinking" in self.config.model.lower()

    def _create_live_config(self) -> types.LiveConnectConfig:
        """Create the Live API configuration for Gemini 3.8 Live / Extended Thinking."""
        current_time = format_local_now()
        instruction_parts = [
            self.config.system_instruction,
            f"Pontos jelenlegi dátum, nap és idő: {current_time}",
        ]
        if self.call_context:
            instruction_parts.append(f"Call instructions / goal:\n{self.call_context}")

        tools: list[types.Tool] = [
            types.Tool(function_declarations=get_tool_declarations(include_consult=self.allow_consult))
        ]
        if self.config.enable_google_search:
            tools.append(types.Tool(google_search=types.GoogleSearch()))

        cfg_kwargs: dict[str, Any] = {
            "response_modalities": [types.Modality.AUDIO],
            "system_instruction": types.Content(
                parts=[types.Part(text="\n\n".join(instruction_parts))]
            ),
            "tools": tools,
            "speech_config": types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=self.config.voice_name
                    )
                )
            ),
            "realtime_input_config": types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(
                    disabled=False,
                    start_of_speech_sensitivity=types.StartSensitivity.START_SENSITIVITY_HIGH,
                    end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_LOW,
                    prefix_padding_ms=300,
                    silence_duration_ms=700,
                )
            ),
            "input_audio_transcription": types.AudioTranscriptionConfig(),
            "output_audio_transcription": types.AudioTranscriptionConfig(),
        }

        if self._is_extended_thinking():
            level = self.config.thinking_level if self.config.thinking_level in ("low", "medium", "high") else "low"
            cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_level=level)

        return types.LiveConnectConfig(**cfg_kwargs)

    async def start_session(self) -> None:
        """Start a new Gemini Live API session."""
        if self._running:
            logger.warning("Session already running")
            return

        self._client = self._create_client()
        self._running = True

        logger.info(f"Starting Gemini Live API session ({self.config.model})...")

        try:
            async with self._client.aio.live.connect(
                model=self.config.model,
                config=self._create_live_config(),
            ) as session:
                self._session = session
                logger.info("Connected to Gemini Live API")

                prompt = self.initial_prompt or self.config.initial_greeting
                if prompt:
                    await session.send_client_content(
                        turns=[types.Content(role="user", parts=[types.Part(text=prompt)])],
                        turn_complete=True,
                    )
                    logger.info("Sent initial greeting prompt")

                async with asyncio.TaskGroup() as tg:
                    tg.create_task(self._send_audio_loop())
                    tg.create_task(self._receive_response_loop())

        except asyncio.CancelledError:
            logger.info("Gemini session cancelled")
        except Exception as e:
            logger.error(f"Gemini session error: {e}")
            raise
        finally:
            self._running = False
            self._session = None
            for task in list(self._tool_tasks):
                task.cancel()
            self._tool_tasks.clear()
            logger.info("Gemini session ended")

    async def stop_session(self) -> None:
        """Stop the current session."""
        self._running = False
        for task in list(self._tool_tasks):
            task.cancel()
        self._tool_tasks.clear()
        logger.info("Gemini session stop requested")

    async def _send_audio_loop(self) -> None:
        """Continuously batch (~60ms) and send audio from the bridge to Gemini."""
        logger.debug("Starting audio send loop")
        # 16kHz * 2 bytes/sample * 0.06s = 1920 bytes (~3 x 20ms SIP frames)
        target_chunk_bytes = int(self.config.send_sample_rate * 2 * 0.06)
        buf = bytearray()

        while self._running and self._session:
            try:
                audio_data = await asyncio.wait_for(
                    self.audio_bridge.get_for_gemini(),
                    timeout=0.05,
                )
                if audio_data:
                    buf.extend(audio_data)

                if len(buf) >= target_chunk_bytes and self._session:
                    chunk = bytes(buf)
                    buf.clear()
                    await self._session.send_realtime_input(
                        audio=types.Blob(
                            data=chunk,
                            mime_type=f"audio/pcm;rate={self.config.send_sample_rate}",
                        )
                    )

            except asyncio.TimeoutError:
                if buf and self._session:
                    chunk = bytes(buf)
                    buf.clear()
                    await self._session.send_realtime_input(
                        audio=types.Blob(
                            data=chunk,
                            mime_type=f"audio/pcm;rate={self.config.send_sample_rate}",
                        )
                    )
                continue
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error sending audio to Gemini: {e}")
                await asyncio.sleep(0.1)

        logger.debug("Audio send loop ended")

    async def _receive_response_loop(self) -> None:
        """Receive and process responses from Gemini."""
        logger.debug("Starting response receive loop")

        while self._running and self._session:
            try:
                async for response in self._session.receive():
                    await self._handle_response(response)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error receiving from Gemini: {e}")
                await asyncio.sleep(0.1)

        logger.debug("Response receive loop ended")

    async def _handle_response(self, response: Any) -> None:
        """Handle a single response event from Gemini."""
        content = response.server_content
        if content:
            # Handle barge-in / interruption by clearing queued playback audio
            if getattr(content, "interrupted", False):
                logger.info("Caller interrupted Gemini — clearing playback queue")
                self.audio_bridge.clear_gemini_to_sip()
                if self.on_interrupted:
                    self.on_interrupted()

            if content.model_turn:
                for part in content.model_turn.parts:
                    if part.inline_data and part.inline_data.data:
                        audio_data = part.inline_data.data
                        if isinstance(audio_data, bytes) and len(audio_data) > 0:
                            await self.audio_bridge.enqueue_from_gemini(audio_data)
                    if part.text:
                        logger.debug(f"Gemini text: {part.text}")

            if getattr(content, "input_transcription", None) and content.input_transcription.text:
                text = content.input_transcription.text.strip()
                if text:
                    logger.info(f"Caller: {text}")
                    self.transcript.append(f"Caller: {text}")
            if getattr(content, "output_transcription", None) and content.output_transcription.text:
                text = content.output_transcription.text.strip()
                if text:
                    logger.info(f"Klara: {text}")
                    self.transcript.append(f"Klara: {text}")

        if response.tool_call:
            for function_call in response.tool_call.function_calls:
                task = asyncio.create_task(self._run_tool_and_respond(function_call))
                self._tool_tasks.add(task)
                task.add_done_callback(self._tool_tasks.discard)

    async def _run_tool_and_respond(self, function_call: Any) -> None:
        """Run a tool off the event loop so audio streaming never stalls."""
        name = function_call.name
        args = dict(function_call.args) if function_call.args else {}
        call_id = function_call.id

        logger.info(f"Gemini requested tool call: {name}({args}) [id={call_id}]")

        try:
            if name == "end_call" and self.on_hangup:
                reason = str(args.get("reason", "Conversation finished"))
                self.on_hangup(reason)
                result = "Call will disconnect shortly."
            elif name == "consult_call" and self.on_consult:
                target = str(args.get("target", "")).strip()
                goal = str(args.get("goal", "")).strip()
                result = await self.on_consult(target, goal)
            else:
                result = await asyncio.to_thread(execute_tool, name, args)
            response_payload = {"result": result}
        except Exception as e:
            logger.error(f"Tool execution error: {e}")
            response_payload = {"error": str(e)}

        if self._session and self._running:
            resp_kwargs: dict[str, Any] = {
                "id": call_id,
                "name": name,
                "response": response_payload,
            }
            # Function scheduling is supported on gemini-3.8-live, but NOT on extended-thinking
            if not self._is_extended_thinking():
                resp_kwargs["scheduling"] = (
                    types.FunctionResponseScheduling.SILENT
                    if name == "end_call"
                    else types.FunctionResponseScheduling.WHEN_IDLE
                )
            fn_resp = types.FunctionResponse(**resp_kwargs)
            await self._session.send_tool_response(function_responses=[fn_resp])
            logger.info(f"Tool {name} result sent to Gemini")


async def run_gemini_session(config: GeminiConfig, audio_bridge: AudioBridge) -> None:
    """Convenience function to run a Gemini voice session."""
    client = GeminiVoiceClient(config, audio_bridge)
    await client.start_session()
