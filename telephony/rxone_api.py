"""
RxOne Webhook API Client for Artemis VoiceAgent.

Handles sending interaction data (appointments, call logs) to RxOne backend.

API Endpoints:
- POST /save/interaction - Save call interaction and booking details
- POST /list/upcoming/booking - List upcoming bookings
- DELETE /delete/booking - Delete a booking
- DELETE /delete/schedule - Delete a schedule
"""

from __future__ import annotations

import os
import re
import asyncio
from datetime import datetime
from typing import Any, Dict, List, Optional
from dataclasses import dataclass, field

import aiohttp
import pytz

from logger import setup_logger

# Initialize logger
logger = setup_logger(debug=os.getenv("DEBUG", "").lower() in {"1", "true", "yes"})


@dataclass
class RxOneConfig:
    """RxOne API configuration."""
    API_BASE_URL: str = os.getenv("RXONE_API_URL", "https://prod-us.rxone.app/api/fast/rova/webhook")
    AUTH_TOKEN: str = os.getenv("RXONE_AUTH_TOKEN", "Basic cnhfdGVzdF9jNmFmYjY1MzdjMTQ6RlIvVjBJNFJpUk9ua05FVW90ald6OTJCaER2NzMzbVVhWldvTW5uMG5EZjR3alMvTzB0c1pvVDVZZ2xNS3J1Tldmd2JvNzFraHJEQ1pCV2NNejlPdlE9PQ==")
    USER_ID: str = os.getenv("RXONE_USER_ID", "f40d0953-b16e-48b4-85e1-6238b7c6d028")  # Artemis Hospital user ID
    AGENT_ID: str = os.getenv("RXONE_AGENT_ID", "695e0af98bcbc0b66a17aa44")  # Artemis Hospital agent ID
    HOS_ID: str = os.getenv("RXONE_HOS_ID", "")  # Hospital ID - set in .env if needed


@dataclass
class TranscriptSegment:
    """A single segment of the conversation transcript."""
    speaker: str  # "customer" or "agent"
    text: str


@dataclass
class DoctorInfo:
    """Doctor information for booking."""
    title: str = "Dr."
    first_name: str = ""
    middle_name: Optional[str] = None
    last_name: str = ""


@dataclass
class AppointmentDetails:
    """Appointment booking details."""
    patient_name: str = ""
    age: Optional[float] = None
    gender: Optional[str] = None  # "male", "female", "other"
    doc_id: str = ""
    hos_id: str = ""
    doctor: Optional[DoctorInfo] = None
    appointment_date: Optional[str] = None  # YYYY-MM-DD
    appointment_time: Optional[str] = None  # HH:MM
    additional_notes: str = ""


@dataclass
class InteractionPayload:
    """Full interaction payload for RxOne API."""
    # Required IDs
    user_id: str
    agent_id: str
    
    # Caller info
    caller_name: str = ""
    phone: str = ""
    email: Optional[str] = None
    
    # Call metadata
    interaction_type: str = "call"  # "call", "chat", "kiosk", "whatsapp"
    call_direction: str = "inbound"  # "inbound", "outbound"
    call_purpose: str = "general_inquiry"  # "appointment_booking", "follow_up", "general_inquiry", etc.
    call_disposition: str = "completed"  # "completed", "missed", "busy", "no_answer"
    call_outcome: str = "successful"  # "successful", "failed", "abandoned"
    
    # Callback
    callback_required: bool = False
    callback_date: Optional[str] = None  # YYYY-MM-DD
    callback_time: Optional[str] = None  # HH:MM
    
    # Timing
    call_start_time: Optional[str] = None  # ISO DateTime
    call_end_time: Optional[str] = None  # ISO DateTime
    call_duration_seconds: int = 0
    
    # Transcript
    transcript: Optional[Dict[str, Any]] = None
    
    # Appointment details (if booking)
    appointment_booking_details: Optional[Dict[str, Any]] = None
    
    # Meta
    meta: Optional[Dict[str, Any]] = None


def normalize_phone_number(phone: str) -> str:
    """
    Normalize phone number to E.164 format (+919876543210).
    
    Handles:
    - 09876543210 -> +919876543210
    - 9876543210 -> +919876543210
    - +919876543210 -> +919876543210
    """
    if not phone:
        return ""
    
    # Remove any non-digit characters except leading +
    cleaned = re.sub(r'[^\d+]', '', phone)
    
    # If already has +91, return as is
    if cleaned.startswith('+91'):
        return cleaned
    
    # Remove leading + if present
    if cleaned.startswith('+'):
        cleaned = cleaned[1:]
    
    # Remove leading 0 if present (Indian format)
    if cleaned.startswith('0'):
        cleaned = cleaned[1:]
    
    # If it's a 10-digit Indian number, add +91
    if len(cleaned) == 10:
        return f"+91{cleaned}"
    
    # If it already has 91 prefix (12 digits), add +
    if len(cleaned) == 12 and cleaned.startswith('91'):
        return f"+{cleaned}"
    
    # Return with + prefix if nothing else matches
    return f"+{cleaned}" if cleaned else ""


def parse_doctor_name(full_name: str) -> DoctorInfo:
    """
    Parse doctor's full name into components.
    
    Examples:
    - "Dr. Arpit Jain" -> DoctorInfo(title="Dr.", first_name="Arpit", last_name="Jain")
    - "Dr. Seema Dhir" -> DoctorInfo(title="Dr.", first_name="Seema", last_name="Dhir")
    - "Dr. Anil Kumar Sharma" -> DoctorInfo(title="Dr.", first_name="Anil", middle_name="Kumar", last_name="Sharma")
    """
    if not full_name:
        return DoctorInfo()
    
    # Remove "Dr." or "Dr" prefix
    name = re.sub(r'^Dr\.?\s*', '', full_name, flags=re.IGNORECASE).strip()
    
    parts = name.split()
    
    if len(parts) == 0:
        return DoctorInfo()
    elif len(parts) == 1:
        return DoctorInfo(first_name=parts[0])
    elif len(parts) == 2:
        return DoctorInfo(first_name=parts[0], last_name=parts[1])
    else:
        # 3+ parts: first, middle(s), last
        return DoctorInfo(
            first_name=parts[0],
            middle_name=" ".join(parts[1:-1]),
            last_name=parts[-1]
        )


def get_ist_datetime() -> datetime:
    """Get current datetime in IST."""
    ist = pytz.timezone('Asia/Kolkata')
    return datetime.now(ist)


def format_iso_datetime(dt: datetime) -> str:
    """
    Format datetime to ISO format for API.
    
    Returns IST time with +05:30 offset: "2026-01-20T15:43:00+05:30"
    """
    if dt is None:
        return None
    
    # Ensure datetime is in IST
    ist = pytz.timezone('Asia/Kolkata')
    
    if dt.tzinfo is not None:
        # Convert to IST if it has timezone
        ist_dt = dt.astimezone(ist)
    else:
        # Assume IST if no timezone
        ist_dt = ist.localize(dt)
    
    # Return IST time with offset (+05:30)
    return ist_dt.strftime("%Y-%m-%dT%H:%M:%S+05:30")


def format_iso_date(dt: datetime) -> str:
    """
    Format datetime to ISO date format for API.
    
    API expects: "YYYY-MM-DD"
    """
    if dt is None:
        return None
    return dt.strftime("%Y-%m-%d")


def format_time_hhmm(dt: datetime = None, time_str: str = None) -> str:
    """
    Format time to HH:MM format for API.
    
    API expects: "HH:MM" (24-hour format)
    
    Args:
        dt: datetime object
        time_str: time string like "10:00 AM", "2:30 PM", "14:30"
    """
    if dt is not None:
        return dt.strftime("%H:%M")
    
    if time_str:
        # Try to parse various time formats
        time_str = time_str.strip().upper()
        
        # Handle "10:00 AM", "2:30 PM" format
        import re
        match = re.match(r'(\d{1,2}):?(\d{2})?\s*(AM|PM)?', time_str, re.IGNORECASE)
        if match:
            hour = int(match.group(1))
            minute = int(match.group(2)) if match.group(2) else 0
            period = match.group(3)
            
            if period:
                if period.upper() == 'PM' and hour != 12:
                    hour += 12
                elif period.upper() == 'AM' and hour == 12:
                    hour = 0
            
            return f"{hour:02d}:{minute:02d}"
        
        # Already in HH:MM format
        if re.match(r'^\d{2}:\d{2}$', time_str):
            return time_str
    
    return None


class RxOneClient:
    """Async client for RxOne webhook API."""
    
    def __init__(self, config: Optional[RxOneConfig] = None):
        self.config = config or RxOneConfig()
        self._session: Optional[aiohttp.ClientSession] = None
    
    async def _get_session(self) -> aiohttp.ClientSession:
        """Get or create aiohttp session."""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={
                    "Content-Type": "application/json",
                    "Authorization": self.config.AUTH_TOKEN
                }
            )
        return self._session
    
    async def close(self):
        """Close the aiohttp session."""
        if self._session and not self._session.closed:
            await self._session.close()
    
    def _get_payload_dir(self) -> str:
        """Get the directory for saving payloads."""
        # Save in telephony/logs/payloads/
        base_dir = os.path.dirname(os.path.abspath(__file__))
        payload_dir = os.path.join(base_dir, "logs", "payloads")
        os.makedirs(payload_dir, exist_ok=True)
        return payload_dir
    
    def _get_payload_filename(self, phone: str) -> str:
        """Generate filename for payload based on phone and timestamp."""
        # Clean phone number for filename
        clean_phone = re.sub(r'[^\d]', '', phone)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        return f"interaction_{clean_phone}_{timestamp}.json"
    
    async def _save_payload_to_file(self, payload: Dict[str, Any], phone: str) -> str:
        """
        Save payload to a JSON file for record-keeping.
        
        Returns the filepath where payload was saved.
        """
        try:
            payload_dir = self._get_payload_dir()
            filename = self._get_payload_filename(phone)
            filepath = os.path.join(payload_dir, filename)
            
            # Add metadata
            save_data = {
                "saved_at": datetime.now().isoformat(),
                "filepath": filepath,
                "api_response": None,  # Will be updated after API call
                "payload": payload
            }
            
            import json
            with open(filepath, 'w', encoding='utf-8') as f:
                json.dump(save_data, f, indent=2, ensure_ascii=False, default=str)
            
            logger.info(f"💾 Payload saved to: {filepath}")
            
            # Store filepath for later update
            self._last_payload_filepath = filepath
            return filepath
            
        except Exception as e:
            logger.error(f"❌ Error saving payload to file: {e}")
            return ""
    
    async def _update_payload_file_with_response(self, phone: str, payload: Dict[str, Any], api_response: Dict[str, Any]) -> None:
        """Update the saved payload file with API response."""
        try:
            filepath = getattr(self, '_last_payload_filepath', None)
            if not filepath or not os.path.exists(filepath):
                return
            
            import json
            with open(filepath, 'r', encoding='utf-8') as f:
                save_data = json.load(f)
            
            save_data["api_response"] = api_response
            save_data["response_at"] = datetime.now().isoformat()
            
            with open(filepath, 'w', encoding='utf-8') as f:
                json.dump(save_data, f, indent=2, ensure_ascii=False, default=str)
            
            logger.info(f"💾 Payload file updated with API response: {filepath}")
            
        except Exception as e:
            logger.error(f"❌ Error updating payload file: {e}")
    
    async def save_interaction(
        self,
        caller_phone: str,
        call_id: str = "",
        caller_name: str = "",
        call_purpose: str = "general_inquiry",
        call_outcome: str = "successful",
        call_start_time: Optional[datetime] = None,
        call_end_time: Optional[datetime] = None,
        transcript_segments: Optional[List[TranscriptSegment]] = None,
        transcript_summary: str = "",
        appointment_details: Optional[AppointmentDetails] = None,
        language: str = "en-IN",
        raw_data: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """
        Save an interaction (call) to RxOne.
        
        Args:
            caller_phone: Caller's phone number
            call_id: Call ID from telephony provider (Exotel call_sid)
            caller_name: Caller's name (if collected)
            call_purpose: Purpose of call (appointment_booking, general_inquiry, etc.)
            call_outcome: Outcome (successful, failed, abandoned)
            call_start_time: When the call started
            call_end_time: When the call ended
            transcript_segments: List of conversation segments
            transcript_summary: Brief summary of the call
            appointment_details: Booking details if appointment was made
            language: Language of conversation (en-IN, hi-IN)
            raw_data: Raw JSON metadata from telephony provider (e.g., Exotel start event)
        
        Returns:
            API response as dict
        """
        
        # Normalize phone number
        phone = normalize_phone_number(caller_phone)
        
        # Calculate duration
        duration_seconds = 0
        if call_start_time and call_end_time:
            duration_seconds = int((call_end_time - call_start_time).total_seconds())
        
        # Build transcript object
        transcript = None
        if transcript_segments or transcript_summary:
            transcript = {
                "summary": transcript_summary,
                "segments": [
                    {"speaker": seg.speaker, "text": seg.text}
                    for seg in (transcript_segments or [])
                ]
            }
        
        # Build appointment details if provided
        appointment_data = None
        if appointment_details and appointment_details.patient_name:
            doctor_data = None
            if appointment_details.doctor:
                doctor_data = {
                    "title": appointment_details.doctor.title,
                    "first_name": appointment_details.doctor.first_name,
                    "middle_name": appointment_details.doctor.middle_name,
                    "last_name": appointment_details.doctor.last_name
                }
            
            # Ensure appointment_time is in HH:MM format
            appt_time = appointment_details.appointment_time
            if appt_time:
                appt_time = format_time_hhmm(time_str=appt_time)
            
            # Ensure gender is lowercase
            gender = appointment_details.gender
            if gender:
                gender = gender.lower()
                if gender not in ["male", "female", "other"]:
                    gender = "other"  # Default if invalid
            
            appointment_data = {
                "patient_name": appointment_details.patient_name,
                "age": float(appointment_details.age) if appointment_details.age else None,
                "gender": gender,
                "doc_id": appointment_details.doc_id or "",
                "hos_id": appointment_details.hos_id or self.config.HOS_ID or "",
                "doctor": doctor_data,
                "appointment_date": appointment_details.appointment_date,  # Already YYYY-MM-DD format
                "appointment_time": appt_time,  # Now guaranteed HH:MM format
                "additional_notes": appointment_details.additional_notes
            }
        
        # Validate enum values
        VALID_INTERACTION_TYPES = ["call", "chat", "kiosk", "whatsapp"]
        VALID_CALL_DIRECTIONS = ["inbound", "outbound"]
        VALID_CALL_PURPOSES = ["appointment_booking", "follow_up", "general_inquiry", "medicine_order", "lab_test_booking", "home_care_service", "treatment_advice", "medical_loan"]
        VALID_CALL_DISPOSITIONS = ["completed", "missed", "busy", "no_answer"]
        VALID_CALL_OUTCOMES = ["successful", "failed", "abandoned"]
        
        # Ensure call_purpose is valid
        if call_purpose not in VALID_CALL_PURPOSES:
            call_purpose = "general_inquiry"
        
        # Ensure call_outcome is valid
        if call_outcome not in VALID_CALL_OUTCOMES:
            call_outcome = "successful"
        
        # Build full payload
        payload = {
            "user_id": self.config.USER_ID,  # Fixed: 77071afc-6bcc-4b15-8b93-31c4933dc93b
            "agent_id": self.config.AGENT_ID,  # Fixed: 6957df5e1475506fbd890364
            "call_sid": call_id,
            "caller_name": caller_name or "",
            "phone": phone,
            "email": None,
            "interaction_type": "call",  # Always "call" for telephony
            "call_direction": "inbound",  # Always "inbound" for now
            "call_purpose": call_purpose,
            "call_disposition": "completed",  # Call completed since we're sending at end
            "call_outcome": call_outcome,
            "callback_required": False,
            "callback_date": None,
            "callback_time": None,
            "call_start_time": format_iso_datetime(call_start_time),
            "call_end_time": format_iso_datetime(call_end_time),
            "call_duration_seconds": duration_seconds,
            "transcript": transcript,
            "appointment_booking_details": appointment_data,
            "meta": {
                "channel": "voice_ai",
                "source": "artemis_telephony",
                "language": language,
                "raw_data": raw_data
            }
        }
        
        # Log payload for debugging (truncate transcript for readability)
        # Use deep copy to avoid modifying the original payload
        import copy
        log_payload = copy.deepcopy(payload)
        if log_payload.get("transcript") and log_payload["transcript"].get("segments"):
            segment_count = len(log_payload["transcript"]["segments"])
            log_payload["transcript"]["segments"] = f"[{segment_count} segments]"
        logger.info(f"📤 RxOne API - Sending interaction payload: {log_payload}")
        
        # Save payload to file for record-keeping
        await self._save_payload_to_file(payload, phone)
        
        # Send to API
        try:
            session = await self._get_session()
            url = f"{self.config.API_BASE_URL}/save/interaction"
            
            async with session.post(url, json=payload) as response:
                response_text = await response.text()
                
                if response.status == 200 or response.status == 201:
                    logger.info(f"✅ RxOne API - Interaction saved successfully")
                    # Update saved file with API response
                    await self._update_payload_file_with_response(phone, payload, {"status": response.status, "response": response_text, "success": True})
                    try:
                        return {"success": True, "data": await response.json()}
                    except:
                        return {"success": True, "data": response_text}
                else:
                    logger.error(f"❌ RxOne API - Error {response.status}: {response_text}")
                    # Update saved file with error
                    await self._update_payload_file_with_response(phone, payload, {"status": response.status, "error": response_text, "success": False})
                    return {"success": False, "error": response_text, "status": response.status}
                    
        except Exception as e:
            logger.error(f"❌ RxOne API - Exception: {e}", exc_info=True)
            return {"success": False, "error": str(e)}
    
    async def list_upcoming_bookings(self, days_ahead: int = 10) -> Dict[str, Any]:
        """
        List upcoming bookings.
        
        Args:
            days_ahead: Number of days to look ahead
        
        Returns:
            API response with bookings list
        """
        payload = {
            "user_id": self.config.USER_ID,
            "agent_id": self.config.AGENT_ID,
            "days_ahead": days_ahead
        }
        
        try:
            session = await self._get_session()
            url = f"{self.config.API_BASE_URL}/list/upcoming/booking"
            
            async with session.post(url, json=payload) as response:
                if response.status == 200:
                    return {"success": True, "data": await response.json()}
                else:
                    error_text = await response.text()
                    logger.error(f"❌ RxOne API - Error listing bookings: {error_text}")
                    return {"success": False, "error": error_text}
                    
        except Exception as e:
            logger.error(f"❌ RxOne API - Exception: {e}", exc_info=True)
            return {"success": False, "error": str(e)}
    
    async def delete_booking(self, booking_id: str) -> Dict[str, Any]:
        """
        Delete a booking.
        
        Args:
            booking_id: The booking ID to delete
        
        Returns:
            API response
        """
        payload = {
            "user_id": self.config.USER_ID,
            "agent_id": self.config.AGENT_ID,
            "booking_id": booking_id
        }
        
        try:
            session = await self._get_session()
            url = f"{self.config.API_BASE_URL}/delete/booking"
            
            async with session.delete(url, json=payload) as response:
                if response.status == 200:
                    return {"success": True, "data": await response.json()}
                else:
                    error_text = await response.text()
                    logger.error(f"❌ RxOne API - Error deleting booking: {error_text}")
                    return {"success": False, "error": error_text}
                    
        except Exception as e:
            logger.error(f"❌ RxOne API - Exception: {e}", exc_info=True)
            return {"success": False, "error": str(e)}
    
    async def delete_schedule(self, schedule_id: str) -> Dict[str, Any]:
        """
        Delete a schedule.
        
        Args:
            schedule_id: The schedule ID to delete
        
        Returns:
            API response
        """
        payload = {
            "user_id": self.config.USER_ID,
            "agent_id": self.config.AGENT_ID,
            "schedule_id": schedule_id
        }
        
        try:
            session = await self._get_session()
            url = f"{self.config.API_BASE_URL}/delete/schedule"
            
            async with session.delete(url, json=payload) as response:
                if response.status == 200:
                    return {"success": True, "data": await response.json()}
                else:
                    error_text = await response.text()
                    logger.error(f"❌ RxOne API - Error deleting schedule: {error_text}")
                    return {"success": False, "error": error_text}
                    
        except Exception as e:
            logger.error(f"❌ RxOne API - Exception: {e}", exc_info=True)
            return {"success": False, "error": str(e)}


# Singleton instance for easy import
_client: Optional[RxOneClient] = None


def get_rxone_client() -> RxOneClient:
    """Get singleton RxOne client instance."""
    global _client
    if _client is None:
        _client = RxOneClient()
    return _client
