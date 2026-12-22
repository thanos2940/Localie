"""Backward-compatible re-export of ``localie.core.subprocess_supervisor``."""
from __future__ import annotations

import sys

from ..core import subprocess_supervisor as _impl

sys.modules[__name__] = _impl
