"""WebDAV Sync: synchronize Winc user settings and installed plugins through WebDAV."""

PLUGIN_ID = "seal.webdav-sync"
VERSION = "0.2.5"
FORMAT = 1


class SyncError(Exception):
    """An error whose message is shown to the user."""
