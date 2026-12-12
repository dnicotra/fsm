"""``python -m fsm.modules PATH...``: the spec linter, same as ``fsm-lint``."""

import sys

from .validate import main

sys.exit(main())
