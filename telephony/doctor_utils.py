"""
Doctor data utilities for Artemis Hospital telephony service.
Provides functions to load and search doctor availability data.
Updated to support department-based JSON structure.
"""

import json
import os
from typing import Dict, List, Optional, Any, Tuple


def load_doctor_data() -> Dict[str, List[Dict[str, Any]]]:
    """
    Load doctor availability data from JSON file.
    
    Returns:
        Dictionary with department names as keys and lists of doctors as values
        Example: {"Internal Medicine": [...], "Cardiology": [...]}
    """
    data_file = os.path.join(os.path.dirname(__file__), "doctors_data.json")
    try:
        with open(data_file, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        print(f"Warning: Doctor data file not found at {data_file}")
        return {}
    except json.JSONDecodeError as e:
        print(f"Warning: Invalid JSON in doctor data file: {e}")
        return {}
    except Exception as e:
        print(f"Warning: Could not load doctor data: {e}")
        return {}


def search_doctor_by_name(doctors_data: Dict[str, List[Dict[str, Any]]], name: str) -> Optional[Tuple[str, Dict[str, Any]]]:
    """
    Search for a doctor by name across all departments (case-insensitive, partial match).
    
    Args:
        doctors_data: Dictionary with department names as keys
        name: Doctor name to search for
        
    Returns:
        Tuple of (department_name, doctor_dict) if found, None otherwise
    """
    name_lower = name.lower().strip()
    
    # Search across all departments
    for department, doctors in doctors_data.items():
        for doctor in doctors:
            doctor_name = doctor.get("consultant_name", "").lower()
            
            # First try exact match
            if doctor_name == name_lower:
                return (department, doctor)
    
    # Then try partial match
    for department, doctors in doctors_data.items():
        for doctor in doctors:
            doctor_name = doctor.get("consultant_name", "").lower()
            if name_lower in doctor_name:
                return (department, doctor)
    
    return None


def search_doctors_by_department(doctors_data: Dict[str, List[Dict[str, Any]]], department: str) -> List[Dict[str, Any]]:
    """
    Get all doctors in a specific department (case-insensitive, partial match).
    
    Args:
        doctors_data: Dictionary with department names as keys
        department: Department name to search for
        
    Returns:
        List of doctor dictionaries in that department
    """
    department_lower = department.lower().strip()
    
    # First try exact match
    for dept_name, doctors in doctors_data.items():
        if dept_name.lower() == department_lower:
            return doctors
    
    # Then try partial match
    for dept_name, doctors in doctors_data.items():
        if department_lower in dept_name.lower():
            return doctors
    
    return []


def get_all_departments(doctors_data: Dict[str, List[Dict[str, Any]]]) -> List[str]:
    """
    Get list of all department names.
    
    Args:
        doctors_data: Dictionary with department names as keys
        
    Returns:
        List of department names
    """
    return sorted(list(doctors_data.keys()))


def format_doctor_info(doctor: Dict[str, Any], include_department: str = "") -> str:
    """
    Format doctor information into a readable string.
    
    Args:
        doctor: Doctor dictionary
        include_department: Optional department name to include
        
    Returns:
        Formatted string with doctor details
    """
    info_parts = []
    
    # Name and designation
    name = doctor.get("consultant_name", "Unknown")
    designation = doctor.get("designation", "")
    if designation:
        info_parts.append(f"{name}, {designation}")
    else:
        info_parts.append(name)
    
    # Department
    if include_department:
        info_parts.append(f"Department: {include_department}")
    
    # ECHS/CGHS
    echs = doctor.get("echs_cghs", "")
    if echs:
        info_parts.append(f"ECHS/CGHS: {echs}")
    
    # Timing
    timing = doctor.get("timing", [])
    if timing:
        info_parts.append("Available:")
        for slot in timing:
            time = slot.get("time", "")
            days = slot.get("days", "")
            if time and days:
                info_parts.append(f"  - {days}: {time}")
    
    # Fee
    fee = doctor.get("fee", "")
    if fee:
        info_parts.append(f"Consultation Fee: {fee}")
    
    # Restrictions
    restrictions = doctor.get("restrictions", "") or doctor.get("max_appointments_or_restrictions", "")
    if restrictions:
        info_parts.append(f"Important: {restrictions}")
    
    # Appointment process
    appt_by = doctor.get("appointment_given_by", "")
    if appt_by:
        info_parts.append(f"Appointments: {appt_by}")
    
    # Coordinator
    coordinator = doctor.get("coordinator_name", "")
    contact = doctor.get("coordinator_contact", "")
    if coordinator and contact:
        info_parts.append(f"Coordinator: {coordinator} ({contact})")
    elif contact:
        info_parts.append(f"Contact: {contact}")
    
    # Panel timing notes
    panel_timing = doctor.get("panel_timing", "")
    if panel_timing and panel_timing not in str(restrictions):
        info_parts.append(f"Panel Timing: {panel_timing}")
    
    # Notes
    notes = doctor.get("notes", "")
    if notes:
        info_parts.append(f"Notes: {notes}")
    
    return "\n".join(info_parts)


def get_doctor_summary(doctor: Dict[str, Any]) -> str:
    """
    Get a brief one-line summary of a doctor.
    
    Args:
        doctor: Doctor dictionary
        
    Returns:
        Brief summary string
    """
    name = doctor.get("consultant_name", "Unknown")
    designation = doctor.get("designation", "")
    fee = doctor.get("fee", "")
    
    parts = [name]
    if designation:
        parts.append(designation)
    if fee:
        parts.append(fee)
    
    return " - ".join(parts)


# For testing
if __name__ == "__main__":
    data = load_doctor_data()
    print(f"Loaded {len(data)} departments")
    
    # List all departments
    print("\n" + "="*50)
    print("All Departments:")
    print("="*50)
    for dept in get_all_departments(data):
        count = len(data[dept])
        print(f"- {dept}: {count} doctors")
    
    # Test search by name
    print("\n" + "="*50)
    print("Search Result for 'Dr Arpit Jain':")
    print("="*50)
    result = search_doctor_by_name(data, "Dr Arpit Jain")
    if result:
        dept, doctor = result
        print(format_doctor_info(doctor, dept))
    else:
        print("Not found")
    
    # Test search by department
    print("\n" + "="*50)
    print("Doctors in Internal Medicine:")
    print("="*50)
    internal_med_doctors = search_doctors_by_department(data, "Internal Medicine")
    for doc in internal_med_doctors[:5]:  # Show first 5
        print(f"- {get_doctor_summary(doc)}")
