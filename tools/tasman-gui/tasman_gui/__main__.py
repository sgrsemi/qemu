# SPDX-License-Identifier: GPL-2.0-or-later
"""Allow ``python3 -m tasman_gui``."""

from __future__ import annotations

import sys


def main() -> int:
    try:
        from .app import main as app_main
    except ImportError as exc:
        print(f"tasman-gui: {exc}", file=sys.stderr)
        return 2
    return app_main()


if __name__ == "__main__":
    raise SystemExit(main())
