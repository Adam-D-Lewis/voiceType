import argparse
import os
import shlex
import shutil
import subprocess
import sys
from ctypes.util import find_library
from pathlib import Path

from voicetype.portaudio import PORTAUDIO_HELP

# Application ID in reverse-DNS format (required for XDG Portal GlobalShortcuts on GNOME)
APP_ID = "io.github.voicetype.VoiceType"

# Systemd service naming follows the format: app-<ApplicationID>.service
# This allows xdg-desktop-portal to derive the correct app_id from cgroups
SERVICE_NAME = f"app-{APP_ID}.service"
SYSTEMD_USER_DIR = Path.home() / ".config" / "systemd" / "user"
SERVICE_FILE_PATH = SYSTEMD_USER_DIR / SERVICE_NAME

APP_CONFIG_DIR = Path.home() / ".config" / "voicetype"
ENV_FILE_PATH = APP_CONFIG_DIR / ".env"

# Desktop file paths
DESKTOP_FILE_NAME = f"{APP_ID}.desktop"
DESKTOP_INSTALL_DIR = Path.home() / ".local" / "share" / "applications"
DESKTOP_INSTALL_PATH = DESKTOP_INSTALL_DIR / DESKTOP_FILE_NAME


def get_project_root() -> Path:
    """
    Determines the project root directory.
    Assumes this script (install.py) is in <project_root>/voicetype/install.py
    """
    # Path(__file__).resolve() is /path/to/project/voicetype/install.py
    # Path(__file__).resolve().parent is /path/to/project/voicetype/
    # Path(__file__).resolve().parent.parent is /path/to/project/
    return Path(__file__).resolve().parent.parent


def get_service_file_content() -> str:
    """Generates the content for the systemd service file."""
    python_executable = sys.executable
    project_root = get_project_root()

    # Use `python -m voicetype` to run the application.
    # This assumes `voicetype` is a package with a `__main__.py` file.
    # `WorkingDirectory` is set to the project root, so Python can find the `voicetype` module.
    exec_start = f"{shlex.quote(python_executable)} -m voicetype"
    working_directory = shlex.quote(str(project_root))
    # %h in systemd unit files expands to the user's home directory.
    # The '-' before the path means that systemd will not fail if the file is missing.
    environment_file_path = f"-{shlex.quote(str(ENV_FILE_PATH))}"

    return f"""[Unit]
Description=VoiceType Application
# Start after the graphical session is available
After=graphical-session.target
# If the graphical session is stopped, this service will be stopped too
PartOf=graphical-session.target

[Service]
ExecStart={exec_start}
WorkingDirectory={working_directory}
Restart=always
RestartSec=5
# Ensures Python output is not buffered, useful for journald logging
Environment="PYTHONUNBUFFERED=1"
# Force GTK to use X11 backend (via XWayland) for system tray support on Wayland
Environment="GDK_BACKEND=x11"
# Load environment variables from the specified file
EnvironmentFile={environment_file_path}

[Install]
# Enable this service for the default user target (starts on login)
WantedBy=default.target
"""


def _resolve_voicetype_binary() -> str:
    """Find the absolute path to the installed `voicetype` script.

    The .desktop file's Exec= must be absolute: xdg-desktop-portal validates
    it via g_find_program_in_path() against the portal daemon's PATH (the
    systemd user PATH), which does not include pixi/venv bin directories.
    A non-absolute Exec= causes validation to fail and GlobalShortcuts
    CreateSession to return "An app id is required" on portal >= 1.21.
    """
    found = shutil.which("voicetype")
    if found:
        return found
    candidate = Path(sys.executable).parent / "voicetype"
    if candidate.exists():
        return str(candidate)
    print(
        "Error: could not locate the 'voicetype' executable on PATH "
        f"or at {candidate}. Aborting install.",
        file=sys.stderr,
    )
    sys.exit(1)


def get_desktop_file_content() -> str:
    """Generate the .desktop file content with an absolute Exec/TryExec path."""
    voicetype_path = _resolve_voicetype_binary()
    return f"""[Desktop Entry]
Type=Application
Name=VoiceType
GenericName=Voice Typing
Comment=Type with your voice using speech-to-text
Exec={voicetype_path}
TryExec={voicetype_path}
Icon=audio-input-microphone
Terminal=false
Categories=Utility;Accessibility;
Keywords=voice;typing;speech;transcription;dictation;
StartupNotify=false
NoDisplay=true
"""


def run_systemctl_command(command: list[str], ignore_errors: bool = False):
    """Runs a systemctl command."""
    try:
        full_command = ["systemctl", "--user"] + command
        print(f"Running: {' '.join(full_command)}")
        # For commands like stop/disable during uninstall, we might not want to exit on error
        if ignore_errors:
            subprocess.run(full_command, check=False)
        else:
            subprocess.run(full_command, check=True)
        print("Command processed.")
    except subprocess.CalledProcessError as e:
        if not ignore_errors:
            print(
                f"Error running command: {' '.join(full_command)}\n{e}", file=sys.stderr
            )
            sys.exit(1)
        else:
            print(
                f"Command {' '.join(full_command)} failed but errors are ignored. Error: {e}",
                file=sys.stderr,
            )
    except FileNotFoundError:
        print(
            "Error: systemctl command not found. Is systemd running and in your PATH?",
            file=sys.stderr,
        )
        sys.exit(1)


def install_service():
    """Installs and starts the systemd user service."""
    print(f"Installing VoiceType systemd user service ('{SERVICE_NAME}')...")

    if sys.platform != "linux":
        print(
            "This installation is for Linux systems with systemd only.", file=sys.stderr
        )
        sys.exit(1)

    if find_library("portaudio") is None:
        print(
            f"PortAudio isn't installed. {PORTAUDIO_HELP}\n\n"
            "Then run 'voicetype install' again.",
            file=sys.stderr,
        )
        sys.exit(1)

    # --- Provider and API Key Configuration ---
    provider = ""
    while provider not in ["litellm", "local"]:
        provider = input("Choose a voice provider [litellm, local]: ").strip().lower()
        if provider not in ["litellm", "local"]:
            print("Invalid provider. Please choose 'litellm' or 'local'.")

    env_vars = {"VOICE__PROVIDER": provider}

    if provider == "litellm":
        api_key = input("Please enter your OPENAI_API_KEY: ").strip()
        if not api_key:
            print(
                "OPENAI_API_KEY cannot be empty for the 'litellm' provider. Installation aborted.",
                file=sys.stderr,
            )
            sys.exit(1)
        env_vars["OPENAI_API_KEY"] = api_key

    # Create app config directory and .env file
    APP_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        with open(ENV_FILE_PATH, "w") as f:
            for key, value in env_vars.items():
                f.write(f"{key}={shlex.quote(value)}\n")
        # Set restrictive permissions for the .env file
        os.chmod(ENV_FILE_PATH, 0o600)
        print(f"Configuration stored in {ENV_FILE_PATH}")
    except IOError as e:
        print(
            f"Error writing environment file to {ENV_FILE_PATH}: {e}", file=sys.stderr
        )
        sys.exit(1)

    # Install .desktop file (required for XDG Portal GlobalShortcuts on GNOME/Wayland)
    # The portal uses the .desktop file to validate the application identity
    DESKTOP_INSTALL_DIR.mkdir(parents=True, exist_ok=True)
    try:
        with open(DESKTOP_INSTALL_PATH, "w") as f:
            f.write(get_desktop_file_content())
        print(f"Desktop file installed at {DESKTOP_INSTALL_PATH}")
    except IOError as e:
        print(
            f"Warning: Could not install desktop file: {e}. "
            "Global shortcuts may not work on Wayland/GNOME.",
            file=sys.stderr,
        )

    # Create systemd service file
    service_content = get_service_file_content()
    SYSTEMD_USER_DIR.mkdir(parents=True, exist_ok=True)

    try:
        with open(SERVICE_FILE_PATH, "w") as f:
            f.write(service_content)
        print(f"Service file created at {SERVICE_FILE_PATH}")
    except IOError as e:
        print(f"Error writing service file: {e}", file=sys.stderr)
        # Attempt to clean up the .env file if service file creation fails
        if ENV_FILE_PATH.exists():
            try:
                ENV_FILE_PATH.unlink()
            except OSError:
                pass  # Ignore error during cleanup
        sys.exit(1)

    run_systemctl_command(["daemon-reload"])
    run_systemctl_command(["enable", SERVICE_NAME])
    run_systemctl_command(["start", SERVICE_NAME])

    print(f"\nVoiceType service '{SERVICE_NAME}' installed and started.")
    if "OPENAI_API_KEY" in env_vars:
        print(f"The OPENAI_API_KEY has been stored in {ENV_FILE_PATH}.")
        print("If you need to change the API key, you can edit this file and then run:")
    else:
        print(f"The provider has been set to 'local' in {ENV_FILE_PATH}.")
        print(
            "If you need to change the provider, you can edit this file and then run:"
        )
    print(f"  systemctl --user restart {SERVICE_NAME}")
    print("\nYou can check the service status with:")
    print(f"  systemctl --user status {SERVICE_NAME}")
    print("And view logs with:")
    print(f"  journalctl --user -u {SERVICE_NAME} -f")


def uninstall_service():
    """Stops, disables, and removes the systemd user service."""
    print(f"Uninstalling VoiceType systemd user service ('{SERVICE_NAME}')...")

    if sys.platform != "linux":
        print(
            "This uninstallation is for Linux systems with systemd only.",
            file=sys.stderr,
        )
        # Allow to proceed if systemctl is not found, as the file might still exist.
        # run_systemctl_command will handle FileNotFoundError for systemctl itself.

    # Try to stop and disable, ignoring errors if service is not found/loaded
    run_systemctl_command(["stop", SERVICE_NAME], ignore_errors=True)
    run_systemctl_command(["disable", SERVICE_NAME], ignore_errors=True)

    # Also clean up old service name (voicetype.service) for backward compatibility
    old_service_name = "voicetype.service"
    old_service_path = SYSTEMD_USER_DIR / old_service_name
    if old_service_path.exists():
        print(f"Found old service file, cleaning up: {old_service_name}")
        run_systemctl_command(["stop", old_service_name], ignore_errors=True)
        run_systemctl_command(["disable", old_service_name], ignore_errors=True)
        try:
            old_service_path.unlink()
            print(f"Old service file removed: {old_service_path}")
        except OSError as e:
            print(f"Error removing old service file: {e}", file=sys.stderr)

    if SERVICE_FILE_PATH.exists():
        try:
            SERVICE_FILE_PATH.unlink()
            print(f"Service file removed: {SERVICE_FILE_PATH}")
        except OSError as e:
            print(
                f"Error removing service file {SERVICE_FILE_PATH}: {e}", file=sys.stderr
            )
            # Continue to daemon-reload even if file removal fails
    else:
        print(f"Service file {SERVICE_FILE_PATH} not found.")

    run_systemctl_command(["daemon-reload"])  # Reload even if files were not present

    # Remove the .desktop file
    if DESKTOP_INSTALL_PATH.exists():
        try:
            DESKTOP_INSTALL_PATH.unlink()
            print(f"Desktop file removed: {DESKTOP_INSTALL_PATH}")
        except OSError as e:
            print(
                f"Error removing desktop file {DESKTOP_INSTALL_PATH}: {e}",
                file=sys.stderr,
            )
    else:
        print(f"Desktop file {DESKTOP_INSTALL_PATH} not found.")

    # Remove the .env file
    if ENV_FILE_PATH.exists():
        try:
            ENV_FILE_PATH.unlink()
            print(f"Environment file removed: {ENV_FILE_PATH}")
        except OSError as e:
            print(
                f"Error removing environment file {ENV_FILE_PATH}: {e}", file=sys.stderr
            )
    else:
        print(f"Environment file {ENV_FILE_PATH} not found.")

    # Attempt to remove the app config directory if it's empty
    if APP_CONFIG_DIR.exists():
        try:
            # Check if directory is empty
            if not any(APP_CONFIG_DIR.iterdir()):
                APP_CONFIG_DIR.rmdir()
                print(f"Removed empty configuration directory: {APP_CONFIG_DIR}")
            else:
                print(
                    f"Configuration directory {APP_CONFIG_DIR} is not empty, not removing."
                )
        except OSError as e:
            print(
                f"Error removing configuration directory {APP_CONFIG_DIR}: {e}",
                file=sys.stderr,
            )
            print(f"You may need to remove it manually: rmdir {APP_CONFIG_DIR}")

    print(f"VoiceType service '{SERVICE_NAME}' uninstalled.")


def service_status():
    """Checks the status of the systemd user service."""
    if sys.platform != "linux":
        print(
            "This status check is for Linux systems with systemd only.", file=sys.stderr
        )
        sys.exit(1)
    run_systemctl_command(["status", SERVICE_NAME], ignore_errors=True)


def _remote_pipeline_stages(settings) -> list[str]:
    """Stages for a remote pipeline: the first local pipeline's, typing remotely."""
    from voicetype.settings import get_pipeline_hotkeys

    stage_configs = settings.stage_configs or {}
    for pipeline in settings.pipelines or []:
        if not pipeline.get("enabled", True):
            continue
        if all(
            hotkey.startswith("remote:") for hotkey in get_pipeline_hotkeys(pipeline)
        ):
            continue
        stages = []
        for stage in pipeline.get("stages", []):
            config = stage_configs.get(stage, {})
            stage_class = config.get("stage_class", config.get("class", stage))
            stages.append("TypeText_remote" if stage_class == "TypeText" else stage)
        if "TypeText_remote" in stages:
            return stages
    return ["RecordAudio", "Transcribe", "CorrectTypos", "TypeText_remote"]


def remote_setup(force: bool = False):
    """Create the TLS certificate and token for a remote trigger device."""
    import socket

    from voicetype.hotkey_listener.remote_credentials import (
        RemoteCredentialsError,
        generate_credentials,
        load_token,
    )
    from voicetype.settings import load_settings

    settings = load_settings()
    remote = settings.remote
    try:
        written = generate_credentials(
            remote.cert_file, remote.key_file, remote.token_file, force=force
        )
        token = load_token(remote.token_file)
    except RemoteCredentialsError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    for path in written:
        print(f"Created {path}")
    if not written:
        print("Using the existing certificate and token (--force replaces them).")

    stages = ", ".join(f'"{stage}"' for stage in _remote_pipeline_stages(settings))
    print(
        f"""
1. Add to voiceType's settings.toml (skip anything already there):

   [remote]
   enabled = true

   [stage_configs.TypeText_remote]
   stage_class = "TypeText"
   keyboard_backend = "remote"

   [[pipelines]]
   name = "remote"
   hotkey = "remote:main"
   stages = [{stages}]

2. Copy {remote.cert_file}
   to the Pico's CIRCUITPY drive as voicetype_cert.pem

3. Put these in the Pico's settings.toml:

   VOICETYPE_HOST = "{socket.gethostname()}"
   VOICETYPE_PORT = {remote.port}
   VOICETYPE_TOKEN = "{token}"

4. Restart voiceType: systemctl --user restart {SERVICE_NAME}

See contrib/pico2w/README.md for the rest of the Pico setup."""
    )


def main():
    parser = argparse.ArgumentParser(
        description="Manage the VoiceType service and remote trigger devices."
    )
    subparsers = parser.add_subparsers(
        dest="command", help="Available commands", required=True
    )

    # Linux systemd commands
    install_parser = subparsers.add_parser(
        "install", help="Install and start the systemd service (Linux only)."
    )
    install_parser.set_defaults(func=install_service)

    uninstall_parser = subparsers.add_parser(
        "uninstall",
        help="Stop, disable and uninstall the systemd service (Linux only).",
    )
    uninstall_parser.set_defaults(func=uninstall_service)

    status_parser = subparsers.add_parser(
        "status", help="Check the status of the systemd service (Linux only)."
    )
    status_parser.set_defaults(func=service_status)

    remote_parser = subparsers.add_parser(
        "remote-setup",
        help="Create the TLS certificate and token for a remote trigger device "
        "(e.g. a Pico 2 W button).",
    )
    remote_parser.add_argument(
        "--force",
        action="store_true",
        help="Replace the existing certificate and token.",
    )
    remote_parser.set_defaults(func=remote_setup)

    args = parser.parse_args()
    options = {k: v for k, v in vars(args).items() if k not in ("command", "func")}
    args.func(**options)


if __name__ == "__main__":
    main()
