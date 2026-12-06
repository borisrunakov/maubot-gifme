# gifme
[![Chat on Matrix](https://img.shields.io/badge/chat_on_matrix-%23dev:mssj.me-green)](https://matrix.to/#/#dev:mssj.me)

A maubot plugin that saves gifs, memes, or optionally any other message, associates tags with it, and returns a random match when those tags are used. Written because GIPHY has gone downhill and a private collection is more reliable for a community’s expectations.

NOTE: this bot has only been tested with SQLite as the plugin database engine. it theoretically now has PostgreSQL support added but it is untested. please let me know if it works!

**Fallback:** when the local database has no (or too few) hits, the bot can fall back to **GIPHY**, **Klipy**, or **DuckDuckGo**. GIPHY and Klipy need an API key in config; DuckDuckGo needs none (it uses DuckDuckGo's unofficial image search, so it may break if they change it). **Tenor is no longer supported.** Google acquired Tenor and later deprecated the public Tenor API with the kind of opaque deprecation notice that’s become typical og Google. We’ve switched to [Klipy](https://klipy.com) as the alternative, which offers a Tenor-compatible API.

**Web archive & widget:** the bot can serve a private, searchable web gallery of everything it has saved, and that same page can be embedded as a Matrix **widget** so you can click a gif to send it straight to the room — no commands needed. See [Web archive & widget](#web-archive--widget) below.

The plugin works with **PostgreSQL** (untested, see note above) or **SQLite**.

---

## Installation

Install like any other maubot plugin: create a `.zip` of this repository and upload it, or use `mbc build` to generate and upload a package to your maubot server.

---

## Commands

| Command | Description |
|--------|-------------|
| `!gifme <phrase>` | Return a random image that matches the phrase. Prefers the local database; falls back to GIPHY, Klipy, or DuckDuckGo if enabled and the DB has too few results. |
| `!gifme giphy <phrase>` | Skip the DB and fetch directly from GIPHY. |
| `!gifme klipy <phrase>` | Skip the DB and fetch directly from Klipy. |
| `!gifme ddg <phrase>` / `!gifme duckduckgo <phrase>` | Skip the DB and fetch directly from DuckDuckGo image search (no API key). |
| `!gifme save <phrase>` | In **reply** to a message: save it and tag it with the phrase. If it’s already stored, new tags are merged and duplicates ignored. |
| `!gifme tags` | In **reply** to a message the bot sent: show the tags for that stored entry. |
| `!gifme delete` | In **reply** to a message the bot sent: remove that entry from the database. |
| `!gifme help` | Show the commands and reactions (also shown for a bare `!gifme`). The web archive commands below are not listed there. |
| `!gifme taglist [word]` | List every tag in the collection with how many entries use it, most used first. With a word, only tags containing it. |
| `!gifme storage` | Show the state of the local media store (copies, re-uploads, lost files) and whether the encryption key is loaded. |
| `!gifme unlock <passphrase>` | Encrypted rooms only, `unlock_users` only: unlock entries from encrypted rooms (first use sets the passphrase, sent twice). |
| `!gifme lock` | `unlock_users` only: forget the key until the next unlock. |
| `!gifme changekey <new passphrase>` | Encrypted rooms only, `unlock_users` only, while unlocked: change the passphrase (sent twice). |
| `!gifme magiclink` | DM you a private, one-time link to browse the saved-gif web archive in your browser. |
| `!gifme addwidget` | Add the web archive as a **widget** in the current room (the bot names it "GIF Archive"). Requires the bot to have enough power level to edit widgets. |
| `!gifme getwidgetinfo` | Show the widget URL so you can add it manually with `/addwidget`. |

---

## Reactions and saving

### Saving with reactions

- **💾 (floppy only)** on **any** message: save that message. Tags are taken from the filename (for media) or the body (for text). Subject to `restrict_users` / `allowed_users` if set.

- **💾 SAVE** on a **bot** message that came from GIPHY, Klipy, or DuckDuckGo: save that image with filename‑derived tags. The bot replies with a **✅ SAVED!** reaction when it’s done. Further **💾 SAVE** on the same message are ignored.

### Searching by reaction

React to **any plain-text message** with one of the configured `react_search_triggers` (default `🖼️`, `🎬`, or the text `gif`) and the bot runs a search using that message's text as the query — exactly as if you'd typed `!gifme <that text>`. Leave the list empty to disable this.

### What the bot adds to its own messages

- **From GIPHY:** reactions `Powered by GIPHY` and `💾 SAVE` (attribution and a one‑click save).
- **From Klipy:** reactions `Powered by KLIPY` and `💾 SAVE`.
- **From DuckDuckGo:** reactions `Powered by DuckDuckGo` and `💾 SAVE`.
- **From the local DB:** reaction `🗃️ from my archives` so it’s clear the image was already saved.
- **On every result:** `♻️ RETRY` (redo the search for a different result) and `🗑️ TRASH` (silently remove the bot's message). Only the person who made the original request can use these.

---

## Local media store

gifme keeps **its own copy of every saved image/video** in a folder on the maubot host. The copy on the homeserver becomes disposable, so homeserver media cleanup (e.g. Synapse's `media_retention.local_media_lifetime`) can never break the archive. No admin account, admin API or homeserver change is needed.

How it works:

- **Saving** (`!gifme save`, 💾, 💾 SAVE): the entry is stored as before, and the file is copied into the local folder right away. Identical files are stored once (named by their SHA-256).
- **Sending**: if the homeserver copy was confirmed recently, it is sent directly with no extra request. Otherwise the bot downloads it first. That confirms it still exists and resets Synapse's "last accessed" clock. If the homeserver says it is gone, the bot uploads its local copy again and remembers the new `mxc://` URI. The entry's identity (`original`) never changes, so `tags`, `delete` and 💾 keep working on older bot messages.
- **Background maintenance** (hourly by default): first copies entries that don't have a local copy yet (e.g. everything saved before this version), then re-checks files before `homeserver_media_lifetime_days` runs out, so widget sends never point to a deleted file.
- **`!gifme delete`** removes the entry and its local copy. The homeserver copy is left to normal media retention.
- **Files from other homeservers** are covered too: if they disappear or the server is unreachable, the local copy is re-hosted on the bot's own homeserver.
- **Copying existing entries:** never-copied entries are always handled before any re-check. If the server holding a file is unreachable, that entry is retried every 6 hours instead of being given up; only a confirmed "not found" counts as lost. The log line `gifme local media store: <folder> (entries not copied yet: N)` at startup shows where copies go.
- The web archive serves thumbnails straight from the local folder.
- `!gifme storage` shows how many entries have a local copy, how many were re-uploaded, and whether any are lost.

**GIPHY, Klipy and DuckDuckGo** results saved with 💾 SAVE are never copied to the local folder: only their homeserver copy is kept alive. If the homeserver deletes it anyway, that entry is lost. (Entries saved before 1.7.0 can't be told apart and keep their copy.)

Upgrading: existing entries are copied by the maintenance task, `media_maintenance_batch` per run. Install this version **before** turning on media retention on your homeserver, and let `!gifme storage` show `not copied yet: 0` first. Files the homeserver has already deleted can't be recovered. Put the local folder on persistent storage and include it in backups.

---

## Encrypted rooms

With `save_from_encrypted_rooms: true` (called `decryption_for_save` before 1.7.2), images and videos saved in an **encrypted room** never exist unencrypted outside the room members' clients. Saved text quotes from encrypted rooms stay in gifme's database and are likewise only posted in encrypted rooms:

- Only **ciphertext** is uploaded to the homeserver and kept in the local folder (`*.enc`). If the sender already posted an encrypted attachment, its ciphertext is reused; a plain file posted in an encrypted room is encrypted first.
- They are sent as standard Matrix **encrypted attachments** (like Element). Members' clients decrypt them with the file key carried inside the end-to-end encrypted message.
- They are **only sent to encrypted rooms**, skipped in unencrypted ones, hidden from the web archive/widget, and their tags are hidden from `!gifme taglist` in unencrypted rooms.
- Each file's key is stored **wrapped** (AES-GCM) with a master key derived (scrypt) from a passphrase that only lives in memory. Until it is entered the bot is **locked**: encrypted entries can't be saved or sent, but their encrypted copies are still kept alive.
- **Unlocking:** users in `unlock_users` send `!gifme unlock <passphrase>` in an **encrypted** room (the bot asks them in an encrypted direct chat when it starts locked). In an unencrypted room the command is refused and the message deleted. The first unlock sets the passphrase (sent twice to confirm). 5 wrong attempts block for 15 minutes. `!gifme lock` forgets the key, `!gifme changekey <new>` changes the passphrase. Alternatively `encryption_passphrase_file` (e.g. a systemd credential) unlocks at start.
- Entries saved before this version stay plain.

Requires maubot's encryption support (`python-olm`, `pycryptodome`) and a bot client with end-to-end encryption enabled. `!gifme storage` shows the number of encrypted entries and whether the key is loaded.

---

## Web archive & widget

The plugin can serve a **web gallery** of every saved entry — a paginated, searchable grid of your gifs/images (plus saved text quotes) — over maubot's built-in web server. Enable it with `web_enabled` and make sure your `maubot.yaml`/instance has the web app available (`webapp: true`, included in this plugin).

**Two ways to view it:**

- **In your browser** — run `!gifme magiclink`. The bot DMs you a private, single-use link that signs you in and drops you on the gallery. Search by tag and page through results; no login form, no password.
- **As a Matrix widget** — run `!gifme addwidget` (or add it manually via `!gifme getwidgetinfo`). Inside a Matrix client the widget shows the same gallery with a **"Send to room"** button on each item, so you can search and fire a gif into the chat with one click — no `!gifme` command required. Sending works in clients that implement the widget send-event API (e.g. Element, gomuks); other clients still get full browse/search.

**Authentication.** Nobody can view the archive anonymously:

- The browser link uses a one-time token (valid for `web_magiclink_ttl` seconds) that's exchanged for a session (valid for `web_session_ttl` seconds). Tokens travel in the URL — never cookies — so the same session works inside a widget iframe.
- The widget authenticates you with Matrix's **OpenID** handshake: the bot verifies your identity with your homeserver and confirms you **share a room with the bot** before granting access. Set `web_restrict_to_allowed_users` to further limit viewing to `allowed_users`.

**Public URL.** Links and the widget use maubot's configured `public_url` by default. If the bot is behind a reverse proxy with a different external hostname, set `base_url` explicitly. For widget use the URL must be **https** (browsers block an `http` widget embedded in an `https` client as mixed content).

---

## Config

| Option | Description |
|--------|-------------|
| `command_aliases` | List of command names. The first is the main one (e.g. `gifme`, `gif`). |
| `allow_fallback` | Fallback when the DB has too few hits: `giphy`, `klipy`, `duckduckgo`, or blank to disable. |
| `fallback_threshold` | Minimum number of DB matches before using fallback. `0` = always use fallback. Default `1`. |
| `giphy_api_key` | GIPHY API key; needed if `allow_fallback` is `giphy`. |
| `klipy_api_key` | [Klipy](https://klipy.com) API key; needed if `allow_fallback` is `klipy`. |
| `duckduckgo_force_gif` | Bias DuckDuckGo results toward gif-typed images (`type:gif`). Default `true`. |
| `duckduckgo_size` | Preferred DuckDuckGo image size: `Small`, `Medium`, `Large`, `Wallpaper`, or blank for any. |
| `duckduckgo_safesearch` | Enable DuckDuckGo strict safesearch. Default `true`. |
| `duckduckgo_result_pool` | Randomly pick from the top N relevance-ranked DuckDuckGo results. `1` = strict best match. |
| `allow_non_files` | Allow saving and returning plain‑text messages (quoted, with sender). *Privacy:* body and sender are stored in gifme's database in plain text; quotes from encrypted rooms are only posted in encrypted rooms. |
| `restrict_users` | If `true`, only `allowed_users` can save (commands and 💾 / 💾 SAVE reactions). |
| `allowed_users` | List of Matrix IDs allowed to save when `restrict_users` is `true`. |
| `save_from_encrypted_rooms` | Allow saving from encrypted rooms (formerly `decryption_for_save`). Nothing is stored decrypted on the homeserver; such entries are only posted in encrypted rooms (see [Encrypted rooms](#encrypted-rooms)). Default `false` (refuse). |
| `unlock_users` | Matrix IDs allowed to use `!gifme unlock`, `lock` and `changekey`. Default empty. |
| `unlock_ask_on_start` | When the bot starts locked, ask `unlock_users` to unlock in an encrypted direct chat. Default `true`. |
| `encryption_passphrase_file` | Optional file with the passphrase (e.g. a systemd credential `${CREDENTIALS_DIRECTORY}/gifme-passphrase`), instead of `!gifme unlock`. Default empty. |
| `react_search_triggers` | Reaction keys (emoji or text) that trigger a gif search on a text message. Empty list disables it. Default `🖼️`, `🎬`, `gif`. |
| `web_enabled` | Enable the web archive gallery and widget endpoints. Default `true`. |
| `web_page_size` | Number of entries shown per page in the gallery. Default `60`. |
| `web_magiclink_ttl` | How long a `!gifme magiclink` login link stays valid, in seconds (single-use). Default `300`. |
| `web_session_ttl` | How long a browser/widget session stays valid once authenticated, in seconds. Default `604800` (7 days). |
| `web_restrict_to_allowed_users` | If `true`, only `allowed_users` may view the web archive (`restrict_users` also implies this). Default `false`. |
| `base_url` | Override the public base URL for links/widget. Blank = auto-detect from maubot's `public_url`. Set this if behind a reverse proxy with a different external hostname. |
| `local_store_enabled` | Keep a local copy of saved files and re-upload them if the homeserver deletes them. Default `true`. |
| `local_store_path` | Folder for the local copies. Blank = `/data/gifme-media/<instance id>` in docker, otherwise `./gifme-media/<instance id>`. |
| `homeserver_media_lifetime_days` | Your homeserver's local media retention in days (`0` = none). Default `90`. |
| `media_refresh_margin_days` | Re-check a file this many days before the lifetime runs out. Default `10`. |
| `media_maintenance_interval_minutes` | How often background maintenance runs. Default `60`. |
| `media_maintenance_batch` | Entries handled per maintenance run. Default `50`. |

---

