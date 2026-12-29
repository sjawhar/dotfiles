"""Setup every pytest process of the shim tests shares."""
from __future__ import annotations

import atexit
import os
import shutil
import tempfile

_RECORDS = tempfile.mkdtemp(prefix="gh-call-records.")
atexit.register(shutil.rmtree, _RECORDS, True)
os.environ["KNIVES_GH_CALL_LOG_DIR"] = _RECORDS
