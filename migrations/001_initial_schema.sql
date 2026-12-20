-- 001_initial_schema.sql
-- Normalized relational schema for EventSync - Live Workshop Check-In

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username VARCHAR(40) NOT NULL UNIQUE,
    password_hash VARCHAR(255) NOT NULL,
    role VARCHAR(20) NOT NULL CHECK (role IN ('participant', 'volunteer', 'organizer')),
    display_name VARCHAR(80) NOT NULL,
    synthetic_student_id VARCHAR(32) UNIQUE,
    department VARCHAR(40),
    batch VARCHAR(20),
    is_active BOOLEAN NOT NULL DEFAULT 1,
    created_at DATETIME NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code VARCHAR(24) NOT NULL UNIQUE,
    title VARCHAR(120) NOT NULL,
    track VARCHAR(60) NOT NULL DEFAULT 'General',
    venue VARCHAR(80) NOT NULL DEFAULT 'Main Auditorium',
    status VARCHAR(20) NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    created_by_id INTEGER REFERENCES users(id),
    created_at DATETIME NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    code VARCHAR(24) NOT NULL UNIQUE,
    title VARCHAR(120) NOT NULL,
    room VARCHAR(60) NOT NULL DEFAULT 'Lab 101',
    starts_at DATETIME NOT NULL,
    ends_at DATETIME NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'open' CHECK (status IN ('scheduled', 'open', 'closed')),
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    CHECK (ends_at > starts_at)
);

CREATE INDEX IF NOT EXISTS ix_sessions_event_id ON sessions(event_id);

CREATE TABLE IF NOT EXISTS capacities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL UNIQUE REFERENCES sessions(id) ON DELETE CASCADE,
    max_seats INTEGER NOT NULL CHECK (max_seats >= 1),
    checked_in_count INTEGER NOT NULL DEFAULT 0 CHECK (checked_in_count >= 0 AND checked_in_count <= max_seats),
    updated_at DATETIME NOT NULL
);

CREATE TABLE IF NOT EXISTS participant_codes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code VARCHAR(32) NOT NULL UNIQUE,
    event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    student_ref VARCHAR(32) NOT NULL,
    display_alias VARCHAR(64) NOT NULL,
    department VARCHAR(40) NOT NULL DEFAULT 'CSE',
    batch VARCHAR(20) NOT NULL DEFAULT '2026',
    status VARCHAR(20) NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked')),
    issued_at DATETIME NOT NULL,
    expires_at DATETIME NOT NULL,
    issued_by_id INTEGER REFERENCES users(id)
);

CREATE INDEX IF NOT EXISTS ix_participant_codes_event_id ON participant_codes(event_id);
CREATE INDEX IF NOT EXISTS ix_participant_codes_student_ref ON participant_codes(student_ref);
CREATE INDEX IF NOT EXISTS ix_participant_codes_expires_at ON participant_codes(expires_at);

CREATE TABLE IF NOT EXISTS checkins (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    checkin_ref VARCHAR(32) NOT NULL UNIQUE,
    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    participant_code_id INTEGER NOT NULL REFERENCES participant_codes(id) ON DELETE RESTRICT,
    student_ref VARCHAR(32) NOT NULL,
    checked_in_by_id INTEGER NOT NULL REFERENCES users(id),
    kiosk_label VARCHAR(40) NOT NULL DEFAULT 'Kiosk-Web',
    idempotency_key VARCHAR(64) NOT NULL UNIQUE,
    checked_in_at DATETIME NOT NULL,
    CONSTRAINT uq_checkin_session_code UNIQUE (session_id, participant_code_id),
    CONSTRAINT uq_checkin_session_student UNIQUE (session_id, student_ref)
);

CREATE INDEX IF NOT EXISTS ix_checkins_session_id ON checkins(session_id);
CREATE INDEX IF NOT EXISTS ix_checkins_checked_in_at ON checkins(checked_in_at);

CREATE TABLE IF NOT EXISTS idempotency_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key VARCHAR(64) NOT NULL UNIQUE,
    endpoint VARCHAR(80) NOT NULL,
    actor_id INTEGER NOT NULL REFERENCES users(id),
    request_hash VARCHAR(64) NOT NULL,
    status_code INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    created_at DATETIME NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at DATETIME NOT NULL,
    action VARCHAR(60) NOT NULL,
    actor_username VARCHAR(40) NOT NULL,
    actor_role VARCHAR(20) NOT NULL,
    entity_type VARCHAR(40) NOT NULL,
    entity_id VARCHAR(64) NOT NULL,
    old_state TEXT,
    new_state TEXT,
    result VARCHAR(20) NOT NULL CHECK (result IN ('accepted', 'rejected')),
    reason VARCHAR(255)
);

CREATE INDEX IF NOT EXISTS ix_audit_occurred_at ON audit_entries(occurred_at);
CREATE INDEX IF NOT EXISTS ix_audit_entity ON audit_entries(entity_type, entity_id);
