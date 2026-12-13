# gifme - a maubot plugin to overcome the fact that giphy kinda sucks

from typing import Awaitable, Type, Optional, Tuple
import asyncio
import base64
import functools
import hashlib
import json
import os
import re
import random
import time
import secrets
import urllib.parse
from collections import OrderedDict

from aiohttp.web import Request, Response, json_response

from mautrix.client import Client
from mautrix.types import (Event, MessageType, EventID, UserID, FileInfo, EventType, RoomID,
                            MediaMessageEventContent, TextMessageEventContent, ContentURI,
                            ReactionEvent, RedactionEvent, ImageInfo, RelationType, Format)
from mautrix.util.config import BaseProxyConfig, ConfigUpdateHelper
from maubot import Plugin, MessageEvent
from maubot.handlers import command, event, web

from .web import (WIDGET_API_SRC, mxc_to_proxy_url, render_style_css, render_card_html,
                  render_gallery_html, render_bootstrap_html, render_message_html)

# Optional: for decrypting images in encrypted rooms
try:
    from mautrix.types import EncryptedEvent
except ImportError:
    class _EncryptedEventPlaceholder:
        pass
    EncryptedEvent = _EncryptedEventPlaceholder  # isinstance never matches

try:
    from mautrix.crypto.attachments import decrypt_attachment
except ImportError:
    decrypt_attachment = None

# Matrix attachment encryption (AES-CTR, same as Element) and AES-GCM for wrapping
# file keys. Both come with maubot's encryption support (pycryptodome).
try:
    from mautrix.crypto.attachments import encrypt_attachment
    from mautrix.types import EncryptedFile
    try:
        from Crypto.Cipher import AES as _AES
    except ImportError:
        from Cryptodome.Cipher import AES as _AES
except ImportError:
    encrypt_attachment = None
    EncryptedFile = None
    _AES = None

# database table related things
from .db import upgrade_table

# instance id -> (kdf salt, master key). Lives only in this maubot process's memory, so
# an unlock survives an instance restart (e.g. a config edit) but not a maubot restart
# or a plugin upgrade (the module is re-imported).
_KEY_CACHE: dict = {}

# saved entries from these sources are never copied to the local folder
_NO_LOCAL_SOURCES = frozenset({"giphy", "klipy", "duckduckgo"})

# DuckDuckGo has no official API and blocks requests without a realistic browser
# User-Agent, so we send one on every request (token, i.js, image download). The
# vqd token is bound to this UA, so it must stay static.
_DDG_USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")


# Klipy webp CDN URL → stable gifproxy media id. The proxy (https://mau.dev/gomuks/gifproxy)
# reconstructs the path from this id via split_idx [32, 34, 36]; we concatenate the four
# captured path components to form the id, matching gomuks-web's gif picker.
_KLIPY_WEBP_RE = re.compile(
    r"https://static\.klipy\.com/ii/([a-f0-9]{32})/([a-f0-9]{2})/([a-f0-9]{2})/([A-Za-z0-9]+)\.webp"
)


class Config(BaseProxyConfig):
    def do_update(self, helper: ConfigUpdateHelper) -> None:
        helper.copy("command_aliases")
        helper.copy("allow_fallback")
        helper.copy("fallback_threshold")
        helper.copy("giphy_api_key")
        helper.copy("klipy_api_key")
        helper.copy("use_media_proxy")
        helper.copy("giphy_proxy")
        helper.copy("klipy_proxy")
        helper.copy("fallback_result_pool")
        helper.copy("duckduckgo_force_gif")
        helper.copy("duckduckgo_size")
        helper.copy("duckduckgo_safesearch")
        helper.copy("duckduckgo_result_pool")
        helper.copy("allow_non_files")
        helper.copy("restrict_users")
        helper.copy("allowed_users")
        # renamed in 1.7.2: the old name suggested files get decrypted, which they don't
        helper.copy("save_from_encrypted_rooms")
        # an old-style line is only present if someone added it after the upgrade
        # removed it, so it is the most recent intent and wins
        helper.copy("decryption_for_save", "save_from_encrypted_rooms")
        helper.copy("react_search_triggers")
        helper.copy("web_enabled")
        helper.copy("web_page_size")
        helper.copy("web_magiclink_ttl")
        helper.copy("web_session_ttl")
        helper.copy("web_restrict_to_allowed_users")
        helper.copy("base_url")
        helper.copy("local_store_enabled")
        helper.copy("local_store_path")
        helper.copy("homeserver_media_lifetime_days")
        helper.copy("media_refresh_margin_days")
        helper.copy("media_maintenance_interval_minutes")
        helper.copy("media_maintenance_batch")
        helper.copy("encryption_passphrase_file")
        helper.copy("unlock_users")
        helper.copy("unlock_ask_on_start")


class GifMe(Plugin):

    async def start(self) -> None:
        self.config.load_and_update()
        self._saved_reaction_event_ids: set = set()
        self._gif_trigger_event_ids: set = set()
        self._web_media_cache: "OrderedDict[str, Tuple[str, bytes]]" = OrderedDict()
        self._web_media_cache_max: int = 128
        self._media_dir: str = ""
        self._maintenance_task: Optional[asyncio.Task] = None
        self._master_key: Optional[bytes] = None
        self._key_status: str = "not configured"
        self._pending_secret: dict = {}
        self._unlock_failures: dict = {}
        self._ask_task: Optional[asyncio.Task] = None
        await self._load_master_key()
        if self._master_key is None:
            await self._restore_cached_key()
        if (self._master_key is None and self.config["unlock_ask_on_start"]
                and self.config["unlock_users"] and self._encryption_available()):
            self._ask_task = asyncio.create_task(self._ask_for_unlock())
        if self.config["local_store_enabled"]:
            self._media_dir = self._resolve_media_dir()
            os.makedirs(self._media_dir, exist_ok=True)
            try:
                waiting = await self.database.fetchval(
                    "SELECT COUNT(*) FROM entries WHERE msgtype IN ('image', 'video') "
                    "AND original LIKE 'mxc://%' AND local_file IS NULL AND media_checked_at IS NULL")
            except Exception:
                waiting = "?"
            self.log.info("gifme local media store: %s (entries not copied yet: %s)",
                          self._media_dir, waiting)
            self._maintenance_task = asyncio.create_task(self._maintenance_loop())

    async def stop(self) -> None:
        if getattr(self, "_ask_task", None):
            self._ask_task.cancel()
        if self._maintenance_task:
            self._maintenance_task.cancel()
            try:
                await self._maintenance_task
            except (asyncio.CancelledError, Exception):
                pass
            self._maintenance_task = None

    # ------------------------------------------------------------------ #
    #  local media store                                                  #
    #                                                                     #
    #  gifme keeps its own copy of every saved image/video in a folder.   #
    #  The copy on the homeserver is treated as disposable: if the        #
    #  homeserver deleted it (e.g. Synapse media retention), the bot      #
    #  uploads its own copy again and remembers the new mxc:// URI.       #
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    #  encryption for entries saved in encrypted rooms                    #
    #                                                                     #
    #  Each such file is a normal Matrix encrypted attachment (random     #
    #  AES-CTR key per file, like Element). Only ciphertext is uploaded   #
    #  and kept locally. The per-file key is stored wrapped (AES-GCM)     #
    #  with a master key derived from a passphrase that is read at start  #
    #  (e.g. a systemd credential) and only ever held in memory.          #
    # ------------------------------------------------------------------ #

    _KDF = {"n": 2 ** 15, "r": 8, "p": 1, "maxmem": 64 * 1024 * 1024, "dklen": 32}
    _KEY_CHECK = b"gifme-key-check-v1"

    @staticmethod
    def _b64e(b: bytes) -> str:
        return base64.b64encode(b).decode()

    @staticmethod
    def _b64d(s: str) -> bytes:
        return base64.b64decode(s)

    def _wrap(self, plain: bytes, key: Optional[bytes] = None) -> str:
        cipher = _AES.new(key or self._master_key, _AES.MODE_GCM)
        ct, tag = cipher.encrypt_and_digest(plain)
        return self._b64e(cipher.nonce + tag + ct)

    def _unwrap(self, blob: str, key: Optional[bytes] = None) -> bytes:
        raw = self._b64d(blob)
        cipher = _AES.new(key or self._master_key, _AES.MODE_GCM, nonce=raw[:16])
        return cipher.decrypt_and_verify(raw[32:], raw[16:32])

    async def _meta_get(self, name: str) -> Optional[str]:
        return await self.database.fetchval("SELECT value FROM gifme_meta WHERE name = $1", name)

    async def _meta_set(self, name: str, value: str) -> None:
        await self.database.execute("INSERT INTO gifme_meta (name, value) VALUES ($1, $2)", name, value)

    def _encryption_available(self) -> bool:
        return encrypt_attachment is not None and _AES is not None

    async def _load_master_key(self) -> None:
        """Read the passphrase file, derive the master key, verify it. On any problem
        the bot stays 'locked': encrypted entries can't be saved or sent, everything
        else works normally. The passphrase and key are never written anywhere."""
        raw_path = (self.config["encryption_passphrase_file"] or "").strip()
        path = os.path.expandvars(os.path.expanduser(raw_path)) if raw_path else ""
        if not path or "$" in path or not os.path.isfile(path):
            self._key_status = "locked (no passphrase file)"
            self.log.info("gifme encryption: no passphrase file at %r, encrypted rooms are locked", raw_path)
            return
        if not self._encryption_available():
            self._key_status = "unavailable (maubot has no encryption support installed)"
            self.log.warning("gifme encryption: pycryptodome/mautrix crypto missing, encrypted rooms are locked")
            return
        try:
            with open(path, "rb") as f:
                passphrase = f.read().strip()
        except OSError as e:
            self._key_status = "locked (passphrase file unreadable)"
            self.log.warning("gifme encryption: cannot read %s: %s", path, e)
            return
        if not passphrase:
            self._key_status = "locked (passphrase file empty)"
            return
        if await self._unlock_with(passphrase):
            self.log.info("gifme encryption: key loaded from passphrase file")
        else:
            self.log.error("gifme encryption: WRONG passphrase in file, encrypted rooms are locked")

    async def _derive(self, passphrase: bytes, salt_b64: str) -> bytes:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, functools.partial(
            hashlib.scrypt, passphrase, salt=self._b64d(salt_b64), **self._KDF))

    def _key_matches(self, key: bytes, check: str) -> bool:
        try:
            return self._unwrap(check, key) == self._KEY_CHECK
        except Exception:
            return False

    async def _unlock_with(self, passphrase: bytes) -> bool:
        """Derive the master key; on first use also set it up. Returns success."""
        salt_b64 = await self._meta_get("kdf_salt")
        if salt_b64 is None:
            salt_b64 = self._b64e(os.urandom(16))
            await self._meta_set("kdf_salt", salt_b64)
        key = await self._derive(passphrase, salt_b64)
        check = await self._meta_get("key_check")
        if check is None:
            await self._meta_set("key_check", self._wrap(self._KEY_CHECK, key))
        elif not self._key_matches(key, check):
            self._key_status = "locked (wrong passphrase)"
            return False
        self._master_key = key
        self._key_status = "loaded"
        _KEY_CACHE[self.id] = (salt_b64, key)
        return True

    async def _restore_cached_key(self) -> None:
        cached = _KEY_CACHE.get(self.id)
        if not cached or not self._encryption_available():
            return
        salt_b64, key = cached
        check = await self._meta_get("key_check")
        if salt_b64 == await self._meta_get("kdf_salt") and check and self._key_matches(key, check):
            self._master_key = key
            self._key_status = "loaded"
            self.log.info("gifme encryption: key restored from memory after instance restart")
        else:
            _KEY_CACHE.pop(self.id, None)

    def _may_unlock(self, user_id) -> bool:
        return str(user_id) in [str(u) for u in (self.config["unlock_users"] or [])]

    async def _redact_secret(self, evt) -> bool:
        try:
            await self.client.redact(evt.room_id, evt.event_id, reason="contained a passphrase")
            return True
        except Exception as e:
            self.log.warning("could not redact a message containing a passphrase: %s", e)
            return False

    def _rate_limited(self, user_id) -> bool:
        count, since = self._unlock_failures.get(str(user_id), (0, 0))
        if time.time() - since > 900:
            return False
        return count >= 5

    def _note_failure(self, user_id) -> None:
        count, since = self._unlock_failures.get(str(user_id), (0, 0))
        if time.time() - since > 900:
            count, since = 0, time.time()
        self._unlock_failures[str(user_id)] = (count + 1, since)

    def _confirmed(self, kind: str, user_id, secret: str) -> bool:
        """Two-step confirmation: True only if the same secret was sent just before."""
        digest = hashlib.sha256(secret.encode()).hexdigest()
        key = (kind, str(user_id))
        if self._pending_secret.get(key) == digest:
            del self._pending_secret[key]
            return True
        self._pending_secret[key] = digest
        return False

    async def _get_encrypted_dm(self, user_id: str) -> Optional[str]:
        """An encrypted direct chat with user_id: an existing one, or a new one."""
        try:
            direct = await self.client.get_account_data("m.direct")
        except Exception:
            direct = None
        if isinstance(direct, dict):
            for r in (direct.get(user_id) or []):
                try:
                    members = await self.client.get_joined_members(r)
                except Exception:
                    continue
                if user_id in members and self.client.mxid in members \
                        and (await self._room_encryption(r)) is True:
                    return r
        try:
            room_id = await self.client.create_room(
                invitees=[user_id], is_direct=True, name="gifme",
                initial_state=[{"type": "m.room.encryption", "state_key": "",
                                "content": {"algorithm": "m.megolm.v1.aes-sha2"}}],
            )
        except Exception as e:
            self.log.warning("could not create encrypted DM with %s: %s", user_id, e)
            return None
        room_id = getattr(room_id, "room_id", room_id)
        try:
            direct = direct if isinstance(direct, dict) else {}
            direct.setdefault(user_id, []).append(room_id)
            await self.client.set_account_data("m.direct", direct)
        except Exception:
            pass
        return room_id

    async def _fresh_room_key(self, room_id) -> None:
        """Make the next message in room_id start a new room key that is shared with
        everyone currently in the room. Needed for a direct chat the bot created:
        maubot's crypto library creates the first key for joined members only and does
        not share it again when the invited user joins, so that user would see
        'Unable to decrypt' for every message the bot sends there."""
        crypto = getattr(self.client, "crypto", None)
        store = getattr(crypto, "crypto_store", None)
        if store is None:
            return
        try:
            await store.remove_outbound_group_session(room_id)
        except Exception as e:
            self.log.debug("could not reset room key for %s: %s", room_id, e)

    async def _wait_until_joined(self, room_id, user_id: str, timeout: int = 7 * 86400) -> bool:
        """Poll until user_id has joined room_id (they were just invited)."""
        waited = 0
        while waited < timeout:
            try:
                if user_id in await self.client.get_joined_members(room_id):
                    return True
            except Exception:
                pass
            await asyncio.sleep(15)
            waited += 15
        return False

    async def _ask_one(self, user: str, text: str) -> None:
        room = await self._get_encrypted_dm(user)
        if not room:
            return
        # don't send before they joined: they could never decrypt that message
        if not await self._wait_until_joined(room, user):
            self.log.warning("%s did not join the unlock chat, not asking", user)
            return
        if self._master_key is not None:
            return  # unlocked meanwhile (e.g. by someone else)
        await self._fresh_room_key(room)
        try:
            await self.client.send_notice(room, text)
        except Exception as e:
            self.log.warning("could not ask %s to unlock: %s", user, e)

    async def _ask_for_unlock(self) -> None:
        await asyncio.sleep(20)  # let the client finish starting
        if self._master_key is not None:
            return
        p = f"!{self.get_command_name()}"
        if await self._meta_get("key_check") is None:
            text = (f"🔐 gifme: to enable saving from encrypted rooms, choose a passphrase and send "
                    f"`{p} unlock <passphrase>` here, twice to confirm. Keep it safe: if it is lost, "
                    f"entries from encrypted rooms can't be recovered.")
        else:
            text = (f"🔒 gifme was restarted: entries from encrypted rooms are locked. "
                    f"Unlock by sending `{p} unlock <passphrase>` here.")
        await asyncio.gather(*(self._ask_one(str(u), text) for u in (self.config["unlock_users"] or [])))

    async def _room_encryption(self, room_id) -> Optional[bool]:
        """True/False if known, None if it could not be determined."""
        store = getattr(self.client, "state_store", None)
        if store is not None:
            try:
                if await store.is_encrypted(room_id):
                    return True
            except Exception:
                pass
        try:
            await self.client.get_state_event(room_id, EventType.ROOM_ENCRYPTION)
            return True
        except Exception as e:
            if self._http_status(e) == 404 or type(e).__name__ == "MNotFound":
                return False
            return None

    def _entry_encrypted(self, row) -> bool:
        return bool(self._row_get(row, "encrypted") or 0)

    async def _allow_encrypted_in(self, room_id) -> bool:
        """Encrypted entries may only go to rooms known to be encrypted, and only
        while the key is loaded."""
        return self._master_key is not None and (await self._room_encryption(room_id)) is True

    async def _filter_for_room(self, entries: list, room_id) -> list:
        if not any(self._entry_encrypted(e) for e in entries):
            return entries
        if await self._allow_encrypted_in(room_id):
            return entries
        return [e for e in entries if not self._entry_encrypted(e)]

    def _file_key_info(self, row) -> Optional[dict]:
        """Full EncryptedFile dict (without url) with the file key unwrapped."""
        if self._master_key is None:
            return None
        try:
            fi = json.loads(self._row_get(row, "file_info") or "")
            k = self._unwrap(fi["key"].pop("k_wrapped")).decode()
            fi["key"]["k"] = k
            return fi
        except Exception as e:
            self.log.warning("entry %s: cannot unwrap file key: %s", self._row_get(row, "id"), e)
            return None

    @staticmethod
    def _sha256_b64(data: bytes) -> str:
        return base64.b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")

    async def _prepare_encrypted(self, info: dict) -> dict:
        """For a save from an encrypted room: make sure only ciphertext is stored.
        Returns DB column values (current_mxc, file_info, local_file, media_checked_at)."""
        content = info.pop("_content")
        enc = getattr(content, "file", None)
        if enc is not None and getattr(enc, "url", None):
            # already an encrypted attachment: keep the sender's ciphertext and key
            ciphertext = await self._download_media(enc.url)
            expected = (getattr(enc, "hashes", None) or {}).get("sha256")
            if expected and self._sha256_b64(ciphertext).rstrip("=") != expected.rstrip("="):
                raise ValueError("downloaded file does not match its hash")
            ef = enc.serialize()
            live = str(enc.url)
        else:
            # plain file posted in an encrypted room: encrypt it now, upload ciphertext only
            plaintext = await self._download_media(content.url)
            ciphertext, ef_obj = encrypt_attachment(plaintext)
            live = str(await self.client.upload_media(
                ciphertext, mime_type="application/octet-stream", filename=None))
            ef = ef_obj.serialize()
        ef.pop("url", None)
        ef["key"]["k_wrapped"] = self._wrap(ef["key"].pop("k").encode())
        cols = {
            "current_mxc": live if live != info["original"] else None,
            "file_info": json.dumps(ef),
            "local_file": None,
            "media_checked_at": int(time.time()),
        }
        if self.config["local_store_enabled"] and self._media_dir and self._wants_local(info):
            cols["local_file"] = self._write_local(ciphertext, None, suffix=".enc")
        return cols

    def _resolve_media_dir(self) -> str:
        configured = (self.config["local_store_path"] or "").strip()
        if configured:
            return os.path.abspath(os.path.expanduser(configured))
        # maubot's docker image keeps persistent data in /data
        if os.path.isdir("/data") and os.access("/data", os.W_OK):
            return os.path.join("/data", "gifme-media", self.id)
        return os.path.abspath(os.path.join("gifme-media", self.id))

    def _bot_server(self) -> str:
        return str(self.client.mxid).split(":", 1)[1]

    @staticmethod
    def _mxc_server(mxc: str) -> str:
        return mxc[6:].split("/", 1)[0] if mxc.startswith("mxc://") else ""

    def _wants_local(self, row_or_info) -> bool:
        if isinstance(row_or_info, dict):
            src = row_or_info.get("source")
        else:
            src = self._row_get(row_or_info, "source")
        return (src or "") not in _NO_LOCAL_SOURCES

    def _is_media_row(self, row) -> bool:
        return (self._row_get(row, "msgtype") in ("image", "video")
                and str(self._row_get(row, "original") or "").startswith("mxc://"))

    def _live_mxc(self, row) -> str:
        """The homeserver copy currently in use for this entry."""
        return self._row_get(row, "current_mxc") or self._row_get(row, "original") or ""

    def _local_path(self, name: str) -> str:
        # names are generated by us (sha256 + suffix); basename() guards anyway
        return os.path.join(self._media_dir, os.path.basename(name))

    def _has_local(self, row) -> bool:
        name = self._row_get(row, "local_file")
        return bool(name) and bool(self._media_dir) and os.path.isfile(self._local_path(name))

    def _write_local(self, data: bytes, mimetype: Optional[str], suffix: Optional[str] = None) -> str:
        """Store bytes under their sha256 (identical files are kept once). Returns file name."""
        name = hashlib.sha256(data).hexdigest() + (suffix or self._mimetype_to_suffix(mimetype))
        path = self._local_path(name)
        if not os.path.isfile(path):
            tmp = path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)  # atomic: never leaves a half-written file
        return name

    def _read_local(self, name: str) -> bytes:
        with open(self._local_path(name), "rb") as f:
            return f.read()

    def _refresh_after_seconds(self) -> int:
        """How long a confirmed homeserver copy is trusted without checking again."""
        lifetime = int(self.config["homeserver_media_lifetime_days"] or 0)
        margin = int(self.config["media_refresh_margin_days"] or 0)
        days = max(1, lifetime - margin) if lifetime > 0 else 30
        return days * 86400

    @staticmethod
    def _http_status(e: Exception) -> Optional[int]:
        for attr in ("status", "http_status"):
            v = getattr(e, attr, None)
            if isinstance(v, int):
                return v
        return None

    async def _ensure_media(self, row, force: bool = False) -> Optional[str]:
        """Make sure the entry's file exists on the homeserver and locally.

        Returns the mxc:// URI to send, or None if the file is lost everywhere.
          * confirmed recently and local copy present -> trust it, no network call
          * otherwise download it from the homeserver: that confirms it exists, resets
            Synapse's last-access clock, and fills in the local copy if missing
          * homeserver says it is gone -> upload the local copy again (new mxc)
        """
        mxc = self._live_mxc(row)
        if not self.config["local_store_enabled"] or not self._is_media_row(row):
            return mxc
        entry_id = self._row_get(row, "id")
        now = int(time.time())
        checked = int(self._row_get(row, "media_checked_at") or 0)
        has_local = self._has_local(row)
        wants_local = self._wants_local(row)
        if (not force and (has_local or not wants_local)
                and now - checked < self._refresh_after_seconds()):
            return mxc

        mime = self._row_get(row, "mime_type")
        try:
            data = await self.client.download_media(mxc)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            status = self._http_status(e)
            remote = self._mxc_server(mxc) != self._bot_server()
            # gone for good on our server, or a foreign/proxy server we can't rely on
            if not has_local:
                if status == 404:
                    # the homeserver confirms the file is gone and we never copied it
                    self.log.warning("entry %s: %s is gone and there is no local copy", entry_id, mxc)
                    await self.database.execute(
                        "UPDATE entries SET media_checked_at = $1 WHERE id = $2", now, entry_id)
                    return None
                # not a definite "gone" (e.g. the other server is down, 502/504, timeout):
                # leave it "not copied yet" and retry later instead of giving up
                self._retry_later()[entry_id] = now + self._RETRY_DELAY
                self.log.warning("entry %s: could not copy %s yet (%s), will retry", entry_id, mxc, e)
                return mxc
            if status != 404 and not remote:
                self.log.warning("could not check %s (%s), sending it as is", mxc, e)
                return mxc
            data = self._read_local(self._row_get(row, "local_file"))
            enc_entry = self._entry_encrypted(row)
            new_mxc = await self.client.upload_media(
                data,
                mime_type="application/octet-stream" if enc_entry else (mime or "application/octet-stream"),
                filename=None if enc_entry else (self._row_get(row, "filename") or None),
            )
            await self.database.execute(
                "UPDATE entries SET current_mxc = $1, media_checked_at = $2 WHERE id = $3",
                str(new_mxc), now, entry_id)
            self.log.info("entry %s: %s was gone, re-uploaded as %s", entry_id, mxc, new_mxc)
            return str(new_mxc)

        self._retry_later().pop(entry_id, None)
        if has_local or not wants_local:
            # GIPHY/Klipy/DuckDuckGo entries: only confirm (and keep alive) the homeserver copy
            await self.database.execute(
                "UPDATE entries SET media_checked_at = $1 WHERE id = $2", now, entry_id)
        else:
            name = self._write_local(data, mime, suffix=".enc" if self._entry_encrypted(row) else None)
            await self.database.execute(
                "UPDATE entries SET local_file = $1, media_checked_at = $2 WHERE id = $3",
                name, now, entry_id)
        return mxc

    async def _maintenance_loop(self) -> None:
        await asyncio.sleep(30)  # let maubot finish starting
        while True:
            try:
                await self._maintenance_pass()
            except asyncio.CancelledError:
                raise
            except Exception:
                self.log.exception("gifme media maintenance failed")
            minutes = int(self.config["media_maintenance_interval_minutes"] or 60)
            await asyncio.sleep(max(1, minutes) * 60)

    _RETRY_DELAY = 6 * 3600  # wait before retrying a file that could not be fetched

    def _retry_later(self) -> dict:
        """entry id -> unix time before which the maintenance task skips it."""
        if not hasattr(self, "_retry_after"):
            self._retry_after = {}
        return self._retry_after

    async def _maintenance_pass(self) -> dict:
        """Process the entries that are due: entries never copied come first (all of
        them, before any re-check), then those confirmed longest ago."""
        now = int(time.time())
        cutoff = now - self._refresh_after_seconds()
        batch = int(self.config["media_maintenance_batch"] or 50)
        retry = self._retry_later()
        for k in [k for k, t in retry.items() if t <= now]:
            del retry[k]
        rows = await self.database.fetch(
            """SELECT * FROM entries
               WHERE msgtype IN ('image', 'video') AND original LIKE 'mxc://%'
                 AND (media_checked_at IS NULL OR media_checked_at < $1)
               ORDER BY COALESCE(media_checked_at, 0), id
               LIMIT $2""",
            cutoff, batch + len(retry),
        )
        rows = [r for r in rows if self._row_get(r, "id") not in retry][:batch]
        stats = {"checked": 0, "reuploaded": 0, "lost": 0, "retry_later": 0}
        for row in rows:
            before = self._live_mxc(row)
            try:
                result = await self._ensure_media(row, force=True)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.log.warning("maintenance of entry %s failed: %s", self._row_get(row, "id"), e)
                continue
            stats["checked"] += 1
            if self._row_get(row, "id") in retry:
                stats["retry_later"] += 1
            elif result is None:
                stats["lost"] += 1
            elif result != before:
                stats["reuploaded"] += 1
        if rows:
            self.log.info("gifme media maintenance: %s", stats)
        return stats

    async def _pick_entry(self, entries: list) -> Optional[dict]:
        """Pick a random entry from the best-ranked tier whose media is available."""
        best_rank = self._row_get(entries[0], "_rank", 999)
        best_tier = [e for e in entries if self._row_get(e, "_rank", 999) == best_rank]
        random.shuffle(best_tier)
        for row in best_tier:
            enc_info = None
            if self._entry_encrypted(row) and self._is_media_row(row):
                enc_info = self._file_key_info(row)
                if enc_info is None:
                    continue  # key not loaded / unusable
            mxc = await self._ensure_media(row)
            if mxc is None:
                continue  # lost everywhere; try another match
            info = self.row_to_info(row)
            info["url"] = mxc
            if enc_info is not None:
                enc_info["url"] = mxc
                info["enc_file"] = enc_info
            return info
        return None

    def _original_from_content(self, content, sender=None) -> Optional[str]:
        """Entry identity of a message: the bot's own messages carry it in the
        org.jobmachine.gifme.mxorig key (the url may be a newer re-upload)."""
        if sender is None or sender == self.client.mxid:
            try:
                orig = content.get("org.jobmachine.gifme.mxorig")
            except (AttributeError, TypeError):
                orig = None
            if orig:
                return orig
        url = getattr(content, "url", None)
        if not url:
            enc = getattr(content, "file", None)
            url = getattr(enc, "url", None) if enc is not None else None
        return url

    def get_command_name(self) -> str:
        return self.config["command_aliases"][0]

    def is_alias(self, command: str) -> bool:
        return command in self.config["command_aliases"]

    def _is_search_trigger(self, key: str) -> bool:
        """True if a reaction key matches a configured react_search_triggers entry.
        Strips the emoji variation selector (U+FE0F) and casefolds so emoji and
        text reactions both match robustly."""
        def norm(s: str) -> str:
            return (s or "").strip().replace("️", "").casefold()
        k = norm(key)
        if not k:
            return False
        for t in (self.config["react_search_triggers"] or []):
            if k == norm(str(t)):
                return True
        return False

    def sanistring(self, query: str) -> str:
        sani = re.sub(r'(\.[a-zA-Z0-9]+)$', '', query) # strip file suffixes first
        sani = re.sub(r'(_|-|\.)', ' ', sani) # substitute common delimiters with normal spaces
        sani = re.sub(r'[^a-zA-Z0-9\s]', '', sani).lower() # strip out any other special characters and make lowercase
        return sani

    def _mimetype_to_suffix(self, mimetype: Optional[str]) -> str:
        """Map mimetype to a file suffix. Default .bin for unknown."""
        if not mimetype:
            return ".bin"
        m = (mimetype or "").strip().lower()
        return {
            "image/webp": ".webp",
            "image/gif": ".gif",
            "image/png": ".png",
            "image/jpeg": ".jpg",
            "image/jpg": ".jpg",
            "image/svg+xml": ".svg",
            "video/mp4": ".mp4",
            "video/webm": ".webm",
        }.get(m, ".bin")

    def _resolve_filename_for_media(self, content) -> str:
        """
        Resolve a filename for image/video content. Matrix uses body for captions
        now; prefer an explicit filename, else treat body as caption and derive.
        - If content.filename is set: use as-is.
        - Else if body ends in a suffix matching the mimetype: use body as-is.
        - Else: sanitize body and append the mimetype-derived suffix.
        """
        explicit = getattr(content, "filename", None)
        if explicit and str(explicit).strip():
            return str(explicit).strip()
        body = getattr(content, "body", None) or ""
        info = getattr(content, "info", None)
        mime = getattr(info, "mimetype", None) if info else None
        suffix = self._mimetype_to_suffix(mime)
        if body and suffix and body.lower().endswith(suffix.lower()):
            return body
        base = self.sanistring(body) or "image"
        return base + suffix

    async def _search_giphy(self, query: str, limit: int = 50) -> list:
        """Query the GIPHY search API and return a list of normalized candidate
        dicts. Raises on HTTP/parse errors; returns [] when there are no results."""
        query = self.sanistring(query)
        url_params = urllib.parse.urlencode(
            {"q": query, "api_key": self.config["giphy_api_key"], "limit": limit}
        )
        async with self.http.get(
            "https://api.giphy.com/v1/gifs/search?{}".format(url_params)
        ) as api_response:
            if api_response.status != 200:
                raise RuntimeError(f"GIPHY search API returned {api_response.status}")
            api_data = await api_response.json()
        out = []
        for g in (api_data.get("data") or []):
            try:
                orig = g["images"]["original"]
                out.append({
                    "id": g["id"],
                    "slug": g.get("slug") or query or "gif",
                    "gif_url": orig["url"],
                    "gif_size": int(orig.get("size") or 0),
                    "webp_url": orig["webp"],
                    "webp_size": int(orig.get("webp_size") or 0),
                    "width": int(orig.get("width") or 0) or 480,
                    "height": int(orig.get("height") or 0) or 270,
                })
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def _pick_from_pool(self, candidates: list):
        """Randomly pick from the top `fallback_result_pool` relevance-ranked
        giphy/klipy candidates. The search helpers fetch a large page for the
        widget; picking from all of it surfaces poorly-matching long-tail results."""
        try:
            pool = int(self.config["fallback_result_pool"])
        except (TypeError, ValueError):
            pool = 5
        pool = max(1, min(pool, len(candidates)))
        return random.choice(candidates[:pool])

    async def get_giphy(self, evt: MessageEvent, query: str) -> None:
        query = self.sanistring(query)
        try:
            candidates = await self._search_giphy(query)
        except Exception as e:
            await evt.reply(f"Something went wrong talking to the Giphy search API: {e}")
            return None
        if not candidates:
            await evt.reply("i couldn't find anything on Giphy for that, sorry.")
            return None
        picked = self._pick_from_pool(candidates)

        info = {
            "source": "giphy",
            "width": picked["width"],
            "height": picked["height"],
        }

        proxy = (self.config["giphy_proxy"] or "").strip()
        if self.config["use_media_proxy"] and proxy:
            info["original"] = f"mxc://{proxy}/{picked['id']}"
            info["mimetype"] = "image/webp"
            info["size"] = picked["webp_size"]
            # filename drives auto-derived tags on save, so keep it the query
            # (matches the legacy giphy path and klipy)
            info["filename"] = f"{query}.webp"
            return info

        # legacy behavior: download the gif and upload it to our media repo
        info["mimetype"] = "image/gif"
        info["size"] = picked["gif_size"]
        info["filename"] = f"{query}.gif"
        async with self.http.get(picked["gif_url"]) as response:
            if response.status != 200:
                await evt.reply(
                    f"Something went wrong downloading the image from Giphy: {response.status}"
                )
                return None
            imgdata = await response.read()
        try:
            info["original"] = await self.client.upload_media(
                imgdata, mime_type=info["mimetype"], filename=info["filename"]
            )
        except Exception as e:
            await evt.reply(f"Oops, I had an accident uploading my image to matrix: {e}")
            return None
        return info

    async def _search_klipy(self, query: str, limit: int = 50) -> list:
        """Query the Klipy search API (webp format) and return normalized candidate
        dicts whose `id` is the gifproxy media id. Raises on HTTP/parse errors;
        returns [] when there are no usable results."""
        query = self.sanistring(query)
        url_params = urllib.parse.urlencode(
            {"q": query, "key": self.config["klipy_api_key"], "limit": limit,
             "media_filter": "webp"}
        )
        async with self.http.get(
            "https://api.klipy.com/v2/search?{}".format(url_params)
        ) as api_response:
            if api_response.status != 200:
                raise RuntimeError(f"Klipy search API returned {api_response.status}")
            api_data = await api_response.json()
        out = []
        for g in (api_data.get("results") or []):
            try:
                webp = g["media_formats"]["webp"]
                m = _KLIPY_WEBP_RE.match(webp["url"])
                if not m:
                    continue
                out.append({
                    "id": m.group(1) + m.group(2) + m.group(3) + m.group(4),
                    "webp_url": webp["url"],
                    "size": int(webp.get("size") or 0),
                    "width": int(webp["dims"][0]) or 480,
                    "height": int(webp["dims"][1]) or 270,
                })
            except (KeyError, TypeError, ValueError, IndexError):
                continue
        return out

    async def get_klipy(self, evt: MessageEvent, query: str) -> None:
        query = self.sanistring(query)
        try:
            candidates = await self._search_klipy(query)
        except Exception as e:
            await evt.reply(f"Something went wrong talking to the Klipy search API: {e}")
            return None
        if not candidates:
            await evt.reply("i couldn't find anything on Klipy for that, sorry.")
            return None
        picked = self._pick_from_pool(candidates)

        info = {
            "source": "klipy",
            "width": picked["width"],
            "height": picked["height"],
            "mimetype": "image/webp",
            "size": picked["size"],
            "filename": f"{query}.webp",
        }

        proxy = (self.config["klipy_proxy"] or "").strip()
        if self.config["use_media_proxy"] and proxy:
            info["original"] = f"mxc://{proxy}/{picked['id']}"
            return info

        # legacy behavior: download the webp and upload it to our media repo
        async with self.http.get(picked["webp_url"]) as response:
            if response.status != 200:
                await evt.reply(
                    f"Something went wrong downloading the image from Klipy: {response.status}"
                )
                return None
            imgdata = await response.read()
        try:
            info["original"] = await self.client.upload_media(
                imgdata, mime_type="image/webp", filename=info["filename"]
            )
        except Exception as e:
            await evt.reply(f"Oops, I had an accident uploading my image to matrix: {e}")
            return None
        return info

    async def get_duckduckgo(self, evt: MessageEvent, query: str) -> None:

        query = self.sanistring(query)
        info = {}
        imgdata = None
        self.log.debug("duckduckgo: searching for %r (force_gif=%s)", query,
                       self.config["duckduckgo_force_gif"])

        ## DuckDuckGo has no official API. We first fetch a "vqd" token from the
        ## HTML page, then use it to query the unofficial i.js JSON endpoint.
        ## Accept-Language is part of the browser fingerprint DDG's bot blocker
        ## checks, so send it alongside the User-Agent.
        ddg_headers = {"User-Agent": _DDG_USER_AGENT, "Accept-Language": "en-US,en;q=0.9"}

        ## step 1: get the vqd token from the image-search page.
        token_params = urllib.parse.urlencode({"q": query, "iax": "images", "ia": "images"})
        async with self.http.get(
            "https://duckduckgo.com/?{}".format(token_params), headers=ddg_headers
        ) as token_response:
            if token_response.status != 200:
                self.log.warning("duckduckgo: token endpoint returned %s", token_response.status)
                await evt.reply(f"Something went wrong, I got the following response from \
                            the DuckDuckGo token endpoint: {token_response.status}")
                return None
            html = await token_response.text()

        ## the token page embeds vqd="4-123..." (or vqd=4-123... unquoted); it may
        ## contain letters, so match word characters and hyphens.
        vqd_match = re.search(r'vqd=["\']?([\w-]+)["\']?', html)
        if not vqd_match:
            self.log.warning("duckduckgo: could not extract vqd token (API may have changed)")
            await evt.reply("Oops, I couldn't get a search token from DuckDuckGo \
                        (their unofficial API may have changed).")
            return None
        vqd = vqd_match.group(1)
        self.log.debug("duckduckgo: got vqd token %s", vqd)

        ## step 2: query the i.js endpoint with a minimal, browser-like param set
        ## (extra params trip DDG's bot blocker with a 403).
        ## the f param is positional: timelimit,size,color,type_image,layout,license
        ## so forcing gif-typed images puts "type:gif" in the 4th slot, and a size
        ## preference (Small/Medium/Large/Wallpaper) goes in the 2nd slot. empty
        ## slots are left blank.
        force_gif = self.config["duckduckgo_force_gif"]
        size = (self.config["duckduckgo_size"] or "").strip()
        size_filter = f"size:{size}" if size else ""
        type_filter = "type:gif" if force_gif else ""
        params = {
            "l": "us-en",
            "o": "json",
            "q": query,
            "vqd": vqd,
            "f": f",{size_filter},,{type_filter},,",
            "p": "1" if self.config["duckduckgo_safesearch"] else "-2",
        }
        url_params = urllib.parse.urlencode(params)

        async with self.http.get(
            "https://duckduckgo.com/i.js?{}".format(url_params),
            headers={**ddg_headers, "Referer": "https://duckduckgo.com/"},
        ) as api_response:
            if api_response.status != 200:
                self.log.warning("duckduckgo: i.js returned %s", api_response.status)
                await evt.reply(f"Something went wrong, I got the following response from \
                            the DuckDuckGo search API: {api_response.status}")
                return None
            try:
                ## DDG serves the JSON under a non-JSON content-type, so bypass the
                ## aiohttp content-type check.
                api_data = await api_response.json(content_type=None)
            except Exception as e:
                self.log.warning("duckduckgo: could not parse i.js JSON (rate-limited?): %s", e)
                await evt.reply(f"Oops, I couldn't read the DuckDuckGo search results \
                            (they may be rate-limiting me): {e}")
                return None

        ## pick a random gif from the top N relevance-ranked results
        results = api_data.get("results") or []
        self.log.debug("duckduckgo: got %d results", len(results))
        if not results:
            await evt.reply("i couldn't find anything on DuckDuckGo for that, sorry.")
            return None
        try:
            pool = min(int(self.config["duckduckgo_result_pool"]), len(results))
            pool = max(pool, 1)
            picked = random.choice(results[:pool])
        except Exception as e:
            await evt.reply(f"Oops, I had an accident trying to pick a Gif from DuckDuckGo: {e}")
            return None

        ## get the info for the image we've picked. DDG gives no byte size and no
        ## reliable mimetype, so we guess from the URL and correct after download.
        gif_link = picked["image"]
        self.log.debug("duckduckgo: picked image %s", gif_link)
        info['width'] = int(picked.get('width') or 0) or 480
        info['height'] = int(picked.get('height') or 0) or 270
        url_path = urllib.parse.urlparse(gif_link).path.lower()
        ext_map = {
            ".gif": "image/gif", ".png": "image/png", ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg", ".webp": "image/webp",
        }
        info['mimetype'] = next(
            (mt for ext, mt in ext_map.items() if url_path.endswith(ext)),
            "image/gif" if force_gif else "image/jpeg",
        )
        info['filename'] = f"{query}{self._mimetype_to_suffix(info['mimetype'])}"

        ## download the image, and upload it to the matrix media repository
        async with self.http.get(gif_link, headers=ddg_headers) as response:
            if response.status != 200:
                await evt.reply(f"Something went wrong, I got the following response when \
                                downloading the image from DuckDuckGo: {response.status}")
                return None
            imgdata = await response.read()
            content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()

        ## prefer the real mimetype from the download when it's an image/video
        if content_type.startswith(("image/", "video/")):
            info['mimetype'] = content_type
            info['filename'] = f"{query}{self._mimetype_to_suffix(info['mimetype'])}"
        if not re.match(r"^(image|video)/.+", info['mimetype']):
            await evt.reply("DuckDuckGo gave me something that isn't an image, sorry.")
            return None

        info['size'] = len(imgdata)

        try:
            info["original"] = await self.client.upload_media(
                imgdata, mime_type=info["mimetype"], filename=info["filename"]
            )
        except Exception as e:
            await evt.reply(f"Oops, I had an accident uploading my image to matrix: {e}")
            return None

        info["source"] = "duckduckgo"
        return info

    def _row_get(self, row, key, default=None):
        """Get value from a DB row (works with sqlite3.Row and asyncpg Record)."""
        try:
            return row[key]
        except (KeyError, IndexError, TypeError):
            return default

    def row_to_info(self, row) -> dict:
        """Build the info dict expected by send_msg from an entries row."""
        info = {
            "original": row["original"],
            "source": self._row_get(row, "source") or "upload",
        }
        if self._row_get(row, "msgtype") in ("image", "video"):
            info["mimetype"] = self._row_get(row, "mime_type") or "image/gif"
            info["width"] = self._row_get(row, "width") or 480
            info["height"] = self._row_get(row, "height") or 270
            info["size"] = self._row_get(row, "size") or 0
            info["filename"] = self._row_get(row, "filename") or "image.gif"
        else:
            info["body"] = self._row_get(row, "body") or ""
            info["formatted_body"] = self._row_get(row, "formatted_body")
            info["sender"] = self._row_get(row, "sender") or ""
        return info

    async def store_msg(self, info: dict, tags: str) -> list:
        if not tags:
            if "filename" in info:
                tags = self.sanistring(info["filename"])
            else:
                tags = self.sanistring(info.get("body") or "")
        else:
            tags = self.sanistring(tags)

        if info.get("msgtype"):
            msgtype = info["msgtype"]
        elif info.get("body") or info.get("sender"):
            msgtype = "text"
        elif (info.get("mimetype") or "").lower().startswith("video"):
            msgtype = "video"
        else:
            msgtype = "image"

        if info.get("source"):
            source = info["source"]
        elif msgtype == "text":
            source = "custom"
        else:
            source = "upload"

        enc_cols = None
        if info.get("encrypted"):
            enc_cols = await self._prepare_encrypted(info)
        await self.database.execute(
            """INSERT INTO entries (
                original, source, msgtype, mime_type, width, height, size,
                filename, body, formatted_body, sender, tags
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)""",
            info["original"],
            source,
            msgtype,
            info.get("mimetype"),
            info.get("width"),
            info.get("height"),
            info.get("size"),
            info.get("filename"),
            info.get("body"),
            info.get("formatted_body"),
            info.get("sender"),
            tags,
        )
        if info.get("encrypted_text"):
            await self.database.execute(
                "UPDATE entries SET encrypted = 1 WHERE original = $1", info["original"])
        if enc_cols is not None:
            await self.database.execute(
                """UPDATE entries SET encrypted = 1, file_info = $1, current_mxc = $2,
                       local_file = $3, media_checked_at = $4 WHERE original = $5""",
                enc_cols["file_info"], enc_cols["current_mxc"], enc_cols["local_file"],
                enc_cols["media_checked_at"], info["original"],
            )
        elif self.config["local_store_enabled"] and msgtype in ("image", "video"):
            row = await self.get_row(info["original"])
            if row is not None:
                try:
                    await self._ensure_media(row, force=True)
                except Exception as e:
                    # not fatal: the maintenance task retries entries without a copy
                    self.log.warning("could not store local copy of %s: %s", info["original"], e)
        return tags

    async def update_tags(self, tags: str, entry_id: int) -> None:
        tags = self.sanistring(tags)
        await self.database.execute(
            "UPDATE entries SET tags = $1 WHERE id = $2", tags, entry_id
        )

    async def get_all_entries(self, tags: str) -> list:
        tags = self.sanistring(tags)
        if not tags:
            return []
        
        # Split into words for all-words matching
        words = [w for w in tags.split() if w]
        if not words:
            return []
        
        results = []
        seen_ids = set()
        
        # Try exact phrase match first (best rank = 1)
        try:
            exact_rows = await self.database.fetch(
                """SELECT *, 1 as _rank FROM entries
                   WHERE LOWER(COALESCE(tags, '')) LIKE LOWER('%' || $1 || '%')""",
                tags,
            )
            for row in exact_rows:
                row_id = self._row_get(row, "id")
                if row_id not in seen_ids:
                    seen_ids.add(row_id)
                    results.append(row)
        except Exception:
            pass
        
        # Try all-words match (good rank = 2) - only if multiple words
        # For single word, exact phrase and all-words are the same, so skip
        # Use LIKE-only for all-words (both SQLite and PostgreSQL): order-independent,
        # no FTS stemmer quirks. Each word must appear in tags, but not adjacent.
        if len(words) > 1:
            try:
                conditions = " AND ".join([
                    f"LOWER(COALESCE(tags, '')) LIKE ${i+1}"
                    for i in range(len(words))
                ])
                params = [f"%{w}%" for w in words]
                query = f"SELECT *, 2 as _rank FROM entries WHERE {conditions}"
                all_words_rows = await self.database.fetch(query, *params)
                for row in all_words_rows:
                    row_id = self._row_get(row, "id")
                    if row_id not in seen_ids:
                        seen_ids.add(row_id)
                        results.append(row)
            except Exception:
                pass
        
        # Sort by rank (1 = exact phrase, 2 = all-words)
        results.sort(key=lambda r: self._row_get(r, "_rank", 999))
        return results

    async def get_row(self, original: str):
        return await self.database.fetchrow(
            "SELECT * FROM entries WHERE original = $1 OR current_mxc = $1", original
        )

    async def delete_row(self, entry_id: int) -> None:
        name = await self.database.fetchval(
            "SELECT local_file FROM entries WHERE id = $1", entry_id)
        await self.database.execute("DELETE FROM entries WHERE id = $1", entry_id)
        if name and self._media_dir:
            # identical files share one local copy: only remove it when unused
            still_used = await self.database.fetchval(
                "SELECT COUNT(*) FROM entries WHERE local_file = $1", name)
            if not still_used:
                try:
                    os.remove(self._local_path(name))
                except FileNotFoundError:
                    pass
                except OSError as e:
                    self.log.warning("could not remove local copy %s: %s", name, e)

    def parse_original(self, body: str):
        orig = re.search(r'mxorig://(.+)">', body).group(1)
        return orig


    async def _decrypt_event_if_needed(self, evt):
        """If evt is EncryptedEvent and save_from_encrypted_rooms is on, decrypt the *message*
        (not any file) so its content can be read, and return the event to use."""
        if not isinstance(evt, EncryptedEvent):
            return evt
        if not self.config.get("save_from_encrypted_rooms"):
            return None
        crypto = getattr(self.client, "crypto", None)
        if not crypto:
            return None
        decrypted = None
        if hasattr(self.client, "decrypt_event"):
            try:
                d = self.client.decrypt_event(evt)
                decrypted = await d if asyncio.iscoroutine(d) else d
            except Exception as e:
                self.log.debug("decrypt_event failed: %s", e)
        if decrypted is None:
            for name in ("decrypt_megolm_event", "decrypt"):
                fn = getattr(crypto, name, None)
                if not fn:
                    continue
                try:
                    d = fn(evt)
                    decrypted = await d if asyncio.iscoroutine(d) else d
                    break
                except Exception as e:
                    self.log.debug("crypto.%s failed: %s", name, e)
        return decrypted

    async def _download_media(self, mxc_or_url: str) -> bytes:
        """Download media from mxc URL. Requires client.download_media (mautrix with crypto)."""
        if hasattr(self.client, "download_media"):
            return await self.client.download_media(mxc_or_url)
        raise RuntimeError("client.download_media not available")

    async def save_msg(
        self, source_evt: MessageEvent, saver: UserID, tags: str = "", silent: bool = False
    ) -> Optional[str]:
        """Save or update an entry. Returns 'stored'|'updated'|'already_saved'|None (error/early exit)."""
        message_info = {}
        if not tags:
            tags = ""

        # Decrypt the message (not files) when save_from_encrypted_rooms is enabled
        if isinstance(source_evt, EncryptedEvent):
            dec = await self._decrypt_event_if_needed(source_evt)
            if dec is None:
                await source_evt.reply(
                    "sorry, that message is encrypted and i can't decrypt it."
                )
                return None
            source_evt = dec

        ## media from an encrypted room: keep it encrypted end to end
        if source_evt.content.msgtype in (MessageType.IMAGE, MessageType.VIDEO):
            content = source_evt.content
            room_enc = await self._room_encryption(source_evt.room_id)
            # fail closed: an encrypted attachment or an unknown room state counts as encrypted
            if room_enc is not False or getattr(content, "file", None) is not None:
                if not self.config["save_from_encrypted_rooms"]:
                    await source_evt.reply("saving from encrypted rooms is turned off.")
                    return None
                if self._master_key is None:
                    await source_evt.reply(
                        "i can't save from encrypted rooms right now: my encryption key isn't loaded.")
                    return None
                info = getattr(content, "info", None)
                message_info["original"] = self._original_from_content(content, source_evt.sender)
                message_info["filename"] = self._resolve_filename_for_media(content)
                message_info["mimetype"] = getattr(info, "mimetype", None) or "image/gif"
                message_info["height"] = getattr(info, "height", None)
                message_info["width"] = getattr(info, "width", None)
                message_info["size"] = getattr(info, "size", None)
                message_info["encrypted"] = True
                message_info["_content"] = content

        ## fetch our replied-to event contents
        if message_info.get("encrypted"):
            pass
        elif source_evt.content.msgtype in (MessageType.IMAGE, MessageType.VIDEO):
            content = source_evt.content
            enc_file = getattr(content, "file", None)
            if (
                enc_file
                and getattr(enc_file, "key", None) is not None
                and decrypt_attachment is not None
            ):
                try:
                    ciphertext = await self._download_media(enc_file.url)
                    # EncryptedFile.key is a key object; .key is the raw key (maubot-hateheif uses file.key.key)
                    key_material = getattr(enc_file.key, "key", enc_file.key)
                    hashes = getattr(enc_file, "hashes", None) or {}
                    h = hashes.get("sha256") if isinstance(hashes, dict) else getattr(hashes, "sha256", None)
                    if h is None and hashes:
                        try:
                            h = hashes["sha256"]
                        except (KeyError, TypeError):
                            pass
                    plaintext = decrypt_attachment(
                        ciphertext, key_material, h, enc_file.iv
                    )
                    info = getattr(content, "info", None) or type("_", (), {})()
                    mime = getattr(info, "mimetype", None) or "image/png"
                    filename = self._resolve_filename_for_media(content)
                    new_mxc = await self.client.upload_media(
                        plaintext, mime_type=mime, filename=filename
                    )
                    message_info["original"] = new_mxc
                    message_info["filename"] = filename
                    message_info["mimetype"] = mime
                    message_info["height"] = getattr(info, "height", None)
                    message_info["width"] = getattr(info, "width", None)
                    message_info["size"] = getattr(info, "size", None)
                except Exception as e:
                    self.log.warning("Failed to decrypt media: %s", e)
                    await source_evt.reply("sorry, i couldn't decrypt the file.")
                    return None
            else:
                filename = self._resolve_filename_for_media(content)
                url = content.url or ""
                # Proxied media (mxc:// pointing at a gifproxy) is ephemeral: it only
                # resolves as long as the proxy + upstream CDN keep serving it. When
                # saving to the archive we download it and re-upload to our own media
                # repo so the saved entry is permanent and self-hosted.
                proxy_servers = {
                    (self.config["giphy_proxy"] or "").strip(),
                    (self.config["klipy_proxy"] or "").strip(),
                }
                proxy_servers.discard("")
                server = url[6:].split("/", 1)[0] if url.startswith("mxc://") else ""
                if server and server in proxy_servers:
                    try:
                        data = await self._download_media(url)
                        mime = content.info.mimetype or "image/webp"
                        message_info["original"] = await self.client.upload_media(
                            data, mime_type=mime, filename=filename
                        )
                    except Exception as e:
                        self.log.warning("failed to persist proxied media %s: %s", url, e)
                        await source_evt.reply(
                            "sorry, i couldn't save that proxied gif permanently."
                        )
                        return None
                else:
                    message_info["original"] = (
                        self._original_from_content(content, source_evt.sender) or content.url
                    )
                message_info["filename"] = filename
                message_info["mimetype"] = content.info.mimetype
                message_info["height"] = content.info.height
                message_info["width"] = content.info.width
                message_info["size"] = content.info.size

        elif source_evt.content.msgtype == MessageType.TEXT:
            if self.config["allow_non_files"] == False:
                await source_evt.reply("i'm not allowed to save anything that isn't a file upload")
                return None
            else:
                # a quote from an encrypted room must never be posted in an unencrypted room
                if (await self._room_encryption(source_evt.room_id)) is not False:
                    if not self.config["save_from_encrypted_rooms"]:
                        await source_evt.reply("saving from encrypted rooms is turned off.")
                        return None
                    message_info["encrypted_text"] = True
                try:
                    message_info["formatted_body"] = source_evt.content.formatted_body
                except:
                    pass
                message_info["body"] = source_evt.content.body
                message_info["sender"] = source_evt.sender
                message_info["original"] = source_evt.event_id

        elif source_evt.content.msgtype == MessageType.NOTICE:
            original = source_evt.content.get("org.jobmachine.gifme.mxorig")
            if original is None:
                try:
                    original = self.parse_original(
                        source_evt.content.formatted_body or ""
                    )
                except (AttributeError, IndexError, TypeError):
                    original = None
            if original is None:
                await source_evt.reply(
                    "i'm not going to save that, it looks like it's from a bot."
                )
                return None
            message_info["original"] = original
            message_info["msgtype"] = "text"
            message_info["source"] = "custom"

        else:
            await source_evt.reply(f"i don't know what {source_evt.content.msgtype} is, but i can't save it.")
            return None

        if not message_info["original"]:
            await source_evt.reply(
                "sorry, that image appears to be encrypted, and i can't save it."
            )
            return None

        if source_evt.sender == self.client.mxid and not message_info.get("source"):
            try:
                bot_src = source_evt.content.get("org.jobmachine.gifme.source")
            except (AttributeError, TypeError):
                bot_src = None
            if bot_src in ("giphy", "klipy", "duckduckgo"):
                message_info["source"] = bot_src

        row = await self.get_row(message_info["original"])

        ## if the entry exists, just append new tags
        if row:
            entry_id = row["id"]
            tags_list = (
                (tags or "").split()
                if isinstance(tags, str)
                else (list(tags) if tags else [])
            )
            oldtags = (self._row_get(row, "tags") or "").split()
            difftags = [t for t in tags_list if t not in oldtags]
            newtags = oldtags + difftags

            if len(difftags) != 0:
                if not silent:
                    updatemsg = await source_evt.reply(
                        f"matching entry found, adding the following new tags: {difftags}"
                    )
                    updateevt = await self.client.get_event(
                        source_evt.room_id, updatemsg
                    )
                try:
                    await self.update_tags(" ".join(newtags), entry_id)
                    if not silent:
                        await updateevt.react("✅")
                    return "updated"
                except Exception:
                    if not silent:
                        await updateevt.react("❌")
                    return None
            else:
                if not silent:
                    await source_evt.reply(
                        f"{saver} reading comprehension grade: 🇫"
                    )
                return "already_saved"
        else:
            try:
                saved_tags = await self.store_msg(message_info, tags)
            except Exception as e:
                self.log.warning("saving failed: %s", e)
                await source_evt.reply(f"sorry, saving failed: {e}")
                return None
            if not silent:
                await source_evt.reply(
                    f"saved to database with tags: {str(saved_tags)}"
                )
            return "stored"




    def _build_content(self, info: dict):
        """Build message content from info dict."""
        if info["original"].startswith("mxc"):
            try:
                msgtype = re.match(r"^(image|video)\/.+", info["mimetype"]).group(1)
                content = MediaMessageEventContent(
                    msgtype=f"m.{msgtype}",
                    url=None if info.get("enc_file") else (info.get("url") or info["original"]),
                    body=info["filename"],
                    info=ImageInfo(
                        mimetype=info["mimetype"],
                        width=info["width"],
                        height=info["height"],
                        size=info["size"],
                    ),
                )
                if info.get("enc_file"):
                    content.file = EncryptedFile.deserialize(info["enc_file"])
                content["filename"] = info["filename"]
                content["org.jobmachine.gifme.mxorig"] = info["original"]
                if info.get("source") in ("giphy", "klipy", "duckduckgo"):
                    content["org.jobmachine.gifme.source"] = info["source"]
                if info.get("query"):
                    content["org.jobmachine.gifme.query"] = info["query"]
                if info.get("original_sender"):
                    content["org.jobmachine.gifme.original_sender"] = info["original_sender"]
                return content
            except Exception:
                self.log.error("mimetype not supported: %s", info.get("mimetype"))
                raise
        else:
            msgbody = (
                info["formatted_body"]
                if info.get("formatted_body")
                else info.get("body", "")
            )
            formatted = (
                f"<blockquote><p>{msgbody}</p>"
                f"<p>--<a href=\"https://matrix.to/#/{info.get('sender', '')}\">"
                f"{info.get('sender', '')}</a></p></blockquote>"
            )
            content = TextMessageEventContent(
                msgtype=MessageType.NOTICE,
                body=info.get("body") or "(quoted)",
                format=Format.HTML,
                formatted_body=formatted,
            )
            content["org.jobmachine.gifme.mxorig"] = info["original"]
            return content

    def _source_attribution(self, source: str) -> str:
        """Human-readable attribution reaction for a fallback backend."""
        return {
            "giphy": "Powered by GIPHY",
            "klipy": "Powered by KLIPY",
            "duckduckgo": "Powered by DuckDuckGo",
        }.get(source, "Powered by the internet")

    async def send_msg(self, evt: MessageEvent, info: dict) -> EventID:
        content = self._build_content(info)
        msg_id = await evt.respond(content=content, allow_html=True)
        return msg_id

    async def send_msg_to_room(self, room_id: RoomID, info: dict) -> EventID:
        """Send a message directly to a room without replying."""
        content = self._build_content(info)
        msg_id = await self.client.send_message(room_id, content)
        return msg_id

    async def _resolve_query(self, evt, tags: str) -> Optional[dict]:
        """Run the local DB + fallback-backend selection for `tags` (already
        sanitized) and return an msg_info dict ready for send_msg, or None on
        error / no result. `evt` is used only for error replies. Callers are
        responsible for setting msg_info["query"] and ["original_sender"]."""
        msg_info = {}
        fb = self.config["allow_fallback"].lower()
        if self.config["fallback_threshold"] < 1:
            if fb == "giphy":
                msg_info = await self.get_giphy(evt, tags)
            elif fb == "klipy":
                msg_info = await self.get_klipy(evt, tags)
            elif fb == "duckduckgo":
                msg_info = await self.get_duckduckgo(evt, tags)
        else:
            entries = await self._filter_for_room(await self.get_all_entries(tags), evt.room_id)
            if entries:
                if len(entries) < self.config["fallback_threshold"]:
                    if fb == "giphy":
                        msg_info = await self.get_giphy(evt, tags)
                    elif fb == "klipy":
                        msg_info = await self.get_klipy(evt, tags)
                    elif fb == "duckduckgo":
                        msg_info = await self.get_duckduckgo(evt, tags)
                else:
                    msg_info = await self._pick_entry(entries)
                    if msg_info is None:
                        await evt.reply("the saved files matching that are missing, sorry.")
                        return None
            else:
                if fb == "giphy":
                    msg_info = await self.get_giphy(evt, tags)
                elif fb == "klipy":
                    msg_info = await self.get_klipy(evt, tags)
                elif fb == "duckduckgo":
                    msg_info = await self.get_duckduckgo(evt, tags)
                else:
                    await evt.reply("i couldn't come up with anything, sorry.")
                    return None
        return msg_info

    @command.new(name=get_command_name, aliases=is_alias, help="save and tag, or return, message contents", require_subcommand=False,
                 arg_fallthrough=False)

    @command.argument("tags", "phrase", pass_raw=True, required=True)
    async def gifme(self, evt: MessageEvent, tags: str) -> None:
        tags = self.sanistring(tags)

        if not tags:
            await evt.reply(self._help_text())
            return None

        await evt.mark_read()
        msg_info = await self._resolve_query(evt, tags)
        if msg_info is None:
            return
        # Store the query and original sender for RETRY functionality
        msg_info["query"] = tags
        msg_info["original_sender"] = str(evt.sender)
        my_msg = await self.send_msg(evt, msg_info)

        if msg_info.get("source") in ("giphy", "klipy", "duckduckgo"):
            await self.client.react(
                evt.room_id,
                my_msg,
                self._source_attribution(msg_info.get("source")),
            )
            # only ask to save if we actually are configured to pull from archives
            if self.config["fallback_threshold"] > 0:
                await self.client.react(evt.room_id, my_msg, "💾 SAVE")
        elif self.config["fallback_threshold"] > 0:
            await self.client.react(evt.room_id, my_msg, "🗃️ from my archives")
        # Add RETRY and TRASH reactions to all images
        await self.client.react(evt.room_id, my_msg, "♻️ RETRY")
        await self.client.react(evt.room_id, my_msg, "🗑️ TRASH")


    @gifme.subcommand("giphy", help="search GIPHY directly, skipping the saved collection")

    @command.argument("tags", "phrase", pass_raw=True, required=True)
    async def giphy(self, evt: MessageEvent, tags: str) -> None:
        if not tags:
            tags = "random"
        await evt.mark_read()
        img_info = await self.get_giphy(evt, tags)
        if not img_info:
            return
        my_msg = await self.send_msg(evt, img_info)
        await self.client.react(evt.room_id, my_msg, "Powered by GIPHY")
        # only ask to save if we actually are configured to pull from archives
        if self.config["fallback_threshold"] > 0:
            await self.client.react(evt.room_id, my_msg, "💾 SAVE")


    @gifme.subcommand("klipy", help="search Klipy directly, skipping the saved collection")

    @command.argument("tags", "phrase", pass_raw=True, required=True)
    async def klipy(self, evt: MessageEvent, tags: str) -> None:
        if not tags:
            tags = "random"
        await evt.mark_read()
        img_info = await self.get_klipy(evt, tags)
        if not img_info:
            return
        # Store the query and original sender for RETRY functionality
        img_info["query"] = tags
        img_info["original_sender"] = str(evt.sender)
        my_msg = await self.send_msg(evt, img_info)
        await self.client.react(evt.room_id, my_msg, "Powered by KLIPY")
        # only ask to save if we actually are configured to pull from archives
        if self.config["fallback_threshold"] > 0:
            await self.client.react(evt.room_id, my_msg, "💾 SAVE")
        # Add RETRY and TRASH reactions to all images
        await self.client.react(evt.room_id, my_msg, "♻️ RETRY")
        await self.client.react(evt.room_id, my_msg, "🗑️ TRASH")


    async def _duckduckgo_cmd(self, evt: MessageEvent, tags: str) -> None:
        if not tags:
            tags = "random"
        await evt.mark_read()
        img_info = await self.get_duckduckgo(evt, tags)
        if not img_info:
            return
        # Store the query and original sender for RETRY functionality
        img_info["query"] = tags
        img_info["original_sender"] = str(evt.sender)
        my_msg = await self.send_msg(evt, img_info)
        await self.client.react(evt.room_id, my_msg, "Powered by DuckDuckGo")
        # only ask to save if we actually are configured to pull from archives
        if self.config["fallback_threshold"] > 0:
            await self.client.react(evt.room_id, my_msg, "💾 SAVE")
        # Add RETRY and TRASH reactions to all images
        await self.client.react(evt.room_id, my_msg, "♻️ RETRY")
        await self.client.react(evt.room_id, my_msg, "🗑️ TRASH")

    @gifme.subcommand("duckduckgo", help="search DuckDuckGo images directly, skipping the saved collection")

    @command.argument("tags", "phrase", pass_raw=True, required=True)
    async def duckduckgo(self, evt: MessageEvent, tags: str) -> None:
        await self._duckduckgo_cmd(evt, tags)

    @gifme.subcommand("ddg", help="short for duckduckgo")

    @command.argument("tags", "phrase", pass_raw=True, required=True)
    async def ddg(self, evt: MessageEvent, tags: str) -> None:
        await self._duckduckgo_cmd(evt, tags)


    @command.passive(
        regex=r"^💾$",
        field=lambda evt: evt.content.relates_to.key,
        event_type=EventType.REACTION,
        msgtypes=None,
    )
    async def save_react_floppy(self, evt: ReactionEvent, key: Tuple[str]) -> None:
        """React with 💾 only to save any message (uses filename-derived tags when no tags)."""
        source_evt = await self.client.get_event(
            evt.room_id, evt.content.relates_to.event_id
        )
        if self.config["restrict_users"] and evt.sender not in self.config.get(
            "allowed_users", []
        ):
            await source_evt.reply(
                f"{evt.sender} reacted with the save emoji, but is not allowed "
                "to save things to my database."
            )
            return
        await self.save_msg(source_evt, saver=evt.sender, tags="")

    @command.passive(
        regex=r"(?s).+",
        field=lambda evt: evt.content.relates_to.key,
        event_type=EventType.REACTION,
        msgtypes=None,
    )
    async def gif_trigger_react(self, evt: ReactionEvent, key: Tuple[str]) -> None:
        """React to a text message with a configured trigger (e.g. 🎬 or 'gif')
        to run a gif search using that message's text as the query."""
        # Ignore the bot's own reactions (attribution, SAVE, etc.)
        if evt.sender == self.client.mxid:
            return
        reaction_key = evt.content.relates_to.key
        if not self._is_search_trigger(reaction_key):
            return

        target_id = evt.content.relates_to.event_id
        dedupe_key = (str(evt.room_id), str(target_id))
        if dedupe_key in self._gif_trigger_event_ids:
            return

        source_evt = await self.client.get_event(evt.room_id, target_id)
        content = getattr(source_evt, "content", None)
        msgtype = getattr(content, "msgtype", None)
        body = getattr(content, "body", None) or ""
        # Only act on plain text messages; skip media, notices, and bot output.
        if msgtype != MessageType.TEXT or not body.strip():
            return

        tags = self.sanistring(body)
        if not tags:
            return

        # Claim this message so repeated reactions don't spam the room.
        self._gif_trigger_event_ids.add(dedupe_key)

        msg_info = await self._resolve_query(source_evt, tags)
        if msg_info is None:
            return
        # The reactor owns RETRY/TRASH on the result.
        msg_info["query"] = tags
        msg_info["original_sender"] = str(evt.sender)
        my_msg = await self.send_msg_to_room(evt.room_id, msg_info)

        if msg_info.get("source") in ("giphy", "klipy", "duckduckgo"):
            await self.client.react(
                evt.room_id,
                my_msg,
                self._source_attribution(msg_info.get("source")),
            )
            if self.config["fallback_threshold"] > 0:
                await self.client.react(evt.room_id, my_msg, "💾 SAVE")
        elif self.config["fallback_threshold"] > 0:
            await self.client.react(evt.room_id, my_msg, "🗃️ from my archives")
        await self.client.react(evt.room_id, my_msg, "♻️ RETRY")
        await self.client.react(evt.room_id, my_msg, "🗑️ TRASH")

    @command.passive(
        regex=r"^💾 SAVE$",
        field=lambda evt: evt.content.relates_to.key,
        event_type=EventType.REACTION,
        msgtypes=None,
    )
    async def save_react(self, evt: ReactionEvent, key: Tuple[str]) -> None:
        target_id = evt.content.relates_to.event_id
        key_saved = (str(evt.room_id), str(target_id))
        if key_saved in self._saved_reaction_event_ids:
            return

        source_evt = await self.client.get_event(evt.room_id, target_id)
        if source_evt.sender != self.client.mxid:
            return
        try:
            src = source_evt.content.get("org.jobmachine.gifme.source")
        except (AttributeError, TypeError):
            src = None
        if src not in ("giphy", "klipy", "duckduckgo"):
            return

        if self.config["restrict_users"] and evt.sender not in self.config.get(
            "allowed_users", []
        ):
            await source_evt.reply(
                f"{evt.sender} reacted with the save emoji, but is not allowed "
                "to save things to my database."
            )
            return

        status = await self.save_msg(
            source_evt, saver=evt.sender, tags="", silent=True
        )
        if status in ("stored", "updated"):
            self._saved_reaction_event_ids.add(key_saved)
            await self.client.react(evt.room_id, target_id, "✅ SAVED!")

    @command.passive(
        regex=r"^♻️ RETRY$",
        field=lambda evt: evt.content.relates_to.key,
        event_type=EventType.REACTION,
        msgtypes=None,
    )
    async def retry_react(self, evt: ReactionEvent, key: Tuple[str]) -> None:
        """React with ♻️ RETRY to redact the message and retry the search with the same query."""
        target_id = evt.content.relates_to.event_id
        source_evt = await self.client.get_event(evt.room_id, target_id)
        
        # Only process reactions to messages sent by the bot
        if source_evt.sender != self.client.mxid:
            return
        
        # Get the query and original sender from the message content
        query = source_evt.content.get("org.jobmachine.gifme.query")
        if not query:
            # If no query stored, we can't retry
            return
        
        # Only allow RETRY from the person who sent the original query
        original_sender = source_evt.content.get("org.jobmachine.gifme.original_sender")
        if original_sender and str(evt.sender) != original_sender:
            # Not the original sender, ignore the reaction
            return
        
        # Redact the original message
        try:
            await self.client.redact(evt.room_id, target_id)
        except Exception as e:
            self.log.warning("Failed to redact message: %s", e)
            return
        
        # Retry the search with the same query
        # We need to determine the source and retry accordingly
        source = source_evt.content.get("org.jobmachine.gifme.source")
        
        # Create a minimal event-like object for get_giphy/get_klipy error handling
        # They only use evt.reply() for errors, so we'll handle that separately
        class FakeEvent:
            def __init__(self, room_id, plugin):
                self.room_id = room_id
                self.plugin = plugin
            
            async def reply(self, text):
                # For errors during retry, just log them
                self.plugin.log.warning(f"Error during retry: {text}")
        
        fake_evt = FakeEvent(evt.room_id, self)
        
        # Retry using the same logic as the original search
        msg_info = {}
        if source == "giphy":
            msg_info = await self.get_giphy(fake_evt, query)
        elif source == "klipy":
            msg_info = await self.get_klipy(fake_evt, query)
        elif source == "duckduckgo":
            msg_info = await self.get_duckduckgo(fake_evt, query)
        else:
            # Image came from archives - retry with same logic as gifme command
            if self.config["fallback_threshold"] < 1:
                # If fallback_threshold < 1, we shouldn't have archives, but handle it anyway
                if self.config["allow_fallback"].lower() == "giphy":
                    msg_info = await self.get_giphy(fake_evt, query)
                elif self.config["allow_fallback"].lower() == "klipy":
                    msg_info = await self.get_klipy(fake_evt, query)
                elif self.config["allow_fallback"].lower() == "duckduckgo":
                    msg_info = await self.get_duckduckgo(fake_evt, query)
            else:
                entries = await self._filter_for_room(await self.get_all_entries(query), evt.room_id)

                if entries:
                    if len(entries) < self.config["fallback_threshold"]:
                        if self.config["allow_fallback"].lower() == "giphy":
                            msg_info = await self.get_giphy(fake_evt, query)
                        elif self.config["allow_fallback"].lower() == "klipy":
                            msg_info = await self.get_klipy(fake_evt, query)
                        elif self.config["allow_fallback"].lower() == "duckduckgo":
                            msg_info = await self.get_duckduckgo(fake_evt, query)
                    else:
                        msg_info = await self._pick_entry(entries)
                        if msg_info is not None:
                            msg_info["query"] = query
                else:
                    if self.config["allow_fallback"].lower() == "giphy":
                        msg_info = await self.get_giphy(fake_evt, query)
                    elif self.config["allow_fallback"].lower() == "klipy":
                        msg_info = await self.get_klipy(fake_evt, query)
                    elif self.config["allow_fallback"].lower() == "duckduckgo":
                        msg_info = await self.get_duckduckgo(fake_evt, query)

        if msg_info is None:
            return
        
        # Store the query and original sender for RETRY functionality
        # Preserve the original sender from the message being retried
        if "query" not in msg_info:
            msg_info["query"] = query
        if "original_sender" not in msg_info:
            # Use the original sender from the message being retried, not the person who reacted
            msg_info["original_sender"] = original_sender or str(evt.sender)
        
        # Send the new message directly to the room (not as a reply)
        my_msg = await self.send_msg_to_room(evt.room_id, msg_info)
        
        # Add reactions as appropriate
        if msg_info.get("source") in ("giphy", "klipy", "duckduckgo"):
            await self.client.react(
                evt.room_id,
                my_msg,
                self._source_attribution(msg_info.get("source")),
            )
            if self.config["fallback_threshold"] > 0:
                await self.client.react(evt.room_id, my_msg, "💾 SAVE")
        elif self.config["fallback_threshold"] > 0:
            await self.client.react(evt.room_id, my_msg, "🗃️ from my archives")
        
        # Add RETRY and TRASH reactions to all images
        await self.client.react(evt.room_id, my_msg, "♻️ RETRY")
        await self.client.react(evt.room_id, my_msg, "🗑️ TRASH")

    @command.passive(
        regex=r"^🗑️ TRASH$",
        field=lambda evt: evt.content.relates_to.key,
        event_type=EventType.REACTION,
        msgtypes=None,
    )
    async def trash_react(self, evt: ReactionEvent, key: Tuple[str]) -> None:
        """React with 🗑️ TRASH to silently redact the bot's message."""
        target_id = evt.content.relates_to.event_id
        source_evt = await self.client.get_event(evt.room_id, target_id)

        # Only process reactions to messages sent by the bot
        if source_evt.sender != self.client.mxid:
            return

        # Only allow TRASH from the person who sent the original query
        original_sender = source_evt.content.get("org.jobmachine.gifme.original_sender")
        if original_sender and str(evt.sender) != original_sender:
            return

        try:
            await self.client.redact(evt.room_id, target_id)
        except Exception as e:
            self.log.warning("Failed to redact message: %s", e)

    @gifme.subcommand("save", help="in reply to a message: save it with these tags (or add tags to a saved one)")
    @command.argument("tags", "phrase", pass_raw=True, required=True)
    async def save(self, evt: MessageEvent, tags: str) -> None:
        await evt.mark_read()

        if self.config["restrict_users"]:
            if evt.sender in self.config["allowed_users"]:
                pass
            else:
                await evt.reply("you're not allowed to do that.")
                return None

        if not evt.content.get_reply_to():
            await evt.reply("use this command in a reply to another message so i know what to save")
            return None

        tags = self.sanistring(tags)

        message_info = {}

        source_evt = await self.client.get_event(evt.room_id, evt.content.get_reply_to())
        saver = evt.sender


        await self.save_msg(source_evt, saver=saver, tags=tags)

    @gifme.subcommand("tags", help="in reply to a message I sent: show its tags")
    async def return_tags(self, evt: MessageEvent) -> None:
        await evt.mark_read()

        if not evt.content.get_reply_to():
            await evt.reply("use this command in a reply to another message so i know what to look up tags for")
            return None

        original = None
        reply_event = await self.client.get_event(evt.room_id, evt.content.get_reply_to())

        if reply_event.content.msgtype in (MessageType.IMAGE, MessageType.VIDEO):
            original = self._original_from_content(reply_event.content, reply_event.sender)
        else:
            original = reply_event.content.get("org.jobmachine.gifme.mxorig")
            if original is None:
                try:
                    original = self.parse_original(
                        reply_event.content.formatted_body or ""
                    )
                except (AttributeError, IndexError, TypeError):
                    original = None
            if original is None:
                await evt.reply(
                    "i couldn't find the original in the message content, sorry."
                )
                return None

        entry = await self.get_row(original)
        if entry:
            await evt.reply(f"this saved entry has the following tags: {entry['tags']}")
        else:
            await evt.reply(f"i don't see this message in my database.")

    @gifme.subcommand("delete", help="in reply to a message I sent: remove it from the collection")
    async def delete_entry(self, evt: MessageEvent) -> None:
        await evt.mark_read()

        if not evt.content.get_reply_to():
            await evt.reply("use this command in a reply to another message so i know what to delete")
            return None

        if self.config["restrict_users"]:
            if evt.sender in self.config["allowed_users"]:
                pass
            else:
                await evt.reply("you're not allowed to do that.")
                return None

        original = None
        reply_event = await self.client.get_event(evt.room_id, evt.content.get_reply_to())

        if reply_event.content.msgtype in (MessageType.IMAGE, MessageType.VIDEO):
            original = self._original_from_content(reply_event.content, reply_event.sender)
        else:
            original = reply_event.content.get("org.jobmachine.gifme.mxorig")
            if original is None:
                try:
                    original = self.parse_original(
                        reply_event.content.formatted_body or ""
                    )
                except (AttributeError, IndexError, TypeError):
                    original = None
            if original is None:
                await evt.reply(
                    "i couldn't find the original in the message content, sorry."
                )
                return None

        entry = await self.get_row(original)
        if entry:
            try:
                await self.delete_row(entry["id"])
                await evt.reply("i have deleted the entry from my database 🚮")
            except Exception as e:
                await evt.reply(f"oh dear, something went wrong when deleting the entry: {e}")
                return None
        else:
            await evt.reply(f"i don't see this message in my database.")



    # web archive / widget commands: still work, just not listed in the help
    _HELP_HIDDEN = frozenset({"magiclink", "getwidgetinfo", "addwidget"})

    def _help_text(self) -> str:
        """Usage text in the style of maubot's generated help (e.g. !rss help).
        Command lines are built from the registered subcommands, so they stay in sync."""
        p = f"!{self.get_command_name()}"
        fb = (self.config["allow_fallback"] or "").strip().lower()
        fb_name = {"giphy": "GIPHY", "klipy": "Klipy", "duckduckgo": "DuckDuckGo"}.get(fb)
        main = "send a saved gif matching the phrase"
        if fb_name:
            main += f" (or one from {fb_name} if nothing is saved)"
        lines = [
            f"**Usage:** {p} <phrase> _OR_ {p} <subcommand> [...]",
            "",
            f"* {p} <phrase> - {main}",
        ]
        for sub in type(self).gifme.__mb_subcommands__:
            if sub.__mb_name__ in self._HELP_HIDDEN:
                continue
            args = sub.__mb_usage_args__.strip()
            lines.append(f"* {p} {sub.__mb_name__}{' ' + args if args else ''} - {sub.__mb_help__}")
        lines += [
            "",
            "**Reactions:**",
            "",
            "* 💾 on any message - save it, tagged from its file name or text",
            "* 💾 SAVE on a GIPHY/Klipy/DuckDuckGo result - save that gif",
            "* ♻️ RETRY on a result - get a different one (only whoever asked)",
            "* 🗑️ TRASH on a result - remove it (only whoever asked)",
        ]
        triggers = [str(t) for t in (self.config["react_search_triggers"] or [])]
        if triggers:
            lines.append(f"* {' / '.join(triggers)} on a text message - send a gif for that text")
        aliases = list(self.config["command_aliases"] or [])[1:]
        if aliases:
            lines += ["", "**Aliases:** " + ", ".join(f"!{a}" for a in aliases)]
        return "\n".join(lines)

    @gifme.subcommand("help", help="show this help")
    async def help(self, evt: MessageEvent) -> None:
        await evt.reply(self._help_text())

    _TAGLIST_MAX = 300  # keep the reply well under Matrix's event size limit

    @gifme.subcommand(
        "taglist",
        help="list all tags in the collection, most used first (optionally only tags containing a word)",
    )
    @command.argument("word", "word", pass_raw=True, required=False)
    async def taglist(self, evt: MessageEvent, word: str = "") -> None:
        await evt.mark_read()
        word = self.sanistring(word or "").strip()
        rows = await self.database.fetch("SELECT tags, encrypted FROM entries")
        if (await self._room_encryption(evt.room_id)) is not True:
            rows = [r for r in rows if not self._entry_encrypted(r)]
        counts: dict = {}
        for row in rows:
            # a tag counts once per entry, even if it is repeated in that entry
            for tag in set((self._row_get(row, "tags") or "").split()):
                if not word or word in tag:
                    counts[tag] = counts.get(tag, 0) + 1
        if not counts:
            await evt.reply(
                f"no tags contain \"{word}\"." if word else "there are no tags in the collection yet."
            )
            return
        ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        shown = ordered[: self._TAGLIST_MAX]
        head = (f"**{len(ordered)} tags containing \"{word}\"**" if word
                else f"**{len(ordered)} tags** in {len(rows)} saved entries")
        body = " · ".join(f"{tag} ({n})" for tag, n in shown)
        more = len(ordered) - len(shown)
        tail = (f"\n\n…and {more} more. Narrow it down with "
                f"`!{self.get_command_name()} taglist <word>`.") if more > 0 else ""
        await evt.reply(f"{head}, most used first:\n\n{body}{tail}")

    @gifme.subcommand(
        "unlock",
        help="(admins, encrypted rooms only) unlock entries from encrypted rooms with the passphrase",
    )
    @command.argument("passphrase", "passphrase", pass_raw=True, required=True)
    async def unlock(self, evt: MessageEvent, passphrase: str) -> None:
        redacted = await self._redact_secret(evt)
        await self._fresh_room_key(evt.room_id)
        p = f"!{self.get_command_name()}"
        gone = "i deleted your message." if redacted else "please delete your message now."
        if (await self._room_encryption(evt.room_id)) is not True:
            exposed = ("it was sent unencrypted, so treat that passphrase as exposed"
                       + (f" and change it with `{p} changekey` from an encrypted room."
                          if await self._meta_get("key_check") else "."))
            await evt.reply(f"⚠️ run this command only in an encrypted room, e.g. an encrypted "
                            f"direct chat with me. {gone} {exposed}")
            return
        if not self._may_unlock(evt.sender):
            await evt.reply(f"you're not allowed to unlock me. {gone}")
            return
        if not self._encryption_available():
            await evt.reply("this maubot has no encryption support installed.")
            return
        if self._master_key is not None:
            await evt.reply(f"already unlocked. {gone}")
            return
        if self._rate_limited(evt.sender):
            await evt.reply("too many wrong attempts, try again in 15 minutes.")
            return
        secret = (passphrase or "").strip()
        if not secret:
            await evt.reply(f"usage: `{p} unlock <passphrase>`")
            return
        if await self._meta_get("key_check") is None and not self._confirmed("setup", evt.sender, secret):
            await evt.reply(f"first-time setup: send the same `{p} unlock …` again to confirm this "
                            f"passphrase. keep it somewhere safe: if it's lost, entries from encrypted "
                            f"rooms can't be recovered. {gone}")
            return
        if await self._unlock_with(secret.encode()):
            self._unlock_failures.pop(str(evt.sender), None)
            self.log.info("gifme encryption: unlocked by %s", evt.sender)
            await evt.reply(f"🔓 unlocked: entries from encrypted rooms are available. {gone}")
        else:
            self._note_failure(evt.sender)
            self.log.warning("gifme encryption: wrong passphrase from %s", evt.sender)
            await evt.reply(f"wrong passphrase. {gone}")

    @gifme.subcommand("lock", help="(admins) forget the encryption key until the next unlock")
    async def lock(self, evt: MessageEvent) -> None:
        await self._fresh_room_key(evt.room_id)
        if not self._may_unlock(evt.sender):
            await evt.reply("you're not allowed to do that.")
            return
        self._master_key = None
        self._key_status = "locked (by command)"
        _KEY_CACHE.pop(self.id, None)
        await evt.reply("🔒 locked: entries from encrypted rooms are unavailable until unlocked.")

    @gifme.subcommand(
        "changekey",
        help="(admins, encrypted rooms only, when unlocked) change the passphrase",
    )
    @command.argument("passphrase", "new passphrase", pass_raw=True, required=True)
    async def changekey(self, evt: MessageEvent, passphrase: str) -> None:
        redacted = await self._redact_secret(evt)
        await self._fresh_room_key(evt.room_id)
        p = f"!{self.get_command_name()}"
        gone = "i deleted your message." if redacted else "please delete your message now."
        if (await self._room_encryption(evt.room_id)) is not True:
            await evt.reply(f"⚠️ run this command only in an encrypted room. nothing was changed. {gone}")
            return
        if not self._may_unlock(evt.sender):
            await evt.reply(f"you're not allowed to do that. {gone}")
            return
        if self._master_key is None:
            await evt.reply(f"unlock me first with the current passphrase. {gone}")
            return
        secret = (passphrase or "").strip()
        if not secret:
            await evt.reply(f"usage: `{p} changekey <new passphrase>`")
            return
        if not self._confirmed("change", evt.sender, secret):
            await evt.reply(f"send the same `{p} changekey …` again to confirm the new passphrase. {gone}")
            return
        old = self._master_key
        salt_b64 = self._b64e(os.urandom(16))
        new = await self._derive(secret.encode(), salt_b64)
        rows = await self.database.fetch(
            "SELECT id, file_info FROM entries WHERE encrypted = 1 AND file_info IS NOT NULL")
        updates = []
        for r in rows:
            fi = json.loads(self._row_get(r, "file_info"))
            k = self._unwrap(fi["key"]["k_wrapped"], old)
            fi["key"]["k_wrapped"] = self._wrap(k, new)
            updates.append((json.dumps(fi), self._row_get(r, "id")))
        async with self.database.acquire() as conn:
            async with conn.transaction():
                for fi, entry_id in updates:
                    await conn.execute("UPDATE entries SET file_info = $1 WHERE id = $2", fi, entry_id)
                await conn.execute("UPDATE gifme_meta SET value = $1 WHERE name = 'kdf_salt'", salt_b64)
                await conn.execute("UPDATE gifme_meta SET value = $1 WHERE name = 'key_check'",
                                   self._wrap(self._KEY_CHECK, new))
        self._master_key = new
        _KEY_CACHE[self.id] = (salt_b64, new)
        self.log.info("gifme encryption: passphrase changed by %s (%d entries)", evt.sender, len(updates))
        await evt.reply(f"🔑 passphrase changed ({len(updates)} entries re-protected). {gone}")

    @gifme.subcommand("storage", help="show the state of the local copies of saved files")
    async def storage(self, evt: MessageEvent) -> None:
        await evt.mark_read()
        if not self.config["local_store_enabled"]:
            await evt.reply("the local media store is turned off.")
            return
        rows = await self.database.fetch(
            "SELECT * FROM entries WHERE msgtype IN ('image', 'video') AND original LIKE 'mxc://%'")
        total = len(rows)
        remote_only = [r for r in rows if not self._wants_local(r)]
        rows_l = [r for r in rows if self._wants_local(r)]
        local = sum(1 for r in rows_l if self._has_local(r))
        rehosted = sum(1 for r in rows if self._row_get(r, "current_mxc"))
        waiting = sum(1 for r in rows_l if not self._has_local(r) and not self._row_get(r, "media_checked_at"))
        lost = len(rows_l) - local - waiting
        size = 0
        for name in {self._row_get(r, "local_file") for r in rows if self._has_local(r)}:
            try:
                size += os.path.getsize(self._local_path(name))
            except OSError:
                pass
        await evt.reply(
            f"saved media: {total} · with local copy: {local} ({size / 1048576:.1f} MiB) · "
            f"GIPHY/Klipy/DuckDuckGo (homeserver only, no local copy): {len(remote_only)} · "
            f"homeserver copy replaced (re-uploaded or encrypted): {rehosted} · not copied yet: {waiting} · "
            f"lost (gone before it was copied): {lost} · "
            f"from encrypted rooms: {sum(1 for r in rows if self._entry_encrypted(r))} "
            f"(key: {self._key_status})"
        )

    # ------------------------------------------------------------------ #
    #  web archive / widget interface                                     #
    # ------------------------------------------------------------------ #

    def _tag_like_clause(self, q: str) -> Tuple[str, list]:
        """Build (where_sql, params) matching every sanitized word of q against
        tags with LIKE. Returns ('', []) when q has no searchable words."""
        words = [w for w in self.sanistring(q).split() if w]
        if not words:
            return "", []
        conds = " AND ".join(
            f"LOWER(COALESCE(tags, '')) LIKE ${i + 1}" for i in range(len(words))
        )
        params = [f"%{w}%" for w in words]
        return conds, params

    async def count_entries(self, q: str) -> int:
        where, params = self._tag_like_clause(q)
        where = (where + " AND " if where else "") + "COALESCE(encrypted, 0) = 0"
        if where:
            n = await self.database.fetchval(
                f"SELECT COUNT(*) FROM entries WHERE {where}", *params
            )
        else:
            n = await self.database.fetchval("SELECT COUNT(*) FROM entries")
        return int(n or 0)

    async def page_entries(self, q: str, limit: int, offset: int) -> list:
        where, params = self._tag_like_clause(q)
        where = (where + " AND " if where else "") + "COALESCE(encrypted, 0) = 0"
        if where:
            sql = (
                f"SELECT * FROM entries WHERE {where} "
                f"ORDER BY id DESC LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}"
            )
            return await self.database.fetch(sql, *params, limit, offset)
        return await self.database.fetch(
            "SELECT * FROM entries ORDER BY id DESC LIMIT $1 OFFSET $2", limit, offset
        )

    async def create_web_token(self, user_id: str, kind: str, ttl: int) -> str:
        token = secrets.token_urlsafe(32)
        expires_at = int(time.time()) + int(ttl)
        await self.database.execute(
            "INSERT INTO gifme_web_sessions (token, user_id, kind, expires_at) "
            "VALUES ($1, $2, $3, $4)",
            token, user_id, kind, expires_at,
        )
        return token

    async def redeem_login_token(self, token: str) -> Optional[str]:
        """Validate and consume a single-use login token; return its user_id or None."""
        if not token:
            return None
        row = await self.database.fetchrow(
            "SELECT user_id, kind, expires_at FROM gifme_web_sessions WHERE token = $1",
            token,
        )
        if not row:
            return None
        # single-use: always delete, valid or not
        await self.database.execute(
            "DELETE FROM gifme_web_sessions WHERE token = $1", token
        )
        if self._row_get(row, "kind") != "login":
            return None
        if int(self._row_get(row, "expires_at") or 0) < int(time.time()):
            return None
        return self._row_get(row, "user_id")

    async def get_session_user(self, token: str) -> Optional[str]:
        if not token:
            return None
        row = await self.database.fetchrow(
            "SELECT user_id, expires_at FROM gifme_web_sessions "
            "WHERE token = $1 AND kind = 'session'",
            token,
        )
        if not row:
            return None
        if int(self._row_get(row, "expires_at") or 0) < int(time.time()):
            return None
        return self._row_get(row, "user_id")

    async def prune_web_sessions(self) -> None:
        try:
            await self.database.execute(
                "DELETE FROM gifme_web_sessions WHERE expires_at < $1", int(time.time())
            )
        except Exception as e:
            self.log.debug("prune_web_sessions failed: %s", e)

    def _web_base(self) -> str:
        """Public base URL for this plugin's web endpoints (no trailing slash)."""
        override = self.config["base_url"]
        if override:
            return str(override).rstrip("/")
        try:
            return str(self.webapp_url).rstrip("/")
        except Exception:
            return ""

    async def _resolve_federation_base(self, server_name: str) -> str:
        """Resolve a Matrix server_name to its federation https base via .well-known."""
        try:
            async with self.http.get(
                f"https://{server_name}/.well-known/matrix/server"
            ) as r:
                if r.status == 200:
                    data = await r.json(content_type=None)
                    delegated = data.get("m.server")
                    if delegated:
                        return f"https://{delegated}"
        except Exception as e:
            self.log.debug("well-known lookup for %s failed: %s", server_name, e)
        return f"https://{server_name}:8448"

    async def _verify_openid(self, access_token: str, server_name: str) -> Optional[str]:
        """Verify a widget OpenID token via the federation userinfo endpoint.
        Returns the verified MXID (sub) or None."""
        if not access_token or not server_name:
            return None
        if not re.match(r"^[A-Za-z0-9.\-]+(:\d+)?$", server_name):
            return None
        base = await self._resolve_federation_base(server_name)
        try:
            async with self.http.get(
                f"{base}/_matrix/federation/v1/openid/userinfo",
                params={"access_token": access_token},
            ) as r:
                if r.status != 200:
                    self.log.debug("openid userinfo returned %s", r.status)
                    return None
                data = await r.json(content_type=None)
                return data.get("sub")
        except Exception as e:
            self.log.warning("openid verification failed: %s", e)
            return None

    def _user_allowed_web(self, user_id: str) -> bool:
        """Apply the web/allowed-users gate to a verified user_id."""
        if self.config["web_restrict_to_allowed_users"] or self.config["restrict_users"]:
            return user_id in (self.config["allowed_users"] or [])
        return True

    async def _shares_room_with_bot(
        self, user_id: str, hint_room: Optional[str] = None
    ) -> bool:
        """True if user_id is a joined member of any room the bot is also in.
        Checks hint_room (the widget's room) first for the common fast path."""
        try:
            bot_rooms = list(await self.client.get_joined_rooms() or [])
        except Exception as e:
            self.log.warning("get_joined_rooms failed: %s", e)
            return False
        ordered = ([hint_room] if hint_room and hint_room in bot_rooms else []) + bot_rooms
        for room_id in ordered:
            try:
                members = await self.client.get_joined_members(room_id)
            except Exception:
                continue
            if user_id in members:
                return True
        return False

    async def _req_session_user(self, req: Request) -> Optional[str]:
        return await self.get_session_user(req.query.get("t", ""))

    def _entry_view(self, row, token: str, base: str) -> dict:
        """Flatten an entries row into the plain dict web.render_card_html expects."""
        msgtype = self._row_get(row, "msgtype") or "image"
        if msgtype not in ("image", "video", "text"):
            msgtype = "image"
        original = self._row_get(row, "original") or ""
        is_media = msgtype in ("image", "video")
        mxc = original if (is_media and original.startswith("mxc://")) else ""
        return {
            "id": self._row_get(row, "id"),
            "msgtype": msgtype,
            "media_url": mxc_to_proxy_url(base, mxc, token) if mxc else "",
            "mxc": (self._row_get(row, "current_mxc") or mxc) if mxc else "",
            "mime": self._row_get(row, "mime_type") or "",
            "w": self._row_get(row, "width"),
            "h": self._row_get(row, "height"),
            "size": self._row_get(row, "size"),
            "filename": self._row_get(row, "filename") or "",
            "body": self._row_get(row, "body") or "",
            "formatted_body": self._row_get(row, "formatted_body") or "",
            "sender": self._row_get(row, "sender") or "",
            "tags": self._row_get(row, "tags") or "",
            "source": self._row_get(row, "source") or "",
        }

    async def _get_dm_room(self, user_id: str) -> Optional[str]:
        """Find an existing DM with user_id (via m.direct) or create one."""
        direct = None
        try:
            direct = await self.client.get_account_data("m.direct")
        except Exception:
            direct = None
        if isinstance(direct, dict):
            for r in (direct.get(user_id) or []):
                try:
                    members = await self.client.get_joined_members(r)
                except Exception:
                    continue
                if user_id in members and self.client.mxid in members:
                    return r
        try:
            created = await self.client.create_room(invitees=[user_id], is_direct=True)
        except Exception as e:
            self.log.warning("could not create DM room for %s: %s", user_id, e)
            return None
        room_id = getattr(created, "room_id", created)
        try:
            direct = direct if isinstance(direct, dict) else {}
            direct.setdefault(user_id, [])
            if room_id not in direct[user_id]:
                direct[user_id].append(room_id)
            await self.client.set_account_data("m.direct", direct)
        except Exception as e:
            self.log.debug("could not update m.direct: %s", e)
        return room_id

    @web.get("/style.css")
    async def web_style(self, req: Request) -> Response:
        return Response(
            text=render_style_css(),
            content_type="text/css",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @web.get("/")
    async def web_gallery(self, req: Request) -> Response:
        if not self.config["web_enabled"]:
            return Response(status=404, text="not found")
        user_id = await self._req_session_user(req)
        if not user_id:
            return Response(
                status=401,
                content_type="text/html",
                text=render_message_html(
                    title="Not authorized",
                    message=(
                        "Your session is missing or has expired. Run "
                        f"!{self.config['command_aliases'][0]} magiclink to get a new link."
                    ),
                ),
            )
        token = req.query.get("t", "")
        q = req.query.get("q", "") or ""
        widget = req.query.get("widget") == "1"
        try:
            page = max(1, int(req.query.get("page", "1")))
        except ValueError:
            page = 1
        per_page = int(self.config["web_page_size"] or 60)
        total = await self.count_entries(q)
        total_pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, total_pages)
        offset = (page - 1) * per_page
        rows = await self.page_entries(q, per_page, offset)
        base = self._web_base()
        live_providers = []
        if self.config["use_media_proxy"]:
            if (self.config["giphy_proxy"] or "").strip() and self.config["giphy_api_key"]:
                live_providers.append("giphy")
            if (self.config["klipy_proxy"] or "").strip() and self.config["klipy_api_key"]:
                live_providers.append("klipy")
        cards = "".join(
            render_card_html(self._entry_view(r, token, base), widget) for r in rows
        )
        return Response(
            text=render_gallery_html(
                base=base, token=token, q=q, page=page,
                total_pages=total_pages, cards_html=cards, widget=widget,
                widget_id=req.query.get("widgetId", ""),
                parent_url=req.query.get("parentUrl", ""),
                live_providers=live_providers,
            ),
            content_type="text/html",
        )

    @web.get("/media/{server}/{media_id}")
    async def web_media(self, req: Request) -> Response:
        if not self.config["web_enabled"]:
            return Response(status=404, text="not found")
        if not await self._req_session_user(req):
            return Response(status=401, text="unauthorized")
        server = req.match_info["server"]
        media_id = req.match_info["media_id"]
        mxc = f"mxc://{server}/{media_id}"
        row = await self.get_row(mxc)
        if row is not None and self._entry_encrypted(row):
            return Response(status=404, text="media not found")
        if row is not None and self._has_local(row):
            # served straight from gifme's own copy, no homeserver round-trip
            return Response(
                body=self._read_local(self._row_get(row, "local_file")),
                content_type=self._row_get(row, "mime_type") or "application/octet-stream",
                headers={"Cache-Control": "private, max-age=86400"},
            )
        if row is not None:
            mxc = self._live_mxc(row)
        cached = self._web_media_cache.get(mxc)
        if cached is None:
            try:
                data = await self.client.download_media(mxc)
            except Exception as e:
                self.log.warning("media download failed for %s: %s", mxc, e)
                return Response(status=404, text="media not found")
            mime = await self.database.fetchval(
                "SELECT mime_type FROM entries WHERE original = $1 OR current_mxc = $1", mxc
            ) or "application/octet-stream"
            cached = (mime, data)
            self._web_media_cache[mxc] = cached
            self._web_media_cache.move_to_end(mxc)
            while len(self._web_media_cache) > self._web_media_cache_max:
                self._web_media_cache.popitem(last=False)
        else:
            self._web_media_cache.move_to_end(mxc)
        mime, data = cached
        return Response(
            body=data, content_type=mime,
            headers={"Cache-Control": "private, max-age=86400"},
        )

    async def _live_search_response(self, req: Request, provider: str) -> Response:
        """Shared handler for the widget live-search endpoints (/search/<provider>).
        Returns JSON {"results": [...]} where each entry carries a proxy mxc:// URL
        (for sending) and a public CDN preview URL (for display in the widget)."""
        if not self.config["web_enabled"]:
            return json_response({"error": "disabled"}, status=404)
        if not await self._req_session_user(req):
            return json_response({"error": "unauthorized"}, status=401)
        proxy = (self.config[f"{provider}_proxy"] or "").strip()
        api_key = self.config[f"{provider}_api_key"]
        if not (self.config["use_media_proxy"] and proxy and api_key):
            return json_response({"error": "not enabled"}, status=404)
        q = req.query.get("q", "") or ""
        # filename drives auto-derived tags if a sent gif is later saved, so base
        # it on the search query (matches the !gifme giphy/klipy save behavior)
        qtag = self.sanistring(q) or "gif"
        try:
            if provider == "giphy":
                cands = await self._search_giphy(q)
                results = [{
                    "mxc": f"mxc://{proxy}/{c['id']}",
                    "preview": c["webp_url"],
                    "w": c["width"], "h": c["height"], "size": c["webp_size"],
                    "mime": "image/webp",
                    "filename": f"{qtag}.webp",
                    "msgtype": "image",
                } for c in cands]
            else:
                cands = await self._search_klipy(q)
                results = [{
                    "mxc": f"mxc://{proxy}/{c['id']}",
                    "preview": c["webp_url"],
                    "w": c["width"], "h": c["height"], "size": c["size"],
                    "mime": "image/webp",
                    "filename": f"{qtag}.webp",
                    "msgtype": "image",
                } for c in cands]
        except Exception as e:
            self.log.warning("live %s search failed: %s", provider, e)
            return json_response({"error": "search failed"}, status=502)
        return json_response({"results": results})

    @web.get("/search/giphy")
    async def web_search_giphy(self, req: Request) -> Response:
        return await self._live_search_response(req, "giphy")

    @web.get("/search/klipy")
    async def web_search_klipy(self, req: Request) -> Response:
        return await self._live_search_response(req, "klipy")

    @web.get("/login")
    async def web_login(self, req: Request) -> Response:
        if not self.config["web_enabled"]:
            return Response(status=404, text="not found")
        await self.prune_web_sessions()
        user_id = await self.redeem_login_token(req.query.get("t", ""))
        if not user_id:
            return Response(
                status=401,
                content_type="text/html",
                text=render_message_html(
                    title="Link expired",
                    message=(
                        "This login link is invalid or already used. Request a new one "
                        f"with !{self.config['command_aliases'][0]} magiclink."
                    ),
                ),
            )
        session = await self.create_web_token(
            user_id, "session", int(self.config["web_session_ttl"] or 604800)
        )
        base = self._web_base()
        return Response(
            status=302,
            headers={"Location": f"{base}/?t={urllib.parse.quote(session)}"},
        )

    @web.get("/widget")
    async def web_widget(self, req: Request) -> Response:
        if not self.config["web_enabled"]:
            return Response(status=404, text="not found")
        return Response(
            text=render_bootstrap_html(base=self._web_base()),
            content_type="text/html",
        )

    @web.post("/widget/auth")
    async def web_widget_auth(self, req: Request) -> Response:
        if not self.config["web_enabled"]:
            return json_response({"error": "disabled"}, status=404)
        await self.prune_web_sessions()
        try:
            body = await req.json()
        except Exception:
            return json_response({"error": "bad request"}, status=400)
        user_id = await self._verify_openid(
            body.get("openid_token"), body.get("matrix_server_name")
        )
        if not user_id:
            return json_response({"error": "openid verification failed"}, status=401)
        if not self._user_allowed_web(user_id):
            return json_response({"error": "not allowed"}, status=403)
        if not await self._shares_room_with_bot(user_id, body.get("room_id") or None):
            return json_response(
                {"error": "you must share a room with the bot"}, status=403
            )
        session = await self.create_web_token(
            user_id, "session", int(self.config["web_session_ttl"] or 604800)
        )
        return json_response({"token": session})

    @gifme.subcommand(
        "magiclink", help="DM you a private link to browse the saved-gif web archive"
    )
    async def magiclink(self, evt: MessageEvent) -> None:
        await evt.mark_read()
        if not self.config["web_enabled"]:
            await evt.reply("the web archive isn't enabled on this bot.")
            return
        if not self._user_allowed_web(str(evt.sender)):
            await evt.reply("you're not allowed to do that.")
            return
        base = self._web_base()
        if not base:
            await evt.reply(
                "i don't have a web address configured, so i can't make a link."
            )
            return
        token = await self.create_web_token(
            str(evt.sender), "login", int(self.config["web_magiclink_ttl"] or 300)
        )
        link = f"{base}/login?t={urllib.parse.quote(token)}"
        ttl_min = max(1, int(self.config["web_magiclink_ttl"] or 300) // 60)
        dm_room = await self._get_dm_room(str(evt.sender))
        if dm_room:
            try:
                await self.client.send_text(
                    dm_room,
                    f"here's your private archive link (valid {ttl_min} min, "
                    f"one-time use): {link}",
                )
                await evt.reply("📬 check your DMs for a private link to the archive.")
                return
            except Exception as e:
                self.log.warning("magiclink DM failed: %s", e)
        await evt.reply(
            f"i couldn't DM you — here's your one-time link (valid {ttl_min} min): {link}"
        )

    @gifme.subcommand(
        "getwidgetinfo", help="show the URL for adding the archive as a Matrix widget"
    )
    async def getwidgetinfo(self, evt: MessageEvent) -> None:
        await evt.mark_read()
        if not self.config["web_enabled"]:
            await evt.reply("the web archive isn't enabled on this bot.")
            return
        base = self._web_base()
        if not base:
            await evt.reply("i don't have a web address configured.")
            return
        widget_url = f"{base}/widget?widgetId=$matrix_widget_id&roomId=$matrix_room_id"
        await evt.reply(
            f"the easiest way is to have me add it (with a proper name): "
            f"<code>!{self.config['command_aliases'][0]} addwidget</code><br /><br />"
            "or add it yourself — an admin can run:<br />"
            f"<code>/addwidget {widget_url}</code><br />"
            "(note: adding it this way names it &quot;Custom&quot;; you can rename it in the "
            "widget's edit menu). inside the widget you can browse, search, and click a gif "
            "to send it straight to the chat.",
            allow_html=True,
        )

    @gifme.subcommand(
        "addwidget", help="add the gif archive as a widget in this room"
    )
    async def addwidget(self, evt: MessageEvent) -> None:
        await evt.mark_read()
        if not self.config["web_enabled"]:
            await evt.reply("the web archive isn't enabled on this bot.")
            return
        if self.config["restrict_users"] and str(evt.sender) not in (
            self.config["allowed_users"] or []
        ):
            await evt.reply("you're not allowed to do that.")
            return
        base = self._web_base()
        if not base:
            await evt.reply("i don't have a web address configured.")
            return
        # The client appends parentUrl and substitutes $matrix_widget_id (= the state_key)
        # and $matrix_room_id when it loads the widget, so we only template those here.
        widget_url = f"{base}/widget?widgetId=$matrix_widget_id&roomId=$matrix_room_id"
        state_key = "gifme"
        content = {
            "type": "m.custom",
            "url": widget_url,
            "name": "GIF Archive",
            "creatorUserId": str(self.client.mxid),
            "id": state_key,
            "waitForIframeLoad": True,
            "data": {"title": "GIF Archive"},
        }
        widget_type = EventType.find(
            "im.vector.modular.widgets", t_class=EventType.Class.STATE
        )
        try:
            await self.client.send_state_event(
                evt.room_id, widget_type, content, state_key=state_key
            )
        except Exception as e:
            self.log.warning("addwidget failed in %s: %s", evt.room_id, e)
            await evt.reply(
                "i couldn't add the widget — i probably don't have permission to edit "
                "widgets in this room. give me a high enough power level, or add it "
                f"manually with <code>!{self.config['command_aliases'][0]} getwidgetinfo</code>.",
                allow_html=True,
            )
            return
        await evt.reply("✅ added the &quot;GIF Archive&quot; widget to this room.", allow_html=True)

    @classmethod
    def get_db_upgrade_table(cls) -> None:
        return upgrade_table

    @classmethod
    def get_config_class(cls) -> Type[BaseProxyConfig]:
        return Config
