"""Almacenamiento en SQLite.

- nodes: último estado conocido de cada nodo de la malla (nombre, hardware, posición, batería, señal…).
- messages: mensajes de texto recibidos y enviados, de los canales y directos (DM).
- kv: valores sueltos (hasta dónde se ha leído cada conversación…).

Conversaciones: «ch:N» = canal N (mensajes a todos), «dm:NUM» = mensajes directos con el nodo NUM.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

BROADCAST = 0xFFFFFFFF

SCHEMA = """
CREATE TABLE IF NOT EXISTS nodes (
    num INTEGER PRIMARY KEY,             -- número del nodo (el id !xxxxxxxx en hexadecimal)
    id TEXT,
    long_name TEXT, short_name TEXT, hw_model TEXT, role TEXT,
    has_key INTEGER,                     -- tiene clave pública: los DM van cifrados extremo a extremo
    lat REAL, lon REAL, alt REAL, pos_time INTEGER,
    pos_precision INTEGER,               -- bits de precisión de la posición (32 = exacta; 13 ≈ ±2,9 km)
    battery INTEGER, voltage REAL, ch_util REAL, air_util REAL, uptime INTEGER,
    snr REAL, rssi INTEGER, hops INTEGER,
    last_heard INTEGER,                  -- epoch s
    first_seen INTEGER,
    favorite INTEGER
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    packet_id INTEGER,                   -- id del paquete Meshtastic
    ts INTEGER NOT NULL,                 -- epoch s
    from_num INTEGER NOT NULL,
    to_num INTEGER NOT NULL,
    channel INTEGER NOT NULL DEFAULT 0,
    conv TEXT NOT NULL,                  -- ch:N o dm:NUM
    direction TEXT NOT NULL,             -- in / out
    text TEXT NOT NULL,
    status TEXT,                         -- solo enviados: pending / relayed / delivered / failed
    error TEXT,
    snr REAL, rssi INTEGER, hops INTEGER,
    reply_id INTEGER, emoji INTEGER,
    via_mqtt INTEGER,
    UNIQUE (from_num, packet_id)
);
CREATE INDEX IF NOT EXISTS messages_conv ON messages (conv, id);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS battery (     -- batería del nodo local, para estimar la autonomía
    ts INTEGER PRIMARY KEY,              -- epoch s
    pct REAL,                            -- 0-100 (None si el nodo solo indica «alimentado»)
    mv INTEGER,                          -- tensión en mV
    ext INTEGER NOT NULL                 -- 1 = con USB / cargando
);
"""

NODE_FIELDS = ("id", "long_name", "short_name", "hw_model", "role", "has_key", "lat", "lon", "alt", "pos_time", "pos_precision",
               "battery", "voltage", "ch_util", "air_util", "uptime", "snr", "rssi", "hops", "last_heard",
               "favorite")
MSG_FIELDS = ("packet_id", "ts", "from_num", "to_num", "channel", "conv", "direction", "text", "status", "error",
              "snr", "rssi", "hops", "reply_id", "emoji", "via_mqtt")


def conv_for(from_num: int, to_num: int, channel: int, my_num: int | None) -> str:
    """Conversación a la que pertenece un mensaje."""
    if to_num == BROADCAST:
        return f"ch:{channel}"
    peer = to_num if from_num == my_num else from_num
    return f"dm:{peer}"


class Store:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.executescript(SCHEMA)
            cols = {r[1] for r in self._db.execute("PRAGMA table_info(nodes)")}
            if "pos_precision" not in cols:   # bases creadas con la versión 0.1
                self._db.execute("ALTER TABLE nodes ADD COLUMN pos_precision INTEGER")

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _q(self, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args).fetchall()]

    # ---- kv ------------------------------------------------------------------------
    def kv_get(self, key: str, default: str | None = None) -> str | None:
        r = self._q("SELECT value FROM kv WHERE key=?", (key,))
        return r[0]["value"] if r else default

    def kv_set(self, key: str, value: str) -> None:
        with self._lock:
            self._db.execute("INSERT INTO kv(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                             (key, value))

    # ---- nodos ---------------------------------------------------------------------
    def upsert_node(self, num: int, **fields: Any) -> bool:
        """Actualiza solo los campos dados (los None se ignoran). Devuelve True si el nodo es nuevo."""
        fields = {k: v for k, v in fields.items() if k in NODE_FIELDS and v is not None}
        with self._lock:
            new = self._db.execute("SELECT 1 FROM nodes WHERE num=?", (num,)).fetchone() is None
            if new:
                self._db.execute("INSERT INTO nodes(num, first_seen) VALUES(?,?)", (num, int(time.time())))
            if fields:
                sets = ", ".join(f"{k}=?" for k in fields)
                self._db.execute(f"UPDATE nodes SET {sets} WHERE num=?", (*fields.values(), num))
        return new

    def node(self, num: int) -> dict[str, Any] | None:
        r = self._q("SELECT * FROM nodes WHERE num=?", (num,))
        return r[0] if r else None

    def nodes(self) -> list[dict[str, Any]]:
        return self._q("SELECT * FROM nodes ORDER BY last_heard IS NULL, last_heard DESC")

    def set_favorites(self, nums: set[int]) -> None:
        """Deja como favoritos exactamente estos nodos."""
        nums = sorted(nums)
        inside = f"num IN ({','.join('?' * len(nums))})" if nums else "0"
        with self._lock:
            self._db.execute(f"UPDATE nodes SET favorite = CASE WHEN {inside} THEN 1 ELSE 0 END", nums)

    def prune_nodes(self, before: int, keep: set[int] = frozenset()) -> int:
        """Borra los nodos no oídos desde `before` (epoch s). Se conservan los de `keep`, los favoritos y los que
        aparecen en algún mensaje (para que el chat siga mostrando sus nombres). Devuelve cuántos ha borrado."""
        keep = sorted(keep)
        not_kept = f"AND num NOT IN ({','.join('?' * len(keep))})" if keep else ""   # NOT IN () vacío no vale en SQL
        with self._lock:
            cur = self._db.execute(
                f"""DELETE FROM nodes WHERE (last_heard IS NULL OR last_heard < ?) {not_kept}
                    AND COALESCE(favorite, 0) = 0
                    AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.from_num = nodes.num OR m.to_num = nodes.num)""",
                (before, *keep))
            return cur.rowcount

    # ---- mensajes ------------------------------------------------------------------
    def channels_with_messages(self) -> set[int]:
        rows = self._q("SELECT DISTINCT channel FROM messages WHERE conv LIKE 'ch:%'")
        return {r["channel"] for r in rows}

    def add_message(self, **m: Any) -> dict[str, Any] | None:
        """Guarda un mensaje. Devuelve la fila, o None si ya existía (el mismo paquete llega repetido)."""
        m = {k: m.get(k) for k in MSG_FIELDS}
        with self._lock:
            cur = self._db.execute(
                f"INSERT OR IGNORE INTO messages({', '.join(MSG_FIELDS)}) VALUES({', '.join('?' * len(MSG_FIELDS))})",
                tuple(m.values()))
            if cur.rowcount == 0:
                return None
            row = self._db.execute("SELECT * FROM messages WHERE id=?", (cur.lastrowid,)).fetchone()
        return dict(row)

    def outgoing(self, packet_id: int, my_num: int | None) -> dict[str, Any] | None:
        r = self._q("SELECT * FROM messages WHERE direction='out' AND packet_id=? AND from_num=? "
                    "ORDER BY id DESC LIMIT 1", (packet_id, my_num))
        return r[0] if r else None

    def set_status(self, msg_id: int, status: str, error: str | None = None) -> dict[str, Any]:
        with self._lock:
            self._db.execute("UPDATE messages SET status=?, error=? WHERE id=?", (status, error, msg_id))
            return dict(self._db.execute("SELECT * FROM messages WHERE id=?", (msg_id,)).fetchone())

    def messages(self, conv: str, before_id: int | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """Los últimos `limit` mensajes de una conversación (anteriores a before_id), en orden cronológico."""
        if before_id:
            rows = self._q("SELECT * FROM messages WHERE conv=? AND id<? ORDER BY id DESC LIMIT ?",
                           (conv, before_id, limit))
        else:
            rows = self._q("SELECT * FROM messages WHERE conv=? ORDER BY id DESC LIMIT ?", (conv, limit))
        return rows[::-1]

    def conversations(self) -> list[dict[str, Any]]:
        """Resumen por conversación: último mensaje, número total y no leídos."""
        read = {r["key"][5:]: int(r["value"]) for r in self._q("SELECT key, value FROM kv WHERE key LIKE 'read:%'")}
        rows = self._q("""
            SELECT g.conv, g.total, g.last_id, m.text AS last_text, m.ts AS last_ts, m.from_num AS last_from
            FROM (SELECT conv, COUNT(*) AS total, MAX(id) AS last_id FROM messages GROUP BY conv) g
            JOIN messages m ON m.id = g.last_id""")
        for r in rows:
            r["read_id"] = read.get(r["conv"], 0)
        with self._lock:
            for r in rows:
                r["unread"] = self._db.execute(
                    "SELECT COUNT(*) FROM messages WHERE conv=? AND id>? AND direction='in'",
                    (r["conv"], r["read_id"])).fetchone()[0]
        return rows

    def mark_read(self, conv: str, last_id: int) -> None:
        cur = int(self.kv_get(f"read:{conv}", "0") or 0)
        if last_id > cur:
            self.kv_set(f"read:{conv}", str(last_id))

    # ---- batería del nodo local ------------------------------------------------------
    def add_battery(self, ts: int, pct: float | None, mv: int | None, ext: bool) -> None:
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO battery(ts, pct, mv, ext) VALUES(?,?,?,?)",
                             (ts, pct, mv, 1 if ext else 0))
            self._db.execute("DELETE FROM battery WHERE ts < ?", (ts - 30 * 86400,))

    def clear_battery(self) -> None:
        with self._lock:
            self._db.execute("DELETE FROM battery")

    def battery_since(self, ts: int) -> list[dict[str, Any]]:
        return self._q("SELECT * FROM battery WHERE ts >= ? ORDER BY ts", (ts,))

    def counts(self) -> dict[str, int]:
        with self._lock:
            return {
                "nodes": self._db.execute("SELECT COUNT(*) FROM nodes").fetchone()[0],
                "messages": self._db.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
            }
