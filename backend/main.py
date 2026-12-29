import os
import re
import json
import math
import asyncio
import requests
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Optional, Dict, Any

from agents import orchestrator, DEFAULT_MODEL_CALIBRATION
from config import FIREBASE_DATABASE_URL, LIVE_ESP32_CHASSIS, LIVE_RTDB_PATH

app = FastAPI(title="VoltPulse AI Multi-Tenant Concurrent Engine")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

active_vehicle_sessions: Dict[str, Dict[str, Any]] = {}
vehicle_models_catalog: Dict[str, Dict[str, Any]] = {}
active_simulations: Dict[str, Dict[str, Any]] = {}
simulation_tasks: Dict[str, asyncio.Task] = {}

FIREBASE_RTDB_BASE = FIREBASE_DATABASE_URL

class SessionBindRequest(BaseModel):
    userId: str = "OWN-DEFAULT"
    vehicleId: str = "VEH-LIVE"
    vehicleModel: str = "Nexon EV"
    companyName: Optional[str] = None
    email: str = "driver@voltpulse.io"
    fullName: str = "Vehicle Owner"
    chassisNumber: Optional[str] = None
    calibration: Optional[Dict[str, Any]] = None

class SessionUnbindRequest(BaseModel):
    chassisNumber: Optional[str] = None

class ModelSyncRequest(BaseModel):
    modelId: str
    modelData: Dict[str, Any]

def _normalize_model_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")

def _normalize_chassis(chassis: Optional[str]) -> str:
    clean = (chassis or "").strip().upper()
    return clean if clean else LIVE_ESP32_CHASSIS

def find_calibration_for_chassis(chassis: str = "", requested_model: str = "", allow_default: bool = True) -> Optional[dict]:
    """Matches a vehicle model (or chassis if assigned) to the Admin-calibrated envelope without blocking any account."""
    clean_chassis = _normalize_chassis(chassis)

    # 1. Match by optional pre-assigned VIN list in catalog
    for m_id, m_data in vehicle_models_catalog.items():
        assigned = m_data.get("assignedChassis", [])
        if isinstance(assigned, list) and any(str(c).strip().upper() == clean_chassis for c in assigned):
            return m_data

    # 2. Match by model name or normalized ID
    if requested_model:
        norm_req = requested_model.strip().lower()
        norm_key = _normalize_model_key(requested_model)
        for m_id, m_data in vehicle_models_catalog.items():
            m_name = m_data.get("modelName", "").strip().lower()
            if (
                m_name == norm_req
                or m_id.lower() == norm_req
                or _normalize_model_key(m_name) == norm_key
                or _normalize_model_key(m_id) == norm_key
            ):
                return m_data

    if not allow_default:
        return None

    return vehicle_models_catalog.get("nexon-ev", DEFAULT_MODEL_CALIBRATION)

@app.get("/")
def read_root():
    return {
        "system": "VoltPulse AI Multi-Tenant Concurrent Engine",
        "database_endpoint": FIREBASE_RTDB_BASE,
        "live_rtdb_path": LIVE_RTDB_PATH,
        "active_vehicle_sessions": list(active_vehicle_sessions.keys()),
        "active_simulations": list(active_simulations.keys()),
        "cached_models": list(vehicle_models_catalog.keys()),
        "total_active_sessions": len(active_vehicle_sessions),
    }

@app.post("/api/session/bind")
def bind_session(req: SessionBindRequest):
    chassis = _normalize_chassis(req.chassisNumber)

    # Prefer latest Admin-synced catalog calibration unless supplied payload is newer
    catalog_cal = find_calibration_for_chassis(chassis, req.vehicleModel, allow_default=False)
    if catalog_cal and req.calibration:
        req_ts = req.calibration.get("updatedAt") or 0
        cat_ts = catalog_cal.get("updatedAt") or 0
        cal = req.calibration if req_ts > cat_ts else catalog_cal
    else:
        cal = catalog_cal or req.calibration or DEFAULT_MODEL_CALIBRATION

    # Cache model into catalog memory only when absent or newer
    model_name_key = _normalize_model_key(cal.get("modelName") or req.vehicleModel)
    if model_name_key:
        existing_cal = vehicle_models_catalog.get(model_name_key)
        if not existing_cal or (cal.get("updatedAt") or 0) >= (existing_cal.get("updatedAt") or 0):
            vehicle_models_catalog[model_name_key] = cal

    active_vehicle_sessions[chassis] = {
        "userId": req.userId,
        "vehicleId": req.vehicleId,
        "vehicleModel": cal.get("modelName", req.vehicleModel),
        "companyName": cal.get("manufacturer", req.companyName or "Tata Motors"),
        "email": req.email,
        "fullName": req.fullName,
        "chassisNumber": chassis,
        "calibration": cal,
    }
    return {"status": "SUCCESS", "chassis": chassis, "live_rtdb_path": LIVE_RTDB_PATH, "calibration": cal}

@app.post("/api/session/unbind")
def unbind_session(req: SessionUnbindRequest):
    chassis = _normalize_chassis(req.chassisNumber)
    if chassis in active_vehicle_sessions:
        del active_vehicle_sessions[chassis]
    return {"status": "SUCCESS", "chassis": chassis}

@app.post("/api/models/sync")
def sync_model(req: ModelSyncRequest):
    vehicle_models_catalog[req.modelId] = req.modelData
    updated_chassis = []

    model_name = req.modelData.get("modelName", "").strip().lower()
    assigned_vins = [str(c).strip().upper() for c in req.modelData.get("assignedChassis", [])]

    for c, sess in active_vehicle_sessions.items():
        if (
            sess.get("vehicleModel", "").strip().lower() == model_name
            or c in assigned_vins
            or sess.get("vehicleModel") == req.modelId
        ):
            sess["calibration"] = req.modelData
            sess["vehicleModel"] = req.modelData.get("modelName", sess.get("vehicleModel"))
            updated_chassis.append(c)

    return {"status": "SUCCESS", "modelId": req.modelId, "affected_sessions": len(updated_chassis)}

def _extract_telemetry_fields(data: Any, chassis: str) -> Optional[dict]:
    if not isinstance(data, dict):
        return None

    if "live" in data and isinstance(data["live"], dict):
        data = data["live"]
    elif chassis in data and isinstance(data[chassis], dict):
        data = data[chassis]
        if "live" in data and isinstance(data["live"], dict):
            data = data["live"]

    lower_map = {str(k).lower(): v for k, v in data.items() if not isinstance(v, (dict, list))}

    v_raw = lower_map.get("voltage", lower_map.get("bus_voltage", None))
    if v_raw is not None:
        try:
            return {
                "Voltage": float(v_raw),
                "Current": float(lower_map.get("current", lower_map.get("current_amps", 0.0))),
                "Temperature": float(lower_map.get("temperature", lower_map.get("temp", lower_map.get("motor_temp", 0.0)))),
                "motor_rpm": float(lower_map.get("motor_rpm", lower_map.get("rpm", 0.0))),
                "ambient_temp": float(lower_map.get("ambient_temp", 25.0)),
                "ambient_humidity": float(lower_map.get("ambient_humidity", 50.0)),
                "vibration_x": float(lower_map.get("vibration_x", 0.05)),
                "vibration_y": float(lower_map.get("vibration_y", 0.08)),
                "vibration_z": float(lower_map.get("vibration_z", 9.81)),
                "chassis": chassis,
            }
        except (ValueError, TypeError):
            pass
    return None

def fetch_firebase_telemetry(chassis: str = "") -> dict:
    """Fetches real-time ESP32 telemetry from Firebase RTDB with no chassis restriction."""
    clean_chassis = _normalize_chassis(chassis)
    # Always prioritize the live ESP32 stream so every account gets real-time telemetry
    lookup_paths = [
        f"{LIVE_RTDB_PATH}.json",
        f"/vehicles/{clean_chassis}/live.json",
        f"/vehicles/{clean_chassis}.json",
        f"/{LIVE_ESP32_CHASSIS}/live.json",
        f"/{LIVE_ESP32_CHASSIS}.json",
        f"/{clean_chassis}.json",
        f"/{clean_chassis}/live.json",
        f"/telemetry/{clean_chassis}.json",
        f"/.json"
    ]
    # Deduplicate while preserving priority order
    seen_paths = set()
    unique_paths = []
    for p in lookup_paths:
        if p not in seen_paths:
            seen_paths.add(p)
            unique_paths.append(p)

    for path in unique_paths:
        url = f"{FIREBASE_RTDB_BASE}{path}"
        try:
            resp = requests.get(url, timeout=2.5)
            if resp.status_code == 200:
                payload = resp.json()
                if payload:
                    extracted = _extract_telemetry_fields(payload, LIVE_ESP32_CHASSIS)
                    if extracted is not None:
                        return extracted
        except Exception:
            continue

    return {
        "Voltage": 0.0,
        "Current": 0.0,
        "Temperature": 0.0,
        "motor_rpm": 0.0,
        "ambient_temp": 25.0,
        "ambient_humidity": 50.0,
        "vibration_x": 0.05,
        "vibration_y": 0.08,
        "vibration_z": 9.81,
        "chassis": LIVE_ESP32_CHASSIS,
    }

async def revert_simulation_after_delay(chassis: str, delay_seconds: float = 10.0):
    try:
        await asyncio.sleep(delay_seconds)
        if chassis in active_simulations:
            del active_simulations[chassis]
    except asyncio.CancelledError:
        pass

@app.get("/api/telemetry")
def get_telemetry_default():
    return get_telemetry(LIVE_ESP32_CHASSIS)

@app.get("/api/telemetry/{chassis}")
def get_telemetry(chassis: str):
    c = _normalize_chassis(chassis)
    sim = active_simulations.get(c)
    if sim:
        return {"source": f"SIMULATION_{c}", "telemetry": sim, "is_simulating": True}
    tel = fetch_firebase_telemetry(c)
    return {"source": f"FIREBASE_LIVE_{LIVE_ESP32_CHASSIS}", "telemetry": tel, "is_simulating": False}

def _get_or_update_session(
    chassis: str,
    email: Optional[str] = None,
    full_name: Optional[str] = None,
    user_id: Optional[str] = None,
    vehicle_model: Optional[str] = None,
) -> Dict[str, Any]:
    c = _normalize_chassis(chassis)
    session = active_vehicle_sessions.get(c)
    if not session:
        cal = find_calibration_for_chassis(c, vehicle_model or "")
        session = {
            "chassisNumber": c,
            "email": "",
            "fullName": "Vehicle Owner",
            "calibration": cal,
        }
        active_vehicle_sessions[c] = session

    clean_email = (email or "").strip()
    if clean_email and "@" in clean_email and clean_email.lower() != "driver@voltpulse.io":
        session["email"] = clean_email
    if full_name and full_name.strip():
        session["fullName"] = full_name.strip()
    if user_id and user_id.strip():
        session["userId"] = user_id.strip()
    if vehicle_model and vehicle_model.strip():
        session["vehicleModel"] = vehicle_model.strip()

    return session

@app.get("/api/state/latest")
def get_latest_state_default(email: Optional[str] = None, fullName: Optional[str] = None):
    return get_latest_state(LIVE_ESP32_CHASSIS, email=email, fullName=fullName)

@app.get("/api/state/latest/{chassis}")
def get_latest_state(chassis: str, email: Optional[str] = None, fullName: Optional[str] = None):
    c = _normalize_chassis(chassis)
    session = _get_or_update_session(c, email=email, full_name=fullName)

    sim = active_simulations.get(c)
    if sim:
        raw_tel = sim
        src = f"SIMULATION_{c}"
        sim_active = True
    else:
        raw_tel = fetch_firebase_telemetry(c)
        src = f"FIREBASE_LIVE_{LIVE_ESP32_CHASSIS}"
        sim_active = False

    res = orchestrator.process_telemetry(raw_tel, session)
    return {"source": src, "telemetry": raw_tel, "agent_result": res, "is_simulating": sim_active}

@app.post("/api/diagnose")
def diagnose_live_telemetry_default(telemetry: Dict[str, Any]):
    return diagnose_live_telemetry(LIVE_ESP32_CHASSIS, telemetry)

@app.post("/api/diagnose/{chassis}")
def diagnose_live_telemetry(chassis: str, telemetry: Dict[str, Any]):
    """Runs immediate ML + threshold diagnosis on a real-time Firebase RTDB snapshot."""
    c = _normalize_chassis(chassis)
    owner_email = telemetry.get("ownerEmail") or telemetry.get("email")
    owner_name = telemetry.get("ownerName") or telemetry.get("fullName")
    owner_user_id = telemetry.get("userId")
    owner_model = telemetry.get("vehicleModel")
    session = _get_or_update_session(
        c,
        email=owner_email,
        full_name=owner_name,
        user_id=owner_user_id,
        vehicle_model=owner_model,
    )

    sim = active_simulations.get(c)
    if sim:
        res = orchestrator.process_telemetry(sim, session)
        return {"source": f"SIMULATION_{c}", "telemetry": sim, "agent_result": res, "is_simulating": True}

    extracted = _extract_telemetry_fields(telemetry, c)
    if extracted is None:
        raise HTTPException(status_code=400, detail="Invalid telemetry payload: missing Voltage field")

    res = orchestrator.process_telemetry(extracted, session)
    return {
        "source": f"FIREBASE_RTDB_REALTIME_{LIVE_ESP32_CHASSIS}",
        "telemetry": extracted,
        "agent_result": res,
        "is_simulating": False,
        "calibration": session.get("calibration", DEFAULT_MODEL_CALIBRATION),
    }

@app.post("/api/simulate/{chassis}/reset")
def reset_simulation(chassis: str):
    c = chassis.strip().upper()
    if c in simulation_tasks and not simulation_tasks[c].done():
        simulation_tasks[c].cancel()
    if c in active_simulations:
        del active_simulations[c]
    return {"status": "SUCCESS", "message": f"Reverted {c} to live Firebase RTDB"}

@app.post("/api/simulate/{chassis}/{fault_class}")
async def simulate_fault(chassis: str, fault_class: int):
    c = _normalize_chassis(chassis)
    session = _get_or_update_session(c)
    cal = session.get("calibration") or find_calibration_for_chassis(c)

    v_min = float(cal.get("voltage_min", cal.get("voltage_sag_limit", 9.8)))
    v_max = float(cal.get("voltage_max", float(cal.get("voltage_nominal", 11.8)) * 1.15))
    v_nom = float(cal.get("voltage_nominal", (v_min + v_max) / 2.0))
    i_max = float(cal.get("current_max", cal.get("current_overload_limit", 0.85)))
    t_max = float(cal.get("temp_max", cal.get("temp_critical_limit", 38.0)))
    rpm_max = float(cal.get("rpm_max", cal.get("rpm_max_rated", 260)))
    vib_max = float(cal.get("vibration_max", cal.get("vibration_limit", 2.2)))

    if c in simulation_tasks and not simulation_tasks[c].done():
        simulation_tasks[c].cancel()

    if fault_class == 0:
        sim_data = {
            "Voltage": round(v_nom, 2),
            "Current": round(float(cal.get("current_nominal", 0.20)), 2),
            "Temperature": round(float(cal.get("temp_nominal", 28.0)), 1),
            "motor_rpm": round(rpm_max * 0.85),
            "ambient_temp": 26.4,
            "ambient_humidity": 52.0,
            "vibration_x": 0.14,
            "vibration_y": 0.09,
            "vibration_z": 9.81,
            "chassis": c,
        }
    elif fault_class == 1:
        sim_data = {
            "Voltage": round(v_nom, 2),
            "Current": round(i_max * 1.40, 2),
            "Temperature": 32.0,
            "motor_rpm": 25.0,
            "ambient_temp": 26.4,
            "ambient_humidity": 52.0,
            "vibration_x": 0.45,
            "vibration_y": 0.60,
            "vibration_z": 9.81,
            "chassis": c,
        }
    elif fault_class == 2:
        sim_data = {
            "Voltage": round(max(0.0, v_min - 1.2), 2),
            "Current": 0.24,
            "Temperature": 29.5,
            "motor_rpm": round(rpm_max * 0.55),
            "ambient_temp": 26.4,
            "ambient_humidity": 52.0,
            "vibration_x": 0.12,
            "vibration_y": 0.10,
            "vibration_z": 9.81,
            "chassis": c,
        }
    elif fault_class == 3:
        sim_data = {
            "Voltage": round(v_nom, 2),
            "Current": 0.22,
            "Temperature": round(t_max + 4.5, 1),
            "motor_rpm": round(rpm_max * 0.8),
            "ambient_temp": 26.4,
            "ambient_humidity": 52.0,
            "vibration_x": 0.15,
            "vibration_y": 0.12,
            "vibration_z": 9.81,
            "chassis": c,
        }
    elif fault_class == 4:
        # Compute lateral acceleration so dynamic |a| - 9.81 exceeds vib_max by 1.5 m/s²
        target_total_accel = 9.81 + vib_max + 1.5
        vib_axis = round(math.sqrt(max(0.0, (target_total_accel ** 2 - 9.81 ** 2) / 2.0)), 2)
        sim_data = {
            "Voltage": round(v_nom, 2),
            "Current": 0.35,
            "Temperature": 30.0,
            "motor_rpm": round(rpm_max * 0.9),
            "ambient_temp": 26.4,
            "ambient_humidity": 52.0,
            "vibration_x": vib_axis,
            "vibration_y": vib_axis,
            "vibration_z": 9.81,
            "chassis": c,
        }
    else:
        raise HTTPException(status_code=400, detail="Invalid fault class (0-4)")

    active_simulations[c] = sim_data
    agent_res = orchestrator.process_telemetry(sim_data, session)
    simulation_tasks[c] = asyncio.create_task(revert_simulation_after_delay(c, 10.0))

    return {
        "status": "SUCCESS",
        "duration_seconds": 10.0,
        "state": {
            "source": f"SIMULATION_{c}",
            "telemetry": sim_data,
            "agent_result": agent_res,
            "is_simulating": True
        }
    }

@app.websocket("/ws/telemetry")
async def websocket_telemetry_default(websocket: WebSocket):
    await websocket_telemetry(websocket, LIVE_ESP32_CHASSIS)

@app.websocket("/ws/telemetry/{chassis}")
async def websocket_telemetry(websocket: WebSocket, chassis: str):
    await websocket.accept()
    c = _normalize_chassis(chassis)
    qp_email = websocket.query_params.get("email")
    qp_name = websocket.query_params.get("fullName")
    _get_or_update_session(c, email=qp_email, full_name=qp_name)

    try:
        while True:
            session = _get_or_update_session(c, email=qp_email, full_name=qp_name)

            sim = active_simulations.get(c)
            if sim:
                raw_tel = sim
                src = f"SIMULATION_{c}"
                sim_active = True
            else:
                raw_tel = await asyncio.to_thread(fetch_firebase_telemetry, c)
                src = f"FIREBASE_LIVE_{LIVE_ESP32_CHASSIS}"
                sim_active = False

            agent_res = await asyncio.to_thread(orchestrator.process_telemetry, raw_tel, session)

            payload = {
                "source": src,
                "telemetry": raw_tel,
                "agent_result": agent_res,
                "is_simulating": sim_active,
                "calibration": session.get("calibration", DEFAULT_MODEL_CALIBRATION),
            }

            await websocket.send_text(json.dumps(payload))
            await asyncio.sleep(1.0)
    except WebSocketDisconnect:
        pass
    except Exception as e:
        print(f"[WebSocket Error] {e}")