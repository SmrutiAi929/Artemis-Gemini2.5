"""
Telephony WebSocket service (Gemini Live backend) - Multi-Provider Support.

Supports multiple telephony providers:
- Ozonetel: JSON with samples array (data.samples = [int, int, ...])
- Exotel: JSON with base64 payload (media.payload = "base64_string")

Protocol:
- event: "start" | "connected" | "media" | "stop" | "clear"
- Session ID: ucid (Ozonetel) or stream_sid/call_sid (Exotel)

Audio flow:
- Telephony 8kHz -> resample -> Gemini 16kHz PCM16 base64
- Gemini 24kHz PCM16 base64 -> resample -> Telephony 8kHz
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

import pytz

import numpy as np
import websockets
from websockets.exceptions import ConnectionClosed, InvalidUpgrade

from config import Config, TelephonyProvider
from audio_processor import AudioProcessor, AudioRates
from gemini_live import GeminiLiveSession, GeminiSessionConfig
from doctor_utils import load_doctor_data, search_doctor_by_name, search_doctors_by_department, format_doctor_info, get_all_departments
from logger import setup_logger
from rxone_api import (
    get_rxone_client, 
    TranscriptSegment, 
    AppointmentDetails, 
    DoctorInfo,
    parse_doctor_name,
    get_ist_datetime
)
from booking_capture import (
    GEMINI_TOOLS,
    BookingData,
    CallTranscript,
    handle_capture_booking_tool,
    save_booking_data,
    load_booking_data,
    save_call_transcript
)

# Initialize logger
# Note: We create a temporary Config just to check DEBUG flag for logger init
logger = setup_logger(debug=Config().DEBUG)

# Load doctor data once at module level
DOCTOR_DATA = load_doctor_data()
logger.info(f"✅ Loaded doctor data: {len(DOCTOR_DATA)} departments, {sum(len(docs) for docs in DOCTOR_DATA.values())} total doctors")


@dataclass
class TelephonySession:
    ucid: str
    client_ws: websockets.WebSocketServerProtocol
    gemini: GeminiLiveSession
    provider: TelephonyProvider
    input_buffer: list[int]
    output_buffer: list[int]
    closed: bool = False
    last_audio_time: float = field(default_factory=time.time)
    input_transcript_buffer: str = field(default_factory=str)
    current_agent_transcript: List[str] = field(default_factory=list)
    # Exotel-specific fields
    stream_sid: str = ""
    call_sid: str = ""
    account_sid: str = ""
    # Caller phone number (from Exotel start.from or Ozonetel)
    caller_phone: str = ""
    exophone: str = ""  # The Exophone/DID number that was called
    # Call timing for API
    call_start_time: Optional[datetime] = None
    call_end_time: Optional[datetime] = None
    # Full transcript for API
    transcript_segments: List[TranscriptSegment] = field(default_factory=list)
    # Detected language (en-IN or hi-IN)
    detected_language: str = "en-IN"
    # Flag to track if booking confirmation was detected (for auto-hangup)
    booking_confirmed: bool = False
    # Flag to signal that call should be disconnected
    should_disconnect: bool = False
    # Accumulator for full bot response (to detect confirmation across multiple transcript chunks)
    full_bot_response: str = field(default_factory=str)
    # Captured booking data from Gemini tool call (structured data - no regex needed!)
    captured_booking: Optional[BookingData] = None
    # Raw Exotel start message
    raw_exotel_data: Optional[Dict[str, Any]] = None


def _parse_provider_from_path(path: str, default_provider: str) -> TelephonyProvider:
    """Extract provider from query string (?provider=exotel or ?provider=ozonetel)."""
    try:
        parsed = urlparse(path)
        query_params = parse_qs(parsed.query)
        provider_str = query_params.get("provider", [default_provider])[0]
        return TelephonyProvider.from_string(provider_str)
    except Exception:
        return TelephonyProvider.from_string(default_provider)


def _detect_provider_from_message(msg: Dict[str, Any], default_provider: TelephonyProvider) -> TelephonyProvider:
    """Auto-detect provider based on message structure."""
    # Exotel sends "connected" event first, or has "start.stream_sid"
    if msg.get("event") == "connected":
        return TelephonyProvider.EXOTEL
    
    # Exotel start message has "start.stream_sid" or "start.call_sid"
    start_data = msg.get("start", {})
    if start_data.get("stream_sid") or start_data.get("call_sid"):
        return TelephonyProvider.EXOTEL
    
    # Exotel media has "media.payload" (base64 string)
    media_data = msg.get("media", {})
    if isinstance(media_data.get("payload"), str):
        return TelephonyProvider.EXOTEL
    
    # Ozonetel has "data.samples" (array of ints)
    data = msg.get("data", {})
    if isinstance(data.get("samples"), list):
        return TelephonyProvider.OZONETEL
    
    return default_provider


def _read_prompt_text() -> str:
    prompt_file = os.getenv("PROMPT_FILE", os.path.join(os.path.dirname(__file__), "Artemis_prompt.txt"))
    try:
        with open(prompt_file, "r", encoding="utf-8") as f:
            base_prompt = f.read()
        
        # Add current date and time in IST (Indian Standard Time)
        ist = pytz.timezone('Asia/Kolkata')
        current_datetime = datetime.now(ist)
        current_date = current_datetime.strftime("%A, %B %d, %Y")
        current_time = current_datetime.strftime("%I:%M %p")
        current_datetime_full = current_datetime.strftime("%Y-%m-%d %H:%M:%S")
        
        # Calculate next available slot (at least 30 min from now)
        next_available_time = (current_datetime + timedelta(minutes=30)).strftime("%I:%M %p")
        
        timezone_info = f"""
====================================================================
CURRENT DATE AND TIME (IST - Indian Standard Time)
====================================================================
IMPORTANT: All date and time references must use IST (Indian Standard Time).

Current Date: {current_date}
Current Time: {current_time} IST
Full DateTime: {current_datetime_full} IST
Earliest Available Slot Today: {next_available_time} IST (minimum 30 min from now)

When patients mention:
- "today" = {current_date}
- "tomorrow" = Calculate next day from {current_date}
- "day after tomorrow" = Calculate 2 days from {current_date}
- "next week" = Calculate 7 days from {current_date}
- "today at 3 PM" = {current_date} at 3:00 PM IST
- Any relative date should be calculated from {current_date}

*** TIME VALIDATION FOR TODAY'S BOOKINGS ***
NEVER accept a booking time for today that is BEFORE {current_time} IST.
Minimum acceptable time for today: {next_available_time} IST

If patient requests a past time (e.g., 11:00 AM when current time is {current_time}):
- REJECT the time politely
- Offer the next available slot: {next_available_time} IST or later
- Or offer to book for tomorrow instead

CRITICAL: Always use IST timezone. Never use UTC, GMT, or any other timezone.
Hospital operates in IST. All appointments are scheduled in IST.

====================================================================

"""
        
        # Insert timezone info after Agent Overview section
        if "Agent Overview" in base_prompt:
            # Find where to insert - after "Purpose:" line
            insert_pos = base_prompt.find("Purpose: Assist patients with appointment bookings")
            if insert_pos > 0:
                # Find end of line after Purpose
                end_pos = base_prompt.find("\n", insert_pos)
                if end_pos > 0:
                    base_prompt = base_prompt[:end_pos+1] + timezone_info + base_prompt[end_pos+1:]
        else:
            # If Agent Overview not found, prepend timezone info
            base_prompt = timezone_info + base_prompt
        
        # Append doctor database with ACTUAL DATA so Gemini has access to it
        doctor_info = "\n\n" + "="*70 + "\n"
        doctor_info += "DOCTOR DATABASE - COMPLETE INFORMATION\n"
        doctor_info += "="*70 + "\n\n"
        doctor_info += f"You have access to complete information about {sum(len(docs) for docs in DOCTOR_DATA.values())} doctors across {len(DOCTOR_DATA)} departments.\n\n"
        doctor_info += "CRITICAL: When a patient asks about a doctor or department, use ONLY the information below. "
        doctor_info += "Provide EXACT details from this database. Never guess or make up information.\n\n"
        doctor_info += "="*70 + "\n"
        doctor_info += "COMPLETE DOCTOR DATABASE:\n"
        doctor_info += "="*70 + "\n\n"
        
        # Format all doctor data by department
        for dept in get_all_departments(DOCTOR_DATA):
            doctors = DOCTOR_DATA[dept]
            doctor_info += f"\n{'='*70}\n"
            doctor_info += f"DEPARTMENT: {dept} ({len(doctors)} doctor(s))\n"
            doctor_info += f"{'='*70}\n\n"
            
            for i, doctor in enumerate(doctors, 1):
                doctor_info += f"--- Doctor {i} ---\n"
                doctor_info += format_doctor_info(doctor, include_department="")
                doctor_info += "\n\n"
        
        doctor_info += "\n" + "="*70 + "\n"
        doctor_info += "END OF DOCTOR DATABASE\n"
        doctor_info += "="*70 + "\n\n"
        doctor_info += "When answering patient queries about doctors:\n"
        doctor_info += "1. Search the database above for the exact doctor name or department\n"
        doctor_info += "2. Provide ONLY the information listed in the database\n"
        doctor_info += "3. Include ALL relevant details: timings, fees, restrictions, coordinator contact\n"
        doctor_info += "4. If doctor not found, say you don't have that information and offer to check departments\n"
        
        return base_prompt + doctor_info
    except Exception as e:
        logger.error(f"Error reading prompt: {e}", exc_info=True)
        # fallback: minimal prompt if file missing
        return "You are a helpful Artemis Hospital assistant. Be concise and friendly."



def _extract_audio_b64_from_gemini_message(msg: Dict[str, Any]) -> Optional[str]:
    """Extract base64 audio data from Gemini message.
    
    Gemini Live API structure:
    - serverContent.modelTurn.parts[].inlineData.data (base64 audio)
    """
    if not isinstance(msg, dict):
        return None
        
    server_content = msg.get("serverContent", {})
    if not server_content:
        return None
    
    model_turn = server_content.get("modelTurn", {})
    if not model_turn:
        return None
    
    parts = model_turn.get("parts") or []
    if not parts:
        return None
    
    # Check all parts for audio data
    for i, part in enumerate(parts):
        if not isinstance(part, dict):
            continue
        inline = part.get("inlineData")
        if inline and isinstance(inline, dict):
            mime_type = inline.get("mimeType", "")
            audio_data = inline.get("data")
            if audio_data and mime_type in ("audio/pcm", "audio/pcm16", ""):
                return audio_data
            # Also check if there's data even without explicit mime type
            if audio_data:
                logger.debug(f"[_extract_audio] Found audio data in part {i}, mimeType: {mime_type}")
                return audio_data
    
    return None


def _is_interrupted(msg: Dict[str, Any]) -> bool:
    return bool(msg.get("serverContent", {}).get("interrupted"))


def _build_output_payload_ozonetel(session: TelephonySession, chunk: List[int], cfg: Config) -> dict:
    """Build Ozonetel output payload with samples array."""
    return {
        "event": "media",
        "type": "media",
        "ucid": session.ucid,
        "data": {
            "samples": chunk,
            "bitsPerSample": 16,
            "sampleRate": cfg.TELEPHONY_SR,
            "channelCount": 1,
            "numberOfFrames": len(chunk),
            "type": "data",
        },
    }


def _build_output_payload_exotel(session: TelephonySession, chunk_b64: str) -> dict:
    """Build Exotel output payload with base64 audio."""
    return {
        "event": "media",
        "stream_sid": session.stream_sid or session.ucid,
        "media": {
            "payload": chunk_b64
        }
    }


def _is_booking_confirmation(text: str) -> bool:
    """
    Check if the bot's message is a booking confirmation that should trigger auto-hangup.
    
    Returns True if the text contains confirmation phrases indicating the booking is complete.
    """
    text_lower = text.lower()
    
    # Primary confirmation phrase - the exact booking confirmation message
    # "Thank you! Your booking has been registered. You will get a call from booking desk to confirm the appointment. Goodbye!"
    primary_phrases = [
        "your booking has been registered",
        "booking has been registered",
        "you will get a call from booking desk",
        "call from booking desk to confirm",
        "booking register ho gayi",
        "aapki booking register ho gayi",
    ]
    
    # Check primary phrases first (these are the main triggers)
    for phrase in primary_phrases:
        if phrase in text_lower:
            return True
    
    # Secondary confirmation phrases (fallback)
    secondary_phrases = [
        "appointment has been confirmed",
        "appointment is confirmed",
        "booking has been confirmed",
        "booking is confirmed",
        "successfully booked",
        "successfully scheduled",
        "appointment has been booked",
        "appointment is booked",
        "your appointment is scheduled",
        # Hindi confirmation phrases
        "appointment confirm ho gaya",
        "booking confirm ho gayi",
        "appointment book ho gaya",
        "booking register ho gaya",
    ]
    
    # Check secondary phrases
    for phrase in secondary_phrases:
        if phrase in text_lower:
            return True
    
    # Check for "goodbye/alvida" combined with booking-related words
    # This catches cases where the transcript comes in fragments
    has_goodbye = any(word in text_lower for word in ["goodbye", "good bye", "alvida", "bye"])
    has_booking_context = any(word in text_lower for word in ["booking", "appointment", "register", "confirm", "dhanyawad", "thank you"])
    
    if has_goodbye and has_booking_context:
        return True
    
    return False


async def _send_hangup_to_client(session: TelephonySession) -> bool:
    """
    Send hangup/disconnect signal to the telephony client.
    
    For Exotel: Send stop event then close WebSocket connection
    For Ozonetel: Send a "stop" event with ucid, then close connection
    
    Returns True if hangup was sent successfully.
    """
    if not is_websocket_open(session.client_ws):
        return False
    
    try:
        if session.provider == TelephonyProvider.EXOTEL:
            # Exotel: Send call_control hangup to end the call
            stop_payload = {
                "type": "call_control",
                "action": "hangup"
            }
            await session.client_ws.send(json.dumps(stop_payload))
            logger.info(f"[{session.ucid}] 📴 Sent call_control hangup to Exotel")
            
            # Small delay before closing connection
            await asyncio.sleep(0.5)
            
            # Close the WebSocket connection
            logger.info(f"[{session.ucid}] 📴 Closing WebSocket to end Exotel call")
            await session.client_ws.close(code=1000, reason="Booking confirmed - call complete")
        else:
            # Ozonetel: Send stop event then close
            hangup_payload = {
                "event": "stop",
                "type": "stop",
                "ucid": session.ucid,
                "data": {
                    "reason": "booking_confirmed"
                }
            }
            await session.client_ws.send(json.dumps(hangup_payload))
            logger.info(f"[{session.ucid}] 📴 Sent stop event to Ozonetel")
            await session.client_ws.close(code=1000, reason="Booking confirmed - call complete")
        
        return True
    except Exception as e:
        logger.error(f"[{session.ucid}] ❌ Error sending hangup: {e}")
        return False


async def _send_audio_to_client(
    session: TelephonySession, 
    audio_processor: AudioProcessor,
    chunk_samples: List[int], 
    cfg: Config
) -> bool:
    """Send audio chunk to telephony client based on provider format."""
    if not is_websocket_open(session.client_ws):
        return False
    
    try:
        if session.provider == TelephonyProvider.EXOTEL:
            # Convert samples to base64 for Exotel
            chunk_np = np.array(chunk_samples, dtype=np.int16)
            chunk_b64 = audio_processor.np_to_exotel_b64(chunk_np)
            payload = _build_output_payload_exotel(session, chunk_b64)
        else:
            # Ozonetel uses samples array
            payload = _build_output_payload_ozonetel(session, chunk_samples, cfg)
        
        await session.client_ws.send(json.dumps(payload))
        return True
    except Exception as e:
        logger.error(f"[{session.ucid}] ❌ Error sending audio to client: {e}")
        return False


async def _gemini_reader(
    session: TelephonySession, audio_processor: AudioProcessor, cfg: Config
) -> None:
    message_count = 0
    audio_chunk_count = 0
    try:
        async for msg in session.gemini.messages():
            message_count += 1
            msg_keys = list(msg.keys()) if isinstance(msg, dict) else []
            if msg.get("setupComplete"):
                logger.info(f"[{session.ucid}] 📩 VoiceAgent msg keys: ['setupComplete']")
                logger.info(f"[{session.ucid}] 🎬 Sent greeting trigger")
            else:
                # Log usageMetadata or other keys if relevant
                pass
            
            # =================================================================
            # HANDLE TOOL CALLS (Function Calling)
            # =================================================================
            # Check for tool calls from Gemini (capture_booking_details)
            tool_call = msg.get("toolCall")
            if tool_call:
                function_calls = tool_call.get("functionCalls", [])
                for fc in function_calls:
                    func_name = fc.get("name", "")
                    func_id = fc.get("id", "")
                    func_args = fc.get("args", {})
                    
                    logger.info(f"[{session.ucid}] 🔧 TOOL CALL: {func_name}")
                    logger.info(f"[{session.ucid}]   Args: {json.dumps(func_args, ensure_ascii=False)}")
                    
                    if func_name == "capture_booking_details":
                        # Handle booking capture tool
                        try:
                            booking_data = handle_capture_booking_tool(
                                call_id=session.ucid,
                                caller_phone=session.caller_phone,
                                tool_args=func_args
                            )
                            session.captured_booking = booking_data
                            session.booking_confirmed = True
                            
                            logger.info(f"[{session.ucid}] ✅ BOOKING CAPTURED via tool call!")
                            logger.info(f"[{session.ucid}]   Patient: {booking_data.patient_name}")
                            logger.info(f"[{session.ucid}]   Age: {booking_data.patient_age}, Gender: {booking_data.patient_gender}")
                            logger.info(f"[{session.ucid}]   Date: {booking_data.appointment_date}, Time: {booking_data.appointment_time}")
                            
                            # Send success response back to Gemini
                            await session.gemini.send_tool_response(
                                func_id,
                                {
                                    "status": "success",
                                    "message": f"Booking details captured successfully for {booking_data.patient_name}",
                                    "booking_id": session.ucid
                                }
                            )
                        except Exception as e:
                            logger.error(f"[{session.ucid}] ❌ Error handling tool call: {e}", exc_info=True)
                            # Send error response
                            await session.gemini.send_tool_response(
                                func_id,
                                {
                                    "status": "error",
                                    "message": str(e)
                                }
                            )
                    else:
                        logger.warning(f"[{session.ucid}] ⚠️ Unknown tool: {func_name}")
                        await session.gemini.send_tool_response(
                            func_id,
                            {"status": "error", "message": f"Unknown tool: {func_name}"}
                        )
                continue  # Tool call handled, continue to next message

            if _is_interrupted(msg):
                # Barge-in: clear any queued audio to telephony
                logger.debug(f"[{session.ucid}] 🛑 Gemini interrupted → clearing output buffer")
                session.output_buffer.clear()
                
                # For Exotel, send a "clear" event to stop playback immediately
                if session.provider == TelephonyProvider.EXOTEL:
                    try:
                        clear_payload = {
                            "event": "clear",
                            "stream_sid": session.stream_sid or session.ucid
                        }
                        if is_websocket_open(session.client_ws):
                            await session.client_ws.send(json.dumps(clear_payload))
                            logger.debug(f"[{session.ucid}] 📤 Sent clear event to Exotel")
                    except Exception as e:
                        logger.error(f"[{session.ucid}] ❌ Error sending clear to Exotel: {e}")
                continue

            # Extract and log transcripts (accumulate partials, log final on one line)
            server_content = msg.get("serverContent", {})
            
            # Check for turnComplete
            if server_content and server_content.get("turnComplete"):
                 # Check if we logged any text this turn
                 if not session.transcript_segments or (session.transcript_segments and session.transcript_segments[-1].speaker != 'agent'):
                     logger.info(f"[{session.ucid}] 🔍 Turn complete but no text, serverContent keys: {list(server_content.keys())}")
                 logger.info(f"[{session.ucid}] ✅ VoiceAgent turn complete")

            if server_content:
                # Input transcription (what the patient said)
                input_transcript = server_content.get("inputTranscription")
                if input_transcript:
                    text = input_transcript.get("text", "")
                    finished = input_transcript.get("finished", False)
                    
                    # Always update buffer with latest text (Gemini sends cumulative text in each update)
                    if text:
                        session.input_transcript_buffer = text
                    
                    # Log final when finished - use text from FINAL if provided, otherwise use buffer
                    if finished:
                        final_text = text if text else session.input_transcript_buffer
                        if final_text:
                            logger.info(f"[{session.ucid}] 👤 CUSTOMER: {final_text}")
                            # Store in transcript segments for API
                            session.transcript_segments.append(
                                TranscriptSegment(speaker="customer", text=final_text)
                            )
                            # Detect Hindi language (simple heuristic)
                            hindi_words = ["haan", "nahi", "kya", "hai", "mujhe", "chahiye", "appointment", "doctor", "ji", "aap", "mera", "naam"]
                            if any(word in final_text.lower() for word in hindi_words):
                                session.detected_language = "hi-IN"
                        session.input_transcript_buffer = ""
                
                # Output transcription (what the agent said)
                output_transcript = server_content.get("outputTranscription")
                if output_transcript:
                    text = output_transcript.get("text", "")
                    finished = output_transcript.get("finished", False)
                    
                    # Accumulate partial text (append, don't overwrite)
                    if text:
                        session.current_agent_transcript.append(text)
                    
                    # Log final when finished - join all accumulated parts
                    if finished and session.current_agent_transcript:
                        # Get the final bot message
                        bot_message = "".join(session.current_agent_transcript).strip()
                        
                        if bot_message:
                            logger.info(f"[{session.ucid}] 🤖 BOT: {bot_message}")
                            # Store in transcript segments for API
                            session.transcript_segments.append(
                                TranscriptSegment(speaker="agent", text=bot_message)
                            )
                            
                            # Accumulate full bot response for confirmation detection
                            session.full_bot_response += " " + bot_message
                            
                            # Check for "bye" or "alvida" or "shubh rahe" to trigger auto-hangup
                            if not session.should_disconnect:
                                phrases_to_check = ["bye", "alvida", "shubh rahe", "din shubh"]
                                if any(phrase in bot_message.lower() for phrase in phrases_to_check):
                                    logger.info(f"[{session.ucid}] ✅ GOODBYE DETECTED - Initiating call disconnect!")
                                    logger.info(f"[{session.ucid}] 📝 Bot message: {bot_message}")
                                    
                                    # Check if booking was captured via tool call
                                    if session.captured_booking:
                                        logger.info(f"[{session.ucid}] ✅ Booking data was captured via tool call - Good!")
                                    else:
                                        # WARNING: Bot said goodbye but tool wasn't called!
                                        # Check if this looks like a booking conversation
                                        full_text = session.full_bot_response.lower()
                                        booking_indicators = ["appointment", "booking", "registered", "confirm", "doctor", "dr."]
                                        if any(indicator in full_text for indicator in booking_indicators):
                                            logger.warning(f"[{session.ucid}] ⚠️ BOOKING TOOL NOT CALLED! Bot said goodbye without capturing booking data!")
                                            logger.warning(f"[{session.ucid}] ⚠️ This booking may be LOST - tool call was skipped!")
                                        else:
                                            logger.info(f"[{session.ucid}] ℹ️ No booking in this call (general inquiry)")
                                    
                                    # Signal turn complete
                                    logger.info(f"[{session.ucid}] ✅ VoiceAgent turn complete")
                                    
                                    session.booking_confirmed = True
                                    session.should_disconnect = True
                                    
                                    # IMMEDIATE DISCONNECT: Don't wait for more audio
                                    # Flush current audio buffer first
                                    if session.output_buffer:
                                        await _send_audio_to_client(session, audio_processor, session.output_buffer, cfg)
                                        logger.info(f"[{session.ucid}] 📤 Flushed {len(session.output_buffer)} samples before disconnect")
                                        session.output_buffer = []
                                    
                                    # Wait briefly for audio to play (goodbye message ~1-2 seconds)
                                    logger.info(f"[{session.ucid}] ⏳ Waiting 2 seconds for goodbye audio to play...")
                                    await asyncio.sleep(2.0)
                                    
                                    # Disconnect the call NOW
                                    logger.info(f"[{session.ucid}] 📴 Disconnecting call after goodbye")
                                    await _send_hangup_to_client(session)
                                    session.closed = True
                                    return  # Exit the gemini reader immediately
                        
                        session.current_agent_transcript.clear()

            audio_b64 = _extract_audio_b64_from_gemini_message(msg)
            if not audio_b64:
                # Log message structure to help debug (always log to help diagnose)
                msg_keys = list(msg.keys()) if isinstance(msg, dict) else []
                server_content = msg.get("serverContent", {}) if isinstance(msg, dict) else {}
                has_model_turn = "modelTurn" in server_content if server_content else False
                if server_content and has_model_turn:
                    model_turn = server_content.get("modelTurn", {})
                    parts = model_turn.get("parts", []) if model_turn else []
                    part_types = [type(p).__name__ if isinstance(p, dict) else str(type(p)) for p in parts[:3]]
                    logger.debug(f"[{session.ucid}] 📨 Message #{message_count}: no audio (keys: {msg_keys}, parts: {len(parts)}, types: {part_types})")
                else:
                    logger.debug(f"[{session.ucid}] 📨 Message #{message_count}: no audio (keys: {msg_keys}, no modelTurn)")
                continue

            # Audio found!
            audio_chunk_count += 1
            logger.debug(f"[{session.ucid}] 🎵 Audio chunk #{audio_chunk_count} received ({len(audio_b64)} base64 chars)")

            try:
                samples_8k = audio_processor.process_output_gemini_b64_to_8k_samples(audio_b64)
                logger.debug(f"[{session.ucid}] 🔊 Decoded {len(samples_8k)} samples at 8kHz")
                session.output_buffer.extend(samples_8k)
                logger.debug(f"[{session.ucid}] 📊 Buffer: {len(session.output_buffer)} samples (need {cfg.AUDIO_BUFFER_SAMPLES_OUTPUT} to send)")
            except Exception as e:
                logger.error(f"[{session.ucid}] ❌ Error processing audio: {e}", exc_info=True)
                continue

            # send consistent chunks
            chunks_sent = 0
            while len(session.output_buffer) >= cfg.AUDIO_BUFFER_SAMPLES_OUTPUT:
                chunk = session.output_buffer[: cfg.AUDIO_BUFFER_SAMPLES_OUTPUT]
                session.output_buffer = session.output_buffer[cfg.AUDIO_BUFFER_SAMPLES_OUTPUT :]

                if await _send_audio_to_client(session, audio_processor, chunk, cfg):
                    chunks_sent += 1
                    logger.debug(f"[{session.ucid}] 📤 Sent audio chunk ({len(chunk)} samples) to client")
            
            if chunks_sent > 0:
                logger.debug(f"[{session.ucid}] ✅ Sent {chunks_sent} audio chunk(s) to client ({session.provider.value})")
                session.last_audio_time = time.time()
            
            # If we have audio in buffer but haven't sent in 300ms, flush it (reduces latency)
            if len(session.output_buffer) > 0:
                time_since_last = time.time() - session.last_audio_time
                if time_since_last > 0.3:  # 300ms threshold
                    # Send whatever we have
                    chunk = session.output_buffer[:]
                    session.output_buffer = []
                    if await _send_audio_to_client(session, audio_processor, chunk, cfg):
                        logger.info(f"[{session.ucid}] 📤 Flushed {len(chunk)} samples (timeout: {time_since_last:.2f}s)")
                        session.last_audio_time = time.time()
                
    except Exception as e:
        logger.error(f"[{session.ucid}] ❌ Gemini reader error: {e}", exc_info=True)
    finally:
        # Flush any remaining audio in buffer before closing
        if session.output_buffer and is_websocket_open(session.client_ws):
            logger.info(f"[{session.ucid}] 🧹 Flushing {len(session.output_buffer)} remaining samples")
            if len(session.output_buffer) > 0:
                await _send_audio_to_client(session, audio_processor, session.output_buffer, cfg)
            session.output_buffer.clear()


def is_websocket_open(ws) -> bool:
    """Check if WebSocket connection is open (works with websockets 16.0)."""
    try:
        # Try different methods depending on websockets version
        if hasattr(ws, 'closed'):
            return not ws.closed
        elif hasattr(ws, 'open'):
            return ws.open
        elif hasattr(ws, 'close_code'):
            # If close_code is None, connection is still open
            return ws.close_code is None
        else:
            # Default to assuming open if we can't determine
            return True
    except:
        # If any error checking, assume closed for safety
        return False


async def _process_ozonetel_media(
    session: TelephonySession, 
    msg: Dict[str, Any], 
    audio_processor: AudioProcessor, 
    cfg: Config
) -> None:
    """Process Ozonetel media message (samples array)."""
    samples = msg.get("data", {}).get("samples", [])
    if not samples:
        return

    session.input_buffer.extend(samples)

    while len(session.input_buffer) >= cfg.AUDIO_BUFFER_SAMPLES_INPUT:
        chunk = session.input_buffer[: cfg.AUDIO_BUFFER_SAMPLES_INPUT]
        session.input_buffer = session.input_buffer[cfg.AUDIO_BUFFER_SAMPLES_INPUT :]

        samples_np = audio_processor.ozonetel_samples_to_np(chunk)
        audio_b64 = audio_processor.process_input_8k_to_gemini_16k_b64(samples_np)
        await session.gemini.send_audio_b64_pcm16(audio_b64)


async def _process_exotel_media(
    session: TelephonySession, 
    msg: Dict[str, Any], 
    audio_processor: AudioProcessor, 
    cfg: Config
) -> None:
    """Process Exotel media message (base64 payload)."""
    payload_b64 = msg.get("media", {}).get("payload", "")
    if not payload_b64:
        return

    # Convert base64 to samples and add to buffer
    samples_np = audio_processor.exotel_b64_to_np(payload_b64)
    samples_list = samples_np.tolist()
    session.input_buffer.extend(samples_list)

    while len(session.input_buffer) >= cfg.AUDIO_BUFFER_SAMPLES_INPUT:
        chunk = session.input_buffer[: cfg.AUDIO_BUFFER_SAMPLES_INPUT]
        session.input_buffer = session.input_buffer[cfg.AUDIO_BUFFER_SAMPLES_INPUT :]

        chunk_np = np.array(chunk, dtype=np.int16)
        audio_b64 = audio_processor.process_input_8k_to_gemini_16k_b64(chunk_np)
        await session.gemini.send_audio_b64_pcm16(audio_b64)


def _generate_enhanced_summary(
    caller_name: str,
    call_purpose: str,
    booking_data: Optional[BookingData],
    appointment_details: Optional[AppointmentDetails],
    transcript_segments: List[TranscriptSegment]
) -> str:
    """
    Generate an enhanced, human-readable summary based on call purpose and data.
    
    Examples:
    - Booking: "Manoj called to book an appointment for Ritu with Dr. Vishal Arora on 21st January at 11:30 AM"
    - Inquiry: "Amit called to inquire about Dr. Sharma's availability"
    - Emergency: "Rahul called regarding emergency services for chest pain"
    """
    caller = caller_name or "Caller"
    
    # Helper to format date nicely
    def format_date(date_str: str) -> str:
        try:
            from datetime import datetime
            dt = datetime.strptime(date_str, "%Y-%m-%d")
            day = dt.day
            suffix = "th" if 11 <= day <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
            return dt.strftime(f"%d{suffix} %B")
        except:
            return date_str
    
    # Helper to format time nicely (24h to 12h)
    def format_time(time_str: str) -> str:
        try:
            from datetime import datetime
            dt = datetime.strptime(time_str, "%H:%M")
            return dt.strftime("%I:%M %p").lstrip("0")
        except:
            return time_str
    
    # 1. APPOINTMENT BOOKING
    if call_purpose == "appointment_booking":
        patient_name = None
        doctor_name = None
        department = None
        appt_date = None
        appt_time = None
        
        # Prefer booking_data (from tool call)
        if booking_data:
            patient_name = booking_data.patient_name
            doctor_name = booking_data.doctor_name
            department = booking_data.department
            appt_date = booking_data.appointment_date
            appt_time = booking_data.appointment_time
        elif appointment_details:
            patient_name = appointment_details.patient_name
            if appointment_details.doctor:
                doctor_name = f"{appointment_details.doctor.title} {appointment_details.doctor.first_name} {appointment_details.doctor.last_name}".strip()
            appt_date = appointment_details.appointment_date
            appt_time = appointment_details.appointment_time
        
        # Build summary
        if patient_name:
            # Check if caller booked for themselves or someone else
            if caller.lower() == patient_name.lower():
                patient_part = "for themselves"
            else:
                patient_part = f"for {patient_name}"
            
            # Doctor or department
            if doctor_name:
                doctor_part = f"with {doctor_name}"
            elif department:
                doctor_part = f"in {department} department"
            else:
                doctor_part = ""
            
            # Date and time
            datetime_part = ""
            if appt_date and appt_time:
                datetime_part = f"on {format_date(appt_date)} at {format_time(appt_time)}"
            elif appt_date:
                datetime_part = f"on {format_date(appt_date)}"
            elif appt_time:
                datetime_part = f"at {format_time(appt_time)}"
            
            summary = f"{caller} called to book an appointment {patient_part}"
            if doctor_part:
                summary += f" {doctor_part}"
            if datetime_part:
                summary += f" {datetime_part}"
            
            return summary
        else:
            return f"{caller} called to book an appointment"
    
    # 2. DOCTOR INQUIRY
    elif call_purpose == "doctor_inquiry":
        # Try to extract doctor name from transcript
        doctor_mentioned = None
        for seg in transcript_segments:
            text_lower = seg.text.lower()
            if "dr." in text_lower or "doctor" in text_lower:
                # Simple extraction - find Dr. Name pattern
                import re
                match = re.search(r'dr\.?\s+(\w+(?:\s+\w+)?)', text_lower)
                if match:
                    doctor_mentioned = "Dr. " + match.group(1).title()
                    break
        
        if doctor_mentioned:
            return f"{caller} called to inquire about {doctor_mentioned}'s availability and specialization"
        else:
            return f"{caller} called to inquire about doctor availability"
    
    # 3. EMERGENCY
    elif call_purpose == "emergency":
        # Try to extract emergency reason from transcript
        emergency_reason = None
        emergency_keywords = ["chest pain", "heart attack", "accident", "breathing", "unconscious", 
                            "bleeding", "fever", "stroke", "emergency", "urgent"]
        
        for seg in transcript_segments:
            if seg.speaker == "customer":
                text_lower = seg.text.lower()
                for keyword in emergency_keywords:
                    if keyword in text_lower:
                        emergency_reason = keyword
                        break
                if emergency_reason:
                    break
        
        if emergency_reason:
            return f"{caller} called regarding emergency services for {emergency_reason}"
        else:
            return f"{caller} called regarding emergency services"
    
    # 4. FOLLOW-UP
    elif call_purpose == "follow_up":
        return f"{caller} called for follow-up regarding previous consultation"
    
    # 5. GENERAL INQUIRY
    elif call_purpose == "general_inquiry":
        # Try to detect what they inquired about
        inquiry_topics = {
            "visiting hour": "hospital visiting hours",
            "timing": "hospital timings",
            "address": "hospital address",
            "location": "hospital location",
            "parking": "parking facilities",
            "insurance": "insurance and billing",
            "report": "medical reports",
            "test": "lab tests",
        }
        
        for seg in transcript_segments:
            if seg.speaker == "customer":
                text_lower = seg.text.lower()
                for keyword, topic in inquiry_topics.items():
                    if keyword in text_lower:
                        return f"{caller} called to inquire about {topic}"
        
        return f"{caller} called for general inquiry"
    
    # 6. DEFAULT - Fallback
    else:
        return f"{caller} called Artemis Hospital"


def _extract_appointment_details_from_transcript(transcript_segments: List[TranscriptSegment], ucid: str) -> Optional[AppointmentDetails]:
    """
    Extract appointment booking details from conversation transcript.
    
    Parses the transcript to find:
    - Patient name
    - Patient age
    - Patient gender
    - Doctor name
    - Appointment date
    - Appointment time
    - Department
    
    Returns AppointmentDetails if booking info found, None otherwise.
    """
    import re
    from datetime import datetime, timedelta
    
    # Combine all transcript text
    full_text = " ".join([seg.text for seg in transcript_segments])
    full_text_lower = full_text.lower()
    
    # Initialize extracted values
    patient_name = ""
    caller_name = ""
    age = None
    gender = None
    doctor_name = ""
    appointment_date = None
    appointment_time = None
    department = ""
    
    # Common words to filter out (not valid names)
    invalid_name_words = [
        "is", "the", "a", "an", "please", "yes", "no", "ok", "okay", "hai", "ji", 
        "of", "for", "and", "old", "it", "you", "today", "tomorrow", "kal", "aaj",
        "me", "my", "i", "we", "he", "she", "they", "want", "need", "help", "can",
        "how", "what", "when", "where", "who", "why", "with", "from", "to", "at",
        "consultation", "consult", "doctor", "dr", "appointment", "book", "booking",
        "years", "year", "saal", "male", "female", "man", "woman", "inku", "haan", "in",
        "was", "which", "that", "this", "name", "age", "gender", "patient", "person"
    ]
    
    def clean_name(name_str):
        """Clean and validate a name string."""
        if not name_str:
            return ""
        words = [w for w in name_str.split() if w.lower() not in invalid_name_words and len(w) > 1]
        if words:
            return " ".join(words[:2]).title()
        return ""
    
    # =================================================================
    # RULE 1: CALLER NAME = First name after greeting (before patient details)
    # RULE 2: PATIENT NAME = Name confirmed by bot along with age/gender
    # =================================================================
    
    # --- Find CALLER name: FIRST name mentioned after greeting ---
    # This is typically the first customer response that contains a name
    first_name_found = ""
    for i, seg in enumerate(transcript_segments):
        if seg.speaker == "customer":
            text = seg.text.strip()
            # Look for name patterns in first few customer responses
            name_match = re.search(r'(?:my\s+)?name\s+is\s+([A-Za-z]+(?:\s+[A-Za-z]+)*)', text, re.IGNORECASE)
            if name_match:
                first_name_found = clean_name(name_match.group(1))
                if first_name_found:
                    caller_name = first_name_found
                    logger.info(f"[{ucid}] 📝 Found CALLER name (first name after greeting): {caller_name}")
                    break
            # Also check "i am X" pattern (but not "i am the patient")
            name_match = re.search(r'i\s+am\s+(?!the\s+patient)([A-Za-z]+(?:\s+[A-Za-z]+)*)', text, re.IGNORECASE)
            if name_match:
                first_name_found = clean_name(name_match.group(1))
                if first_name_found:
                    caller_name = first_name_found
                    logger.info(f"[{ucid}] 📝 Found CALLER name (i am X): {caller_name}")
                    break
        # Stop searching after first few exchanges (caller name comes early)
        if i > 6:
            break
    
    # --- Find PATIENT name ---
    # Strategy 1: Look for various patient name patterns
    for seg in transcript_segments:
        if seg.speaker == "customer":
            text = seg.text.strip()
            
            # "I am the patient, my name is X" - patient is same as the name given
            patient_match = re.search(r'i\s+am\s+the\s+patient.*?(?:my\s+)?name\s+is\s+([A-Za-z]+(?:\s+[A-Za-z]+)*)', text, re.IGNORECASE)
            if patient_match:
                patient_name = clean_name(patient_match.group(1))
                if patient_name:
                    logger.info(f"[{ucid}] 📝 Found PATIENT name (i am the patient): {patient_name}")
                    break
            
            # "the name is X" or "name which X" or "name is X" (for patient context)
            # This handles "was the name which Seema" -> captures "Seema"
            patient_match = re.search(r'(?:the\s+)?name\s+(?:is|which)\s+([A-Za-z]+(?:\s+[A-Za-z]+)*)', text, re.IGNORECASE)
            if patient_match:
                potential_name = clean_name(patient_match.group(1))
                if potential_name and potential_name.lower() not in ["name", "is", "was", "the", "which"]:
                    patient_name = potential_name
                    logger.info(f"[{ucid}] 📝 Found PATIENT name (name is/which pattern): {patient_name}")
                    break
            
            # "patient name is X" or "person name is X"
            patient_match = re.search(r'(?:patient|person)\s+(?:name\s+is\s+)?([A-Za-z]+(?:\s+[A-Za-z]+)*)', text, re.IGNORECASE)
            if patient_match:
                potential_name = clean_name(patient_match.group(1))
                if potential_name and potential_name.lower() not in ["name", "is"]:
                    patient_name = potential_name
                    logger.info(f"[{ucid}] 📝 Found PATIENT name (patient/person pattern): {patient_name}")
                    break
    
    # Strategy 2: Find name BEFORE age/gender is mentioned
    age_gender_segment_idx = -1  # Initialize outside the if block
    if not patient_name:
        for i, seg in enumerate(transcript_segments):
            if seg.speaker == "customer":
                text_lower = seg.text.lower()
                # Check if this segment has age or gender info (more lenient patterns)
                # Include "mail" as common speech-to-text error for "male"
                has_age = bool(re.search(r'\d+\s*(?:years?|yrs?|saal|mail|male|female)?', text_lower))
                has_gender = bool(re.search(r'\b(male|female|man|woman|ladka|ladki|mail)\b', text_lower))
                if has_age or has_gender:
                    age_gender_segment_idx = i
                    break
    
        # Now find the name that was mentioned BEFORE the age/gender (that's the patient name)
        if age_gender_segment_idx > 0:
            # Look backwards from age/gender segment to find the patient name
            for i in range(age_gender_segment_idx - 1, -1, -1):
                seg = transcript_segments[i]
                if seg.speaker == "customer":
                    text = seg.text.strip()
                    # Look for name patterns - this is likely the patient name
                    name_patterns = [
                        r'(?:patient\s+)?(?:name\s+is\s+)?([A-Za-z]+(?:\s+[A-Za-z]+)*)',
                        r'in\s+the\s+name\s+(?:is|of)?\s*([A-Za-z]+(?:\s+[A-Za-z]+)*)',
                    ]
                    for pattern in name_patterns:
                        name_match = re.search(pattern, text, re.IGNORECASE)
                        if name_match:
                            potential_name = clean_name(name_match.group(1))
                            # Make sure it's different from caller name
                            if potential_name and potential_name != caller_name:
                                patient_name = potential_name
                                logger.info(f"[{ucid}] 📝 Found PATIENT name (before age/gender): {patient_name}")
                                break
                    if patient_name:
                        break
                # Also check agent confirmations
                if seg.speaker == "agent" and "name" in seg.text.lower():
                    # Agent might be confirming a name
                    pass
    
    # --- Fallback: Pattern matching on full text ---
    # Patient-specific patterns (high priority)
    if not patient_name:
        patient_patterns = [
            r"patient(?:'s)?\s+name\s+is\s+([A-Za-z]+(?:\s+[A-Za-z]+)*)",
            r"person\s+name\s+is\s+([A-Za-z]+(?:\s+[A-Za-z]+)*)",
            r"in\s+the\s+name\s+(?:is|of)\s+([A-Za-z]+(?:\s+[A-Za-z]+)*)",
            r"patient\s+ka\s+naam\s+([A-Za-z]+(?:\s+[A-Za-z]+)*)",
        ]
        
        for pattern in patient_patterns:
            match = re.search(pattern, full_text, re.IGNORECASE)
            if match:
                potential_name = clean_name(match.group(1))
                if potential_name and potential_name != caller_name:
                    patient_name = potential_name
                    logger.info(f"[{ucid}] 📝 Found PATIENT name (pattern fallback): {patient_name}")
                    break
    
    # Caller-specific patterns (fallback)
    if not caller_name:
        caller_patterns = [
            r"my\s+name\s+is\s+([A-Za-z]+(?:\s+[A-Za-z]+)*)",
            r"i\s+am\s+([A-Za-z]+(?:\s+[A-Za-z]+)*)",
            r"mera\s+naam\s+([A-Za-z]+(?:\s+[A-Za-z]+)*)",
            r"caller\s+name\s+is\s+([A-Za-z]+(?:\s+[A-Za-z]+)*)",
            r"color\s+name\s+is\s+([A-Za-z]+(?:\s+[A-Za-z]+)*)",
        ]
        
        for pattern in caller_patterns:
            match = re.search(pattern, full_text, re.IGNORECASE)
            if match:
                caller_name = clean_name(match.group(1))
                if caller_name:
                    logger.info(f"[{ucid}] 📝 Found CALLER name (pattern fallback): {caller_name}")
                    break
    
    # --- Extract Age ---
    age_patterns = [
        r"(\d{1,3})\s*(?:years?\s*old|yrs?\s*old|years?|yrs?|saal|mail|male|female)",
        r"age\s*(?:is|:)?\s*(\d{1,3})",
        r"umar\s*(?:hai|:)?\s*(\d{1,3})",  # Hindi
        r"(\d{1,2})\s+(?:mail|male|female)",  # "25 mail" (speech-to-text error for "25 male")
    ]
    
    for pattern in age_patterns:
        match = re.search(pattern, full_text_lower)
        if match:
            try:
                age_val = int(match.group(1))
                if 0 < age_val < 120:  # Valid age range
                    age = float(age_val)
                    logger.info(f"[{ucid}] 📝 Found AGE: {age}")
                    break
            except:
                pass
    
    # --- Extract Gender ---
    # Include "mail" as common speech-to-text error for "male"
    if re.search(r'\b(male|man|gents?|purush|ladka|mail)\b', full_text_lower):
        gender = "male"
        logger.info(f"[{ucid}] 📝 Found GENDER: male")
    elif re.search(r'\b(female|woman|ladies?|mahila|ladki|stri)\b', full_text_lower):
        gender = "female"
        logger.info(f"[{ucid}] 📝 Found GENDER: female")
    
    # --- Extract Doctor Name ---
    doctor_patterns = [
        r"(?:dr\.?|doctor)[,\s]+([A-Za-z]+(?:[,\s]+[A-Za-z]+)*)",
        r"with\s+(?:dr\.?|doctor)[,\s]+([A-Za-z]+(?:[,\s]+[A-Za-z]+)*)",
        r"(?:dr\.?|doctor)[,\s]+([A-Za-z]+(?:[,\s]+[A-Za-z]+)*)\s+(?:ke\s+saath|se)",  # Hindi
        r"डॉक्टर[,\s]*([A-Za-z]+(?:[,\s]+[A-Za-z]+)*)",  # Hindi: डॉक्टर
        r"consultation.*(?:dr\.?|doctor)[,\s]+([A-Za-z]+(?:[,\s]+[A-Za-z]+)*)",
        r"consult.*(?:dr\.?|doctor)[,\s]+([A-Za-z]+(?:[,\s]+[A-Za-z]+)*)",
    ]
    
    for pattern in doctor_patterns:
        match = re.search(pattern, full_text, re.IGNORECASE)
        if match:
            doc_name = match.group(1).strip()
            # Clean up commas and extra spaces
            doc_name = re.sub(r'[,\s]+', ' ', doc_name).strip()
            if doc_name.lower() not in ["is", "the", "available", "ke", "se", "saath", "with", "for"]:
                doctor_name = "Dr. " + doc_name.title()
                break
    
    # --- Extract Department ---
    departments = [
        "internal medicine", "cardiology", "orthopedics", "orthopaedics", 
        "neurology", "pediatrics", "paediatrics", "gynecology", "gynaecology",
        "dermatology", "ophthalmology", "ent", "psychiatry", "urology",
        "gastroenterology", "pulmonology", "nephrology", "oncology"
    ]
    
    for dept in departments:
        if dept in full_text_lower:
            department = dept.title()
            break
    
    # --- Extract Date ---
    # Get current date in IST
    ist = pytz.timezone('Asia/Kolkata')
    today = datetime.now(ist).date()
    
    # Check for relative dates (including multiple languages/transliterations)
    # Today patterns: English, Hindi (aaj/आज), Gujarati transliteration
    if re.search(r'(today|aaj|aaje|आज|આજે)', full_text_lower) or re.search(r'आज', full_text):
        appointment_date = today.strftime("%Y-%m-%d")
    # Tomorrow patterns: English, Hindi (kal/कल), Gujarati (kale/tamara/tomorrow variations)
    # Note: No word boundary \b as it doesn't work well with Hindi script
    # Added "टुमारो" (Hindi script for "tomorrow") and common transliterations
    elif re.search(r'(tomorrow|kal|kale|tamara|कल|ટુમોરો|કાલે|tumoro|tumorro|tomorow|टुमारो|टुमॉरो)', full_text_lower) or re.search(r'(कल|टुमारो|टुमॉरो)', full_text):
        appointment_date = (today + timedelta(days=1)).strftime("%Y-%m-%d")
        logger.info(f"[{ucid}] 📝 Found DATE: tomorrow ({appointment_date})")
    elif re.search(r'(day after tomorrow|parson|parso|परसों|પરમદિવસે)', full_text_lower) or re.search(r'परसों', full_text):
        appointment_date = (today + timedelta(days=2)).strftime("%Y-%m-%d")
        logger.info(f"[{ucid}] 📝 Found DATE: day after tomorrow ({appointment_date})")
    else:
        # Look for specific dates like "22nd January", "January 22", "22/01/2026"
        date_patterns = [
            r'(\d{1,2})(?:st|nd|rd|th)?\s+(january|february|march|april|may|june|july|august|september|october|november|december)',
            r'(january|february|march|april|may|june|july|august|september|october|november|december)\s+(\d{1,2})',
            r'(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?',
        ]
        
        months = {
            'january': 1, 'february': 2, 'march': 3, 'april': 4,
            'may': 5, 'june': 6, 'july': 7, 'august': 8,
            'september': 9, 'october': 10, 'november': 11, 'december': 12
        }
        
        for pattern in date_patterns[:2]:  # Named month patterns
            match = re.search(pattern, full_text_lower)
            if match:
                try:
                    if match.group(1).isdigit():
                        day = int(match.group(1))
                        month = months.get(match.group(2).lower())
                    else:
                        month = months.get(match.group(1).lower())
                        day = int(match.group(2))
                    
                    if month and 1 <= day <= 31:
                        year = today.year
                        # If date is in past, assume next year
                        test_date = datetime(year, month, day).date()
                        if test_date < today:
                            year += 1
                        appointment_date = f"{year}-{month:02d}-{day:02d}"
                        break
                except:
                    pass
    
    # --- Extract Time ---
    time_patterns = [
        r'(\d{1,2})(?::(\d{2}))?\s*(am|pm|AM|PM)',
        r'(\d{1,2})(?::(\d{2}))?\s*(?:o\'?clock|baje)',
        r'at\s+(\d{1,2})(?::(\d{2}))?(?:\s*(am|pm))?',
    ]
    
    for pattern in time_patterns:
        match = re.search(pattern, full_text, re.IGNORECASE)
        if match:
            try:
                hour = int(match.group(1))
                minute = int(match.group(2)) if match.group(2) else 0
                period = match.group(3).upper() if len(match.groups()) > 2 and match.group(3) else None
                
                if period == 'PM' and hour != 12:
                    hour += 12
                elif period == 'AM' and hour == 12:
                    hour = 0
                elif not period and hour < 8:  # Assume PM for clinic hours
                    hour += 12
                
                if 0 <= hour <= 23 and 0 <= minute <= 59:
                    appointment_time = f"{hour:02d}:{minute:02d}"
                    break
            except:
                pass
    
    # Log all extracted values for debugging
    logger.info(f"[{ucid}] 🔍 Extraction results:")
    logger.info(f"[{ucid}]   Patient: '{patient_name}', Age: {age}, Gender: '{gender}'")
    logger.info(f"[{ucid}]   Doctor: '{doctor_name}', Dept: '{department}'")
    logger.info(f"[{ucid}]   Date: '{appointment_date}', Time: '{appointment_time}'")
    
    # --- Check if we have enough info for a booking ---
    # Need at least patient name OR (doctor name with age/gender)
    # Be more lenient - if we have ANY booking-related info, create the details
    has_booking_info = patient_name or (doctor_name and (age or gender))
    
    if has_booking_info:
        logger.info(f"[{ucid}] ✅ Booking details found - creating AppointmentDetails")
        
        return AppointmentDetails(
            patient_name=patient_name or "Unknown",
            age=age,
            gender=gender,
            doctor=parse_doctor_name(doctor_name) if doctor_name else None,
            appointment_date=appointment_date,
            appointment_time=appointment_time,
            additional_notes=department or "General consultation"
        )
    
    logger.info(f"[{ucid}] ℹ️ No booking details found (need patient name or doctor+age/gender)")
    return None


def _extract_caller_name_from_transcript(transcript_segments: List[TranscriptSegment]) -> str:
    """
    Extract caller's name from transcript.
    
    Strategy:
    1. Look for "caller name is X" pattern (most explicit)
    2. Look for explicit patterns like "my name is X"
    3. Look for the customer response after agent asks for caller name
    """
    import re
    
    full_text = " ".join([seg.text for seg in transcript_segments])
    
    # First try explicit caller name patterns
    caller_patterns = [
        r"caller\s+name\s+is\s+([A-Za-z]+(?:\s+[A-Za-z]+)*)",
        r"color\s+name\s+is\s+([A-Za-z]+(?:\s+[A-Za-z]+)*)",  # Speech-to-text may hear "color" instead of "caller"
        r"calling\s+(?:is|from)\s+([A-Za-z]+(?:\s+[A-Za-z]+)*)",
    ]
    
    for pattern in caller_patterns:
        match = re.search(pattern, full_text, re.IGNORECASE)
        if match:
            name = match.group(1).strip()
            # Clean up and validate
            name_words = [w for w in name.split() if w.lower() not in ["is", "the", "a", "please", "yes", "no", "ok", "hai", "ji", "for", "it"]]
            if name_words:
                return " ".join(name_words).title()
    
    # Then try general "my name is" patterns
    name_patterns = [
        r"my\s+name\s+is\s+([A-Za-z]+(?:\s+[A-Za-z]+)*)",
        r"i\s+am\s+([A-Za-z]+(?:\s+[A-Za-z]+)*)",
        r"this\s+is\s+([A-Za-z]+(?:\s+[A-Za-z]+)*)\s+(?:calling|speaking)",
        r"mera\s+naam\s+([A-Za-z]+(?:\s+[A-Za-z]+)*)",
        r"naam\s+hai\s+([A-Za-z]+(?:\s+[A-Za-z]+)*)",
    ]
    
    for pattern in name_patterns:
        match = re.search(pattern, full_text, re.IGNORECASE)
        if match:
            name = match.group(1).strip()
            if name.lower() not in ["is", "the", "a", "please", "yes", "no", "ok", "hai", "ji", "for"]:
                return name.title()
    
    # Strategy 2: Find customer response after agent asks for caller name
    for i, seg in enumerate(transcript_segments):
        agent_text = seg.text.lower() if seg.speaker == "agent" else ""
        if seg.speaker == "agent" and (
            "caller" in agent_text or
            "your name" in agent_text or
            ("name" in agent_text and "please" in agent_text and "patient" not in agent_text)
        ):
            # Get next customer response
            for j in range(i+1, min(i+3, len(transcript_segments))):
                if transcript_segments[j].speaker == "customer":
                    response = transcript_segments[j].text.strip()
                    # Remove common prefixes
                    response = re.sub(r'^(my name is|i am|this is|mera naam|naam hai|the caller name is|the color name is|caller name is|color name is)\s*', '', response, flags=re.IGNORECASE)
                    # Get words that could be a name
                    words = [w for w in response.split() if w.lower() not in ["is", "the", "a", "it", "for", "hai", "ji", "yes", "no", "ok"]]
                    if words:
                        # Take up to 2 words as name
                        return " ".join(words[:2]).title()
                    break
    
    return ""


async def _send_interaction_to_rxone(session: TelephonySession) -> None:
    """
    Send call interaction data to RxOne API when call ends.
    
    This function uses:
    1. CAPTURED BOOKING DATA from Gemini tool call (primary - most accurate)
    2. Regex extraction as fallback (if tool call didn't happen)
    
    Determines:
    - Call purpose (appointment_booking vs general_inquiry)
    - Call outcome (successful vs failed vs abandoned)
    """
    # Skip if no caller phone (can't send without phone)
    if not session.caller_phone:
        logger.warning(f"[{session.ucid}] ⚠️ No caller phone - skipping RxOne API call")
        return
    
    # Skip if no transcript (call was too short/no conversation)
    if not session.transcript_segments:
        logger.warning(f"[{session.ucid}] ⚠️ No transcript segments - skipping RxOne API call")
        return
    
    logger.info(f"[{session.ucid}] 📤 Preparing to send interaction to RxOne API...")
    
    # =================================================================
    # PRIORITY 1: Use captured booking data from Gemini tool call
    # This is the most accurate source - AI extracted structured data
    # =================================================================
    appointment_details = None
    caller_name = "User"
    
    if session.captured_booking:
        logger.info(f"[{session.ucid}] ✅ Using CAPTURED BOOKING DATA from tool call (most accurate)")
        booking = session.captured_booking
        
        # Convert BookingData to AppointmentDetails for RxOne API
        appointment_details = AppointmentDetails(
            patient_name=booking.patient_name,
            age=float(booking.patient_age) if booking.patient_age else None,
            gender=booking.patient_gender,
            doctor=parse_doctor_name(booking.doctor_name) if booking.doctor_name else None,
            appointment_date=booking.appointment_date,
            appointment_time=booking.appointment_time,
            additional_notes=booking.department or booking.reason_for_visit or "General consultation"
        )
        
        # Use caller name from captured data
        caller_name = booking.caller_name or booking.patient_name or "User"
        
        logger.info(f"[{session.ucid}]   Patient: {booking.patient_name}, Age: {booking.patient_age}, Gender: {booking.patient_gender}")
        logger.info(f"[{session.ucid}]   Doctor: {booking.doctor_name}, Date: {booking.appointment_date}, Time: {booking.appointment_time}")
    else:
        # =================================================================
        # FALLBACK: Use regex extraction (less accurate, but better than nothing)
        # =================================================================
        logger.info(f"[{session.ucid}] ℹ️ No tool call data - falling back to regex extraction")
        
        # Extract caller name from transcript
        caller_name = _extract_caller_name_from_transcript(session.transcript_segments)
        if not caller_name:
            caller_name = "User"
            logger.info(f"[{session.ucid}] ℹ️ No caller name found - defaulting to 'User'")
        
        # Try to extract appointment details via regex
        appointment_details = _extract_appointment_details_from_transcript(
            session.transcript_segments, 
            session.ucid
        )
    
    # Analyze transcript to determine call purpose and outcome
    full_transcript = " ".join([seg.text for seg in session.transcript_segments]).lower()
    
    # Detect call purpose based on captured data or keywords
    if session.captured_booking or (appointment_details and appointment_details.patient_name):
        call_purpose = "appointment_booking"
    else:
        call_purpose = "general_inquiry"
        appointment_details = None  # Ensure it's None for general inquiry
    
    # Detect call outcome
    call_outcome = "successful"
    
    # Calculate call duration
    call_duration_seconds = 0
    if session.call_start_time and session.call_end_time:
        call_duration_seconds = (session.call_end_time - session.call_start_time).total_seconds()
    
    # Detect abandoned: call duration less than 30 seconds
    if call_duration_seconds < 30:
        call_outcome = "abandoned"
        logger.info(f"[{session.ucid}] ⚠️ Call marked as ABANDONED (duration: {call_duration_seconds}s < 30s)")
    else:
        # If we have captured booking data, it's definitely successful
        if session.captured_booking:
            call_outcome = "successful"
        else:
            # Check conversation content for success/failure indicators
            success_phrases = ["confirmed", "booked", "appointment has been", "appointment is confirmed", "registered", "see you", "thank you for calling"]
            failure_phrases = ["sorry", "unable to", "cannot", "not available", "try again later", "no slots"]
            abrupt_end_phrases = ["hello", "can you hear me", "are you there"]
            
            if any(phrase in full_transcript for phrase in success_phrases):
                call_outcome = "successful"
            elif any(phrase in full_transcript for phrase in failure_phrases):
                call_outcome = "failed"
            else:
                # Check if call ended abruptly
                last_customer_msg = ""
                for seg in reversed(session.transcript_segments):
                    if seg.speaker == "customer":
                        last_customer_msg = seg.text.lower()
                        break
                
                if len(last_customer_msg.split()) <= 2 and any(phrase in last_customer_msg for phrase in abrupt_end_phrases):
                    call_outcome = "abandoned"
    
    # Generate enhanced transcript summary based on call purpose
    transcript_summary = _generate_enhanced_summary(
        caller_name=caller_name,
        call_purpose=call_purpose,
        booking_data=session.captured_booking,
        appointment_details=appointment_details,
        transcript_segments=session.transcript_segments
    )
    
    # =================================================================
    # Save complete transcript to transcripts folder
    # =================================================================
    try:
        call_transcript = CallTranscript(
            call_id=session.ucid,
            caller_phone=session.caller_phone,
            call_start_time=session.call_start_time.isoformat() if session.call_start_time else "",
            call_end_time=session.call_end_time.isoformat() if session.call_end_time else "",
            call_duration_seconds=int(call_duration_seconds),
            segments=[{"speaker": seg.speaker, "text": seg.text} for seg in session.transcript_segments],
            booking_data=session.captured_booking.to_dict() if session.captured_booking else None
        )
        save_call_transcript(call_transcript)
    except Exception as e:
        logger.error(f"[{session.ucid}] ⚠️ Failed to save transcript: {e}")
    
    # Get RxOne client and send
    try:
        client = get_rxone_client()
        
        result = await client.save_interaction(
            caller_phone=session.caller_phone,
            call_id=session.ucid,
            caller_name=caller_name,
            call_purpose=call_purpose,
            call_outcome=call_outcome,
            call_start_time=session.call_start_time,
            call_end_time=session.call_end_time,
            transcript_segments=session.transcript_segments,
            transcript_summary=transcript_summary,
            appointment_details=appointment_details,
            language=session.detected_language,
            raw_data=session.raw_exotel_data
        )
        
        if result.get("success"):
            logger.info(f"[{session.ucid}] ✅ Successfully sent interaction to RxOne API")
            logger.info(f"[{session.ucid}]   Data source: {'TOOL CALL (accurate)' if session.captured_booking else 'REGEX (fallback)'}")
        else:
            logger.error(f"[{session.ucid}] ❌ Failed to send to RxOne API: {result.get('error')}")
            
    except Exception as e:
        logger.error(f"[{session.ucid}] ❌ Exception sending to RxOne API: {e}", exc_info=True)


async def handle_client(client_ws, path: str):
    # Log immediately when function is called
    try:
        remote_addr = f"{client_ws.remote_address[0]}:{client_ws.remote_address[1]}" if hasattr(client_ws, 'remote_address') and client_ws.remote_address else "unknown"
    except:
        remote_addr = "unknown"
    
    logger.info(f"🔌 NEW WebSocket connection attempt from {remote_addr} on path: {path}")
    
    cfg = Config()
    Config.validate(cfg)
    
    # Log WebSocket connection details
    logger.info(f"🔌 WebSocket connection received from {remote_addr} on path: {path}")

    # websockets passes the request path including querystring (e.g. "/ws?agent=spotlight&provider=exotel").
    # Accept connections as long as the base path matches.
    base_path = (path or "").split("?", 1)[0]

    # Only accept configured base path (e.g. /ws)
    if base_path != cfg.WS_PATH:
        logger.warning(
            f"[telephony] ❌ Rejecting connection: path={path!r} base_path={base_path!r} expected={cfg.WS_PATH!r}"
        )
        await client_ws.close(code=1008, reason="Invalid path")
        return
    
    # Parse provider from query string (can be overridden by message detection)
    initial_provider = _parse_provider_from_path(path, cfg.DEFAULT_PROVIDER)
    logger.info(f"✅ WebSocket connection accepted from {remote_addr} on path: {base_path} (initial provider: {initial_provider.value})")

    rates = AudioRates(
        telephony_sr=cfg.TELEPHONY_SR,
        gemini_input_sr=cfg.GEMINI_INPUT_SR,
        gemini_output_sr=cfg.GEMINI_OUTPUT_SR,
    )
    audio_processor = AudioProcessor(rates)

    prompt = _read_prompt_text()

    service_url = (
        "wss://us-central1-aiplatform.googleapis.com/ws/"
        "google.cloud.aiplatform.v1beta1.LlmBidiService/BidiGenerateContent"
    )
    gemini_cfg = GeminiSessionConfig(
        service_url=service_url,
        model_uri=cfg.model_uri,
        voice=cfg.GEMINI_VOICE,
        system_instructions=prompt,
        enable_affective_dialog=True,
        enable_input_transcription=True,
        enable_output_transcription=True,
        vad_silence_ms=300,
        vad_prefix_ms=400,
        activity_handling="START_OF_ACTIVITY_INTERRUPTS",
        tools=GEMINI_TOOLS,  # Enable booking capture tool
    )

    # Create session with temporary ucid until 'start' arrives
    ucid = "UNKNOWN"
    gemini = GeminiLiveSession(gemini_cfg)

    session = TelephonySession(
        ucid=ucid,
        client_ws=client_ws,
        gemini=gemini,
        provider=initial_provider,
        input_buffer=[],
        output_buffer=[],
    )

    try:
        # Wait for first event (could be "connected" for Exotel or "start" for Ozonetel)
        first = await asyncio.wait_for(client_ws.recv(), timeout=10.0)
        first_msg = json.loads(first)
        
        # Auto-detect provider from first message
        detected_provider = _detect_provider_from_message(first_msg, initial_provider)
        if detected_provider != initial_provider:
            logger.info(f"[telephony] 🔄 Provider auto-detected: {detected_provider.value} (was {initial_provider.value})")
            session.provider = detected_provider
        
        # Handle Exotel "connected" event (handshake)
        if first_msg.get("event") == "connected":
            logger.info(f"[telephony] 🤝 Exotel connected event received (protocol: {first_msg.get('protocol', 'unknown')})")
            session.provider = TelephonyProvider.EXOTEL
            
            # Wait for the actual "start" event from Exotel
            second = await asyncio.wait_for(client_ws.recv(), timeout=10.0)
            first_msg = json.loads(second)
        
        # Now we should have a "start" event
        if first_msg.get("event") != "start":
            logger.warning(f"[telephony] ❌ Expected start event, got: {first_msg.get('event')}")
            await client_ws.close(code=1008, reason="Expected start event")
            return

        # Extract session ID based on provider
        if session.provider == TelephonyProvider.EXOTEL:
            start_data = first_msg.get("start", {})
            session.stream_sid = start_data.get("stream_sid", "")
            session.call_sid = start_data.get("call_sid", "")
            session.account_sid = start_data.get("account_sid", "")
            session.ucid = session.call_sid or "UNKNOWN"
            
            # Extract caller phone number from Exotel start event
            session.caller_phone = start_data.get("from", "")
            session.exophone = start_data.get("to", "")
            
            # Store raw Exotel start data
            session.raw_exotel_data = first_msg
            
            # Log caller info
            logger.info(f"[{session.ucid}] 📞 Caller Phone: {session.caller_phone}")
            logger.info(f"[{session.ucid}] 📱 Exophone (To): {session.exophone}")
            
            # Log Exotel media config if present
            media_config = first_msg.get("media", {})
            if media_config:
                logger.info(f"[{session.ucid}] 📊 Exotel media config: sample_rate={media_config.get('sample_rate')}, encoding={media_config.get('encoding')}")
        else:
            # Ozonetel format
            session.ucid = (
                first_msg.get("ucid")
                or first_msg.get("start", {}).get("ucid")
                or first_msg.get("data", {}).get("ucid")
                or "UNKNOWN"
            )

        # Log full start message for debugging (to see all available fields)
        logger.info(f"[{session.ucid}] 📋 Full start event: {json.dumps(first_msg, default=str)[:500]}")
        logger.info(f"[{session.ucid}] 🎬 start event received (provider: {session.provider.value}) on path={path}")
        logger.info(f"[{session.ucid}] 🔗 WebSocket connected: {is_websocket_open(client_ws)}")
        
        # Record call start time
        session.call_start_time = get_ist_datetime()

        # Connect to Gemini
        logger.info(f"[{session.ucid}] 🔄 Connecting to Gemini Live...")
        await session.gemini.connect()
        logger.info(f"[{session.ucid}] ✅ Connected to Gemini Live")

        # Start reader task
        gemini_task = asyncio.create_task(_gemini_reader(session, audio_processor, cfg))
        
        # Send initial trigger to get Gemini to speak first (greeting)
        # This ensures the agent speaks immediately when call connects
        logger.info(f"[{session.ucid}] 🎤 Sending initial trigger to Gemini to start speaking...")
        try:
            await session.gemini.send_json({
                "realtime_input": {
                    "text": "Hello"
                }
            })
            logger.info(f"[{session.ucid}] ✅ Initial trigger sent to Gemini")
        except Exception as e:
            logger.error(f"[{session.ucid}] ❌ Error sending initial trigger: {e}")

        # Process remaining messages
        async for raw in client_ws:
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue

            event = msg.get("event")
            
            # Handle stop/end events
            if event in {"stop", "end", "close"}:
                logger.info(f"[{session.ucid}] 📞 {event} event received")
                break
            
            # Handle DTMF (Exotel)
            if event == "dtmf":
                digit = msg.get("dtmf", {}).get("digit", "")
                logger.info(f"[{session.ucid}] 🔢 DTMF received: {digit}")
                # Could send DTMF to Gemini as text if needed
                continue
            
            # Handle clear event (Exotel)
            if event == "clear":
                logger.info(f"[{session.ucid}] 🧹 Clear event received from client")
                session.output_buffer.clear()
                continue

            # Handle media event
            if event == "media":
                if session.provider == TelephonyProvider.EXOTEL:
                    await _process_exotel_media(session, msg, audio_processor, cfg)
                else:
                    await _process_ozonetel_media(session, msg, audio_processor, cfg)

        gemini_task.cancel()
        try:
            await gemini_task
        except asyncio.CancelledError:
            pass

    except asyncio.TimeoutError:
        await client_ws.close(code=1008, reason="Timeout waiting for start event")
    except ConnectionClosed:
        pass
    except Exception as e:
        logger.error(f"[{session.ucid}] ❌ Telephony handler error: {e}", exc_info=True)
    finally:
        # Record call end time
        session.call_end_time = get_ist_datetime()
        
        # Send interaction data to RxOne API
        try:
            await _send_interaction_to_rxone(session)
        except Exception as e:
            logger.error(f"[{session.ucid}] ❌ Error sending to RxOne API: {e}", exc_info=True)
        
        try:
            await session.gemini.close()
        except Exception:
            pass


async def handle_client_with_error_trapping(websocket):
    """Wrapper to catch and log handshake errors gracefully."""
    # Extract path from websocket connection object
    # In websockets 16.0, path is available via request.path
    path = '/ws'  # default
    try:
        if hasattr(websocket, 'request') and hasattr(websocket.request, 'path'):
            path = websocket.request.path
        elif hasattr(websocket, 'path'):
            path = websocket.path
    except:
        pass
    
    try:
        await handle_client(websocket, path)
    except InvalidUpgrade as e:
        # Log invalid upgrade attempts (e.g., HTTP health checks, probes)
        try:
            remote_addr = f"{websocket.remote_address[0]}:{websocket.remote_address[1]}" if hasattr(websocket, 'remote_address') and websocket.remote_address else "unknown"
        except:
            remote_addr = "unknown"
        logger.debug(f"⚠️ Invalid WebSocket upgrade from {remote_addr} on {path}: {e}")
        # Don't log as error - this is often just health checks or probes
    except Exception as e:
        try:
            remote_addr = f"{websocket.remote_address[0]}:{websocket.remote_address[1]}" if hasattr(websocket, 'remote_address') and websocket.remote_address else "unknown"
        except:
            remote_addr = "unknown"
        logger.error(f"❌ Unexpected error handling client {remote_addr} on {path}: {e}", exc_info=True)


async def main() -> None:
    cfg = Config()
    Config.validate(cfg)
    logger.info(cfg.to_string())

    # websockets.serve passes just the websocket connection
    # Use a wrapper to handle handshake errors gracefully and extract path
    async with websockets.serve(handle_client_with_error_trapping, cfg.HOST, cfg.PORT):
        logger.info(f"✅ Telephony WS listening on ws://{cfg.HOST}:{cfg.PORT}{cfg.WS_PATH}")
        await asyncio.Future()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("\n👋 Telephony service stopped")


