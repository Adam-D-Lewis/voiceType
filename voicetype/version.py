"""The version shown in the tray menu, in the log and by --version."""

import re
import subprocess
from functools import lru_cache
from pathlib import Path

from voicetype import __version__

REPO = Path(__file__).resolve().parent.parent


@lru_cache(maxsize=None)
def get_version_text() -> str:
    """Return "VoiceType 0.5.0", for a git checkout with the commit that is running.

    __version__ is written at install time, so in an editable checkout it doesn't
    change with a git pull. There, git is asked instead. That happens only once, at
    startup: a later pull doesn't change the code that is already running.
    """
    installed = f"VoiceType {__version__}"
    # Only look right beside the package: git itself would also find a repository
    # further up, which says nothing about an installed or packaged VoiceType.
    if not (REPO / ".git").exists():
        return installed

    command = "git describe --tags --long --always --dirty --match v[0-9]*"
    try:
        described = subprocess.run(
            command.split(),
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return f"{installed} (may be outdated)"

    # "v0.5.0-14-g96c4130", or only "96c4130" without a tag; "-dirty" if modified
    tag, count, commit, modified = re.fullmatch(
        r"(?:v(.+)-(\d+)-g)?([0-9a-f]+)(-dirty)?", described
    ).groups()
    text = f"VoiceType {tag}" if tag else "VoiceType"
    if tag and count != "0":
        text += f" + {count} commit{'' if count == '1' else 's'}"
    return f"{text} ({commit}{', modified' if modified else ''})"
