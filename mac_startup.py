"""Per-user, opt-in start at sign-in on macOS: a LaunchAgent for the installed app.

Same functions as startup.py. The agent runs the app bundle's executable, which
is sys.executable in a frozen build.
"""
import plistlib
import sys
from pathlib import Path

LABEL = "com.copythat.app"


def agent_path():
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def enabled():
    try:
        with open(agent_path(), "rb") as handle:
            agent = plistlib.load(handle)
        return agent.get("ProgramArguments") == [sys.executable]
    except (FileNotFoundError, plistlib.InvalidFileException):
        return False


def set_enabled(value):
    if not getattr(sys, "frozen", False):
        raise ValueError("Start at login requires the installed app")
    path = agent_path()
    if value:
        path.parent.mkdir(parents=True, exist_ok=True)
        agent = {"Label": LABEL, "ProgramArguments": [sys.executable], "RunAtLoad": True,
                 "ProcessType": "Interactive"}
        with open(path, "wb") as handle:
            plistlib.dump(agent, handle)
    else:
        path.unlink(missing_ok=True)
