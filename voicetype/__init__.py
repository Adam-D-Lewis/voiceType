try:
    from ._version import __version__
except ModuleNotFoundError:  # written at install time, so a bare checkout has none
    __version__ = "unknown version"
