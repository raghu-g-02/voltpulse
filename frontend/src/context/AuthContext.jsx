import React, { createContext, useContext, useState, useEffect } from "react";
import { 
  createUserWithEmailAndPassword, 
  signInWithEmailAndPassword, 
  signOut, 
  onAuthStateChanged,
  updateEmail,
  updatePassword
} from "firebase/auth";
import { doc, setDoc, getDoc, updateDoc, collection, query, where, getDocs } from "firebase/firestore";
import { auth, db } from "../firebase";

const AuthContext = createContext();

const rawApiBase = import.meta.env.VITE_API_BASE || "http://localhost:8000";
const API_BASE = rawApiBase.replace(/\/$/, "");

const DEFAULT_LIVE_CHASSIS = "MAT612089N1A23456";

export function AuthProvider({ children }) {
  const [currentUser, setCurrentUser] = useState(null);
  const [userProfile, setUserProfile] = useState(null);
  const [userRole, setUserRole] = useState(null);
  const [loading, setLoading] = useState(true);

  const generateUniqueId = (prefix) => {
    return `${prefix}-${Math.random().toString(36).substring(2, 8).toUpperCase()}`;
  };

  const signup = async (email, password, role = "user", extraData = {}) => {
    const userCredential = await createUserWithEmailAndPassword(auth, email, password);
    const user = userCredential.user;

    let profile;

    if (role === "admin") {
      profile = {
        uid: user.uid,
        userId: generateUniqueId("MFG"),
        email: user.email,
        companyName: extraData.companyName || extraData.organizationName || "Tata Motors",
        fullName: extraData.fullName || extraData.organizationName || "Fleet Administrator",
        divisionCode: extraData.divisionCode || "PLANT-BLR-01",
        phone: extraData.phone || "",
        role: "admin",
        createdAt: new Date().toISOString()
      };
    } else {
      const chassisClean = (extraData.chassisNumber || DEFAULT_LIVE_CHASSIS).trim().toUpperCase();
      const assignedVehicleId = extraData.vehicleId || `VEH-${chassisClean.slice(-6) || "EV01"}`;

      profile = {
        uid: user.uid,
        userId: generateUniqueId("OWN"),
        email: user.email,
        fullName: extraData.fullName || "Vehicle Owner",
        phone: extraData.phone || "",
        role: "user",
        companyName: extraData.companyName || "Tata Motors",
        vehicleId: assignedVehicleId,
        vehicleModel: extraData.vehicleModel || "Nexon EV",
        chassisNumber: chassisClean,
        calibration: extraData.calibration || null,
        createdAt: new Date().toISOString()
      };
    }

    await setDoc(doc(db, "users", user.uid), profile);
    setUserProfile(profile);
    setUserRole(role);
    return user;
  };

  const updateUserProfileData = async (updatedFields, newPassword = null) => {
    if (!currentUser) return;

    if (updatedFields.chassisNumber !== undefined && userRole === "user") {
      updatedFields.chassisNumber = (updatedFields.chassisNumber || DEFAULT_LIVE_CHASSIS).trim().toUpperCase();
    }

    if (updatedFields.email && updatedFields.email !== currentUser.email) {
      await updateEmail(currentUser, updatedFields.email);
    }

    if (newPassword && newPassword.trim().length >= 6) {
      await updatePassword(currentUser, newPassword.trim());
    }

    const userDocRef = doc(db, "users", currentUser.uid);
    await updateDoc(userDocRef, updatedFields);
    setUserProfile((prev) => ({ ...prev, ...updatedFields }));

    if (userRole === "user") {
      try {
        await fetch(`${API_BASE}/api/session/bind`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            userId: userProfile?.userId || "OWN-DEFAULT",
            vehicleId: updatedFields.vehicleId || userProfile?.vehicleId || "VEH-DEFAULT",
            vehicleModel: updatedFields.vehicleModel || userProfile?.vehicleModel || "Nexon EV",
            email: updatedFields.email || currentUser.email,
            fullName: updatedFields.fullName || userProfile?.fullName || "Vehicle Owner",
            chassisNumber: updatedFields.chassisNumber || userProfile?.chassisNumber || "MAT612089N1A23456",
            calibration: userProfile?.calibration || null,
          })
        });
      } catch (e) {
        console.error("Backend re-bind error:", e);
      }
    }
  };

  const login = async (email, password) => {
    return signInWithEmailAndPassword(auth, email, password);
  };

  const logout = async () => {
    if (typeof window !== "undefined" && window.speechSynthesis) {
      window.speechSynthesis.cancel();
    }
    try {
      await fetch(`${API_BASE}/api/session/unbind`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          chassisNumber: userProfile?.chassisNumber || ""
        })
      });
    } catch (e) {
      console.error("Backend unbind error:", e);
    }
    setUserProfile(null);
    setUserRole(null);
    setCurrentUser(null);
    return signOut(auth);
  };

const normalizeRole = (role) => {
  return String(role || "").trim().toLowerCase() === "admin" ? "admin" : "user";
};

  const syncUserProfile = (profile) => {
    if (!profile) return;
    const role = normalizeRole(profile.role);
    setUserProfile(profile);
    setUserRole(role);
  };

  useEffect(() => {
    const unsubscribe = onAuthStateChanged(auth, async (user) => {
      setCurrentUser(user);
      if (user) {
        try {
          const userDocRef = doc(db, "users", user.uid);
          const docSnap = await getDoc(userDocRef);
          if (docSnap.exists()) {
            const data = docSnap.data();
            const role = normalizeRole(data.role);
            const hydrated =
              role !== "admin" && !data.chassisNumber
                ? { ...data, chassisNumber: DEFAULT_LIVE_CHASSIS }
                : data;
            setUserProfile(hydrated);
            setUserRole(role);
          } else {
            // Account created directly in Firebase Auth without a Firestore profile doc
            const fallbackProfile = {
              uid: user.uid,
              userId: `OWN-${user.uid.slice(0, 6).toUpperCase()}`,
              email: user.email || "",
              fullName: user.displayName || (user.email ? user.email.split("@")[0] : "Vehicle Owner"),
              phone: "",
              role: "user",
              companyName: "Tata Motors",
              vehicleModel: "Nexon EV",
              vehicleId: `VEH-${DEFAULT_LIVE_CHASSIS.slice(-6)}`,
              chassisNumber: DEFAULT_LIVE_CHASSIS,
              calibration: null,
              createdAt: Date.now(),
            };
            setDoc(userDocRef, fallbackProfile, { merge: true }).catch((e) =>
              console.warn("Could not auto-create Firestore user profile:", e)
            );
            setUserProfile(fallbackProfile);
            setUserRole("user");
          }
        } catch (err) {
          console.error("Failed to fetch user profile:", err);
          setUserProfile((prev) => prev || {
            uid: user.uid,
            userId: `OWN-${user.uid.slice(0, 6).toUpperCase()}`,
            email: user.email || "",
            fullName: user.displayName || (user.email ? user.email.split("@")[0] : "Vehicle Owner"),
            role: "user",
            companyName: "Tata Motors",
            vehicleModel: "Nexon EV",
            vehicleId: `VEH-${DEFAULT_LIVE_CHASSIS.slice(-6)}`,
            chassisNumber: DEFAULT_LIVE_CHASSIS,
          });
          setUserRole((prev) => prev || "user");
        }
      } else {
        setUserProfile(null);
        setUserRole(null);
      }
      setLoading(false);
    });

    return unsubscribe;
  }, []);

  return (
    <AuthContext.Provider value={{ 
      currentUser, 
      userProfile, 
      userRole, 
      signup, 
      login, 
      logout, 
      updateUserProfileData,
      syncUserProfile,
      loading 
    }}>
      {!loading && children}
    </AuthContext.Provider>
  );
}

export const useAuth = () => useContext(AuthContext);