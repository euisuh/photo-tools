"""Local test package for module-based unittest runs."""
import os
import tempfile

# Volume discovery must never see the real /Volumes during tests: point it at an empty dir.
os.environ["PHOTO_TOOLS_VOLUMES_DIR"] = tempfile.mkdtemp(prefix="no-volumes-")
