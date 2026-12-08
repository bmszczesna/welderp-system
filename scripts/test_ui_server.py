"""Start WeldERP for Playwright with a disposable database and upload directory."""

import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn


def main(port: int):
    with TemporaryDirectory(prefix="welderp-ui-") as directory:
        root = Path(directory)
        os.environ["DATABASE_URL"] = f"sqlite:///{(root / 'welderp.db').as_posix()}"
        os.environ["UPLOAD_DIR"] = str(root / "uploads")
        os.environ["GEMINI_API_KEY"] = ""

        from backend.database import engine

        try:
            uvicorn.run("backend.main:app", host="127.0.0.1", port=port)
        finally:
            engine.dispose()


if __name__ == "__main__":
    main(int(sys.argv[1]))
