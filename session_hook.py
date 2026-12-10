"""Entry point for Claude Code's SessionStart hook.

Claude Code runs hooks from whatever folder the session was opened in, so this script puts
its own folder (the one with invoice_check/ in it) on sys.path before importing the package.
It always exits 0: a problem with the invoice check must never block a Claude session.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from invoice_check.__main__ import main  # noqa: E402

if __name__ == "__main__":
    try:
        main(["session-hook"] + sys.argv[1:])
    except Exception:
        pass
    sys.exit(0)
