"""Pytest configuration and fixtures."""

import os

import pytest

# Give the tests a D-Bus session bus that doesn't exist. Some of them look for the
# desktop portal, and on a private bus (dbus-run-session) that starts a second portal,
# which unmounts the desktop's own /run/user/<uid>/doc. Flatpak apps then can't start
# until xdg-document-portal is restarted. Set here rather than in a fixture so that it
# also covers anything the test modules do on import.
os.environ["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/dev/null"


@pytest.fixture(scope="function", autouse=True)
def cleanup_sounddevice():
    """Cleanup sounddevice/PortAudio after each test to prevent thread corruption.

    This fixture ensures that PortAudio threads are properly terminated after tests
    that use sounddevice, preventing segfaults in subsequent tests that use threading.
    This is particularly important with Python 3.13 which has stricter thread safety.
    """
    yield
    # Cleanup after test
    try:
        import sounddevice as sd

        # Terminate PortAudio to cleanup all threads
        sd._terminate()
        sd._initialize()
    except Exception:
        # Silently ignore if sounddevice wasn't imported or already terminated
        pass
