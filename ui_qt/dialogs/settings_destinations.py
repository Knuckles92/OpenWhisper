"""Stable destination keys for the unified Settings window.

Callers deep-link into one destination by key, so these never depend on rail
order. ``LEGACY_ALIASES`` keeps the destination names the separate Model
Manager and Downloads windows used working for code that still passes them.
"""
from typing import Final

OVERVIEW: Final[str] = "overview"
BASIC_DICTATION: Final[str] = "basic_dictation"
BASIC_MEETINGS: Final[str] = "basic_meetings"
BASIC_APP: Final[str] = "basic_app"

# Dictation
VOICE_MODEL: Final[str] = "voice_model"
REMOTE_ENGINE: Final[str] = "remote_engine"
RECORDING: Final[str] = "recording"
CLEANUP: Final[str] = "cleanup"
WALKTHROUGHS: Final[str] = "walkthroughs"

# Personalize
DICTIONARY: Final[str] = "dictionary"
SNIPPETS: Final[str] = "snippets"
STYLES: Final[str] = "styles"
CLEANUP_RULES: Final[str] = "cleanup_rules"
CLEANUP_PROFILES: Final[str] = "cleanup_profiles"
COMMANDS: Final[str] = "commands"

# Automate (docs/design/automation/design.md); API & MCP is MCP below.
ACTIONS: Final[str] = "actions"
HOOKS: Final[str] = "hooks"
PLUGINS: Final[str] = "plugins"

# Meeting Mode
MEETING_VOICE: Final[str] = "meeting_voice"
MEETING_CALLS: Final[str] = "meeting_calls"
MEETING_INTELLIGENCE: Final[str] = "meeting_intelligence"
MEETING_FAST: Final[str] = "meeting_fast"
MEETING_AFTER: Final[str] = "meeting_after"
MEETING_DASHBOARD: Final[str] = "meeting_dashboard"

# Models & storage
DOWNLOADS: Final[str] = "downloads"
RUNTIME: Final[str] = "runtime"
STORAGE: Final[str] = "storage"
HOST_MODE: Final[str] = "host_mode"
BACKUP: Final[str] = "backup"

# App
GENERAL: Final[str] = "general"
APPEARANCE: Final[str] = "appearance"
HOTKEYS: Final[str] = "hotkeys"
API_KEYS: Final[str] = "api_keys"
MCP: Final[str] = "mcp"
ADVANCED: Final[str] = "advanced"

#: Names the retired Model Manager and Downloads windows accepted.
LEGACY_ALIASES: Final[dict] = {
    "ondemand": VOICE_MODEL,
    "text": CLEANUP,
    "meeting": MEETING_VOICE,
    "library": DOWNLOADS,
    "voice": DOWNLOADS,
    "engine_downloads": DOWNLOADS,
    "runtime": DOWNLOADS,
    "host_storage": HOST_MODE,
    "client_storage": HOST_MODE,
    "save_directory": STORAGE,
    "save_folders": STORAGE,
    "storage_folders": STORAGE,
}


def resolve_destination(name: str) -> str:
    """Map a destination key or legacy alias to a destination key."""
    return LEGACY_ALIASES.get(name, name)
