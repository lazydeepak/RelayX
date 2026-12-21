"""Legacy module alias; the canonical implementation is ``relayx_dashboard``.

The module object itself is aliased (not re-imported), so the legacy and the
canonical name always resolve to one implementation, one set of classes and
one runtime state - never a duplicate module initialization.
"""
import sys

import relayx_dashboard as _canonical

sys.modules[__name__] = _canonical
