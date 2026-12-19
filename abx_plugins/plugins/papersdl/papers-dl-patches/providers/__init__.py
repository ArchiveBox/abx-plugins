import sys
import os

import aiohttp

# aiohttp includes DNS in connect, but not in sock_connect. Keep the full
# transfer allowance once the provider has accepted the connection.
TIMEOUT = aiohttp.ClientTimeout(total=30, connect=5)

sys.path.insert(
    0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "fetch"))
)
