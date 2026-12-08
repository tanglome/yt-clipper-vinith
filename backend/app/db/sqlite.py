import sqlite3
from contextlib import contextmanager
from app.config import STORAGE_DIR

DB_PATH = STORAGE_DIR / "yt_clipper_raw.db"


def get_connection() -> sqlite3.Connection:
    """Open a SQLite connection configured for concurrent multi-thread access."""
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def db_session():
    """Context manager that yields a SQLite connection and closes it safely."""
    conn = get_connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    """Initialize required SQLite tables and apply lightweight migrations."""
    with db_session() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                url TEXT NOT NULL,
                status TEXT DEFAULT 'pending',
                progress INTEGER DEFAULT 0,
                status_detail TEXT,
                failed_stage TEXT,
                error TEXT,
                expires_at REAL,
                expired INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        for alter_sql in (
            "ALTER TABLE jobs ADD COLUMN failed_stage TEXT",
            "ALTER TABLE jobs ADD COLUMN status_detail TEXT",
            "ALTER TABLE jobs ADD COLUMN expires_at REAL",
            "ALTER TABLE jobs ADD COLUMN expired INTEGER DEFAULT 0",
        ):
            try:
                cursor.execute(alter_sql)
            except sqlite3.OperationalError:
                pass

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS clips (
                id TEXT PRIMARY KEY,
                job_id TEXT,
                title TEXT,
                start_time REAL,
                end_time REAL,
                file_path TEXT,
                score REAL,
                subtitles_json TEXT,
                caption_style TEXT DEFAULT 'default',
                FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS donations (
                id TEXT PRIMARY KEY,
                order_id TEXT UNIQUE NOT NULL,
                payment_id TEXT,
                amount_paise INTEGER NOT NULL,
                currency TEXT DEFAULT 'INR',
                supporter_name TEXT,
                message TEXT,
                status TEXT DEFAULT 'created',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_clips_job_id ON clips(job_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_jobs_created_at ON jobs(created_at)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_donations_status ON donations(status)")
