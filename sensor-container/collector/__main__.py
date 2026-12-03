"""``python -m collector``: the ``collect-sensors`` command."""

import sys

from .collector import main

if __name__ == "__main__":
    sys.exit(main())
