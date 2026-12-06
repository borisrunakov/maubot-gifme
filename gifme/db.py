from __future__ import annotations

import json

from mautrix.util.async_db import UpgradeTable, Connection, Scheme

upgrade_table = UpgradeTable()


@upgrade_table.register(description="Table initialization (SQLite FTS4 responses)")
async def upgrade_v1(conn: Connection, scheme: Scheme) -> None:
    if scheme == Scheme.SQLITE:
        await conn.execute(
            """CREATE VIRTUAL TABLE responses USING fts4(
                msg_info TEXT,
                tags TEXT,
                tokenize=porter
            )"""
        )
    # Postgres: FTS4 does not exist; do nothing. v2 will create entries.


@upgrade_table.register(description="Replace responses with columnar entries table and migrate")
async def upgrade_v2(conn: Connection, scheme: Scheme) -> None:
    # Create entries table (dialect-aware)
    if scheme == Scheme.SQLITE:
        await conn.execute("""
            CREATE TABLE entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                original TEXT NOT NULL UNIQUE,
                source TEXT NOT NULL,
                msgtype TEXT NOT NULL,
                mime_type TEXT,
                width INTEGER,
                height INTEGER,
                size INTEGER,
                filename TEXT,
                body TEXT,
                formatted_body TEXT,
                sender TEXT,
                tags TEXT
            )
        """)
    else:
        await conn.execute("""
            CREATE TABLE entries (
                id SERIAL PRIMARY KEY,
                original TEXT NOT NULL UNIQUE,
                source TEXT NOT NULL,
                msgtype TEXT NOT NULL,
                mime_type TEXT,
                width INTEGER,
                height INTEGER,
                size BIGINT,
                filename TEXT,
                body TEXT,
                formatted_body TEXT,
                sender TEXT,
                tags TEXT
            )
        """)

    # Full-text search: GIN on Postgres, no extra object on SQLite (we use LIKE in app)
    if scheme != Scheme.SQLITE:
        await conn.execute("""
            CREATE INDEX idx_entries_tags_fts ON entries
            USING GIN (to_tsvector('english', COALESCE(tags, '')))
        """)

    # Migrate from responses if it exists (SQLite only; Postgres would not have FTS4)
    if await conn.table_exists("responses"):
        rows = await conn.fetch("SELECT docid, msg_info, tags FROM responses")
        for r in rows:
            try:
                j = json.loads(r["msg_info"])
            except (json.JSONDecodeError, TypeError):
                continue
            orig = j.get("original") or ""
            if not orig:
                continue

            # Infer msgtype
            if "body" in j or "sender" in j:
                msgtype = "text"
            elif (j.get("mimetype") or "").lower().startswith("video"):
                msgtype = "video"
            elif (
                "filename" in j
                or "mimetype" in j
                or (isinstance(orig, str) and orig.startswith("mxc:"))
            ):
                msgtype = "image"
            else:
                msgtype = "text"

            tags_val = r["tags"] or ""

            await conn.execute(
                """INSERT INTO entries (
                    original, source, msgtype, mime_type, width, height, size,
                    filename, body, formatted_body, sender, tags
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)""",
                orig,
                "migrated",
                msgtype,
                j.get("mimetype"),
                j.get("width"),
                j.get("height"),
                j.get("size"),
                j.get("filename"),
                j.get("body"),
                j.get("formatted_body"),
                j.get("sender"),
                tags_val,
            )

        await conn.execute("DROP TABLE responses")


@upgrade_table.register(description="Add gifme_web_sessions table for web archive / widget auth")
async def upgrade_v3(conn: Connection, scheme: Scheme) -> None:
    # Portable DDL (TEXT + BIGINT work on both SQLite and Postgres).
    # kind is 'login' (single-use magic-link token) or 'session' (browser/widget session).
    await conn.execute(
        """
        CREATE TABLE gifme_web_sessions (
            token      TEXT PRIMARY KEY,
            user_id    TEXT NOT NULL,
            kind       TEXT NOT NULL,
            expires_at BIGINT NOT NULL
        )
        """
    )


@upgrade_table.register(description="Local media store: keep own copies of saved files")
async def upgrade_v4(conn: Connection, scheme: Scheme) -> None:
    # current_mxc: the copy on the homeserver that is currently in use. NULL means
    #              `original` itself. Changes when the bot re-uploads a file that the
    #              homeserver deleted (e.g. Synapse media retention).
    # local_file:  file name of gifme's own copy inside the local media folder.
    # media_checked_at: unix time the homeserver copy was last confirmed to exist
    #              (downloading it also resets Synapse's "last accessed" clock).
    # `original` is never changed: it stays the entry's identity, so tags/delete
    # keep working on messages the bot sent before a re-upload.
    await conn.execute("ALTER TABLE entries ADD COLUMN current_mxc TEXT")
    await conn.execute("ALTER TABLE entries ADD COLUMN local_file TEXT")
    await conn.execute("ALTER TABLE entries ADD COLUMN media_checked_at BIGINT")


@upgrade_table.register(description="Encrypted entries from encrypted rooms")
async def upgrade_v5(conn: Connection, scheme: Scheme) -> None:
    # encrypted: 1 = saved in an encrypted room. The homeserver copy and the local
    #            copy are ciphertext; the entry is only ever sent to encrypted rooms.
    # file_info: JSON of the Matrix EncryptedFile (iv, hashes, key metadata) with the
    #            file key itself wrapped by the master key derived from the passphrase.
    await conn.execute("ALTER TABLE entries ADD COLUMN encrypted INTEGER NOT NULL DEFAULT 0")
    await conn.execute("ALTER TABLE entries ADD COLUMN file_info TEXT")
    # kdf_salt / key_check for the passphrase-derived master key
    await conn.execute(
        "CREATE TABLE gifme_meta (name TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
