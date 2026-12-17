-- Election-agnostic schema. One database can hold any number of elections (2022 archive,
-- 2027 live, rehearsals). Boundaries are stored per election because they can change.

CREATE TABLE IF NOT EXISTS elections(
  id     TEXT PRIMARY KEY,                       -- e.g. ke2022, ke2027
  name   TEXT NOT NULL,
  year   INTEGER,
  kind   TEXT NOT NULL DEFAULT 'official' CHECK(kind IN ('official','parallel','simulation')),
  status TEXT NOT NULL DEFAULT 'archived',       -- archived | live | rehearsal | ...
  note   TEXT
);

-- The elective seats. level = the geographic level at which one contest is decided.
CREATE TABLE IF NOT EXISTS races(
  election_id TEXT NOT NULL,
  code  TEXT NOT NULL,                           -- president, governor, senator, woman_rep, mp, mca
  name  TEXT NOT NULL,
  level TEXT NOT NULL CHECK(level IN ('national','county','constituency','ward')),
  ord   INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(election_id, code)
);

-- Geography as a tree. path is a materialised path ("/1/15/68/") so a whole subtree is one range scan.
CREATE TABLE IF NOT EXISTS regions(
  id INTEGER PRIMARY KEY,
  election_id TEXT NOT NULL,
  level TEXT NOT NULL CHECK(level IN ('national','county','constituency','ward','station')),
  code  TEXT NOT NULL,
  name  TEXT NOT NULL,
  parent_id INTEGER,
  path  TEXT NOT NULL DEFAULT '',
  registered INTEGER,
  UNIQUE(election_id, level, code)
);
CREATE INDEX IF NOT EXISTS ix_regions_path   ON regions(election_id, path);
CREATE INDEX IF NOT EXISTS ix_regions_parent ON regions(parent_id);
CREATE INDEX IF NOT EXISTS ix_regions_level  ON regions(election_id, level);

CREATE TABLE IF NOT EXISTS parties(
  election_id TEXT NOT NULL,
  abbr TEXT NOT NULL, name TEXT, colour TEXT,
  PRIMARY KEY(election_id, abbr)
);

-- A candidate stands in exactly one contest = (race, contest_region_id).
CREATE TABLE IF NOT EXISTS candidates(
  id INTEGER PRIMARY KEY,
  election_id TEXT NOT NULL,
  race TEXT NOT NULL,
  contest_region_id INTEGER NOT NULL,
  name TEXT NOT NULL,
  party TEXT,
  running_mate TEXT,
  UNIQUE(election_id, race, contest_region_id, name)
);

CREATE TABLE IF NOT EXISTS sources(
  id INTEGER PRIMARY KEY,
  election_id TEXT NOT NULL,
  key TEXT NOT NULL, label TEXT, url TEXT, note TEXT,
  UNIQUE(election_id, key)
);

-- Votes are stored at the LOWEST level they were reported (e.g. county for the presidency in the
-- 2022 county table, polling station once Form 34A data exists) and summed upward by path.
CREATE TABLE IF NOT EXISTS results(
  candidate_id INTEGER NOT NULL,
  region_id    INTEGER NOT NULL,
  votes        INTEGER CHECK(votes IS NULL OR votes >= 0),   -- NULL = declared winner, vote count not loaded
  source_id    INTEGER,
  PRIMARY KEY(candidate_id, region_id)
);
CREATE INDEX IF NOT EXISTS ix_results_region ON results(region_id);

-- Turnout/quality facts for a reporting region and race, and how complete the candidate list is.
CREATE TABLE IF NOT EXISTS contest_status(
  race TEXT NOT NULL,
  region_id INTEGER NOT NULL,
  registered INTEGER, valid INTEGER, rejected INTEGER,
  coverage TEXT NOT NULL DEFAULT 'complete' CHECK(coverage IN ('complete','winner_only','partial')),
  source_id INTEGER,
  PRIMARY KEY(race, region_id)
);

-- Officially published totals kept separately so they can be reconciled against summed rows.
CREATE TABLE IF NOT EXISTS reference_totals(
  candidate_id INTEGER NOT NULL,
  region_id INTEGER NOT NULL,
  votes INTEGER NOT NULL,
  source_id INTEGER,
  PRIMARY KEY(candidate_id, region_id)
);

-- Hash-chained record of every file imported (provenance + tamper evidence).
CREATE TABLE IF NOT EXISTS import_log(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL, election_id TEXT NOT NULL, file TEXT NOT NULL,
  sha256 TEXT NOT NULL, rows INTEGER NOT NULL,
  prev_hash TEXT NOT NULL, hash TEXT NOT NULL
);

-- ---- Live transmission (v3) -------------------------------------------------------------------------------
-- An agent is a person (or device) allowed to report ONE polling station. Only the hash of their token is kept.
CREATE TABLE IF NOT EXISTS agents(
  id INTEGER PRIMARY KEY,
  election_id TEXT NOT NULL, station_id INTEGER NOT NULL,
  token_hash TEXT NOT NULL UNIQUE,
  name TEXT, phone TEXT,
  active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_agents_station ON agents(station_id);

-- Everything an agent ever sent, append-only and hash-chained. Only `status`, which moves
-- held -> accepted/rejected and accepted -> superseded, ever changes; each change is also written to tx_events.
CREATE TABLE IF NOT EXISTS submissions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  election_id TEXT NOT NULL, station_id INTEGER NOT NULL, county_id INTEGER NOT NULL, agent_id INTEGER NOT NULL,
  idem TEXT NOT NULL,                       -- sent by the agent's phone; a resend with the same key is not counted twice
  received_at TEXT NOT NULL,
  payload TEXT NOT NULL, payload_hash TEXT NOT NULL,
  photo_sha256 TEXT, photo_path TEXT,
  status TEXT NOT NULL CHECK(status IN ('accepted','held','rejected','superseded')),
  reasons TEXT NOT NULL DEFAULT '[]',
  prev_hash TEXT NOT NULL, hash TEXT NOT NULL,
  UNIQUE(agent_id, idem)
);
CREATE INDEX IF NOT EXISTS ix_sub_station ON submissions(station_id, status);
CREATE INDEX IF NOT EXISTS ix_sub_status  ON submissions(election_id, status, county_id);

CREATE TABLE IF NOT EXISTS tx_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL, election_id TEXT NOT NULL, submission_id INTEGER, station_id INTEGER,
  event TEXT NOT NULL, actor TEXT, note TEXT
);
CREATE INDEX IF NOT EXISTS ix_events_election ON tx_events(election_id, id);

-- ---------------------------------------------------------------- party / parallel-tally additions (schema v4)
-- Close races: a submission from these stations is held until a second agent sends the same numbers or a reviewer approves.
CREATE TABLE IF NOT EXISTS watch_stations(
  election_id TEXT NOT NULL, station_id INTEGER NOT NULL, reason TEXT NOT NULL DEFAULT '', added_at TEXT NOT NULL,
  PRIMARY KEY(election_id, station_id)
);

-- The official Form 34A figures as typed or imported from the IEBC's published forms, kept apart from our own tally
-- so the two can be compared. One row per station per seat.
CREATE TABLE IF NOT EXISTS official_forms(
  election_id TEXT NOT NULL, station_id INTEGER NOT NULL, race TEXT NOT NULL,
  payload TEXT NOT NULL,                    -- {"votes": {"<candidate id>": n}, "rejected": n}
  source TEXT NOT NULL, imported_at TEXT NOT NULL,
  PRIMARY KEY(election_id, station_id, race)
);

-- People who may look at a private (party) tally. role 'viewer' = whole tally; 'coordinator' = command-centre views
-- inside scope_path only. Only a hash of the token is stored.
CREATE TABLE IF NOT EXISTS viewers(
  id INTEGER PRIMARY KEY, election_id TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('viewer','coordinator')),
  scope_path TEXT NOT NULL DEFAULT '', active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL
);

-- Every text message received and the reply sent, so SMS entries (which have no photo) can be audited.
CREATE TABLE IF NOT EXISTS sms_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, phone TEXT NOT NULL, agent_id INTEGER, election_id TEXT,
  body TEXT NOT NULL, outcome TEXT NOT NULL, reply TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_agents_phone ON agents(phone);

-- seat-by-seat sending looks up what is already counted at one station
CREATE INDEX IF NOT EXISTS ix_cs_region ON contest_status(region_id);

-- ---------------------------------------------------------------- staff, agent sign-in codes (schema v5)
-- Reviewers (may approve/reject/pull back, by their own name) and clerks (call-centre: enter results for any station).
CREATE TABLE IF NOT EXISTS staff(
  id INTEGER PRIMARY KEY, election_id TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('reviewer','clerk')),
  active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL
);
-- One-time codes sent by text to an agent's registered phone, and the short sessions they open.
CREATE TABLE IF NOT EXISTS otp_codes(
  id INTEGER PRIMARY KEY AUTOINCREMENT, phone TEXT NOT NULL, code_hash TEXT NOT NULL,
  expires_at TEXT NOT NULL, tries INTEGER NOT NULL DEFAULT 0, used INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_otp_phone ON otp_codes(phone, id);
CREATE TABLE IF NOT EXISTS agent_sessions(
  token_hash TEXT PRIMARY KEY, agent_id INTEGER NOT NULL, expires_at TEXT NOT NULL
);
