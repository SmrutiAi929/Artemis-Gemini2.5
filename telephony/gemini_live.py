"""
Gemini Live session client for telephony.

This is the server-side equivalent of the browser demo logic in `frontend/geminilive.js`,
implemented for asyncio Python websockets.

Supports:
- Audio streaming (PCM16 base64)
- Input/Output transcription
- Function calling (tools) for structured data capture
"""

from __future__ import annotations

import asyncio
import json
import ssl
from dataclasses import dataclass, field
from typing import AsyncIterator, Optional, List, Dict, Any

import certifi
import google.auth
from google.auth.transport.requests import Request
import websockets
from websockets.exceptions import ConnectionClosed


@dataclass(frozen=True)
class GeminiSessionConfig:
    service_url: str
    model_uri: str
    voice: str
    system_instructions: str
    temperature: float = 1.0
    enable_affective_dialog: bool = True
    enable_input_transcription: bool = True
    enable_output_transcription: bool = True
    
    # Tools/Function calling
    tools: Optional[List[Dict[str, Any]]] = None  # Gemini tools definition

    # Barge-in / activity detection tuned for telephony
    vad_silence_ms: int = 300
    vad_prefix_ms: int = 400
    activity_handling: str = "START_OF_ACTIVITY_INTERRUPTS"


class GeminiLiveSession:
    def __init__(self, cfg: GeminiSessionConfig):
        self.cfg = cfg
        self._ws: Optional[websockets.WebSocketClientProtocol] = None

    @staticmethod
    def _generate_access_token() -> str:
        creds, _ = google.auth.default()
        if not creds.valid:
            creds.refresh(Request())
        return creds.token

    async def connect(self) -> None:
        token = self._generate_access_token()
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        }
        ssl_context = ssl.create_default_context(cafile=certifi.where())

        # websockets 16.0 uses 'additional_headers' instead of 'extra_headers'
        # Try both for compatibility
        try:
            self._ws = await websockets.connect(
                self.cfg.service_url, additional_headers=headers, ssl=ssl_context
            )
        except TypeError:
            # Fallback for older versions
            self._ws = await websockets.connect(
                self.cfg.service_url, extra_headers=headers, ssl=ssl_context
            )

        # Send setup message
        setup_msg = {
            "setup": {
                "model": self.cfg.model_uri,
                "generation_config": {
                    "response_modalities": ["AUDIO"],
                    "temperature": self.cfg.temperature,
                    "speech_config": {
                        "voice_config": {
                            "prebuilt_voice_config": {"voice_name": self.cfg.voice}
                        }
                    },
                    "enable_affective_dialog": self.cfg.enable_affective_dialog,
                },
                "system_instruction": {"parts": [{"text": self.cfg.system_instructions}]},
                "realtime_input_config": {
                    "automatic_activity_detection": {
                        "disabled": False,
                        "silence_duration_ms": self.cfg.vad_silence_ms,
                        "prefix_padding_ms": self.cfg.vad_prefix_ms,
                        "end_of_speech_sensitivity": "END_SENSITIVITY_UNSPECIFIED",
                        "start_of_speech_sensitivity": "START_SENSITIVITY_UNSPECIFIED",
                    },
                    "activity_handling": self.cfg.activity_handling,
                },
            }
        }

        if self.cfg.enable_input_transcription:
            setup_msg["setup"]["input_audio_transcription"] = {}
        if self.cfg.enable_output_transcription:
            setup_msg["setup"]["output_audio_transcription"] = {}
        
        # Add tools if configured
        if self.cfg.tools:
            setup_msg["setup"]["tools"] = self.cfg.tools

        await self.send_json(setup_msg)
    
    async def send_tool_response(self, function_call_id: str, response: Dict[str, Any]) -> None:
        """
        Send a tool/function call response back to Gemini.
        
        Args:
            function_call_id: The ID of the function call to respond to
            response: The response data to send
        """
        tool_response_msg = {
            "tool_response": {
                "function_responses": [
                    {
                        "id": function_call_id,
                        "response": response
                    }
                ]
            }
        }
        await self.send_json(tool_response_msg)

    async def close(self) -> None:
        if self._ws is not None and not self._ws.closed:
            await self._ws.close()

    async def send_json(self, msg: dict) -> None:
        if not self._ws:
            raise RuntimeError("GeminiLiveSession not connected")
        await self._ws.send(json.dumps(msg))

    async def send_audio_b64_pcm16(self, audio_b64: str) -> None:
        # Matches browser demo: mime_type "audio/pcm"
        await self.send_json(
            {
                "realtime_input": {
                    "media_chunks": [{"mime_type": "audio/pcm", "data": audio_b64}]
                }
            }
        )

    async def messages(self) -> AsyncIterator[dict]:
        if not self._ws:
            raise RuntimeError("GeminiLiveSession not connected")
        try:
            async for raw in self._ws:
                yield json.loads(raw)
        except ConnectionClosed:
            return


