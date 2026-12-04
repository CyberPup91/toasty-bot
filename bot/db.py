import time
import sqlite3

conn = sqlite3.connect("bot_data.db", check_same_thread=False)
cursor = conn.cursor()


def init_db():
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS raids (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            raider_name TEXT NOT NULL,
            viewers INTEGER DEFAULT 0,
            timestamp INTEGER NOT NULL,
            stream_id TEXT
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS raids_out (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target_name TEXT NOT NULL,
            viewers INTEGER DEFAULT 0,
            timestamp INTEGER NOT NULL,
            stream_id TEXT
        )
    ''')

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS custom_commands (
            name TEXT PRIMARY KEY,
            response TEXT NOT NULL
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS stream_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            stream_id TEXT,
            started_at INTEGER
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS auto_shoutout_friends (
            username TEXT PRIMARY KEY,
            added_by TEXT NOT NULL,
            added_at INTEGER NOT NULL
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS auto_shoutout_history (
            stream_id TEXT NOT NULL,
            username TEXT NOT NULL,
            triggered_at INTEGER NOT NULL,
            PRIMARY KEY (stream_id, username)
        )
    """)

    conn.commit()


init_db()


# ------------------------------------------------------------
# Stream State Helpers
# ------------------------------------------------------------

def get_current_stream_id() -> str | None:
    cursor.execute("SELECT stream_id FROM stream_state WHERE id = 1")
    row = cursor.fetchone()
    return row[0] if row else None


def set_current_stream(stream_id: str):
    cursor.execute("""
        INSERT INTO stream_state (id, stream_id, started_at)
        VALUES (1, ?, ?)
        ON CONFLICT(id)
        DO UPDATE SET
            stream_id = excluded.stream_id,
            started_at = excluded.started_at
    """, (stream_id, int(time.time())))
    conn.commit()


def is_stream_currently_tracked(stream_id: str) -> bool:
    return get_current_stream_id() == stream_id


def start_new_stream(stream_id: str) -> bool:
    old_stream_id = get_current_stream_id()
    if old_stream_id == stream_id:
        return False

    if old_stream_id is not None:
        print(f"[STREAM] New stream detected: {old_stream_id} -> {stream_id}")
    else:
        print(f"[STREAM] Starting raid tracking for stream {stream_id}")

    set_current_stream(stream_id)
    return True


# ------------------------------------------------------------
# Incoming & Outgoing Raid Helpers
# ------------------------------------------------------------

def clear_stream_raids():
    cursor.execute("DELETE FROM raids")
    conn.commit()
    print("[RAIDS] Cleared previous stream's raid history.")


def record_raid(stream_id: str, raider_name: str, viewers: int):
    cursor.execute("""
        INSERT INTO raids (stream_id, raider_name, viewers, timestamp)
        VALUES (?, ?, ?, ?)
    """, (stream_id, raider_name, viewers, int(time.time())))
    conn.commit()


def get_stream_raids(stream_id: str) -> list[tuple[str, int]]:
    cursor.execute("""
        SELECT raider_name, viewers
        FROM raids
        WHERE stream_id = ?
        ORDER BY timestamp ASC
    """, (stream_id,))
    return cursor.fetchall()


def get_all_unique_raiders() -> list[str]:
    cursor.execute("""
        SELECT LOWER(raider_name)
        FROM raids
        GROUP BY LOWER(raider_name)
        ORDER BY MAX(timestamp) DESC
    """)
    return [row[0] for row in cursor.fetchall()]


def record_raid_out(stream_id: str | None, target_name: str, viewers: int):
    cursor.execute("""
        INSERT INTO raids_out (stream_id, target_name, viewers, timestamp)
        VALUES (?, ?, ?, ?)
    """, (stream_id, target_name, viewers, int(time.time())))
    conn.commit()


def get_last_raid_out(target_name: str) -> tuple[int, int] | None:
    """Returns (timestamp, viewers) of the most recent outgoing raid to target_name, or None."""
    cursor.execute("""
        SELECT timestamp, viewers
        FROM raids_out
        WHERE LOWER(target_name) = ?
        ORDER BY timestamp DESC
        LIMIT 1
    """, (target_name.strip().lstrip("@").lower(),))
    return cursor.fetchone()


def get_all_last_raids_out() -> dict[str, int]:
    cursor.execute("""
        SELECT LOWER(target_name), MAX(timestamp)
        FROM raids_out
        GROUP BY LOWER(target_name)
    """)
    return {
        row[0]: int(row[1])
        for row in cursor.fetchall()
        if row[0] and row[1] is not None
    }


# ------------------------------------------------------------
# Custom Commands Helpers
# ------------------------------------------------------------

def list_custom_commands() -> list[str]:
    cursor.execute("SELECT name FROM custom_commands")
    return [row[0] for row in cursor.fetchall()]


def get_custom_command(name: str) -> str | None:
    cursor.execute("SELECT response FROM custom_commands WHERE name = ?", (name.lower(),))
    row = cursor.fetchone()
    return row[0] if row else None


def upsert_custom_command(name: str, response: str):
    cursor.execute(
        """
        INSERT INTO custom_commands (name, response)
        VALUES (?, ?)
        ON CONFLICT(name)
        DO UPDATE SET response = excluded.response
        """,
        (name.lower(), response),
    )
    conn.commit()


def delete_custom_command(name: str):
    cursor.execute("DELETE FROM custom_commands WHERE name = ?", (name.lower(),))
    conn.commit()


# ------------------------------------------------------------
# Auto-Shoutout Friends Helpers
# ------------------------------------------------------------

def add_auto_so_friend(username: str, added_by: str):
    cursor.execute("""
        INSERT INTO auto_shoutout_friends (username, added_by, added_at)
        VALUES (?, ?, ?)
        ON CONFLICT(username) DO NOTHING
    """, (username.lower(), added_by.lower(), int(time.time())))
    conn.commit()


def remove_auto_so_friend(username: str):
    cursor.execute("DELETE FROM auto_shoutout_friends WHERE username = ?", (username.lower(),))
    conn.commit()


def get_auto_so_friends() -> list[str]:
    cursor.execute("SELECT username FROM auto_shoutout_friends ORDER BY username ASC")
    return [row[0] for row in cursor.fetchall()]


def is_auto_so_friend(username: str) -> bool:
    cursor.execute("SELECT 1 FROM auto_shoutout_friends WHERE username = ?", (username.lower(),))
    return cursor.fetchone() is not None


def has_been_auto_shouted_out(stream_id: str, username: str) -> bool:
    cursor.execute("""
        SELECT 1 FROM auto_shoutout_history
        WHERE stream_id = ? AND username = ?
    """, (stream_id, username.lower()))
    return cursor.fetchone() is not None


def record_auto_shoutout(stream_id: str, username: str):
    cursor.execute("""
        INSERT INTO auto_shoutout_history (stream_id, username, triggered_at)
        VALUES (?, ?, ?)
        ON CONFLICT(stream_id, username) DO NOTHING
    """, (stream_id, username.lower(), int(time.time())))
    conn.commit()

def get_all_custom_commands() -> list[tuple[str, str]]:
    cursor.execute("SELECT name, response FROM custom_commands ORDER BY name ASC")
    return cursor.fetchall()