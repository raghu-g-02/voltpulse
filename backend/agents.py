import smtplib
import ssl
import time
import math
import threading
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from ml_engine import diagnostic_engine
from config import ENABLE_GMAIL_ALERTS, SMTP_SERVER, SMTP_PORT, SENDER_GMAIL, SENDER_APP_PASSWORD

FAULT_NAME_MAP = {
    1: "Motor Transmission Overload / Mechanical Jam",
    2: "Inverter Bus Voltage Out-of-Bounds (Sag / Surge)",
    3: "Battery Pack Thermal Overheat",
    4: "Drivetrain Severe Mechanical Vibration & Imbalance",
}

VOICE_ALERT_MAP = {
    0: "Vehicle condition is normal. You may continue your journey. The system is monitoring your vehicle.",
    1: "Motor overload detected. Reduce acceleration and avoid putting extra load on the motor. Continuous overload may cause motor overheating or damage. Stop safely if the warning continues and arrange a service check.",
    2: "Electrical voltage abnormal. Ease off the accelerator. Continuous voltage instability may affect vehicle performance or damage electrical components. If the warning continues, pull over safely and contact roadside assistance.",
    3: "Critical battery temperature detected. Pull over safely and stop the vehicle. Continued overheating may cause serious battery damage and create a fire risk. Move away if you notice smoke or a burning smell, and contact emergency assistance.",
}

DEFAULT_MODEL_CALIBRATION = {
    "modelName": "Nexon EV",
    "manufacturer": "Tata Motors",
    "voltage_min": 9.8,
    "voltage_max": 12.6,
    "voltage_nominal": 11.8,
    "current_nominal": 0.20,
    "current_max": 0.85,
    "temp_nominal": 28.0,
    "temp_max": 38.0,
    "rpm_min": 30,
    "rpm_max": 260,
    "vibration_max": 2.2,
    "assignedChassis": [],
}

def _to_float(val, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        return float(val)
    except (ValueError, TypeError):
        return default

class PredictiveDiagnosticAgent:
    """
    Evaluates vehicle telemetry against the model's Admin-calibrated thresholds.
    """

    def diagnose(self, telemetry: dict, model_calibration: dict = None) -> dict:
        v = _to_float(telemetry.get("Voltage", telemetry.get("bus_voltage", 0.0)), 0.0)
        i = _to_float(telemetry.get("Current", telemetry.get("current_amps", 0.0)), 0.0)
        t = _to_float(telemetry.get("Temperature", telemetry.get("motor_temp", 0.0)), 0.0)
        rpm = _to_float(telemetry.get("motor_rpm", telemetry.get("rpm", 0.0)), 0.0)
        amb_t = _to_float(telemetry.get("ambient_temp", 25.0), 25.0)
        amb_h = _to_float(telemetry.get("ambient_humidity", 50.0), 50.0)
        vib_x = _to_float(telemetry.get("vibration_x", 0.0), 0.0)
        vib_y = _to_float(telemetry.get("vibration_y", 0.0), 0.0)
        vib_z = _to_float(telemetry.get("vibration_z", 9.81), 9.81)

        limits = model_calibration if model_calibration and isinstance(model_calibration, dict) else DEFAULT_MODEL_CALIBRATION

        # Extract thresholds defined by the OEM Admin in VehicleModelManager
        v_min = float(limits.get("voltage_min", limits.get("voltage_sag_limit", 9.8)))
        v_max = float(limits.get("voltage_max", float(limits.get("voltage_nominal", 11.8)) * 1.15))
        v_nom = float(limits.get("voltage_nominal", (v_min + v_max) / 2.0))
        i_max = float(limits.get("current_max", limits.get("current_overload_limit", 0.85)))
        t_max = float(limits.get("temp_max", limits.get("temp_critical_limit", 38.0)))
        rpm_min = float(limits.get("rpm_min", 30))
        rpm_max = float(limits.get("rpm_max", limits.get("rpm_max_rated", 260)))
        vib_max = float(limits.get("vibration_max", limits.get("vibration_limit", 2.2)))
        model_name = limits.get("modelName", "Nexon EV")

        # Hardware standby or disconnected state
        if v <= 0.2 and t <= 1.0:
            return {
                "fault_class": 0,
                "fault_classes": [0],
                "active_faults": [],
                "fault_count": 0,
                "confidence_pct": 100.0,
                "diagnosis_label": "System Standby / Offline",
                "affected_subsystem": "Powertrain Core Nominal",
                "severity": "NOMINAL",
                "asil_rating": "QM",
                "hazard_description": "Hardware in standby or sensor bus initializing.",
                "driver_suggestion": "Power on battery and logic rail to begin real-time monitoring.",
                "dtc_code": "DTC-SYS-000",
                "model_applied": model_name,
                "applied_thresholds": {
                    "voltage_min": v_min,
                    "voltage_max": v_max,
                    "current_max": i_max,
                    "temp_max": t_max,
                    "rpm_min": rpm_min,
                    "rpm_max": rpm_max,
                    "vibration_max": vib_max,
                },
                "normalized_stress": {
                    "voltage_breach": 0.0,
                    "current_load": 0.0,
                    "thermal_load": 0.0,
                    "rpm_load": 0.0,
                    "dynamic_vibration": 0.0,
                },
                "freeze_frame": {
                    "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "trigger_dtc": "DTC-SYS-000",
                    "bus_voltage_v": 0.0,
                    "current_draw_a": 0.0,
                    "core_temp_c": 0.0,
                    "motor_speed_rpm": 0.0,
                    "asil_rating": "QM",
                },
            }

        # Stress calculations against Admin thresholds
        if v < v_min:
            norm_v_stress = (v_min - v) / max(0.1, v_min) + 1.0
        elif v > v_max:
            norm_v_stress = (v - v_max) / max(0.1, v_max) + 1.0
        else:
            norm_v_stress = 0.0

        norm_i_stress = i / max(0.01, i_max)
        norm_t_stress = max(0.0, (t - amb_t) / max(1.0, (t_max - amb_t))) if t > amb_t else 0.0
        norm_rpm = rpm / max(1.0, rpm_max)

        # Dynamic vibration isolated from static gravity tilt
        total_accel = math.sqrt(vib_x**2 + vib_y**2 + vib_z**2)
        dynamic_vib = max(0.0, abs(total_accel - 9.81))
        norm_vib = dynamic_vib / max(0.1, vib_max)

        ml_result = diagnostic_engine.predict(telemetry)
        ml_fault_class = ml_result.get("fault_class", 0)

        active_fault_items = []
        fault_classes_detected = set()

        # Check 1: Voltage boundary
        if norm_v_stress >= 1.0 or ml_fault_class == 2:
            fault_classes_detected.add(2)
            if norm_v_stress >= 1.0:
                condition_desc = f"{v:.2f}V < {v_min:.2f}V Min Sag" if v < v_min else f"{v:.2f}V > {v_max:.2f}V Max Surge"
                breach_msg = f"Voltage {condition_desc} (Safe Envelope: {v_min:.2f}V - {v_max:.2f}V)"
                sugg_msg = f"Voltage outside OEM envelope ({v_min:.2f}V - {v_max:.2f}V). Check battery charge state and supply."
            else:
                breach_msg = f"ML Model Flagged Electrical/Voltage Anomaly (Voltage: {v:.2f}V, Safe Envelope: {v_min:.2f}V - {v_max:.2f}V)"
                sugg_msg = f"ML diagnostic engine detected an electrical anomaly at {v:.2f}V. Inspect battery and inverter bus."
            active_fault_items.append({
                "class": 2,
                "label": FAULT_NAME_MAP[2],
                "subsystem": "Traction Voltage Rail",
                "severity": "CRITICAL",
                "dtc": "DTC-ELEC-202",
                "threshold_breach": breach_msg,
                "suggestion": sugg_msg
            })

        # Check 2: Current overload
        if norm_i_stress >= 1.0 or (i >= (i_max * 0.75) and rpm < rpm_min) or ml_fault_class == 1:
            fault_classes_detected.add(1)
            if norm_i_stress >= 1.0 or (i >= (i_max * 0.75) and rpm < rpm_min):
                breach_msg = f"Current {i:.2f}A >= {i_max:.2f}A Cutoff (Stress: {norm_i_stress*100:.0f}%)"
                sugg_msg = f"Current breached OEM cutoff ({i_max:.2f}A). Check motor for mechanical binding or wheel stall."
            else:
                breach_msg = f"ML Model Flagged Drivetrain Overload (Current: {i:.2f}A, OEM Cutoff: {i_max:.2f}A)"
                sugg_msg = f"ML diagnostic engine detected drivetrain overload at {i:.2f}A. Inspect motor and gearbox."
            active_fault_items.append({
                "class": 1,
                "label": FAULT_NAME_MAP[1],
                "subsystem": "Drivetrain Gearbox & Motor",
                "severity": "HIGH",
                "dtc": "DTC-MECH-101",
                "threshold_breach": breach_msg,
                "suggestion": sugg_msg
            })

        # Check 3: Thermal cutoff
        if norm_t_stress >= 1.0 or t >= t_max or ml_fault_class == 3:
            fault_classes_detected.add(3)
            temp_delta = t - amb_t
            delta_str = f"+{temp_delta:.1f}°C" if temp_delta >= 0 else f"{temp_delta:.1f}°C"
            if norm_t_stress >= 1.0 or t >= t_max:
                breach_msg = f"Temperature {t:.1f}°C >= {t_max:.1f}°C Cutoff (Delta: {delta_str})"
                sugg_msg = f"Temperature exceeded safety limit ({t_max:.1f}°C). Pull over safely and let powertrain cool."
            else:
                breach_msg = f"ML Model Flagged Thermal Anomaly Pattern (Temp: {t:.1f}°C, Cutoff: {t_max:.1f}°C, Delta: {delta_str})"
                sugg_msg = f"ML model flagged a thermal runaway pattern (current temp {t:.1f}°C vs cutoff {t_max:.1f}°C). Pull over safely and inspect pack."
            active_fault_items.append({
                "class": 3,
                "label": FAULT_NAME_MAP[3],
                "subsystem": "Thermal Enclosure",
                "severity": "EMERGENCY",
                "dtc": "DTC-THERM-303",
                "threshold_breach": breach_msg,
                "suggestion": sugg_msg
            })

        # Check 4: Dynamic vibration
        if norm_vib >= 1.0:
            fault_classes_detected.add(1)
            active_fault_items.append({
                "class": 1,
                "label": FAULT_NAME_MAP[4],
                "subsystem": "Chassis Mounts & IMU",
                "severity": "MEDIUM",
                "dtc": "DTC-VIB-404",
                "threshold_breach": f"Dynamic vibration {dynamic_vib:.2f} m/s² >= {vib_max:.2f} m/s² Cutoff",
                "suggestion": f"Vibration exceeded safe cutoff ({vib_max:.2f} m/s²). Check mounting screws and motor alignment."
            })

        if not active_fault_items:
            fault_classes_detected.add(0)
            primary_class = 0
            composite_label = "Nominal Operation"
            combined_subsystem = "All Sensor Channels Within Calibrated Bounds"
            primary_severity = "NOMINAL"
            primary_asil = "QM"
            primary_dtc = "DTC-SYS-000"
            hazard_desc = f"Operating nominally within calibrated {model_name} envelopes."
            combined_suggestion = "Powertrain operating nominally within calibrated limits. Safe and fine to drive."
            active_count = 0
        else:
            active_count = len(active_fault_items)
            classes_sorted = sorted(list(fault_classes_detected), reverse=True)
            primary_class = classes_sorted[0]
            labels_list = [item["label"] for item in active_fault_items]
            subsystems_list = list(set([item["subsystem"] for item in active_fault_items]))
            suggestions_list = [item["suggestion"] for item in active_fault_items]

            composite_label = f"Multiple Faults ({active_count} Active): " + " & ".join(labels_list) if active_count > 1 else active_fault_items[0]["label"]
            combined_subsystem = ", ".join(subsystems_list)
            combined_suggestion = " ".join(suggestions_list)
            primary_severity = "EMERGENCY" if 3 in fault_classes_detected else ("CRITICAL" if 2 in fault_classes_detected else "HIGH")
            primary_asil = "ASIL-D" if 3 in fault_classes_detected else ("ASIL-C" if 2 in fault_classes_detected else "ASIL-B")
            primary_fault_item = next(
                (item for item in active_fault_items if item["class"] == primary_class),
                active_fault_items[0],
            )
            primary_dtc = primary_fault_item["dtc"]
            hazard_desc = f"Threshold breach detected across {active_count} channel(s) on {model_name}."

        freeze_frame = {
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "trigger_dtc": primary_dtc,
            "bus_voltage_v": round(v, 2),
            "current_draw_a": round(i, 2),
            "core_temp_c": round(t, 1),
            "motor_speed_rpm": round(rpm, 0),
            "dynamic_vibration_ms2": round(dynamic_vib, 2),
            "asil_rating": primary_asil,
        }

        return {
            **ml_result,
            "fault_class": primary_class,
            "fault_classes": sorted(list(fault_classes_detected)),
            "fault_count": active_count,
            "active_faults": active_fault_items,
            "diagnosis_label": composite_label,
            "dtc_code": primary_dtc,
            "severity": primary_severity,
            "affected_subsystem": combined_subsystem,
            "hazard_description": hazard_desc,
            "driver_suggestion": combined_suggestion,
            "asil_rating": primary_asil,
            "model_applied": model_name,
            "applied_thresholds": {
                "voltage_min": v_min,
                "voltage_max": v_max,
                "current_max": i_max,
                "temp_max": t_max,
                "rpm_min": rpm_min,
                "rpm_max": rpm_max,
                "vibration_max": vib_max,
            },
            "normalized_stress": {
                "voltage_breach": round(norm_v_stress, 2),
                "current_load": round(norm_i_stress, 2),
                "thermal_load": round(norm_t_stress, 2),
                "rpm_load": round(norm_rpm, 2),
                "dynamic_vibration": round(norm_vib, 2),
            },
            "freeze_frame": freeze_frame,
        }


class AutonomousOutreachAgent:
    def __init__(self):
        self.last_email_sent_times = {}
        self.EMAIL_COOLDOWN_SECONDS = 180

    def generate_human_voice_script(self, diagnosis: dict, raw_telemetry: dict) -> str:
        fault_classes = sorted({c for c in diagnosis.get("fault_classes", [0]) if c != 0}, reverse=True)
        active_faults = diagnosis.get("active_faults", [])
        active_dtcs = {f.get("dtc") for f in active_faults if isinstance(f, dict)}

        if not fault_classes:
            return VOICE_ALERT_MAP[0]

        if len(fault_classes) > 1:
            scripts = [VOICE_ALERT_MAP[c] for c in fault_classes if c in VOICE_ALERT_MAP]
            return " ".join(scripts) if scripts else VOICE_ALERT_MAP[fault_classes[0]]

        single = fault_classes[0]
        if single == 1 and "DTC-VIB-404" in active_dtcs and "DTC-MECH-101" not in active_dtcs:
            return "Caution: Severe drivetrain vibration detected! Please reduce speed and inspect motor mounts."

        return VOICE_ALERT_MAP.get(single, VOICE_ALERT_MAP[0])

    def send_gmail_alert(self, diagnosis: dict, raw_telemetry: dict, voice_script: str, active_owner: dict):
        fault_classes = [c for c in diagnosis.get("fault_classes", [0]) if c != 0]
        if not ENABLE_GMAIL_ALERTS or not fault_classes:
            return

        recipient_email = (active_owner.get("email") or "").strip()
        chassis = active_owner.get("chassisNumber") or raw_telemetry.get("chassis") or "LIVE-DEVICE"
        # Never send alerts to empty or placeholder fallback emails
        if (
            not recipient_email
            or "@" not in recipient_email
            or recipient_email.lower() in ("driver@voltpulse.io", "placeholder@voltpulse.io")
            or not SENDER_APP_PASSWORD
        ):
            return

        current_time = time.time()
        signature = "_".join(map(str, sorted(fault_classes)))
        cooldown_key = (chassis, signature)

        if current_time - self.last_email_sent_times.get(cooldown_key, 0) < self.EMAIL_COOLDOWN_SECONDS:
            return

        self.last_email_sent_times[cooldown_key] = current_time

        def _email_worker():
            try:
                subject = f"Diagnostic Alert for Chassis [{chassis}]"
                v = raw_telemetry.get("Voltage", 0.0)
                i = raw_telemetry.get("Current", 0.0)
                t = raw_telemetry.get("Temperature", 0.0)
                rpm = raw_telemetry.get("motor_rpm", 0.0)
                owner_name = active_owner.get("fullName", "Driver")

                html_body = f"""
                <html>
                  <body style="font-family: Arial, sans-serif; background-color: #f8fafc; color: #1e293b; padding: 20px;">
                    <div style="max-width: 600px; margin: auto; background-color: #ffffff; padding: 25px; border-radius: 12px; border: 1px solid #e2e8f0;">
                      <h2 style="color: #0284c7; margin-top: 0;">VoltPulse Safety Advisory</h2>
                      <p>Dear <strong>{owner_name}</strong>,</p>
                      
                      <div style="background-color: #fef2f2; padding: 14px; border-radius: 8px; border-left: 4px solid #e11d48; margin: 15px 0;">
                        <p style="font-size: 14px; color: #9f1239; margin: 0; font-weight: bold;">{voice_script}</p>
                      </div>

                      <table style="width: 100%; font-size: 13px; color: #334155; margin-bottom: 15px;">
                        <tr><td><strong>Chassis VIN:</strong></td><td style="color: #0284c7; font-weight: bold;">{chassis}</td></tr>
                        <tr><td><strong>Status:</strong></td><td style="color: #e11d48; font-weight: bold;">{diagnosis.get('diagnosis_label')}</td></tr>
                        <tr><td><strong>Recommendation:</strong></td><td>{diagnosis.get('driver_suggestion')}</td></tr>
                        <tr><td><strong>Pack Voltage:</strong></td><td>{v:.2f} V</td></tr>
                        <tr><td><strong>Current Draw:</strong></td><td>{i:.2f} A</td></tr>
                        <tr><td><strong>Temperature:</strong></td><td>{t:.1f} °C</td></tr>
                        <tr><td><strong>Speed:</strong></td><td>{rpm:.0f} RPM</td></tr>
                      </table>
                    </div>
                  </body>
                </html>
                """

                msg = MIMEMultipart("alternative")
                msg["Subject"] = subject
                msg["From"] = SENDER_GMAIL
                msg["To"] = recipient_email
                msg.attach(MIMEText(html_body, "html"))

                context = ssl.create_default_context()
                with smtplib.SMTP_SSL(SMTP_SERVER, SMTP_PORT, context=context) as server:
                    server.login(SENDER_GMAIL, SENDER_APP_PASSWORD)
                    server.sendmail(SENDER_GMAIL, recipient_email, msg.as_string())

                print(f"[Alert] Email dispatched to {recipient_email} for Chassis {chassis}")
            except Exception as e:
                print(f"[Email Error] Failed to send email to {recipient_email}: {e}")

        threading.Thread(target=_email_worker, daemon=True).start()

    def execute_service_booking(self, diagnosis: dict) -> dict:
        fault_classes = [c for c in diagnosis.get("fault_classes", [0]) if c != 0]
        if not fault_classes:
            return {"booking_required": False, "status": "No action needed"}

        if 3 in fault_classes:
            bay = "Emergency Thermal Isolation Bay 4"
        elif 2 in fault_classes:
            bay = "High-Voltage Electrical Bay 1"
        else:
            bay = "Mechanical Drivetrain Bay 2"

        return {
            "booking_required": True,
            "booking_id": f"SRV-RIG-{int(time.time()) % 10000}",
            "assigned_bay": bay,
            "slot_time": "Immediate Hardware Priority Slot",
            "service_hub": "Bengaluru Central EV Tech Bench",
        }


class MasterOrchestratorAgent:
    def __init__(self):
        self.diagnostic_agent = PredictiveDiagnosticAgent()
        self.outreach_agent = AutonomousOutreachAgent()

    def process_telemetry(self, raw_telemetry: dict, active_owner: dict = None) -> dict:
        if not active_owner:
            return None

        cal = active_owner.get("calibration", DEFAULT_MODEL_CALIBRATION)
        diagnosis = self.diagnostic_agent.diagnose(raw_telemetry, model_calibration=cal)
        voice_script = self.outreach_agent.generate_human_voice_script(diagnosis, raw_telemetry)

        if diagnosis["fault_class"] != 0:
            self.outreach_agent.send_gmail_alert(diagnosis, raw_telemetry, voice_script, active_owner)

        booking = self.outreach_agent.execute_service_booking(diagnosis)

        return {
            "orchestrator_state": "ACTIVE_MONITORING" if diagnosis["fault_class"] == 0 else "ANOMALY_ESCALATED",
            "alert_active": diagnosis["fault_class"] != 0,
            "diagnosis": diagnosis,
            "outreach": {
                "voice_script": voice_script,
                "timestamp": time.strftime("%H:%M:%S"),
            },
            "booking": booking,
        }

orchestrator = MasterOrchestratorAgent()