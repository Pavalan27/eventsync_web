# EventSync - Live Workshop Check-In (SRS 03)

A real-time, multi-user, database-backed **Flask** web application for student workshop registration, short-lived check-in token issuance, atomic seat-capacity enforcement, and live attendance synchronization.

---

## 1. Architecture & Framework Justification (Flask + SSE)

- **Flask + SQLAlchemy (SQLite WAL)**: Flask provides explicit control over request lifecycles, server-side RBAC decorators, transactional boundaries (`BEGIN IMMEDIATE` + atomic conditional SQL `UPDATE`), and streaming responses without heavyweight framework overhead.
- **Server-Sent Events (SSE) (`/api/stream`)**:
  - Attendance boards and volunteer kiosks primarily need **server-to-client live pushes** whenever a check-in, capacity update, or token change commits.
  - SSE runs natively over standard HTTP/1.1 with Flask `stream_with_context`, auto-reconnects via the browser's `EventSource`, emits periodic heartbeats (`heartbeat` events), and pairs with a client-side **Stale / Disconnected** banner if heartbeats stop arriving.
  - Every live UI mutation also reconciles from `/api/summary` so counts always match database truth.

---

## 2. Database Entities & Integrity Guarantees

Normalized schema in `models.py` and `migrations/001_initial_schema.sql`:

1. **`users`**: Authenticated accounts (`participant`, `volunteer`, `organizer`) with bcrypt password hashes and minimal synthetic student attributes (`synthetic_student_id`, `department`, `batch`). No sensitive PII (no Aadhaar, health, financial, or address fields).
2. **`events`**: Top-level workshops (`EVT-2026-A`, etc.).
3. **`sessions`**: Individual workshop sessions linked to an event (`scheduled`, `open`, `closed`).
4. **`capacities`**: 1:1 seat capacity tracker per session enforcing `CHECK (checked_in_count <= max_seats)` and atomic conditional increments (`WHERE checked_in_count < max_seats`).
5. **`participant_codes`**: Short-lived check-in tokens (`CHK-XXXXXX`) with explicit `issued_at`, `expires_at`, and `status` (`active` / `revoked`).
6. **`checkins`**: Accepted check-in records enforcing `UNIQUE(session_id, participant_code_id)` and `UNIQUE(session_id, student_ref)` so repeat scans or renewed tokens can never double-count a student in the same session.
7. **`idempotency_records`**: Stores `(key, actor_id, request_hash, status_code, response_json)` so network retries or double-clicks with the same `Idempotency-Key` replay safely without duplicate writes.
8. **`audit_entries`**: Immutable log recording every **accepted** and **rejected** state change (`occurred_at`, `action`, `actor_username`, `actor_role`, `entity_type`, `entity_id`, `old_state`, `new_state`, `result`, `reason`).

---

## 3. Role-Permission Matrix (Server-Side RBAC)

| Route / Capability | Participant | Volunteer Checker | Event Organizer |
| :--- | :---: | :---: | :---: |
| `/dashboard` & `/api/summary` & `/api/stream` | Yes | Yes | Yes |
| `/participant` (Own pass & check-ins) | Yes | No (`403`) | Yes |
| `POST /api/codes` (Generate code) | Own ID only | No (`403`) | Any synthetic ID |
| `/kiosk` & `POST /api/checkins` | No (`403`) | Yes | Yes |
| `/organizer` (Events, Sessions, Revoke) | No (`403`) | No (`403`) | Yes |
| `/audit` & `/api/audit` | No (`403`) | No (`403`) | Yes |
| `/organizer/export.csv` (Synthetic CSV) | No (`403`) | No (`403`) | Yes |

---

## 4. Clean Environment Setup & Run Instructions

```bash
# 1. Create and activate virtual environment (recommended)
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1

# 2. Install dependencies
pip install -r requirements.txt

# 3. Copy environment template and set a strong SECRET_KEY
copy .env.example .env

# 4. Run SQL schema migrations
python migrations/migrate.py

# 5. Seed synthetic demo data (generates runtime passwords or accepts --demo-pass)
python seed.py

# 6. Run automated test suite
pytest -v

# 7. Start the application
python app.py
```

Open `http://127.0.0.1:5000` in two browser windows (for example, `kiosk_a` in Window 1 and `organizer` or `kiosk_b` in Window 2) to observe live SSE updates, capacity enforcement, and audit logging.

---

## 5. Mentor Checkpoint & Demo Scenarios

- **Two-Browser Live Sync (CP-4)**: Open `/dashboard` in Browser A and `/kiosk` in Browser B. Submit a check-in in Browser B (`CHK-LIVE01` -> `SES-101`); Browser A updates seat occupancy and recent check-ins immediately via SSE and updates `Last update`. Stopping the server triggers the red **Connection Disconnected / Stale Data** banner in Browser A.
- **Expired & Duplicate Edge Cases (CP-5)**:
  - Seeded expired token `CHK-EXP020` (expired 20s ago) returns `409` with exact expiry seconds and logs a `rejected` audit entry.
  - Seeded revoked token `CHK-REV001` returns `409` (`code_revoked`).
  - Resubmitting the same `Idempotency-Key` returns the cached response (`idempotent_replay: true`) with 0 duplicate counts.
  - Submitting a different `Idempotency-Key` for an already checked-in student returns `409` (`duplicate_checkin`).
- **Concurrent Two-Kiosk Race**: Automated test `tests/test_concurrency_idempotency.py` fires simultaneous threads for the same participant and for the last remaining seat, proving `0` double-counted check-ins and exact capacity reconciliation.
