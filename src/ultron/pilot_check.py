"""Say why Pilot Mode might be stuck or blind on Linux:  python -m ultron.pilot_check

Read-only: it takes one screenshot, reads it locally and deletes nothing.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys

_TOOLS = {
    "xdotool": "sudo apt install xdotool",
    "scrot": "sudo apt install scrot",
    "tesseract": "sudo apt install tesseract-ocr",
}


def check(env=None, which=shutil.which) -> list[tuple[bool, str]]:
    env = os.environ if env is None else env
    session = env.get("XDG_SESSION_TYPE", "").lower()
    wayland = session == "wayland" or bool(env.get("WAYLAND_DISPLAY"))
    found = [
        (
            not wayland,
            "Wayland session: mouse and screen control will not work. Log in with Xorg."
            if wayland
            else f"Session type: {session or 'not set'}",
        ),
        (bool(env.get("DISPLAY")), "DISPLAY is " + env.get("DISPLAY", "not set")),
    ]
    for tool, fix in _TOOLS.items():
        ok = bool(which(tool))
        found.append((ok, f"{tool} found" if ok else f"{tool} missing: {fix}"))
    ok = importlib.util.find_spec("Xlib") is not None
    found.append(
        (ok, "python-xlib (animated arrow, Esc) " + ("ok" if ok else "missing"))
    )
    return found


def _screen_read() -> tuple[bool, str]:
    from ultron.server import desktop_control_linux as linux

    try:
        page = linux.observe_window("", include_ocr=True)["page"]
    except Exception as exc:  # noqa: BLE001 - this is the report
        return False, f"Could not read the front window: {exc}"
    seen = len(page.get("elements", [])) + len(page.get("ocr_text", []))
    return seen > 0, f"Read {seen} items from the window “{page.get('window', '')}”"


def main() -> int:
    if not sys.platform.startswith("linux"):
        print("This check is for Linux.")
        return 1
    results = check()
    if all(ok for ok, _ in results[:5]):
        results.append(_screen_read())
    for ok, text in results:
        print(("OK    " if ok else "FIX   ") + text)
    return 0 if all(ok for ok, _ in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
