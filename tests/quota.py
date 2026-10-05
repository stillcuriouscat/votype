"""How the real-service checks recognise a Polishing endpoint quota error in what votype reported.

votype reports an HTTP error as "HTTP <code> from <url>: <body>" (votype/http_client.py), and the
endpoint names its usage limit usage_limit_reached. A bare "429" is not enough: it also appears in
port numbers and file names (2026-10-05: the unused port 42923 stopped the pre-release check).
"""

import re

QUOTA_ERROR = re.compile(r"\bHTTP 429 from |usage_limit_reached")


def is_quota_error(text: str) -> bool:
    return QUOTA_ERROR.search(text) is not None
