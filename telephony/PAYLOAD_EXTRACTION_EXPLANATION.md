# Payload Data Extraction - Complete Explanation

## 📦 Payload Structure (What We Send to RxOne)

The payload we send to RxOne API (`/api/fast/rova/webhook/save/interaction`) contains:

```json
{
  "user_id": "f40d0953-b16e-48b4-85e1-6238b7c6d028",
  "agent_id": "695e0af98bcbc0b66a17aa44",
  "caller_name": "Rohan",                    // ← Extracted from transcript
  "phone": "+919971113297",
  "interaction_type": "call",
  "call_direction": "inbound",
  "call_purpose": "appointment_booking",     // ← Detected from conversation
  "call_disposition": "completed",
  "call_outcome": "successful",
  "call_start_time": "2026-01-22T18:32:50+05:30",
  "call_end_time": "2026-01-22T18:35:58+05:30",
  "call_duration_seconds": 188,
  "transcript": {
    "summary": "Rohan called to book...",     // ← Enhanced summary
    "segments": [...]                        // ← Full conversation
  },
  "appointment_booking_details": {           // ← Main booking data
    "patient_name": "Rohan",
    "age": 33,
    "gender": "male",
    "doctor": {
      "title": "Dr.",
      "first_name": "...",
      "last_name": "..."
    },
    "appointment_date": "2026-01-23",
    "appointment_time": "09:00"
  }
}
```

---

## 🔍 Data Extraction Methods (How We Get the Data)

We use **TWO methods** in priority order:

### **Method 1: AI Tool-Based Extraction (PRIMARY - Most Accurate)** ✅

**How it works:**
1. Gemini AI listens to the conversation in real-time
2. When customer provides all booking details, Gemini calls the `capture_booking_details` tool
3. Tool returns structured data: `BookingData` object
4. We use this data directly for the payload

**Code Location:** `telephony/booking_capture.py`

**Tool Definition:**
```python
CAPTURE_BOOKING_TOOL = {
    "name": "capture_booking_details",
    "description": "Capture appointment booking details...",
    "parameters": {
        "caller_name": "string",
        "patient_name": "string",
        "patient_age": "integer",
        "patient_gender": "male|female",
        "doctor_name": "string",
        "appointment_date": "YYYY-MM-DD",
        "appointment_time": "HH:MM"
    }
}
```

**Advantages:**
- ✅ Most accurate (AI understands context)
- ✅ Handles mixed Hindi/English
- ✅ Understands speech-to-text errors
- ✅ Distinguishes caller vs patient name

**When it's used:**
- Gemini successfully calls the tool during conversation
- `session.captured_booking` is populated

---

### **Method 2: Regex Extraction (FALLBACK - Less Accurate)** ⚠️

**How it works:**
1. After call ends, we parse the transcript text
2. Use regex patterns to find:
   - Patient name: `"patient name is X"`, `"for X"`, etc.
   - Age: `"age is 33"`, `"33 years"`, etc.
   - Gender: `"male"`, `"female"`, `"m"`, `"f"`
   - Doctor: `"Dr. X"`, `"doctor X"`
   - Date: `"tomorrow"`, `"22nd January"`, `"2026-01-23"`
   - Time: `"9 AM"`, `"11:30"`, etc.

**Code Location:** `telephony/main.py` → `_extract_appointment_details_from_transcript()`

**Example Patterns:**
```python
# Patient name patterns
r"patient\s+name\s+is\s+([A-Za-z]+)"
r"for\s+([A-Za-z]+(?:\s+[A-Za-z]+)*)"

# Age patterns
r"age\s+is\s+(\d+)"
r"(\d+)\s+years?\s+old"

# Date patterns
r"tomorrow" → Calculate next day
r"(\d{1,2})(?:st|nd|rd|th)?\s+(january|february|...)"
```

**Disadvantages:**
- ❌ Less accurate (can't understand context)
- ❌ Fails with garbled speech-to-text
- ❌ Can't distinguish caller vs patient easily
- ❌ Misses data in mixed language conversations

**When it's used:**
- Gemini didn't call the tool (tool call failed/skipped)
- `session.captured_booking` is `None`
- Falls back to regex parsing

---

## 📊 Data Flow Diagram

```
┌─────────────────────────────────────────────────────────┐
│                    CALL IN PROGRESS                      │
│  Gemini AI listens to conversation in real-time         │
└────────────────────┬────────────────────────────────────┘
                     │
                     ▼
         ┌───────────────────────┐
         │  Customer provides    │
         │  booking details      │
         └───────────┬───────────┘
                     │
                     ▼
    ┌────────────────────────────────────┐
    │  Gemini calls capture_booking_    │
    │  details tool?                     │
    └────┬───────────────────────┬───────┘
         │                       │
    YES  │                       │  NO
         ▼                       ▼
┌─────────────────┐      ┌──────────────────┐
│ Tool Call       │      │ No Tool Call     │
│ SUCCESS         │      │ (Fallback)       │
└────────┬────────┘      └────────┬─────────┘
         │                        │
         ▼                        ▼
┌─────────────────┐      ┌──────────────────┐
│ BookingData     │      │ Parse transcript │
│ (Structured)    │      │ with regex       │
└────────┬────────┘      └────────┬─────────┘
         │                        │
         └──────────┬─────────────┘
                    ▼
         ┌──────────────────────┐
         │  AppointmentDetails   │
         │  (Formatted for API)  │
         └──────────┬────────────┘
                    ▼
         ┌──────────────────────┐
         │  Generate Summary    │
         │  (Enhanced format)    │
         └──────────┬────────────┘
                    ▼
         ┌──────────────────────┐
         │  Build RxOne Payload │
         └──────────┬────────────┘
                    ▼
         ┌──────────────────────┐
         │  Send to RxOne API   │
         └──────────────────────┘
```

---

## 🛠️ What We've Done (Recent Fixes)

### 1. **Enhanced Summary Generation** ✅
- **Before:** Generic summary like "User called for general inquiry"
- **After:** Detailed summary like "Rohan called to book an appointment for himself in Infertility/Fertility department on 23rd January at 9:00 AM"
- **Location:** `_generate_enhanced_summary()` in `main.py`

### 2. **Time Validation** ✅
- **Before:** Could book past times (e.g., 11 AM when current time is 2 PM)
- **After:** Rejects past times, only accepts slots 30+ minutes from now
- **Location:** `Artemis_prompt.txt` + timezone info in `main.py`

### 3. **Caller vs Patient Name Distinction** ✅
- **Before:** Often confused caller and patient names
- **After:** Clear instructions in prompt to distinguish:
  - Caller = First name given at start of call
  - Patient = Name given when asked "patient's name"
- **Location:** `Artemis_prompt.txt` + `booking_capture.py`

### 4. **Local Data Storage** ✅
- **Before:** Only sent to RxOne (lost if API failed)
- **After:** Saves both:
  - `booking_*.json` - Structured booking data
  - `transcript_*.json` - Full call transcript
- **Location:** `telephony/transcripts/` folder

### 5. **Manual Payload Correction** ✅
- **Before:** No way to fix incorrect data
- **After:** Can manually send corrected payloads using curl commands
- **Example:** Fixed Rohan's booking (was "Will Do", corrected to "Rohan")

---

## 📝 Current Issues & Solutions

### Issue 1: Tool Not Always Called
**Problem:** Sometimes Gemini skips calling the tool
**Solution:** 
- Strengthened prompt instructions
- Added warnings in logs
- Fallback to regex extraction

### Issue 2: Fragmented Transcripts
**Problem:** Speech-to-text sometimes captures partial sentences
**Solution:**
- Tool-based extraction is more robust (understands context)
- Regex fallback tries multiple patterns

### Issue 3: Past Time Bookings
**Problem:** Could book appointments in the past
**Solution:**
- Added time validation in prompt
- Shows current IST time to Gemini
- Calculates earliest available slot (current + 30 min)

---

## 🔄 Data Extraction Priority

```
1. Tool Call Data (session.captured_booking)
   ↓ (if available)
   Use directly → Most accurate

2. Regex Extraction (if tool call failed)
   ↓ (fallback)
   Parse transcript → Less accurate but better than nothing

3. Default Values (if both fail)
   ↓
   caller_name = "User"
   appointment_details = null
```

---

## 📍 Key Files

- **`telephony/main.py`**: Main logic, payload building, regex extraction
- **`telephony/booking_capture.py`**: Tool definition, BookingData class
- **`telephony/Artemis_prompt.txt`**: Instructions for Gemini AI
- **`telephony/transcripts/`**: Local storage of booking data and transcripts
- **`telephony/logs/payloads/`**: Saved payloads (for debugging/retry)

---

## 🎯 Summary

**We extract data using:**
1. **AI Tool Call** (primary) - Gemini calls `capture_booking_details` tool
2. **Regex Parsing** (fallback) - Pattern matching on transcript text

**We send to RxOne:**
- Complete payload with caller info, transcript, booking details
- Enhanced summary (e.g., "Rohan called to book...")
- Validated data (no past times, correct caller/patient names)

**We store locally:**
- Booking data JSON files
- Full transcript JSON files
- Payload files (for debugging/retry)
