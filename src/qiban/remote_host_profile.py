"""Configuration defaults for Linux installations of the shared workbench."""
from .desktop_profile import desktop_profile


def linux_profile():
    return desktop_profile(linux_defaults=True)
