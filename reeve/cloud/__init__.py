"""reeve-cloud platform: device linking and push-only sync.

The cloud is a mirror of the local store, never an authority: the
engine collects rows incrementally and POSTs them to the platform; the
platform upserts by stable keys and pulls nothing. The device token
from the pairing flow is a secret and lives in a 0600 cloud.json next
to the database — the same pattern as the MCP OAuth token cache.

Public surface:
- CloudCredentials / credentials_path / load / save / clear (credentials)
- CloudClient (client): five HTTP calls, injectable transport for tests
- pair_device (pairing): the device-flow-style login
- SyncEngine (sync): collect + push with per-table rowid cursors
"""

from reeve.cloud.client import CloudClient, CloudError
from reeve.cloud.credentials import (
    CloudCredentials,
    SyncCursors,
    clear_credentials,
    credentials_path,
    load_credentials,
    save_credentials,
)
from reeve.cloud.pairing import pair_device
from reeve.cloud.sync import SyncEngine

__all__ = [
    "CloudClient",
    "CloudError",
    "CloudCredentials",
    "SyncCursors",
    "SyncEngine",
    "clear_credentials",
    "credentials_path",
    "load_credentials",
    "pair_device",
    "save_credentials",
]
