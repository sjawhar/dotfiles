"""Setup every pytest process of the shim tests shares."""
from __future__ import annotations

import atexit
import os
import shutil
import tempfile

# shims/gh appends one JSON line for each agent gh call (gh_shim_record) to KNIVES_GH_CALL_LOG_DIR, else to the durable
# disk, where the records of real calls are counted. This process names a directory of its own, which every test that
# hands this process's environment to the shim passes on; bounded_launch's launch names one per test.
_RECORDS = tempfile.mkdtemp(prefix="gh-call-records.")
atexit.register(shutil.rmtree, _RECORDS, True)
os.environ["KNIVES_GH_CALL_LOG_DIR"] = _RECORDS
