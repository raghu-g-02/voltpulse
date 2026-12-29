// src/context/TelemetryContext.jsx
import React, { createContext, useContext, useState, useEffect, useRef, useCallback } from "react";
import { collection, doc, setDoc, query, orderBy, onSnapshot } from "firebase/firestore";
import { ref as rtdbRef, onValue } from "firebase/database";
import { db, rtdb } from "../firebase";
import { useAuth } from "./AuthContext";

const FAULT_NAMES = {
  1: "Motor Transmission Overload",
  2: "Inverter Voltage Sag",
  3: "Battery Thermal Overheat",
  4: "Drivetrain Severe Vibration",
};

const formatEVDate = (d) => {
  const day = String(d.getDate()).padStart(2, "0");
  const month = String(d.getMonth() + 1).padStart(2, "0");
  const year = d.getFullYear();
  return `${day}/${month}/${year}`;
};

const formatEVTime = (d) => {
  return d.toLocaleTimeString("en-US", {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: true,
  });
};

const defaultContextValue = {
  telemetry: {
    Voltage: 0.0,
    Current: 0.0,
    motor_rpm: 0.0,
    Temperature: 0.0,
    ambient_temp: 25.0,
    ambient_humidity: 50.0,
    vibration_x: 0.05,
    vibration_y: 0.08,
    vibration_z: 9.81
  },
  agentResult: null,
  source: "STANDBY",
  history: [],
  faultHistory: [],
  telemetryLogs: [],
  isSimulating: false,
  simulationCountdown: 0,
  triggerSimulation: () => {},
  resetSimulation: () => {},
  isVoiceMuted: false,
  toggleVoiceMute: () => {},
  speakText: () => {}
};

const TelemetryContext = createContext(defaultContextValue);

const rawApiBase = import.meta.env.VITE_API_BASE || "http://localhost:8000";
const API_BASE = rawApiBase.replace(/\/$/, "");
const LIVE_ESP32_CHASSIS = "MAT612089N1A23456";
const LIVE_RTDB_PATH = `vehicles/${LIVE_ESP32_CHASSIS}/live`;

export function TelemetryProvider({ children }) {
  const { userProfile, currentUser, userRole } = useAuth();
  const isAdmin = String(userRole || userProfile?.role || "").trim().toLowerCase() === "admin";
  // Start live RTDB + WS streaming for EVERY logged-in non-admin owner account immediately
  const isDriverReady = Boolean(currentUser && !isAdmin);
  const userChassis = (userProfile?.chassisNumber || LIVE_ESP32_CHASSIS).trim().toUpperCase();
  const ownerEmail = (currentUser?.email || userProfile?.email || "").trim();
  const ownerName = (userProfile?.fullName || (ownerEmail ? ownerEmail.split("@")[0] : "Vehicle Owner")).trim();

  const [telemetry, setTelemetry] = useState(defaultContextValue.telemetry);
  const [agentResult, setAgentResult] = useState(null);
  const [source, setSource] = useState("STANDBY");
  const [history, setHistory] = useState([]);
  const [faultHistory, setFaultHistory] = useState([]);
  const [telemetryLogs, setTelemetryLogs] = useState([]);

  // 10-Second Simulation States
  const [isSimulating, setIsSimulating] = useState(false);
  const [simulationCountdown, setSimulationCountdown] = useState(0);
  const countdownIntervalRef = useRef(null);
  const simStartingUntilRef = useRef(0);
  const isSimulatingRef = useRef(false);
  const lastRtdbPushAtRef = useRef(0);
  const diagnoseSeqRef = useRef(0);

  useEffect(() => {
    isSimulatingRef.current = isSimulating;
  }, [isSimulating]);

  const [isVoiceMuted, setIsVoiceMuted] = useState(() => {
    try {
      return localStorage.getItem("voltpulse_voice_muted") === "true";
    } catch (e) {
      return false;
    }
  });

  const latestTelemetryRef = useRef(telemetry);
  const latestAgentResultRef = useRef(agentResult);

  useEffect(() => {
    latestTelemetryRef.current = telemetry;
  }, [telemetry]);

  useEffect(() => {
    latestAgentResultRef.current = agentResult;
  }, [agentResult]);

  const lastSpokenSignatureRef = useRef(null);
  const hasSpokenInitialGreetingRef = useRef(false);
  const lastProcessedSignatureRef = useRef(null);

  const toggleVoiceMute = () => {
    setIsVoiceMuted((prev) => {
      const next = !prev;
      try {
        localStorage.setItem("voltpulse_voice_muted", String(next));
      } catch (e) {}
      if (next && typeof window !== "undefined" && window.speechSynthesis) {
        window.speechSynthesis.cancel();
      }
      return next;
    });
  };

  const speakText = useCallback((text) => {
    if (isAdmin || isVoiceMuted || typeof window === "undefined" || !window.speechSynthesis || !text) return;
    window.speechSynthesis.cancel();
    const utterance = new SpeechSynthesisUtterance(text);
    utterance.rate = 1.0;
    utterance.pitch = 1.0;
    window.speechSynthesis.speak(utterance);
  }, [isAdmin, isVoiceMuted]);

  // Bind session to user's chassis with real logged-in Gmail
  useEffect(() => {
    if (!isDriverReady || !userChassis || !ownerEmail) return;

    fetch(`${API_BASE}/api/session/bind`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        userId: userProfile?.userId || currentUser?.uid || "OWN-DEFAULT",
        vehicleId: userProfile?.vehicleId || "VEH-LIVE",
        vehicleModel: userProfile?.vehicleModel || "Nexon EV",
        email: ownerEmail,
        fullName: ownerName,
        chassisNumber: userChassis,
        calibration: userProfile?.calibration || null
      })
    })
      .then((res) => res.json())
      .catch((err) => console.error(`[Multi-Tenant Bind Error for ${userChassis}]:`, err));
  }, [userProfile, currentUser, isDriverReady, userChassis, ownerEmail, ownerName]);

  // Real-time Firestore sync for Fault History
  useEffect(() => {
    if (!isDriverReady) return;
    const incidentsRef = collection(db, "users", currentUser.uid, "fault_history");
    const q = query(incidentsRef, orderBy("timestampRaw", "desc"));

    const unsubscribe = onSnapshot(q, (snapshot) => {
      const records = [];
      snapshot.forEach((docSnap) => {
        records.push({ id: docSnap.id, ...docSnap.data() });
      });
      setFaultHistory(records);
    }, (error) => {
      console.error("Firestore fault history listener error:", error);
    });

    return () => unsubscribe();
  }, [currentUser, isDriverReady]);

  // Real-time Firestore sync for 60s Logs
  useEffect(() => {
    if (!isDriverReady) return;
    const logsRef = collection(db, "users", currentUser.uid, "telemetry_logs");
    const q = query(logsRef, orderBy("timestampRaw", "desc"));

    const unsubscribe = onSnapshot(q, (snapshot) => {
      const records = [];
      snapshot.forEach((docSnap) => {
        records.push({ id: docSnap.id, ...docSnap.data() });
      });
      setTelemetryLogs(records);
    }, (error) => {
      console.error("Firestore telemetry logs listener error:", error);
    });

    return () => unsubscribe();
  }, [currentUser, isDriverReady]);

  // Continuous 60-Second Telemetry Logger
  useEffect(() => {
    if (!isDriverReady || !userChassis) return;

    const timer = setInterval(() => {
      const tel = latestTelemetryRef.current;
      const agent = latestAgentResultRef.current;

      const v = parseFloat(tel?.Voltage ?? tel?.bus_voltage ?? 0);
      const temp = parseFloat(tel?.Temperature ?? tel?.motor_temp ?? 0);

      if (v <= 0.5 && temp <= 1.0) return;

      const now = new Date();
      const currentClass = agent?.diagnosis?.fault_class ?? 0;
      const currentLabel = agent?.diagnosis?.diagnosis_label || (currentClass === 0 ? "Normal Operation" : "Fault Detected");

      const minuteBucket = Math.floor(now.getTime() / 60000);
      const logDocId = `LOG_${userChassis}_${minuteBucket}`;

      const record = {
        timestampRaw: now.getTime(),
        date: formatEVDate(now),
        time: formatEVTime(now),
        chassis: userChassis,
        voltage: v.toFixed(2),
        current: parseFloat(tel?.Current ?? tel?.current_amps ?? 0).toFixed(2),
        temperature: temp.toFixed(1),
        rpm: Math.round(tel?.motor_rpm ?? 0),
        ambient_temp: parseFloat(tel?.ambient_temp ?? 25.0).toFixed(1),
        ambient_humidity: parseFloat(tel?.ambient_humidity ?? 50.0).toFixed(0),
        status: currentLabel,
        faultClass: currentClass
      };

      const logDocRef = doc(db, "users", currentUser.uid, "telemetry_logs", logDocId);
      setDoc(logDocRef, record, { merge: true }).catch((e) =>
        console.error("Error logging 60s telemetry:", e)
      );
    }, 60000);

    return () => clearInterval(timer);
  }, [currentUser, isDriverReady, userChassis]);

  // Fault Transition & Recovery State Logger
  useEffect(() => {
    if (!agentResult || !isDriverReady || !userChassis) return;

    const diagnosis = agentResult.diagnosis;
    if (!diagnosis) return;

    const currentActiveClasses = (diagnosis.fault_classes || (diagnosis.fault_class !== 0 ? [diagnosis.fault_class] : []))
      .filter((c) => c !== 0)
      .sort((a, b) => a - b);

    const currentCount = currentActiveClasses.length;
    const currentSignature = currentActiveClasses.join("_");

    const tel = latestTelemetryRef.current;
    const v = parseFloat(tel?.Voltage ?? tel?.bus_voltage ?? 0);
    const temp = parseFloat(tel?.Temperature ?? tel?.motor_temp ?? 0);

    if (v <= 0.5 && temp <= 1.0) return;
    if (lastProcessedSignatureRef.current === currentSignature) return;

    const lastEvent = faultHistory.length > 0 ? faultHistory[0] : null;
    if (lastEvent && (lastEvent.signature ?? "") === currentSignature && (Date.now() - (lastEvent.timestampRaw || 0) < 15000)) {
      lastProcessedSignatureRef.current = currentSignature;
      return;
    }

    let prevActiveClasses = [];
    if (lastEvent) {
      if (lastEvent.eventType === "RECOVERY_NORMAL") {
        prevActiveClasses = [];
      } else if (Array.isArray(lastEvent.faultClasses)) {
        prevActiveClasses = lastEvent.faultClasses.filter((c) => c !== 0).sort((a, b) => a - b);
      } else if (lastEvent.faultClass && lastEvent.faultClass !== 0) {
        prevActiveClasses = [lastEvent.faultClass];
      }
    }

    const prevCount = prevActiveClasses.length;
    const prevSignature = prevActiveClasses.join("_");

    if (currentSignature !== prevSignature) {
      const prevSet = new Set(prevActiveClasses);
      const currSet = new Set(currentActiveClasses);

      const addedClasses = currentActiveClasses.filter((c) => !prevSet.has(c));
      const clearedClasses = prevActiveClasses.filter((c) => !currSet.has(c));

      const addedNames = addedClasses.map((c) => FAULT_NAMES[c] || `Fault ${c}`);
      const clearedNames = clearedClasses.map((c) => FAULT_NAMES[c] || `Fault ${c}`);
      const activeNames = currentActiveClasses.map((c) => FAULT_NAMES[c] || `Fault ${c}`);

      let eventType = "";
      let transitionLabel = "";

      if (prevCount === 0 && currentCount > 0) {
        eventType = "FAULT_INCEPTION";
        transitionLabel = `Initial Fault Inception (${currentCount} Active): Detected ${activeNames.join(" & ")}`;
      } else if (currentCount === 0 && prevCount > 0) {
        eventType = "RECOVERY_NORMAL";
        transitionLabel = `Restored to Safe Operation: Cleared ${clearedNames.join(" & ")}. Safe to drive.`;
      } else if (currentCount > prevCount) {
        eventType = "FAULT_ESCALATED";
        transitionLabel = `Faults Increased (${prevCount} → ${currentCount}): Added ${addedNames.join(" & ")}. Active: ${activeNames.join(" & ")}`;
      } else if (currentCount < prevCount && currentCount > 0) {
        eventType = "FAULT_DEESCALATED";
        transitionLabel = `Faults Decreased (${prevCount} → ${currentCount}): Cleared ${clearedNames.join(" & ")}. Active: ${activeNames.join(" & ")}`;
      } else {
        eventType = "FAULT_TRANSITION";
        transitionLabel = `Fault Shifted: Cleared ${clearedNames.join(" & ")}, Added ${addedNames.join(" & ")}. Active: ${activeNames.join(" & ")}`;
      }

      lastProcessedSignatureRef.current = currentSignature;

      const now = new Date();
      const timeBucket = Math.floor(now.getTime() / 15000);
      const docId = `EVT_${userChassis}_${eventType}_${currentSignature || "SAFE"}_${timeBucket}`;

      const record = {
        timestampRaw: now.getTime(),
        date: formatEVDate(now),
        time: formatEVTime(now),
        eventType: eventType,
        signature: currentSignature,
        chassis: userChassis,
        faultCount: currentCount,
        prevCount: prevCount,
        faultClass: diagnosis.fault_class,
        faultClasses: currentActiveClasses,
        addedFaults: addedNames,
        clearedFaults: clearedNames,
        activeFaults: activeNames,
        label: transitionLabel,
        subsystem: diagnosis.affected_subsystem || "Main Powertrain",
        voltage: v.toFixed(2),
        current: parseFloat(tel?.Current ?? tel?.current_amps ?? 0).toFixed(2),
        temp: temp.toFixed(1),
        rpm: Math.round(tel?.motor_rpm ?? 0),
        ambient_temp: parseFloat(tel?.ambient_temp ?? 25.0).toFixed(1),
        ambient_humidity: parseFloat(tel?.ambient_humidity ?? 50.0).toFixed(0)
      };

      const docRef = doc(db, "users", currentUser.uid, "fault_history", docId);
      setDoc(docRef, record, { merge: true }).catch((e) =>
        console.error("Error logging state transition:", e)
      );
    }
  }, [agentResult, currentUser, isDriverReady, userChassis, faultHistory]);

  const updateRollingHistory = (newTel) => {
    const timeStr = formatEVTime(new Date());
    setHistory((prev) => {
      const point = {
        time: timeStr,
        voltage: parseFloat(newTel.Voltage ?? newTel.bus_voltage ?? 0).toFixed(2),
        current: parseFloat(newTel.Current ?? newTel.current_amps ?? 0).toFixed(2),
        temperature: parseFloat(newTel.Temperature ?? newTel.motor_temp ?? 0).toFixed(1),
        rpm: Math.round(newTel.motor_rpm ?? 0)
      };
      return [...prev, point].slice(-20);
    });
  };

  // Co-Pilot Voice playback: Speaks on fault trigger AND speaks on safe recovery
  useEffect(() => {
    if (isAdmin || isVoiceMuted || !agentResult) return;

    const diagnosis = agentResult.diagnosis;
    if (!diagnosis) return;

    const activeClasses = (diagnosis.fault_classes || (diagnosis.fault_class !== 0 ? [diagnosis.fault_class] : []))
      .filter((c) => c !== 0)
      .sort((a, b) => a - b);

    const currentSignature = activeClasses.length === 0 ? "SAFE" : activeClasses.join("_");
    const script = agentResult?.outreach?.voice_script;

    if (!script) return;

    if (currentSignature === "SAFE") {
      if (!hasSpokenInitialGreetingRef.current) {
        speakText(script);
        hasSpokenInitialGreetingRef.current = true;
        lastSpokenSignatureRef.current = "SAFE";
        return;
      }
      if (lastSpokenSignatureRef.current !== null && lastSpokenSignatureRef.current !== "SAFE") {
        speakText(script);
        lastSpokenSignatureRef.current = "SAFE";
        return;
      }
      return;
    }

    if (currentSignature !== lastSpokenSignatureRef.current) {
      speakText(script);
      lastSpokenSignatureRef.current = currentSignature;
    }
  }, [agentResult, isVoiceMuted, isAdmin, speakText]);

  // Direct Real-Time Firebase RTDB Listener — streams live ESP32 data at full Firebase speed
  useEffect(() => {
    if (!isDriverReady) return;

    let isCleanedUp = false;
    lastRtdbPushAtRef.current = 0;
    const liveRef = rtdbRef(rtdb, LIVE_RTDB_PATH);

    const unsubscribe = onValue(
      liveRef,
      (snapshot) => {
        if (isCleanedUp) return;
        const val = snapshot.val();
        if (!val || typeof val !== "object") return;

        // Ignore live RTDB pushes while a 10-second demo simulation override is active
        if (isSimulatingRef.current) return;

        const lowerMap = {};
        Object.keys(val).forEach((k) => {
          lowerMap[k.toLowerCase()] = val[k];
        });

        const vRaw = lowerMap.voltage ?? lowerMap.bus_voltage;
        if (vRaw === undefined || vRaw === null || Number.isNaN(parseFloat(vRaw))) return;

        const toNum = (v, fallback) => {
          const n = parseFloat(v);
          return Number.isFinite(n) ? n : fallback;
        };

        const normalized = {
          Voltage: toNum(vRaw, 0.0),
          Current: toNum(lowerMap.current ?? lowerMap.current_amps, 0.0),
          Temperature: toNum(lowerMap.temperature ?? lowerMap.temp ?? lowerMap.motor_temp, 0.0),
          motor_rpm: toNum(lowerMap.motor_rpm ?? lowerMap.rpm, 0.0),
          ambient_temp: toNum(lowerMap.ambient_temp, 25.0),
          ambient_humidity: toNum(lowerMap.ambient_humidity, 50.0),
          vibration_x: toNum(lowerMap.vibration_x, 0.05),
          vibration_y: toNum(lowerMap.vibration_y, 0.08),
          vibration_z: toNum(lowerMap.vibration_z, 9.81),
          chassis: LIVE_ESP32_CHASSIS,
        };

        lastRtdbPushAtRef.current = Date.now();
        setTelemetry(normalized);
        updateRollingHistory(normalized);
        setSource(`FIREBASE_RTDB_REALTIME_${LIVE_ESP32_CHASSIS}`);

        // Trigger immediate ML diagnosis, voice alert script, and Gmail alert to real logged-in email
        const seq = ++diagnoseSeqRef.current;
        fetch(`${API_BASE}/api/diagnose/${encodeURIComponent(userChassis)}`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            ...normalized,
            ownerEmail,
            ownerName,
            userId: userProfile?.userId || currentUser?.uid || "OWN-DEFAULT",
            vehicleModel: userProfile?.vehicleModel || "Nexon EV",
          }),
        })
          .then((res) => (res.ok ? res.json() : null))
          .then((data) => {
            if (isCleanedUp || !data || seq !== diagnoseSeqRef.current) return;
            if (data.is_simulating) return;
            if (data.agent_result) setAgentResult(data.agent_result);
          })
          .catch((err) => {
            console.warn("Realtime diagnose request failed:", err);
          });
      },
      (error) => {
        lastRtdbPushAtRef.current = 0;
        console.warn(`Firebase RTDB listener error for ${LIVE_RTDB_PATH}:`, error);
      }
    );

    return () => {
      isCleanedUp = true;
      lastRtdbPushAtRef.current = 0;
      unsubscribe();
    };
  }, [isDriverReady, userChassis, ownerEmail, ownerName, userProfile?.userId, userProfile?.vehicleModel, currentUser?.uid]);

  // WebSocket Live Stream per Chassis (automatic 1s backup + simulation sync)
  useEffect(() => {
    if (!isDriverReady || !userChassis) return;

    let ws = null;
    let fallbackInterval = null;
    let isCleanedUp = false;
    lastProcessedSignatureRef.current = null;

    const encodedChassis = encodeURIComponent(userChassis);
    const ownerQuery = ownerEmail
      ? `?email=${encodeURIComponent(ownerEmail)}&fullName=${encodeURIComponent(ownerName)}`
      : "";
    const wsProtocol = API_BASE.startsWith("https") ? "wss" : "ws";
    const cleanHost = API_BASE.replace(/^https?:\/\//, "");
    const chassisWsUrl = `${wsProtocol}://${cleanHost}/ws/telemetry/${encodedChassis}${ownerQuery}`;

    const applyIncomingData = (data) => {
      if (isCleanedUp) return;
      const incomingSim = typeof data.is_simulating === "boolean" ? data.is_simulating : false;
      const wasSimulating = isSimulatingRef.current;

      if (typeof data.is_simulating === "boolean") {
        // Ignore stale false frames right after triggering a simulation
        if (!data.is_simulating && Date.now() < simStartingUntilRef.current) {
          return;
        }
        isSimulatingRef.current = data.is_simulating;
        setIsSimulating(data.is_simulating);
        if (!data.is_simulating && countdownIntervalRef.current) {
          clearInterval(countdownIntervalRef.current);
          countdownIntervalRef.current = null;
          setSimulationCountdown(0);
        }
      }

      // Let direct RTDB onValue drive updates immediately; WS fills in automatically whenever idle/fallback/simulating
      if (!incomingSim && !wasSimulating && Date.now() - lastRtdbPushAtRef.current < 1500) {
        return;
      }

      if (data.telemetry) {
        setTelemetry(data.telemetry);
        updateRollingHistory(data.telemetry);
      }
      if (data.agent_result) setAgentResult(data.agent_result);
      if (data.source) setSource(data.source);
    };

    const connect = () => {
      try {
        ws = new WebSocket(chassisWsUrl);
        ws.onopen = () => {
          if (isCleanedUp) return;
          if (fallbackInterval) {
            clearInterval(fallbackInterval);
            fallbackInterval = null;
          }
          if (Date.now() - lastRtdbPushAtRef.current >= 1500) {
            setSource(`LIVE_WS_${userChassis}`);
          }
        };
        ws.onmessage = (event) => {
          if (isCleanedUp) return;
          try {
            const data = JSON.parse(event.data);
            applyIncomingData(data);
          } catch (parseErr) {
            console.error("Invalid telemetry WebSocket payload:", parseErr);
          }
        };
        ws.onerror = () => {
          if (isCleanedUp) return;
          setSource("POLLING_FALLBACK");
        };
        ws.onclose = () => {
          if (isCleanedUp) return;
          setSource("POLLING_FALLBACK");
          if (!fallbackInterval) fallbackInterval = setInterval(fetchLatest, 1000);
        };
      } catch {
        if (isCleanedUp) return;
        setSource("POLLING_FALLBACK");
        fallbackInterval = setInterval(fetchLatest, 1000);
      }
    };

    const fetchLatest = async () => {
      if (isCleanedUp) return;
      try {
        const res = await fetch(`${API_BASE}/api/state/latest/${encodedChassis}${ownerQuery}`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        applyIncomingData(data);
      } catch {
        if (!isCleanedUp) setSource("DISCONNECTED");
      }
    };

    // Fetch latest live snapshot immediately on login while RTDB/WS streams connect
    fetchLatest();
    connect();

    return () => {
      isCleanedUp = true;
      if (ws) ws.close(1000, `User closed session (${userChassis})`);
      if (fallbackInterval) clearInterval(fallbackInterval);
      if (countdownIntervalRef.current) {
        clearInterval(countdownIntervalRef.current);
        countdownIntervalRef.current = null;
      }
      if (typeof window !== "undefined" && window.speechSynthesis) {
        window.speechSynthesis.cancel();
      }
      hasSpokenInitialGreetingRef.current = false;
      lastSpokenSignatureRef.current = null;
      lastProcessedSignatureRef.current = null;
    };
  }, [isDriverReady, userChassis, ownerEmail, ownerName]);

  // 10-Second Countdown Simulation Trigger
  const triggerSimulation = async (faultClass) => {
    if (!userChassis) return;

    if (countdownIntervalRef.current) {
      clearInterval(countdownIntervalRef.current);
    }

    simStartingUntilRef.current = Date.now() + 2000;
    isSimulatingRef.current = true;
    setIsSimulating(true);
    setSimulationCountdown(10);

    countdownIntervalRef.current = setInterval(() => {
      setSimulationCountdown((prev) => {
        if (prev <= 1) {
          clearInterval(countdownIntervalRef.current);
          countdownIntervalRef.current = null;
          isSimulatingRef.current = false;
          setIsSimulating(false);
          // Automatically snap back to live Firebase RTDB without requiring manual reset
          const ownerQuery = ownerEmail
            ? `?email=${encodeURIComponent(ownerEmail)}&fullName=${encodeURIComponent(ownerName)}`
            : "";
          fetch(`${API_BASE}/api/state/latest/${encodeURIComponent(userChassis)}${ownerQuery}`)
            .then((r) => (r.ok ? r.json() : null))
            .then((latestData) => {
              if (!latestData) return;
              if (latestData.telemetry) {
                setTelemetry(latestData.telemetry);
                updateRollingHistory(latestData.telemetry);
              }
              if (latestData.agent_result) setAgentResult(latestData.agent_result);
              if (latestData.source) setSource(latestData.source);
            })
            .catch(() => {});
          return 0;
        }
        return prev - 1;
      });
    }, 1000);

    try {
      const res = await fetch(`${API_BASE}/api/simulate/${encodeURIComponent(userChassis)}/${faultClass}`, { method: "POST" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      if (data.state) {
        setTelemetry(data.state.telemetry);
        setAgentResult(data.state.agent_result);
        setSource(data.state.source);
        updateRollingHistory(data.state.telemetry);
      }
    } catch (e) {
      console.error(`Simulation trigger failed for ${userChassis}:`, e);
      simStartingUntilRef.current = 0;
      setIsSimulating(false);
      setSimulationCountdown(0);
      if (countdownIntervalRef.current) {
        clearInterval(countdownIntervalRef.current);
        countdownIntervalRef.current = null;
      }
    }
  };

  const resetSimulation = async () => {
    if (!userChassis) return;
    simStartingUntilRef.current = 0;
    isSimulatingRef.current = false;
    lastRtdbPushAtRef.current = 0;
    if (countdownIntervalRef.current) {
      clearInterval(countdownIntervalRef.current);
      countdownIntervalRef.current = null;
    }
    setIsSimulating(false);
    setSimulationCountdown(0);

    try {
      const res = await fetch(`${API_BASE}/api/simulate/${encodeURIComponent(userChassis)}/reset`, { method: "POST" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      // Immediately pull latest live RTDB snapshot & diagnosis after clearing simulation
      const ownerQuery = ownerEmail
        ? `?email=${encodeURIComponent(ownerEmail)}&fullName=${encodeURIComponent(ownerName)}`
        : "";
      const latestRes = await fetch(`${API_BASE}/api/state/latest/${encodeURIComponent(userChassis)}${ownerQuery}`);
      if (latestRes.ok) {
        const latestData = await latestRes.json();
        if (latestData.telemetry) {
          setTelemetry(latestData.telemetry);
          updateRollingHistory(latestData.telemetry);
        }
        if (latestData.agent_result) setAgentResult(latestData.agent_result);
        if (latestData.source) setSource(latestData.source);
      }
    } catch (e) {
      console.error("Reset simulation error:", e);
    }
  };

  return (
    <TelemetryContext.Provider value={{
      telemetry,
      agentResult,
      source,
      history,
      faultHistory,
      telemetryLogs,
      isSimulating,
      simulationCountdown,
      triggerSimulation,
      resetSimulation,
      isVoiceMuted,
      toggleVoiceMute,
      speakText
    }}>
      {children}
    </TelemetryContext.Provider>
  );
}

export const useTelemetry = () => useContext(TelemetryContext) || defaultContextValue;