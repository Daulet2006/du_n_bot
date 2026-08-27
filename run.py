#!/usr/bin/env python3
"""Локальный запуск: `python run.py`. Код живёт в app/ (в Docker CMD=app/auto_bot.py)."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent / "app"))

from auto_bot import main  # noqa: E402

if __name__ == "__main__":
    main()
