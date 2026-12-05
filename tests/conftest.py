"""Keep every test away from the real home directory.

The bridge and the command line tool default to paths under the home directory:
the settings file, the sign-in credential and the status file. The tests start
them as child processes, so the whole session runs with HOME pointing at an
empty temporary directory, and without any bridge settings a shell may export.
"""

import atexit
import os
import shutil
import tempfile

_SANDBOX = tempfile.mkdtemp(prefix="anova-oven-bridge-tests-")
atexit.register(shutil.rmtree, _SANDBOX, ignore_errors=True)
os.environ["HOME"] = _SANDBOX
for _name in list(os.environ):
    if _name.startswith(("ANOVA_", "HASS_")):
        del os.environ[_name]
