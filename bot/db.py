import sqlite3
import time

from bot import config

conn = sqlite3.connect("bot_data.db", check_same_thread=False)
cursor = conn.cursor()


def init_db():
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS raids (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            raider_name TEXT NOT NULL,
            viewers INTEGER DEFAULT 0,
            timestamp INTEGER NOT NULL,
            stream_id TEXT
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS raids_out (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target_name TEXT NOT NULL,
            viewers INTEGER DEFAULT 0,
            timestamp INTEGER NOT NULL,
            stream_id TEXT
        )
    """)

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
            twitch_stream_id TEXT,
            started_at INTEGER,
            last_seen_live_at INTEGER
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS redemption_queue (
            redemption_id TEXT PRIMARY KEY,
            reward_title TEXT NOT NULL,
            user_name TEXT NOT NULL,
            user_input TEXT,
            label TEXT NOT NULL,
            duration_seconds INTEGER NOT NULL DEFAULT 0,
            redeemed_at INTEGER NOT NULL
        )
    """)

    # Safe migration for existing stream_state tables missing the new columns
    cursor.execute("PRAGMA table_info(stream_state)")
    existing_cols = {row[1] for row in cursor.fetchall()}
    if "twitch_stream_id" not in existing_cols:
        cursor.execute("ALTER TABLE stream_state ADD COLUMN twitch_stream_id TEXT")
        cursor.execute(
            "UPDATE stream_state SET twitch_stream_id = stream_id WHERE id = 1"
        )
    if "last_seen_live_at" not in existing_cols:
        cursor.execute("ALTER TABLE stream_state ADD COLUMN last_seen_live_at INTEGER")
        cursor.execute(
            "UPDATE stream_state SET last_seen_live_at = started_at WHERE id = 1"
        )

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
# Stream State Helpers (Grace-Period Aware)
# ------------------------------------------------------------


def _get_stream_state_row() -> tuple[str | None, str | None, int | None] | None:
    cursor.execute("""
        SELECT stream_id, twitch_stream_id, last_seen_live_at
        FROM stream_state
        WHERE id = 1
    """)
    return cursor.fetchone()


def get_current_stream_id() -> str | None:
    """
    Returns the active logical stream session ID if live or within the
    STREAM_SESSION_GRACE_SECONDS disconnect window; otherwise None.
    """
    row = _get_stream_state_row()
    if not row or not row[0]:
        return None

    session_id, _, last_seen_live_at = row
    if last_seen_live_at is None:
        return session_id

    if (
        int(time.time()) - int(last_seen_live_at)
    ) <= config.STREAM_SESSION_GRACE_SECONDS:
        return session_id

    return None


def touch_stream_live(twitch_stream_id: str):
    """Updates the last-seen-live timestamp and current Twitch stream ID."""
    cursor.execute(
        """
        UPDATE stream_state
        SET twitch_stream_id = ?, last_seen_live_at = ?
        WHERE id = 1
    """,
        (twitch_stream_id, int(time.time())),
    )
    conn.commit()


def set_current_stream(twitch_stream_id: str, session_id: str | None = None):
    now = int(time.time())
    logical_id = session_id or twitch_stream_id
    cursor.execute(
        """
        INSERT INTO stream_state (id, stream_id, twitch_stream_id, started_at, last_seen_live_at)
        VALUES (1, ?, ?, ?, ?)
        ON CONFLICT(id)
        DO UPDATE SET
            stream_id = excluded.stream_id,
            twitch_stream_id = excluded.twitch_stream_id,
            started_at = excluded.started_at,
            last_seen_live_at = excluded.last_seen_live_at
    """,
        (logical_id, twitch_stream_id, now, now),
    )
    conn.commit()


def is_stream_currently_tracked(twitch_stream_id: str) -> bool:
    row = _get_stream_state_row()
    if not row:
        return False
    session_id, tracked_twitch_id, last_seen_live_at = row
    if not session_id or tracked_twitch_id != twitch_stream_id:
        return False
    if last_seen_live_at is None:
        return True
    return (
        int(time.time()) - int(last_seen_live_at)
    ) <= config.STREAM_SESSION_GRACE_SECONDS


def start_new_stream(twitch_stream_id: str, force_new: bool = False) -> bool:
    """
    Called when Twitch reports the channel is live with `twitch_stream_id`.
    - Returns True ONLY when a genuinely new logical stream session begins
      (so startup tasks like pause_startup_reward() run once per real stream).
    - If Twitch minted a new stream ID within STREAM_SESSION_GRACE_SECONDS of the
      last live heartbeat (internet drop / OBS crash), seamlessly resumes the
      existing logical session_id and returns False.
    """
    now = int(time.time())
    row = _get_stream_state_row()

    if row and row[0] and not force_new:
        session_id, tracked_twitch_id, last_seen_live_at = row
        within_grace = (
            last_seen_live_at is None
            or (now - int(last_seen_live_at)) <= config.STREAM_SESSION_GRACE_SECONDS
        )

        if within_grace:
            if tracked_twitch_id != twitch_stream_id:
                print(
                    f"[STREAM] Reconnected within grace window ({config.STREAM_SESSION_GRACE_SECONDS}s): "
                    f"keeping session {session_id} (Twitch ID {tracked_twitch_id} -> {twitch_stream_id})"
                )
            touch_stream_live(twitch_stream_id)
            return False

        print(
            f"[STREAM] New stream session detected (previous session {session_id} expired) -> {twitch_stream_id}"
        )
    else:
        print(f"[STREAM] Starting tracking for new stream session {twitch_stream_id}")

    clear_redemption_queue()
    set_current_stream(twitch_stream_id, session_id=twitch_stream_id)
    return True


def force_reset_stream_session() -> str | None:
    """Manually starts a fresh logical stream session on the current Twitch stream ID."""
    row = _get_stream_state_row()
    if not row or not row[1]:
        return None
    twitch_stream_id = row[1]
    new_session_id = f"{twitch_stream_id}_{int(time.time())}"
    set_current_stream(twitch_stream_id, session_id=new_session_id)
    print(f"[STREAM] Manually started fresh logical stream session: {new_session_id}")
    return new_session_id


# ------------------------------------------------------------
# Incoming & Outgoing Raid Helpers
# ------------------------------------------------------------


def clear_stream_raids():
    cursor.execute("DELETE FROM raids")
    conn.commit()
    print("[RAIDS] Cleared previous stream's raid history.")


def record_raid(stream_id: str, raider_name: str, viewers: int):
    cursor.execute(
        """
        INSERT INTO raids (stream_id, raider_name, viewers, timestamp)
        VALUES (?, ?, ?, ?)
    """,
        (stream_id, raider_name, viewers, int(time.time())),
    )
    conn.commit()


def get_stream_raids(stream_id: str) -> list[tuple[str, int]]:
    cursor.execute(
        """
        SELECT raider_name, viewers
        FROM raids
        WHERE stream_id = ?
        ORDER BY timestamp ASC
    """,
        (stream_id,),
    )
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
    cursor.execute(
        """
        INSERT INTO raids_out (stream_id, target_name, viewers, timestamp)
        VALUES (?, ?, ?, ?)
    """,
        (stream_id, target_name, viewers, int(time.time())),
    )
    conn.commit()


def get_last_raid_out(target_name: str) -> tuple[int, int] | None:
    """Returns (timestamp, viewers) of the most recent outgoing raid to target_name, or None."""
    cursor.execute(
        """
        SELECT timestamp, viewers
        FROM raids_out
        WHERE LOWER(target_name) = ?
        ORDER BY timestamp DESC
        LIMIT 1
    """,
        (target_name.strip().lstrip("@").lower(),),
    )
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
    cursor.execute(
        "SELECT response FROM custom_commands WHERE name = ?", (name.lower(),)
    )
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


def get_all_custom_commands() -> list[tuple[str, str]]:
    cursor.execute("SELECT name, response FROM custom_commands ORDER BY name ASC")
    return cursor.fetchall()


# ------------------------------------------------------------
# Auto-Shoutout Friends Helpers
# ------------------------------------------------------------


def add_auto_so_friend(username: str, added_by: str):
    clean_user = username.strip().lstrip("@").lower()
    cursor.execute(
        """
        INSERT INTO auto_shoutout_friends (username, added_by, added_at)
        VALUES (?, ?, ?)
        ON CONFLICT(username) DO NOTHING
    """,
        (clean_user, added_by.lower(), int(time.time())),
    )
    conn.commit()

    # Pre-mark as already shouted out for the active stream session (if live / in grace window)
    active_session_id = get_current_stream_id()
    if active_session_id:
        record_auto_shoutout(active_session_id, clean_user)


def remove_auto_so_friend(username: str):
    cursor.execute(
        "DELETE FROM auto_shoutout_friends WHERE username = ?",
        (username.strip().lstrip("@").lower(),),
    )
    conn.commit()


def get_auto_so_friends() -> list[str]:
    cursor.execute("SELECT username FROM auto_shoutout_friends ORDER BY username ASC")
    return [row[0] for row in cursor.fetchall()]


def is_auto_so_friend(username: str) -> bool:
    cursor.execute(
        "SELECT 1 FROM auto_shoutout_friends WHERE username = ?",
        (username.strip().lstrip("@").lower(),),
    )
    return cursor.fetchone() is not None


def has_been_auto_shouted_out(stream_id: str, username: str) -> bool:
    cursor.execute(
        """
        SELECT 1 FROM auto_shoutout_history
        WHERE stream_id = ? AND username = ?
    """,
        (stream_id, username.strip().lstrip("@").lower()),
    )
    return cursor.fetchone() is not None


def record_auto_shoutout(stream_id: str, username: str):
    cursor.execute(
        """
        INSERT INTO auto_shoutout_history (stream_id, username, triggered_at)
        VALUES (?, ?, ?)
        ON CONFLICT(stream_id, username) DO NOTHING
    """,
        (stream_id, username.strip().lstrip("@").lower(), int(time.time())),
    )
    conn.commit()

# ------------------------------------------------------------
# Redemption Queue Helpers
# ------------------------------------------------------------


def enqueue_redemption(
    redemption_id: str,
    reward_title: str,
    user_name: str,
    user_input: str,
    label: str,
    duration_seconds: int,
):
    if not redemption_id:
        return
    cursor.execute(
        """
        INSERT INTO redemption_queue (
            redemption_id, reward_title, user_name, user_input, label, duration_seconds, redeemed_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(redemption_id) DO NOTHING
        """,
        (
            redemption_id,
            reward_title,
            user_name,
            user_input or "",
            label,
            int(duration_seconds),
            int(time.time()),
        ),
    )
    conn.commit()


def dequeue_redemption(redemption_id: str) -> bool:
    if not redemption_id:
        return False
    cursor.execute(
        "DELETE FROM redemption_queue WHERE redemption_id = ?", (redemption_id,)
    )
    changed = cursor.rowcount > 0
    conn.commit()
    return changed


def pop_oldest_queued_redemption() -> tuple[str, str, str] | None:
    """Removes and returns (redemption_id, user_name, label) of the oldest queued item."""
    cursor.execute("""
        SELECT redemption_id, user_name, label
        FROM redemption_queue
        ORDER BY redeemed_at ASC, rowid ASC
        LIMIT 1
    """)
    row = cursor.fetchone()
    if not row:
        return None
    cursor.execute("DELETE FROM redemption_queue WHERE redemption_id = ?", (row[0],))
    conn.commit()
    return row


def clear_redemption_queue() -> int:
    cursor.execute("DELETE FROM redemption_queue")
    count = cursor.rowcount
    conn.commit()
    return count


def get_redemption_queue() -> list[tuple[str, str, str, str, int]]:
    """Returns [(redemption_id, reward_title, user_name, label, duration_seconds), ...] oldest first."""
    cursor.execute("""
        SELECT redemption_id, reward_title, user_name, label, duration_seconds
        FROM redemption_queue
        ORDER BY redeemed_at ASC, rowid ASC
    """)
    return cursor.fetchall()