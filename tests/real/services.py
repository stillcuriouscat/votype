"""The local services these real-service scripts use by default: the ones `votype setup` suggests.

Votype itself holds no service address (they live in settings.db); a script that talks to the real
services needs defaults, so it takes Setup's suggestions and the model the user chose there.
"""

from pathlib import Path

from votype import settings
from votype.asr import PHONEME_MODEL, PRIMARY_MODEL, SECONDARY_MODEL
from votype.setup import SUGGESTED_API_KEY_FILE, SUGGESTED_URLS

PRIMARY_ASR_URL = SUGGESTED_URLS[settings.PRIMARY_ASR]
SECONDARY_ASR_URL = SUGGESTED_URLS[settings.SECONDARY_ASR]
POLISHING_ENDPOINT = SUGGESTED_URLS[settings.POLISHING_ENDPOINT]
PHONEME_SERVICE_URL = SUGGESTED_URLS[settings.PHONEME_SERVICE]
POLISHING_MODEL = "gpt-5.6-terra"  # the Polishing model chosen in Setup (user, 2026-10-05)
API_KEY_FILE = Path(SUGGESTED_API_KEY_FILE)
__all__ = ["API_KEY_FILE", "PHONEME_MODEL", "PHONEME_SERVICE_URL", "POLISHING_ENDPOINT", "POLISHING_MODEL",
           "PRIMARY_ASR_URL", "PRIMARY_MODEL", "SECONDARY_ASR_URL", "SECONDARY_MODEL"]
