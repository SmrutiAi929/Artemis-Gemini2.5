"""
Telephony service configuration for Artemis VoiceAgent.

Supports multiple telephony providers:
- Ozonetel: JSON with samples array (data.samples: [int, int, ...])
- Exotel: JSON with base64 payload (media.payload: "base64_string")

This service is intentionally separated from the UI Gemini proxy so that:
- UI deployment remains stable (Gemini WS routed via nginx on /geminiWs)
- Telephony can own raw WS ports 8080 (/ws) and 8081 (/wsNew1)
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import Enum

from dotenv import load_dotenv

# Load .env from project root directory
import os
project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
env_path = os.path.join(project_root, '.env')
load_dotenv(env_path)


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


class TelephonyProvider(Enum):
    """Supported telephony providers."""
    OZONETEL = "ozonetel"  # JSON with samples array: data.samples = [int, int, ...]
    EXOTEL = "exotel"      # JSON with base64 payload: media.payload = "base64_string"
    
    @classmethod
    def from_string(cls, value: str) -> "TelephonyProvider":
        """Parse provider from string (case-insensitive)."""
        value_lower = value.strip().lower()
        for provider in cls:
            if provider.value == value_lower:
                return provider
        # Default to Ozonetel if unknown
        return cls.OZONETEL


@dataclass(frozen=True)
class Config:
    # Server
    HOST: str = os.getenv("HOST", "0.0.0.0")
    PORT: int = int(os.getenv("PORT", os.getenv("PYTHON_PORT", "8085")))
    WS_PATH: str = os.getenv("WS_PATH", "/ws")

    DEBUG: bool = _env_bool("DEBUG", False)
    
    # Default telephony provider (can be overridden via query param ?provider=exotel)
    DEFAULT_PROVIDER: str = os.getenv("TELEPHONY_PROVIDER", "ozonetel")

    # GCP / Gemini
    GCP_PROJECT_ID: str = os.getenv("GCP_PROJECT_ID", "")
    GEMINI_LOCATION: str = os.getenv("GEMINI_LOCATION", "us-central1")
    GEMINI_MODEL: str = os.getenv(
        "GEMINI_MODEL", "gemini-live-2.5-flash-native-audio"
    )
    GEMINI_VOICE: str = os.getenv("GEMINI_VOICE", "Aoede")

    # Audio
    TELEPHONY_SR: int = int(os.getenv("TELEPHONY_SR", "8000"))  # Waybeo input/output
    GEMINI_INPUT_SR: int = int(os.getenv("GEMINI_INPUT_SR", "16000"))  # Gemini mic input
    GEMINI_OUTPUT_SR: int = int(os.getenv("GEMINI_OUTPUT_SR", "24000"))  # Gemini audio output

    # Buffers (ms)
    AUDIO_BUFFER_MS_INPUT: int = int(os.getenv("AUDIO_BUFFER_MS_INPUT", "200"))
    AUDIO_BUFFER_MS_OUTPUT: int = int(os.getenv("AUDIO_BUFFER_MS_OUTPUT", "200"))

    @property
    def AUDIO_BUFFER_SAMPLES_INPUT(self) -> int:
        return int((self.AUDIO_BUFFER_MS_INPUT / 1000.0) * self.TELEPHONY_SR)

    @property
    def AUDIO_BUFFER_SAMPLES_OUTPUT(self) -> int:
        return int((self.AUDIO_BUFFER_MS_OUTPUT / 1000.0) * self.TELEPHONY_SR)

    @property
    def model_uri(self) -> str:
        return (
            f"projects/{self.GCP_PROJECT_ID}/locations/{self.GEMINI_LOCATION}"
            f"/publishers/google/models/{self.GEMINI_MODEL}"
        )

    @classmethod
    def validate(cls, cfg: "Config") -> None:
        if not cfg.GCP_PROJECT_ID:
            raise ValueError("GCP_PROJECT_ID is required (e.g. voiceagentprojects)")

        if not cfg.WS_PATH.startswith("/"):
            raise ValueError("WS_PATH must start with '/' (e.g. /ws or /wsNew1)")

    def to_string(self) -> str:
        lines = []
        lines.append("=" * 68)
        lines.append("📞 Artemis VoiceAgent Telephony (Gemini Live) – Configuration")
        lines.append("=" * 68)
        lines.append(f"🌐 Server: ws://{self.HOST}:{self.PORT}{self.WS_PATH}")
        lines.append(f"📞 Default Provider: {self.DEFAULT_PROVIDER}")
        lines.append(f"   (Override via query param: ?provider=ozonetel or ?provider=exotel)")
        lines.append(f"🧠 Gemini model: {self.GEMINI_MODEL}")
        lines.append(f"🎙️  Voice: {self.GEMINI_VOICE}")
        lines.append(f"📍 Location: {self.GEMINI_LOCATION}")
        lines.append(f"🏷️  Project: {self.GCP_PROJECT_ID}")
        lines.append(
            f"🎵 Audio SR: telephony={self.TELEPHONY_SR}Hz, "
            f"gemini_in={self.GEMINI_INPUT_SR}Hz, gemini_out={self.GEMINI_OUTPUT_SR}Hz"
        )
        lines.append(
            f"🎵 Buffers: in={self.AUDIO_BUFFER_MS_INPUT}ms "
            f"({self.AUDIO_BUFFER_SAMPLES_INPUT} samples), "
            f"out={self.AUDIO_BUFFER_MS_OUTPUT}ms "
            f"({self.AUDIO_BUFFER_SAMPLES_OUTPUT} samples)"
        )
        lines.append(f"🐞 DEBUG: {self.DEBUG}")
        lines.append("=" * 68)
        return "\n".join(lines)


