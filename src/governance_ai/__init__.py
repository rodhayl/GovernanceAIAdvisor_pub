"""Shared GovernanceAIAdvisor runtime."""

import os

# Release bundles replace this module with a literal version.  PyInstaller uses
# a generated runtime hook so the frozen binary reports the immutable tag while
# the checkout keeps its development version.
__version__ = os.environ.get("GOVAI_RELEASE_VERSION", "1.1.0.dev0")
