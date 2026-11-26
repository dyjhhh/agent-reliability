"""One bad message is not an outage. An ordered inbox consumer that quarantines a poison message.

The source and the handler are caller objects and time is passed in, so every failure path runs
offline. Nothing here opens a network connection or sends anything.

    source.list(after)        -> iterable of (seq, message_id) for messages with an integer seq above `after`
    source.fetch(message_id)  -> the raw message as bytes; may raise, a timeout for example
    handle(message_id, text)  -> True only when the message was fully handled

The consumer keeps a cursor: every message at or below it is handled or held in quarantine.

- `extract_text` reads every readable alternative before it gives up: text/plain, then text/html
  with the markup removed, then a summary of a text/calendar part. An invite whose plain part is
  empty is read from its calendar part. Only a message with no readable text is unparseable.
- An unparseable message is quarantined on the first run: the same bytes parse the same way every
  time, so retrying them hourly proves nothing. A handler failure may be transient, so it is retried
  on later runs and quarantined after `max_attempts` failed runs. Until then the cursor waits on it.
- A transport failure (the list or a fetch raised, or a fetch returned something other than bytes)
  is not the message's fault. Nothing is quarantined, the cursor stays before that message and the
  run is degraded, so a dead provider stays loud.
- The quarantine is bounded. A full quarantine does not drop the next poison message: the cursor
  stops before it and the run is degraded. More than `burst` new quarantines in one run looks like a
  broken parser, not bad messages, so the run stops at the next one and is degraded.
- `health` reports the quarantine count beside the run status. A held message does not make the
  consumer unhealthy, and it is never invisible. `release` puts held messages back for one retry.
"""
import email
import html
import json
import re
import sqlite3
from dataclasses import asdict, dataclass

from reliability import seconds

_ID = re.compile(r"[A-Za-z0-9_.-]{1,80}")


class Unparseable(ValueError):
    """The message has no readable text. Deterministic, so it is quarantined, never retried."""


@dataclass(frozen=True)
class QuarantinePolicy:
    capacity: int = 20       # held messages at most; a full quarantine stops the cursor instead of dropping
    burst: int = 2           # new quarantines allowed in one run before the run stops as a parser fault
    max_attempts: int = 3    # failed runs a handler gets on one message before it is quarantined

    def __post_init__(self):
        for name, value in asdict(self).items():
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")


def _part_text(part):
    raw = part.get_payload(decode=True) or b""
    try:
        return raw.decode(part.get_content_charset() or "utf-8", errors="replace")
    except LookupError:  # an unknown charset name still yields readable text
        return raw.decode("utf-8", errors="replace")


def _strip_html(text):
    text = re.sub(r"(?is)<(script|style)\b.*?</\1\s*>", " ", text)
    text = re.sub(r"(?i)<br\s*/?>|</p\s*>|</div\s*>", "\n", text)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return "\n".join(" ".join(line.split()) for line in text.splitlines() if line.strip())


def _calendar_summary(text):
    """Summary and start of the first event. Attendees, links and descriptions are left out."""
    lines = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line[:1] in (" ", "\t") and lines:
            lines[-1] += line[1:]   # RFC 5545 folded line
        elif line:
            lines.append(line)
    fields, depth = {}, []
    for line in lines:
        head, sep, value = line.partition(":")
        if not sep:
            continue
        name = head.split(";", 1)[0].upper()
        if name == "BEGIN":
            depth.append(value.strip().upper())
        elif name == "END":
            if depth:
                depth.pop()
            if value.strip().upper() == "VEVENT" and "SUMMARY" in fields:
                break
        elif name == "METHOD" or (depth[-1:] == ["VEVENT"] and name in ("SUMMARY", "DTSTART")):
            fields.setdefault(name, re.sub(r"\\([,;\\])", r"\1", value).strip())
    if not fields.get("SUMMARY") and not fields.get("DTSTART"):
        return ""
    label = "Calendar cancellation" if fields.get("METHOD", "").upper() == "CANCEL" else "Calendar invitation"
    out = [f"{label}: {fields.get('SUMMARY', '(no title)')}"]
    if fields.get("DTSTART"):
        out.append(f"Starts: {fields['DTSTART']}")
    return "\n".join(out)


def extract_text(raw):
    """Return (kind, text) from the first readable alternative, or raise Unparseable with what was seen."""
    if not isinstance(raw, (bytes, bytearray)):
        raise TypeError("raw message must be bytes")
    message = email.message_from_bytes(bytes(raw))
    found, seen = {}, []
    for part in message.walk():
        if part.is_multipart():
            continue
        kind = part.get_content_type()
        if part.get_content_disposition() == "attachment":
            seen.append(kind + " attachment")
            continue
        text = _part_text(part) if kind in ("text/plain", "text/html", "text/calendar") else ""
        if kind == "text/html":
            text = _strip_html(text)
        elif kind == "text/calendar":
            text = _calendar_summary(text)
        text = text.strip()
        seen.append(kind + ("" if text else " empty"))
        if text:
            found.setdefault(kind, text)
    for kind, label in (("text/plain", "plain"), ("text/html", "html"), ("text/calendar", "calendar")):
        if kind in found:
            return label, found[kind]
    raise Unparseable("no readable text in " + (", ".join(seen) or "an empty message"))


def _rows(listing, after):
    rows = []
    for row in listing:
        if not isinstance(row, (tuple, list)) or len(row) != 2:
            raise ValueError("each listing row must be (seq, message_id)")
        seq, message_id = row
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
            raise ValueError("seq must be a nonnegative integer")
        if not isinstance(message_id, str) or not _ID.fullmatch(message_id):
            raise ValueError("message identifiers must be short labels")
        if seq > after:
            rows.append((seq, message_id))
    rows.sort()
    if len({seq for seq, _ in rows}) != len(rows):
        raise ValueError("two messages share a seq")
    return rows


class Consumer:
    """SQLite state for one consumer: the cursor, handler attempts, the quarantine and the last run."""

    def __init__(self, database, policy=QuarantinePolicy()):
        self.policy = policy
        self.db = sqlite3.connect(database, timeout=5, isolation_level=None)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS config (id INTEGER PRIMARY KEY CHECK (id = 1), policy TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS cursor (id INTEGER PRIMARY KEY CHECK (id = 1), seq INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS attempts (id TEXT PRIMARY KEY, seq INTEGER NOT NULL, failures INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS quarantine (
                id TEXT PRIMARY KEY, seq INTEGER NOT NULL, stage TEXT NOT NULL, reason TEXT NOT NULL,
                held_at REAL NOT NULL, attempts INTEGER NOT NULL, released_at REAL);
            CREATE TABLE IF NOT EXISTS last_run (
                id INTEGER PRIMARY KEY CHECK (id = 1), at REAL NOT NULL, status TEXT NOT NULL, reason TEXT);
        """)
        expected = json.dumps(asdict(policy), sort_keys=True)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute("SELECT policy FROM config").fetchone()
            if row and row[0] != expected:
                raise ValueError("existing database uses a different policy")
            if not row:
                self.db.execute("INSERT INTO config VALUES (1, ?)", (expected,))
                self.db.execute("INSERT INTO cursor VALUES (1, -1)")
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def cursor(self):
        return self.db.execute("SELECT seq FROM cursor").fetchone()[0]

    def held(self):
        """Quarantine entries in seq order, released ones included until their retry runs."""
        names = ("id", "seq", "stage", "reason", "held_at", "attempts", "released_at")
        return [dict(zip(names, row)) for row in self.db.execute(
            "SELECT id, seq, stage, reason, held_at, attempts, released_at FROM quarantine ORDER BY seq")]

    def _write(self, statements):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            for sql, args in statements:
                self.db.execute(sql, args)
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    def release(self, now, message_ids=None):
        """Mark held messages for one retry on the next run, after a parser fix for example."""
        seconds(now)
        wanted = None if message_ids is None else set(message_ids)
        ids = [row["id"] for row in self.held()
               if row["released_at"] is None and (wanted is None or row["id"] in wanted)]
        self._write([("UPDATE quarantine SET released_at=? WHERE id=?", (now, key)) for key in ids])
        return ids

    def _attempt(self, source, handle, message_id):
        """One message: ('ok'|'transport'|'parse'|'handler', detail)."""
        try:
            raw = source.fetch(message_id)
        except Exception as error:
            return "transport", type(error).__name__
        if not isinstance(raw, (bytes, bytearray)):
            return "transport", "fetch returned " + type(raw).__name__
        try:
            _, text = extract_text(raw)
        except Unparseable as error:
            return "parse", str(error)
        try:
            done = handle(message_id, text) is True
        except Exception as error:
            return "handler", type(error).__name__
        return ("ok", "") if done else ("handler", "handler did not confirm")

    def run(self, source, handle, now):
        """Replay released messages, then consume in seq order until done or a stop. Never drops one."""
        seconds(now)
        report = {"status": "ok", "reason": None, "handled": [], "quarantined": [], "recovered": [],
                  "requarantined": [], "retrying": [], "cursor": self.cursor()}

        def finish(status=None, reason=None):
            if status:
                report.update(status=status, reason=reason)
            report["cursor"] = self.cursor()
            self._write([("INSERT OR REPLACE INTO last_run VALUES (1, ?, ?, ?)", (now, report["status"], reason))])
            return report

        # Released messages sit behind the cursor, so they are retried here, once each.
        for entry in [row for row in self.held() if row["released_at"] is not None]:
            outcome, detail = self._attempt(source, handle, entry["id"])
            if outcome == "ok":
                self._write([("DELETE FROM quarantine WHERE id=?", (entry["id"],))])
                report["recovered"].append(entry["id"])
            elif outcome == "transport":
                return finish("degraded", "transport")   # still released; the next run tries again
            else:
                self._write([("UPDATE quarantine SET released_at=NULL, attempts=attempts+1, stage=?, reason=?, "
                              "held_at=? WHERE id=?", (outcome, detail[:160], now, entry["id"]))])
                report["requarantined"].append(entry["id"])

        try:
            rows = _rows(source.list(self.cursor()), self.cursor())
        except Exception as error:
            # A failed list is not an empty inbox, and it is not any one message's fault.
            return finish("degraded", "list-failed:" + type(error).__name__)
        new_holds = 0
        for seq, message_id in rows:
            outcome, detail = self._attempt(source, handle, message_id)
            if outcome == "ok":
                self._write([("UPDATE cursor SET seq=?", (seq,)), ("DELETE FROM attempts WHERE id=?", (message_id,))])
                report["handled"].append(message_id)
                continue
            if outcome == "transport":
                return finish("degraded", "transport")
            if outcome == "handler":
                row = self.db.execute("SELECT failures FROM attempts WHERE id=?", (message_id,)).fetchone()
                failures = (row[0] if row else 0) + 1
                if failures < self.policy.max_attempts:
                    self._write([("INSERT OR REPLACE INTO attempts VALUES (?, ?, ?)", (message_id, seq, failures))])
                    report["retrying"].append(message_id)
                    return finish("degraded", "handler-retry")
            else:
                failures = 1
            if len(self.held()) >= self.policy.capacity:
                return finish("degraded", "quarantine-full")
            if new_holds >= self.policy.burst:
                return finish("degraded", "burst")
            self._write([
                ("INSERT OR IGNORE INTO quarantine VALUES (?, ?, ?, ?, ?, ?, NULL)", (message_id, seq, outcome, detail[:160], now, failures)),
                ("UPDATE cursor SET seq=?", (seq,)),
                ("DELETE FROM attempts WHERE id=?", (message_id,)),
            ])
            new_holds += 1
            report["quarantined"].append(message_id)
        return finish()

    def health(self):
        """The last run's status beside the quarantine count. A held message is visible, not a fault."""
        last = self.db.execute("SELECT at, status, reason FROM last_run").fetchone()
        held = self.held()
        return {"status": "never-ran" if last is None else ("healthy" if last[1] == "ok" else "degraded"),
                "reason": last[2] if last else None, "last_run_at": last[0] if last else None,
                "cursor": self.cursor(), "quarantined": len(held), "capacity": self.policy.capacity,
                "oldest_held_at": min((row["held_at"] for row in held), default=None)}
