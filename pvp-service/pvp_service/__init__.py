# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The pairing service contributors.
# Released under the MIT licence; see the LICENSE file next to this package.
"""Pairing service and UDP relay for head-to-head play.

The package has two halves that run in one process:

* a small HTTP/JSON *pairing API* through which two launchers find each
  other and each receive an API token and a relay credential, and
* a *UDP relay* that forwards the game's datagrams between the two verified
  tunnels, so neither player needs an open port and the service never tells
  either the other's address.

The service knows nothing about the game protocol it carries.
"""

from .config import Config, ConfigError
from .service import PairingService

__all__ = ["Config", "ConfigError", "PairingService"]
__version__ = "0.3.0"
