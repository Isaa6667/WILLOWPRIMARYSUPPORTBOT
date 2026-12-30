"""SQLite storage. All timestamps are Unix seconds in UTC."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import time

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    user_name TEXT NOT NULL,
    mode TEXT NOT NULL,
    department TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    priority TEXT NOT NULL DEFAULT 'normal',
    channel_id INTEGER,
    header_id INTEGER,
    assignee_id INTEGER,
    assignee_name TEXT,
    created_at INTEGER NOT NULL,
    first_response_at INTEGER,
    last_customer_at INTEGER NOT NULL,
    last_staff_at INTEGER,
    target_alerted INTEGER NOT NULL DEFAULT 0,
    warned_at INTEGER,
    closed_at INTEGER,
    closed_by TEXT,
    close_reason TEXT,
    rating INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_ticket ON tickets(user_id) WHERE status = 'open';
CREATE INDEX IF NOT EXISTS ticket_channel ON tickets(channel_id);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    author_id INTEGER NOT NULL,
    author_name TEXT NOT NULL,
    public_name TEXT NOT NULL,
    content TEXT NOT NULL,
    attachments TEXT NOT NULL DEFAULT '[]',
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS message_ticket ON messages(ticket_id);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS blocked (
    user_id INTEGER PRIMARY KEY, reason TEXT NOT NULL, blocked_by TEXT NOT NULL, created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS saved_replies (name TEXT PRIMARY KEY, content TEXT NOT NULL);
"""


@dataclass
class Ticket:
    id: int
    user_id: int
    user_name: str
    mode: str  # modmail or tickets, fixed when the ticket is opened
    department: str
    subject: str
    status: str
    priority: str
    channel_id: int | None
    header_id: int | None
    assignee_id: int | None
    assignee_name: str | None
    created_at: int
    first_response_at: int | None
    last_customer_at: int
    last_staff_at: int | None
    target_alerted: int
    warned_at: int | None
    closed_at: int | None
    closed_by: str | None
    close_reason: str | None
    rating: int | None

    @property
    def shared(self) -> bool:
        """Whether the customer can read the ticket channel."""
        return self.mode == "tickets"

    @property
    def log_name(self) -> str:
        """For the operator's log only. Tickets have no visible reference number."""
        return f"ticket {self.id}"


@dataclass
class StoredMessage:
    kind: str  # customer, staff, note or system
    author_name: str
    public_name: str
    content: str
    attachments: list[str]
    created_at: int


class Database:
    def __init__(self, path: str | Path):
        self.path = str(path)
        self.db: aiosqlite.Connection

    async def connect(self) -> None:
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = await aiosqlite.connect(self.path)
        self.db.row_factory = aiosqlite.Row
        await self.db.execute("PRAGMA foreign_keys = ON")
        await self.db.execute("PRAGMA journal_mode = WAL")
        await self.db.executescript(SCHEMA)
        await self.db.commit()

    async def close(self) -> None:
        if hasattr(self, "db"):
            await self.db.close()

    async def _write(self, sql: str, args: tuple = ()) -> aiosqlite.Cursor:
        cursor = await self.db.execute(sql, args)
        await self.db.commit()
        return cursor

    async def _all(self, sql: str, args: tuple = ()) -> list[aiosqlite.Row]:
        return list(await self.db.execute_fetchall(sql, args))

    async def _ticket(self, where: str, args: tuple) -> Ticket | None:
        rows = await self._all(f"SELECT * FROM tickets WHERE {where}", args)
        return Ticket(**dict(rows[0])) if rows else None

    # Tickets

    async def create_ticket(
        self, user_id: int, user_name: str, department: str, subject: str, mode: str = "modmail"
    ) -> Ticket:
        now = int(time.time())
        cursor = await self._write(
            "INSERT INTO tickets (user_id, user_name, mode, department, subject, created_at, last_customer_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user_id, user_name, mode, department, subject, now, now),
        )
        return await self.get_ticket(cursor.lastrowid)

    async def get_ticket(self, ticket_id: int) -> Ticket | None:
        return await self._ticket("id = ?", (ticket_id,))

    async def open_ticket_for_user(self, user_id: int) -> Ticket | None:
        return await self._ticket("user_id = ? AND status = 'open'", (user_id,))

    async def open_ticket_for_channel(self, channel_id: int) -> Ticket | None:
        return await self._ticket("channel_id = ? AND status = 'open'", (channel_id,))

    async def open_tickets(self) -> list[Ticket]:
        return [Ticket(**dict(r)) for r in await self._all("SELECT * FROM tickets WHERE status = 'open'")]

    async def user_tickets(self, user_id: int, limit: int = 10) -> list[Ticket]:
        rows = await self._all(
            "SELECT * FROM tickets WHERE user_id = ? ORDER BY id DESC LIMIT ?", (user_id, limit)
        )
        return [Ticket(**dict(r)) for r in rows]

    async def update_ticket(self, ticket_id: int, **values) -> None:
        """Column names come from code, never from user input."""
        columns = ", ".join(f"{name} = ?" for name in values)
        await self._write(f"UPDATE tickets SET {columns} WHERE id = ?", (*values.values(), ticket_id))

    async def close_ticket(self, ticket_id: int, closed_by: str, reason: str) -> bool:
        """Return False if the ticket was already closed."""
        cursor = await self._write(
            "UPDATE tickets SET status = 'closed', closed_at = ?, closed_by = ?, close_reason = ?"
            " WHERE id = ? AND status = 'open'",
            (int(time.time()), closed_by, reason, ticket_id),
        )
        return cursor.rowcount == 1

    async def delete_ticket(self, ticket_id: int) -> None:
        await self._write("DELETE FROM tickets WHERE id = ?", (ticket_id,))

    async def rate_ticket(self, ticket_id: int, user_id: int, score: int) -> bool:
        cursor = await self._write(
            "UPDATE tickets SET rating = ? WHERE id = ? AND user_id = ? AND rating IS NULL",
            (score, ticket_id, user_id),
        )
        return cursor.rowcount == 1

    # Messages

    async def add_message(
        self, ticket_id: int, kind: str, author_id: int, author_name: str, content: str,
        attachments: list[str] | None = None, public_name: str | None = None,
    ) -> None:
        now = int(time.time())
        await self._write(
            "INSERT INTO messages (ticket_id, kind, author_id, author_name, public_name, content,"
            " attachments, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (ticket_id, kind, author_id, author_name, public_name or author_name, content,
             json.dumps(attachments or []), now),
        )
        if kind == "customer":
            await self.update_ticket(ticket_id, last_customer_at=now, warned_at=None)
        elif kind == "staff":
            await self._write(
                "UPDATE tickets SET last_staff_at = ?, warned_at = NULL,"
                " first_response_at = COALESCE(first_response_at, ?) WHERE id = ?",
                (now, now, ticket_id),
            )

    async def messages(self, ticket_id: int) -> list[StoredMessage]:
        rows = await self._all(
            "SELECT kind, author_name, public_name, content, attachments, created_at"
            " FROM messages WHERE ticket_id = ? ORDER BY id", (ticket_id,)
        )
        return [StoredMessage(**{**dict(r), "attachments": json.loads(r["attachments"])}) for r in rows]

    # Settings, blocked customers and saved replies

    async def settings(self) -> dict:
        return {r["key"]: json.loads(r["value"]) for r in await self._all("SELECT * FROM settings")}

    async def set_setting(self, key: str, value) -> None:
        await self._write("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, json.dumps(value)))

    async def block(self, user_id: int, reason: str, blocked_by: str) -> None:
        await self._write(
            "INSERT OR REPLACE INTO blocked VALUES (?, ?, ?, ?)", (user_id, reason, blocked_by, int(time.time()))
        )

    async def unblock(self, user_id: int) -> bool:
        return (await self._write("DELETE FROM blocked WHERE user_id = ?", (user_id,))).rowcount == 1

    async def is_blocked(self, user_id: int) -> bool:
        return bool(await self._all("SELECT 1 FROM blocked WHERE user_id = ?", (user_id,)))

    async def saved_replies(self) -> dict[str, str]:
        return {r["name"]: r["content"] for r in await self._all("SELECT * FROM saved_replies")}

    async def save_reply(self, name: str, content: str) -> None:
        await self._write("INSERT OR REPLACE INTO saved_replies VALUES (?, ?)", (name, content))

    async def delete_reply(self, name: str) -> bool:
        return (await self._write("DELETE FROM saved_replies WHERE name = ?", (name,))).rowcount == 1
