from flask import Flask, request, jsonify
import re, time
import pyodbc
from urllib.parse import quote_plus
from langchain.chat_models import AzureChatOpenAI
from langchain.schema import HumanMessage, SystemMessage

app = Flask(__name__)

# =========================
# 🔐 CONFIG (use env vars in prod)
# =========================
DB_USERNAME = "confitechsql"
DB_PASSWORD = "Ganges@123"
DB_SERVER   = "confitechsql.database.windows.net"
DB_NAME     = "confitechsql"

OPENAI_API_KEY = "32obHSutgHYfCst8XyDi2vKUv0VcWnV7wfznAGMQIl3njYHU1wJIJQQJ99BDACHYHv6XJ3w3AAAAACOGAimG"
AZURE_OPENAI_ENDPOINT   = "https://sauga-m9v6tumo-eastus2.cognitiveservices.azure.com/"
AZURE_OPENAI_MODEL      = "gpt-35-turbo"      # your deployment name
AZURE_OPENAI_API_VERSION= "2024-12-01-preview"

# =========================
# 🧠 LLM helpers
# =========================
def make_llm(temp=0.0):
    return AzureChatOpenAI(
        openai_api_key=OPENAI_API_KEY,
        azure_endpoint=AZURE_OPENAI_ENDPOINT,
        deployment_name=AZURE_OPENAI_MODEL,
        openai_api_version=AZURE_OPENAI_API_VERSION,
        temperature=temp,
    )

def llm_classify_specialization(problem_text: str) -> str:
    llm = make_llm(0.0)
    sys = SystemMessage(content=(
        "You classify patient problems to ONE medical specialization from this fixed list:\n"
        "General Physician, Cardiologist, Dermatologist, Orthopedic, Neurologist, ENT, Gynecologist, "
        "Gastroenterologist, Psychiatrist, Pulmonologist, Ophthalmologist, Dentist, Endocrinologist, "
        "Urologist, Nephrologist, Pediatrician, Rheumatologist, Oncologist.\n"
        "Return only the specialization text, nothing else."
    ))
    usr = HumanMessage(content=f"Problem: {problem_text}")
    resp = llm([sys, usr]).content.strip()
    return resp

def llm_pick_best_slot(preference: str, available_slots_text: str) -> str:
    """
    Given user's free-text time preference and a doctor's available_slots string,
    pick one slot verbatim from available_slots_text or return 'none' if no match.
    """
    llm = make_llm(0.0)
    sys = SystemMessage(content=(
        "You act as a strict slot selector. From the doctor's 'available_slots' text, "
        "choose ONE exact slot that best matches the user's preference. "
        "If none fits, return exactly: none"
    ))
    usr = HumanMessage(content=f"Preference: {preference}\nAvailable: {available_slots_text}")
    out = llm([sys, usr]).content.strip()
    return out

# =========================
# 🗄️ DB helpers
# =========================
def get_db_connection():
    conn_str = (
        "DRIVER={ODBC Driver 18 for SQL Server};"
        f"SERVER=tcp:{DB_SERVER},1433;"
        f"DATABASE={DB_NAME};"
        f"UID={DB_USERNAME};"
        f"PWD={DB_PASSWORD};"
        "Encrypt=yes;TrustServerCertificate=no;Connection Timeout=30;"
    )
    return pyodbc.connect(conn_str)

def fetch_doctors_by_specialization(spec: str):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("""
        SELECT id, doctor_name, specialization, available_slots
        FROM Doctors
        WHERE specialization = ?
    """, spec)
    rows = cur.fetchall()
    conn.close()
    return [
        {
            "doctor_id": r[0],
            "doctor_name": r[1],
            "specialization": r[2],
            "available_slots": r[3],
        } for r in rows
    ]

def insert_appointment(patient_name, phone, doctor_name, slot):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO Appointments (patient_name, phone, doctor_name, slot)
        VALUES (?, ?, ?, ?)
    """, (patient_name, phone, doctor_name, slot))
    conn.commit()
    conn.close()

# =========================
# 💬 Minimal in-memory dialog state
# =========================
# WARNING: for demo/dev only. Use Redis/DB in production and add auth.
SESSIONS = {}
SESSION_TTL_SEC = 60 * 20  # 20 minutes

def now() -> float:
    return time.time()

def get_state(session_id: str):
    s = SESSIONS.get(session_id)
    if not s or now() - s["last"] > SESSION_TTL_SEC:
        SESSIONS[session_id] = {
            "stage": "collect_name",
            "data": {},
            "last": now()
        }
    else:
        SESSIONS[session_id]["last"] = now()
    return SESSIONS[session_id]

PHONE_RE = re.compile(r"^\+?\d{10,13}$")

# =========================
# 🚦 Conversation flow
# =========================
@app.route("/chat", methods=["POST"])
def chat():
    """
    Request JSON:
      {
        "session_id": "abc123",     # required
        "message": "hi i need..."   # user utterance for this turn
      }

    Response JSON (always includes next prompt or final confirmation):
      {
        "stage": "<current_stage>",
        "reply": "<text to show user>",
        "context": {...}            # current collected data
      }
    """
    payload = request.get_json(force=True)
    session_id = payload.get("session_id")
    user_msg   = (payload.get("message") or "").strip()

    if not session_id:
        return jsonify({"error": "session_id is required"}), 400
    st = get_state(session_id)
    stage = st["stage"]
    data  = st["data"]

    # Helper to respond
    def respond(stage_name, text):
        st["stage"] = stage_name
        return jsonify({"stage": stage_name, "reply": text, "context": data})

    # ---- STAGE MACHINE ----
    if stage == "collect_name":
        if not user_msg:
            return respond("collect_name", "Hi! I can help you book a doctor. What is your full name?")
        data["patient_name"] = user_msg
        return respond("collect_phone", f"Thanks {data['patient_name']}! Please share your phone number (10–13 digits, can include + country code).")

    if stage == "collect_phone":
        if not PHONE_RE.match(user_msg):
            return respond("collect_phone", "That doesn’t look like a valid phone number. Please enter 10–13 digits (you can add +country code).")
        data["phone"] = user_msg
        return respond("collect_problem", "Got it ✅. Briefly describe your health concern (e.g., 'chest pain for 2 days', 'skin rash', 'knee pain').")

    if stage == "collect_problem":
        if len(user_msg) < 5:
            return respond("collect_problem", "Could you add a bit more detail about the problem?")
        data["problem"] = user_msg

        # Classify specialization
        try:
            spec = llm_classify_specialization(data["problem"])
        except Exception as e:
            return respond("collect_problem", f"Sorry, I couldn’t understand that yet ({e}). Please rephrase your problem.")
        data["specialization"] = spec

        # Fetch doctors
        doctors = fetch_doctors_by_specialization(spec)
        data["doctors"] = doctors

        if not doctors:
            st["stage"] = "collect_problem"  # stay here so user can rephrase
            return jsonify({
                "stage": "collect_problem",
                "reply": f"I’d suggest a **{spec}**, but I don’t see any doctors for that specialty right now. "
                         f"You can rephrase your problem or try a different concern.",
                "context": data
            })

        # Present options
        numbered = "\n".join([f"{i+1}. {d['doctor_name']} — {d['available_slots']}"
                              for i, d in enumerate(doctors)])
        return respond(
            "collect_time_preference",
            f"I recommend a **{spec}**. Here are available doctors:\n{numbered}\n\n"
            f"When would you prefer the appointment? (e.g., 'Monday evening', 'tomorrow 3pm'). "
            f"You can also reply with a number to pick a doctor first."
        )

    if stage == "collect_time_preference":
        doctors = data.get("doctors", [])
        # If user sent a number, set doctor first
        chosen_idx = None
        if user_msg.isdigit():
            i = int(user_msg) - 1
            if 0 <= i < len(doctors):
                chosen_idx = i
        if chosen_idx is not None:
            data["chosen_doctor"] = doctors[chosen_idx]
            return respond(
                "collect_time_preference_after_doctor",
                f"Great choice: **{data['chosen_doctor']['doctor_name']}**.\n"
                f"Your time preference? (e.g., 'next Tuesday afternoon')."
            )

        # No doctor chosen yet: store preference then ask for doctor
        data["time_preference"] = user_msg
        numbered = "\n".join([f"{i+1}. {d['doctor_name']} — {d['available_slots']}"
                              for i, d in enumerate(doctors)])
        return respond(
            "select_doctor",
            f"Noted preference: *{data['time_preference']}*.\nPick a doctor number:\n{numbered}"
        )

    if stage == "collect_time_preference_after_doctor":
        data["time_preference"] = user_msg
        return respond(
            "confirm_slot",
            "Thanks! I’ll match your preference with the doctor’s slots."
        )

    if stage == "select_doctor":
        doctors = data.get("doctors", [])
        if not user_msg.isdigit():
            numbered = "\n".join([f"{i+1}. {d['doctor_name']} — {d['available_slots']}"
                                  for i, d in enumerate(doctors)])
            return respond("select_doctor", f"Please reply with a number:\n{numbered}")
        i = int(user_msg) - 1
        if not (0 <= i < len(doctors)):
            return respond("select_doctor", "That number is out of range. Try again.")
        data["chosen_doctor"] = doctors[i]
        return respond("confirm_slot", "Great! Matching your time preference with the doctor’s slots...")

    if stage == "confirm_slot":
        pref = data.get("time_preference", "")
        doc  = data.get("chosen_doctor")
        if not doc:
            # Fallback: pick first doctor if none set (shouldn’t happen)
            docs = data.get("doctors", [])
            if not docs:
                st["stage"] = "collect_problem"
                return respond("collect_problem", "Let’s start over. What’s your health concern?")
            data["chosen_doctor"] = docs[0]
            doc = data["chosen_doctor"]

        # Ask LLM to pick a specific slot string from available_slots
        try:
            picked = llm_pick_best_slot(pref or "", doc["available_slots"])
        except Exception as e:
            picked = "none"

        if picked.lower() == "none":
            # Offer raw slots to choose
            return respond(
                "choose_exact_slot",
                f"I couldn’t match *{pref}* to the doctor’s availability.\n"
                f"Please pick one from: {doc['available_slots']}"
            )

        data["chosen_slot"] = picked
        return respond(
            "final_confirm",
            f"Please confirm: Book **{doc['doctor_name']} ({doc['specialization']})** at **{picked}** "
            f"for **{data['patient_name']}** ({data['phone']})?\nReply **yes** to confirm or **no** to change."
        )

    if stage == "choose_exact_slot":
        # Trust user to paste/type a slot string contained in available slots
        doc = data["chosen_doctor"]
        user_slot = user_msg.strip()
        if user_slot.lower() in ("cancel", "no"):
            # restart time preference
            return respond("collect_time_preference_after_doctor", "No problem. What time works for you?")
        # Optional sanity: check substring presence
        if user_slot not in (doc.get("available_slots") or ""):
            return respond("choose_exact_slot", f"Please choose a slot exactly from: {doc['available_slots']}")
        data["chosen_slot"] = user_slot
        return respond(
            "final_confirm",
            f"Confirm booking **{doc['doctor_name']}** at **{user_slot}**?\nReply **yes** or **no**."
        )

    if stage == "final_confirm":
        if user_msg.lower() in ("yes", "y", "confirm", "book"):
            try:
                insert_appointment(
                    data["patient_name"],
                    data["phone"],
                    data["chosen_doctor"]["doctor_name"],
                    data["chosen_slot"]
                )
            except Exception as e:
                return respond("final_confirm", f"Sorry, booking failed: {e}. Reply **yes** to retry or **no** to cancel.")
            # Reset session to allow new booking
            success_msg = (
                f"🎉 Booked! {data['patient_name']} with {data['chosen_doctor']['doctor_name']} "
                f"at {data['chosen_slot']}. You’ll receive a confirmation shortly."
            )
            SESSIONS.pop(session_id, None)
            return jsonify({"stage": "done", "reply": success_msg, "context": {}})
        else:
            # Let user adjust preference again
            return respond("collect_time_preference_after_doctor", "Okay, no booking made. What time works better?")

    # Fallback (shouldn’t hit)
    st["stage"] = "collect_name"
    return jsonify({"stage": "collect_name", "reply": "Let’s start over — what is your name?", "context": {}})

# Simple health & connection checks
@app.route("/")
def home():
    return "✅ Conversational Doctor Booking Bot is running."

@app.route("/testdb")
def testdb():
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT GETDATE()")
        t = cur.fetchone()[0]
        conn.close()
        return f"DB OK: {t}"
    except Exception as e:
        return f"DB ERROR: {e}", 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)






