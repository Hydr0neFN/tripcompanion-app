"""SQLite storage layer for tripcompanion."""
import pathlib
import sqlite3

DATA_DIR = pathlib.Path(__file__).resolve().parent.parent / "data"
DB_PATH = DATA_DIR / "tripcompanion.db"
ATTACH_DIR = DATA_DIR / "attachments"

SCHEMA = """
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY,
  title TEXT NOT NULL,
  category TEXT NOT NULL DEFAULT 'sight',
  start_at TEXT NOT NULL,              -- 'YYYY-MM-DDTHH:MM', naive local time in tz
  end_at TEXT,                         -- same shape, same tz, optional
  tz TEXT NOT NULL DEFAULT 'Europe/Madrid',
  city TEXT NOT NULL DEFAULT '',
  location TEXT NOT NULL DEFAULT '',   -- place name -> Google Maps query
  code TEXT NOT NULL DEFAULT '',       -- booking / reservation locator
  warning TEXT NOT NULL DEFAULT '',    -- shown at TOP of the card
  notes TEXT NOT NULL DEFAULT '',
  position INTEGER NOT NULL DEFAULT 0, -- tie-break within the same start_at
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_events_start ON events(start_at);
CREATE TABLE IF NOT EXISTS attachments(
  id INTEGER PRIMARY KEY,
  event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
  stored_name TEXT NOT NULL,
  orig_name TEXT NOT NULL,
  mime TEXT NOT NULL,
  size INTEGER NOT NULL,
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_attach_event ON attachments(event_id);
CREATE TABLE IF NOT EXISTS night_prep(
  id INTEGER PRIMARY KEY,
  -- target_date = the date of the EVENING this is for, i.e. the day whose events just ended.
  -- It is NOT the date of the event being prepared for: the 03:00 shuttle on 3 Jan is prepared on
  -- the evening of 2 Jan, so its items carry target_date 2027-01-02. Getting this wrong puts an
  -- alarm 24 hours off.
  target_date TEXT NOT NULL,            -- 'YYYY-MM-DD'
  title TEXT NOT NULL,
  alarm_time TEXT NOT NULL DEFAULT '',  -- 'HH:MM': the wake-up alarm to set tonight
  due_time TEXT NOT NULL DEFAULT '',    -- 'HH:MM': when this has to happen that evening
  is_done INTEGER NOT NULL DEFAULT 0,   -- shared across every phone
  linked_event_id INTEGER REFERENCES events(id) ON DELETE SET NULL,
  position INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_prep_date ON night_prep(target_date);
CREATE TABLE IF NOT EXISTS meta(
  k TEXT PRIMARY KEY,
  v TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS proposals(
  id INTEGER PRIMARY KEY,
  created_at TEXT NOT NULL,
  author TEXT NOT NULL,
  source TEXT NOT NULL,
  action TEXT NOT NULL,
  event_id INTEGER,
  fields TEXT NOT NULL DEFAULT '{}',
  before TEXT NOT NULL DEFAULT '{}',
  reason TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending',
  decided_at TEXT,
  decided_by TEXT,
  note TEXT
);
CREATE INDEX IF NOT EXISTS idx_proposals_status ON proposals(status);
CREATE TABLE IF NOT EXISTS guide_sections(
  key TEXT PRIMARY KEY,
  grp TEXT NOT NULL DEFAULT '',        -- plain group label shown above the sections (not collapsible)
  title TEXT NOT NULL,
  position INTEGER NOT NULL DEFAULT 0,
  body TEXT NOT NULL DEFAULT '',       -- plain text, line format documented in app.js renderGuideBody
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(exist_ok=True)
    ATTACH_DIR.mkdir(exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=5000")
    return con


# Columns added after the first deploy. ALTER TABLE keeps existing data; SCHEMA stays the
# original shape so old databases and new ones converge through the same path.
ADDED_COLUMNS = {
    "hint": "TEXT NOT NULL DEFAULT ''",   # collapsed practical tips; one per blank-line block
    "eve": "TEXT NOT NULL DEFAULT ''",    # what to prepare the night before this event
    # 'HH:MM' wall-clock in the event's OWN tz (same tz as start_at): when to walk out the door.
    # Not the start time, and never derived from it. '' = unknown, nothing is shown.
    "leave_at": "TEXT NOT NULL DEFAULT ''",
    # Short free text: HOW the trip to the first stop goes and about how long (e.g. 'metro L1 about 24
    # min'). A string, not minutes: the mode matters as much as the number. '' = not checked, nothing shown.
    "travel_note": "TEXT NOT NULL DEFAULT ''",
    # 交通段（總覽的導航式顯示）用：到站、月台／航廈／登機門、班次，以及這一筆是只有出發或只有抵達。
    # 全部手填；'' = 不知道，畫面上就不顯示，不猜。leg：'' = 自動、'depart' = 只有出發、'arrive' = 只有抵達。
    "arrival_place": "TEXT NOT NULL DEFAULT ''",
    "platform": "TEXT NOT NULL DEFAULT ''",
    "service_no": "TEXT NOT NULL DEFAULT ''",
    "leg": "TEXT NOT NULL DEFAULT ''",
}


def init() -> None:
    con = connect()
    try:
        con.executescript(SCHEMA)
        have = {r["name"] for r in con.execute("PRAGMA table_info(events)")}
        for col, decl in ADDED_COLUMNS.items():
            if col not in have:
                con.execute(f"ALTER TABLE events ADD COLUMN {col} {decl}")
        con.commit()
    finally:
        con.close()


def bump_rev(con: sqlite3.Connection) -> None:
    """Monotonic revision counter — clients poll it to detect edits cheaply."""
    con.execute(
        "INSERT INTO meta(k,v) VALUES('rev','1') "
        "ON CONFLICT(k) DO UPDATE SET v = CAST(CAST(v AS INTEGER) + 1 AS TEXT)"
    )


def get_rev(con: sqlite3.Connection) -> int:
    row = con.execute("SELECT v FROM meta WHERE k='rev'").fetchone()
    return int(row["v"]) if row else 0
