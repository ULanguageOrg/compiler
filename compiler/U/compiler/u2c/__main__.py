"""Enables `python -m u2c ...` and the `u2c` console entry point."""

import sys

from .cli import main

if __name__ == '__main__':
    sys.exit(main())
