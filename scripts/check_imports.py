"""Check that all imports work as expected in the built package."""

from pprint import pprint

import types_for_jinja

pprint(vars(types_for_jinja))  # ruff:ignore[p-print]
