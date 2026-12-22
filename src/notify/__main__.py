"""``python -m notify`` runs the ``notify`` command."""

import sys

from .cli import main

sys.exit(main())
