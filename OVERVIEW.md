# WebDAV Sync overview

WebDAV Sync is a Winc code plugin (Python 3, standard library only) that synchronizes Winc's user settings and installed plugins with any WebDAV server.

- **Page**: a "WebDAV Sync" page (opened from the tab bar button or the status bar item) with Sync now, Check, Force upload, History and Test buttons, a change preview tree, conflict cards with "Keep local / Keep remote" choices, snapshot history with two-step restore, and a log tail.
- **Protocol**: `latest.json` pointer + immutable ZIP snapshots under `snapshots/`. Uploads use conditional PUT (`If-Match`/`If-None-Match`) and retry the merge on HTTP 412.
- **Merge**: three-way (base = snapshot of the last sync). Settings merge key by key, plugins as whole folders per plugin id. Excluded config keys and excluded plugins never leave the machine and are never overwritten.
- **Encryption**: optional passphrase, scrypt key derivation and ChaCha20-Poly1305 (both implemented in pure Python in `webdav_sync/crypto.py`).
- **Background**: a status bar item shows the last result; an optional timer runs periodic syncs; the command palette entry runs `main.py --cli sync` in the background.

Source layout: `main.py` (entry point), `webdav_sync/` (engine, merge, manifest/zip, remote protocol, WebDAV client, crypto, JSONC, exclusions, state/lock/log, JSON-RPC transport, UI). Tests live in `tests/`.
