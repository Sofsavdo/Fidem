"""Railway shows stderr as "error": only warnings and errors may go there."""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DB_NAME", "test_db")
os.environ.setdefault("JWT_SECRET", "test-secret-for-local-testing")

import logging_setup  # noqa: E402


def test_info_goes_to_stdout_and_warnings_to_stderr(capfd):
    saved = (logging.getLogger().handlers[:], logging.getLogger().level)
    try:
        logging_setup.configure()
        logging.getLogger("fidem.ai").info("AI self-check: OK")
        logging.getLogger("uvicorn.error").info("Application startup complete.")
        logging.getLogger("fidem").warning("Telegram sendMessage failed: 403")
        logging.getLogger("fidem").error("boom")
        out, err = capfd.readouterr()
        assert "AI self-check: OK" in out and "Application startup complete." in out
        assert "AI self-check" not in err and "startup complete" not in err      # nothing harmless in red
        assert "Telegram sendMessage failed" in err and "boom" in err
        assert "Telegram sendMessage failed" not in out
    finally:
        logging.getLogger().handlers[:] = saved[0]
        logging.getLogger().setLevel(saved[1])
