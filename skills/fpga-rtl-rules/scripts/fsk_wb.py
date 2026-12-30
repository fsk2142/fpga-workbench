"""Backward-compatible CLI shim delegating to fpga_wb.py."""

from pathlib import Path
import sys


_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from fpga_wb import main  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(main())
