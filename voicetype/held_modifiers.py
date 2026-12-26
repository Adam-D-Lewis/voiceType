"""Wait for the user to let go of modifier keys before typing.

With a hotkey like Ctrl+Alt+Space, releasing Space ends the recording while Ctrl
and Alt may still be down. Text typed at that moment turns into Ctrl+Alt+letter
shortcuts, and can even trigger the hotkey again.
"""

import re
import sys
import threading
import time
from typing import TYPE_CHECKING, Optional

from loguru import logger

if TYPE_CHECKING:
    from voicetype.pipeline.trigger_events import TriggerEvent

# Type anyway after this long, e.g. if a modifier key is stuck
MAX_WAIT_S = 2.0

_POLL_INTERVAL_S = 0.01
_MODIFIER_RE = re.compile(r"<(ctrl|alt|shift|cmd|super)(_\w+)?>", re.IGNORECASE)


def hotkey_has_modifiers(hotkey: Optional[str]) -> bool:
    """Whether a hotkey string like "<ctrl>+<alt>+p" includes a modifier key."""
    return bool(hotkey and _MODIFIER_RE.search(hotkey))


def _x11_modifiers_held() -> bool:
    from Xlib import X, display

    d = display.Display()
    try:
        mask = d.screen().root.query_pointer().mask
    finally:
        d.close()
    # Mod1 is Alt and Mod4 is Super. Lock and Mod2 (Num Lock) are toggles.
    return bool(mask & (X.ShiftMask | X.ControlMask | X.Mod1Mask | X.Mod4Mask))


def _windows_modifiers_held() -> bool:
    import ctypes

    # VK_SHIFT, VK_CONTROL, VK_MENU (Alt), VK_LWIN, VK_RWIN
    return any(
        ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000
        for vk in (0x10, 0x11, 0x12, 0x5B, 0x5C)
    )


def _macos_modifiers_held() -> bool:
    import Quartz

    flags = Quartz.CGEventSourceFlagsState(
        Quartz.kCGEventSourceStateCombinedSessionState
    )
    return bool(
        flags
        & (
            Quartz.kCGEventFlagMaskShift
            | Quartz.kCGEventFlagMaskControl
            | Quartz.kCGEventFlagMaskAlternate
            | Quartz.kCGEventFlagMaskCommand
        )
    )


def modifiers_held() -> Optional[bool]:
    """Whether a modifier key is down, or None if that can't be determined.

    Wayland doesn't let clients read the keyboard state.
    """
    try:
        if sys.platform == "win32":
            return _windows_modifiers_held()
        if sys.platform == "darwin":
            return _macos_modifiers_held()

        from voicetype.platform_detection import is_x11

        if is_x11():
            return _x11_modifiers_held()
    except Exception as e:
        logger.debug(f"Could not read the modifier key state: {e}")
    return None


def wait_for_modifier_release(
    trigger_event: Optional["TriggerEvent"],
    cancel_requested: threading.Event,
    release_delay: float,
) -> None:
    """Block until it's safe to type, the wait times out, or it's cancelled.

    Args:
        trigger_event: What started the pipeline
        cancel_requested: Event that ends the wait early
        release_delay: Where the keyboard state can't be read (Wayland), seconds
            after the hotkey's release to give the user to let go of its modifiers
    """
    # Imported here because voicetype.pipeline imports this module via TypeText
    from voicetype.pipeline.trigger_events import HotkeyTriggerEvent

    deadline = time.monotonic() + MAX_WAIT_S
    held = modifiers_held()
    while held:
        if time.monotonic() >= deadline:
            logger.warning("Modifier keys still held, typing anyway")
            return
        if cancel_requested.wait(_POLL_INTERVAL_S):
            return
        held = modifiers_held()

    if (
        held is None
        and isinstance(trigger_event, HotkeyTriggerEvent)
        and trigger_event.release_time is not None
        and hotkey_has_modifiers(trigger_event.hotkey)
    ):
        elapsed = time.monotonic() - trigger_event.release_time
        if elapsed < release_delay:
            cancel_requested.wait(release_delay - elapsed)
