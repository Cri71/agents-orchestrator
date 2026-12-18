"""Additive Store schema for validated portable evidence."""

# Scoped evidence is provisioned explicitly. Ordinary Stores still migrate to v5.
SCOPED_EVIDENCE_VERSION = 6

V5 = (
    """CREATE TABLE evidence_observations (
        id TEXT PRIMARY KEY NOT NULL CHECK (length(id) = 64),
        source TEXT NOT NULL CHECK (length(source) = 64),
        uid TEXT NOT NULL CHECK (length(uid) > 0),
        provenance TEXT NOT NULL CHECK (provenance IN ('controlled', 'observational', 'synthetic')),
        source_unit TEXT NOT NULL CHECK (length(source_unit) > 0),
        local_run_id INTEGER UNIQUE REFERENCES runs(id),
        sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
        available_at REAL NOT NULL CHECK (available_at BETWEEN 0 AND 1000000000000),
        received_at REAL NOT NULL CHECK (received_at BETWEEN 0 AND 1000000000000),
        origin_sha256 TEXT CHECK (length(origin_sha256) = 64),
        backend TEXT,
        model TEXT,
        effort TEXT,
        task_category TEXT,
        topology TEXT,
        outcome TEXT NOT NULL CHECK (outcome IN (
            'done', 'partial', 'failed', 'completed', 'task_failure', 'infrastructure_failure',
            'authentication_failure', 'admission_abstention', 'cancelled', 'unknown'
        )),
        payload_json TEXT NOT NULL CHECK (json_valid(payload_json)),
        UNIQUE (source, provenance, uid),
        UNIQUE (source, provenance, source_unit)
    )""",
    """CREATE INDEX idx_evidence_observations_time
       ON evidence_observations(available_at, id)""",
    """CREATE INDEX idx_evidence_observations_profile
       ON evidence_observations(backend, model, effort, available_at, id)""",
    """CREATE TABLE evidence_acceptance (
        observation_id TEXT NOT NULL REFERENCES evidence_observations(id),
        sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
        verdict TEXT NOT NULL CHECK (verdict IN (
            'functional_pass', 'functional_failure', 'integrity_failure',
            'unknown', 'manual_pass', 'manual_failure'
        )),
        available_at REAL NOT NULL CHECK (available_at BETWEEN 0 AND 1000000000000),
        received_at REAL NOT NULL CHECK (received_at BETWEEN 0 AND 1000000000000),
        origin_sha256 TEXT CHECK (length(origin_sha256) = 64),
        payload_json TEXT NOT NULL CHECK (json_valid(payload_json)),
        PRIMARY KEY (observation_id, sha256)
    ) WITHOUT ROWID""",
)
