"""
Booking Data Capture Module - Tool-based approach for extracting booking details.

This module uses Gemini's function calling capability to extract structured
booking data directly from the conversation, instead of regex parsing.

The AI model calls the `capture_booking_details` tool with structured parameters
when it has collected all the booking information from the customer.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Any, Dict, List, Optional

import pytz

from logger import setup_logger

# Initialize logger
logger = setup_logger(debug=os.getenv("DEBUG", "").lower() in {"1", "true", "yes"})

# Transcripts folder path
TRANSCRIPTS_DIR = os.path.join(os.path.dirname(__file__), "transcripts")


@dataclass
class BookingData:
    """Structured booking data captured by Gemini tool call."""
    # Call identification
    call_id: str = ""
    caller_phone: str = ""
    
    # Caller info (person making the call)
    caller_name: str = ""
    
    # Patient info (person for whom appointment is being booked)
    patient_name: str = ""
    patient_age: Optional[int] = None
    patient_gender: Optional[str] = None  # "male", "female"
    
    # Appointment details
    doctor_name: str = ""
    department: str = ""
    appointment_date: str = ""  # YYYY-MM-DD format
    appointment_time: str = ""  # HH:MM format (24-hour)
    
    # Additional info
    reason_for_visit: str = ""
    special_requests: str = ""
    
    # Metadata
    captured_at: str = ""
    booking_confirmed: bool = False
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary."""
        return asdict(self)
    
    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "BookingData":
        """Create from dictionary."""
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


# =============================================================================
# GEMINI TOOL DEFINITION
# =============================================================================

CAPTURE_BOOKING_TOOL = {
    "name": "capture_booking_details",
    "description": """
    Use this tool to capture and save appointment booking details when you have collected 
    ALL the required information from the customer. Call this tool BEFORE giving the 
    confirmation message.
    
    REQUIRED information before calling:
    - Patient name
    - Patient age
    - Patient gender (male/female)
    - Doctor name OR department
    - Appointment date
    - Appointment time
    
    OPTIONAL information:
    - Caller name (if different from patient)
    - Reason for visit
    - Special requests
    """,
    "parameters": {
        "type": "object",
        "properties": {
            "caller_name": {
                "type": "string",
                "description": "Name of the person making the call (if different from patient, otherwise same as patient_name)"
            },
            "patient_name": {
                "type": "string",
                "description": "Full name of the patient for whom the appointment is being booked"
            },
            "patient_age": {
                "type": "integer",
                "description": "Age of the patient in years"
            },
            "patient_gender": {
                "type": "string",
                "enum": ["male", "female"],
                "description": "Gender of the patient"
            },
            "doctor_name": {
                "type": "string",
                "description": "Name of the doctor (e.g., 'Dr. Sharma', 'Dr. Anil Kumar')"
            },
            "department": {
                "type": "string",
                "description": "Department name (e.g., 'Cardiology', 'Orthopedics', 'Internal Medicine')"
            },
            "appointment_date": {
                "type": "string",
                "description": "Appointment date in YYYY-MM-DD format (e.g., '2026-01-21')"
            },
            "appointment_time": {
                "type": "string",
                "description": "Appointment time in HH:MM 24-hour format (e.g., '11:00', '14:30')"
            },
            "reason_for_visit": {
                "type": "string",
                "description": "Reason for the appointment/consultation"
            },
            "special_requests": {
                "type": "string",
                "description": "Any special requests or notes from the patient"
            }
        },
        "required": ["patient_name", "patient_age", "patient_gender", "appointment_date", "appointment_time"]
    }
}


# Tool definition in Gemini format
GEMINI_TOOLS = [
    {
        "function_declarations": [
            {
                "name": CAPTURE_BOOKING_TOOL["name"],
                "description": CAPTURE_BOOKING_TOOL["description"],
                "parameters": CAPTURE_BOOKING_TOOL["parameters"]
            }
        ]
    }
]


# =============================================================================
# TOOL HANDLER
# =============================================================================

def handle_capture_booking_tool(
    call_id: str,
    caller_phone: str,
    tool_args: Dict[str, Any]
) -> BookingData:
    """
    Handle the capture_booking_details tool call from Gemini.
    
    Args:
        call_id: Unique call identifier (ucid)
        caller_phone: Caller's phone number
        tool_args: Arguments passed to the tool by Gemini
        
    Returns:
        BookingData object with captured information
    """
    ist = pytz.timezone('Asia/Kolkata')
    now = datetime.now(ist)
    
    # Create BookingData from tool arguments
    booking = BookingData(
        call_id=call_id,
        caller_phone=caller_phone,
        caller_name=tool_args.get("caller_name", ""),
        patient_name=tool_args.get("patient_name", ""),
        patient_age=tool_args.get("patient_age"),
        patient_gender=tool_args.get("patient_gender"),
        doctor_name=tool_args.get("doctor_name", ""),
        department=tool_args.get("department", ""),
        appointment_date=tool_args.get("appointment_date", ""),
        appointment_time=tool_args.get("appointment_time", ""),
        reason_for_visit=tool_args.get("reason_for_visit", ""),
        special_requests=tool_args.get("special_requests", ""),
        captured_at=now.isoformat(),
        booking_confirmed=True
    )
    
    # If caller_name not provided, use patient_name
    if not booking.caller_name:
        booking.caller_name = booking.patient_name
    
    logger.info(f"[{call_id}] 🎯 TOOL CALL: capture_booking_details")
    logger.info(f"[{call_id}]   Caller: {booking.caller_name}")
    logger.info(f"[{call_id}]   Patient: {booking.patient_name}, Age: {booking.patient_age}, Gender: {booking.patient_gender}")
    logger.info(f"[{call_id}]   Doctor: {booking.doctor_name}, Dept: {booking.department}")
    logger.info(f"[{call_id}]   Date: {booking.appointment_date}, Time: {booking.appointment_time}")
    
    # Save to transcripts folder
    save_booking_data(booking)
    
    return booking


def save_booking_data(booking: BookingData) -> str:
    """
    Save booking data to transcripts folder.
    
    Args:
        booking: BookingData object to save
        
    Returns:
        Path to saved file
    """
    # Ensure transcripts directory exists
    os.makedirs(TRANSCRIPTS_DIR, exist_ok=True)
    
    # Generate filename: booking_{call_id}_{timestamp}.json
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"booking_{booking.call_id}_{timestamp}.json"
    filepath = os.path.join(TRANSCRIPTS_DIR, filename)
    
    # Save as JSON
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(booking.to_dict(), f, indent=2, ensure_ascii=False)
    
    logger.info(f"[{booking.call_id}] 💾 Saved booking data to: {filepath}")
    
    return filepath


def load_booking_data(call_id: str) -> Optional[BookingData]:
    """
    Load the most recent booking data for a call.
    
    Args:
        call_id: Call identifier to search for
        
    Returns:
        BookingData if found, None otherwise
    """
    if not os.path.exists(TRANSCRIPTS_DIR):
        return None
    
    # Find all files matching this call_id
    matching_files = []
    for filename in os.listdir(TRANSCRIPTS_DIR):
        if filename.startswith(f"booking_{call_id}_") and filename.endswith(".json"):
            matching_files.append(filename)
    
    if not matching_files:
        return None
    
    # Get the most recent file (sorted by timestamp in filename)
    matching_files.sort(reverse=True)
    latest_file = matching_files[0]
    filepath = os.path.join(TRANSCRIPTS_DIR, latest_file)
    
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
        return BookingData.from_dict(data)
    except Exception as e:
        logger.error(f"Error loading booking data from {filepath}: {e}")
        return None


def get_all_bookings_for_call(call_id: str) -> List[BookingData]:
    """
    Get all booking data files for a call (in case of multiple tool calls).
    
    Args:
        call_id: Call identifier
        
    Returns:
        List of BookingData objects
    """
    if not os.path.exists(TRANSCRIPTS_DIR):
        return []
    
    bookings = []
    for filename in os.listdir(TRANSCRIPTS_DIR):
        if filename.startswith(f"booking_{call_id}_") and filename.endswith(".json"):
            filepath = os.path.join(TRANSCRIPTS_DIR, filename)
            try:
                with open(filepath, "r", encoding="utf-8") as f:
                    data = json.load(f)
                bookings.append(BookingData.from_dict(data))
            except Exception as e:
                logger.error(f"Error loading {filepath}: {e}")
    
    return bookings


# =============================================================================
# TRANSCRIPT STORAGE (Raw conversation)
# =============================================================================

@dataclass
class CallTranscript:
    """Complete call transcript with metadata."""
    call_id: str
    caller_phone: str
    call_start_time: str = ""
    call_end_time: str = ""
    call_duration_seconds: int = 0
    segments: List[Dict[str, str]] = field(default_factory=list)  # [{"speaker": "customer/agent", "text": "..."}]
    booking_data: Optional[Dict[str, Any]] = None  # Captured booking data if any
    
    def add_segment(self, speaker: str, text: str):
        """Add a transcript segment."""
        self.segments.append({"speaker": speaker, "text": text})
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary."""
        return {
            "call_id": self.call_id,
            "caller_phone": self.caller_phone,
            "call_start_time": self.call_start_time,
            "call_end_time": self.call_end_time,
            "call_duration_seconds": self.call_duration_seconds,
            "segments": self.segments,
            "booking_data": self.booking_data
        }


def save_call_transcript(transcript: CallTranscript) -> str:
    """
    Save complete call transcript to transcripts folder.
    
    Args:
        transcript: CallTranscript object
        
    Returns:
        Path to saved file
    """
    os.makedirs(TRANSCRIPTS_DIR, exist_ok=True)
    
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"transcript_{transcript.call_id}_{timestamp}.json"
    filepath = os.path.join(TRANSCRIPTS_DIR, filename)
    
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(transcript.to_dict(), f, indent=2, ensure_ascii=False)
    
    logger.info(f"[{transcript.call_id}] 💾 Saved transcript to: {filepath}")
    
    return filepath


def load_call_transcript(call_id: str) -> Optional[CallTranscript]:
    """
    Load the most recent transcript for a call.
    
    Args:
        call_id: Call identifier
        
    Returns:
        CallTranscript if found, None otherwise
    """
    if not os.path.exists(TRANSCRIPTS_DIR):
        return None
    
    matching_files = []
    for filename in os.listdir(TRANSCRIPTS_DIR):
        if filename.startswith(f"transcript_{call_id}_") and filename.endswith(".json"):
            matching_files.append(filename)
    
    if not matching_files:
        return None
    
    matching_files.sort(reverse=True)
    latest_file = matching_files[0]
    filepath = os.path.join(TRANSCRIPTS_DIR, latest_file)
    
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
        
        transcript = CallTranscript(
            call_id=data.get("call_id", ""),
            caller_phone=data.get("caller_phone", ""),
            call_start_time=data.get("call_start_time", ""),
            call_end_time=data.get("call_end_time", ""),
            call_duration_seconds=data.get("call_duration_seconds", 0),
            segments=data.get("segments", []),
            booking_data=data.get("booking_data")
        )
        return transcript
    except Exception as e:
        logger.error(f"Error loading transcript from {filepath}: {e}")
        return None
