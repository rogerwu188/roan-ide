#!/usr/bin/python3 -I
"""Prepare a new Ubuntu 24.04 machine from a source checkout. The installer itself ships with the worker."""
import runpy
from pathlib import Path

if __name__ == "__main__":
    runpy.run_path(str(Path(__file__).resolve().parents[1] / "worker/desktop_install.py"), run_name="__main__")
