import os
import tempfile
from pathlib import Path

os.environ["CASA_BOURSE_SKIP_SCHEDULER"] = "1"
os.environ["CASA_BOURSE_DB_PATH"] = str(Path(tempfile.mkdtemp()) / "cote.db")
