"""Named output formats selected explicitly or by the focused app."""

from dataclasses import asdict, dataclass
from typing import Any, Mapping

from config import config
from services.focus_context import catalog
from services.input.hotkey_manager import format_hotkey, parse_hotkey
from services.settings import (
    SettingsKey,
    compose_transcript_cleanup_prompt,
)


@dataclass(frozen=True)
class CleanupProfile:
    id: str
    name: str
    instructions: str
    hotkey: str = ""
    use_learned_rules: bool = True
    targets: tuple[str, ...] = ()
    #: Its tile's colour and icon, by name; "" follows its place in the list and its name.
    color: str = ""
    icon: str = ""

    def to_dict(self) -> dict:
        result = asdict(self)
        for key in ("targets", "color", "icon"):
            if not result[key]:
                result.pop(key)
        if self.targets:
            result["targets"] = list(self.targets)
        return result


def profile_targets(values) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple)):
        return ()
    names: dict[str, str] = {}
    for value in values:
        if isinstance(value, str) and value.strip():
            names.setdefault(value.strip().casefold(), value.strip())
    return tuple(names.values())


def automatic_profile(profiles, identity) -> CleanupProfile | None:
    """Site matches beat browser matches. Never infer a destination in our own UI."""
    if not identity or identity.is_self:
        return None
    site = catalog.site_key(identity)
    apps = catalog.app_keys(identity)
    fallback = None
    for profile in profiles:
        for target in profile.targets:
            key = target.casefold()
            if site and key == site:
                return profile
            if fallback is None and key in apps:
                fallback = profile
    return fallback


#: Standard cleanup, as the profile Quick Record and Settings show it. It is
#: never saved: its prompt comes from the AI cleanup settings, and Start uses it
#: when cleanup is on and no saved profile is chosen. The words here are its tile's.
STANDARD_CLEANUP = CleanupProfile(
    "standard-cleanup",
    "Standard cleanup",
    "Fixes punctuation and removes filler words.",
    color="green",
    icon="wand",
)

STARTER_PROFILES = (
    CleanupProfile(
        "support-ticket",
        "Support ticket",
        "Format the dictation as a clear support ticket with a short Title, "
        "Summary, Steps to reproduce, Expected behavior, Actual behavior, and "
        "Environment. Use numbered steps when provided. Omit sections whose "
        "information was not spoken. Keep error messages and technical details exact.",
    ),
    CleanupProfile(
        "email",
        "Email",
        "Turn the dictation into a concise, professional email with a Subject "
        "line and a readable body. Preserve the speaker's intent and requests. "
        "Use short paragraphs. Include a recipient, greeting, or signature only "
        "when supplied; do not invent names or commitments.",
    ),
)


#: More formats to start a profile from. Offered, never added by themselves.
PROFILE_IDEAS = (
    *STARTER_PROFILES,
    CleanupProfile(
        "chat-message",
        "Chat message",
        "Write the dictation as a short, friendly chat message. Keep it casual and "
        "direct, in one or two short paragraphs. No subject line, greeting or sign-off "
        "unless one was spoken.",
    ),
    CleanupProfile(
        "to-do-list",
        "To-do list",
        "Turn the dictation into a checklist with one task per line, each starting "
        "with a verb. Keep names, dates and deadlines with their task. Leave out "
        "anything that is not a task.",
    ),
    CleanupProfile(
        "meeting-notes",
        "Meeting notes",
        "Write the dictation as meeting notes with short bullets under Discussed, "
        "Decided and Next steps. Put the owner and date beside each next step when "
        "they were spoken. Omit empty sections.",
    ),
    CleanupProfile(
        "status-update",
        "Status update",
        "Write the dictation as a brief status update with Done, Doing and Blocked. "
        "Use one short bullet per item and omit empty sections.",
    ),
    CleanupProfile(
        "commit-message",
        "Commit message",
        "Write the dictation as a git commit message: an imperative summary line of at "
        "most 72 characters, a blank line, then a short body saying what changed and "
        "why. Keep file, function and flag names exact.",
    ),
    CleanupProfile(
        "journal-entry",
        "Journal entry",
        "Write the dictation as a first-person journal entry in my own voice. Fix the "
        "grammar, split it into natural paragraphs, and keep my wording and feelings. "
        "Do not summarize.",
    ),
)


def load_cleanup_profiles(settings: Mapping[str, Any]) -> list[CleanupProfile]:
    """Read valid profiles; starters appear only before a library is saved."""
    raw = SettingsKey.TRANSCRIPT_CLEANUP_PROFILES.read(settings)
    if raw is None:
        return list(STARTER_PROFILES)
    if not isinstance(raw, list):
        return []
    profiles = []
    seen = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        values: list[Any] = [item.get(key) for key in ("id", "name", "instructions")]
        if any(not isinstance(value, str) or not value.strip() for value in values):
            continue
        profile_id, name, instructions = (value.strip() for value in values)
        if profile_id in seen:
            continue
        seen.add(profile_id)
        hotkey = item.get("hotkey", "")
        profiles.append(
            CleanupProfile(
                profile_id,
                name,
                instructions,
                normalize_hotkey(hotkey) if isinstance(hotkey, str) else "",
                item.get("use_learned_rules", True) is not False,
                profile_targets(item.get("targets")),
                _look(item.get("color")),
                _look(item.get("icon")),
            )
        )
    return profiles


def _look(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def find_cleanup_profile(
    settings: Mapping[str, Any], profile_id: str,
) -> CleanupProfile | None:
    return next(
        (p for p in load_cleanup_profiles(settings) if p.id == profile_id), None
    )


def is_standard_cleanup(profile: CleanupProfile | None) -> bool:
    return profile is not None and profile.id == STANDARD_CLEANUP.id


def recording_profile(settings: Mapping[str, Any], profile_id: str) -> CleanupProfile | None:
    """What a recording or upload asked for by id: a saved profile, or standard cleanup."""
    if profile_id == STANDARD_CLEANUP.id:
        return STANDARD_CLEANUP
    return find_cleanup_profile(settings, profile_id)


def start_profile_id(settings: Mapping[str, Any]) -> str:
    """What Start and the record shortcut use, by id; "" is plain dictation, with no AI."""
    chosen = SettingsKey.QUICK_RECORD_PROFILE.read(settings)
    if chosen and find_cleanup_profile(settings, chosen) is not None:
        return chosen
    return STANDARD_CLEANUP.id if SettingsKey.TRANSCRIPT_CLEANUP_ENABLED.read(settings) else ""


def choose_start_profile(settings: dict, profile_id: str) -> None:
    """Make Start and the record shortcut use a profile, or "" for plain dictation.

    Mutate inside SettingsManager.mutate_settings. A saved profile leaves the
    cleanup switch alone: it still decides what files dropped outside a tile get.
    """
    if profile_id in ("", STANDARD_CLEANUP.id):
        settings[SettingsKey.TRANSCRIPT_CLEANUP_ENABLED] = bool(profile_id)
        profile_id = ""
    settings[SettingsKey.QUICK_RECORD_PROFILE] = profile_id


def cleanup_may_run(settings: dict) -> bool:
    """Whether a recording can reach AI cleanup with these settings.

    Start and the record shortcut clean up when cleanup is on; a profile always
    does, and is reached from its shortcut or the Quick Record tab's choice.
    Command Mode and transforms always use the cleanup model, so their
    shortcuts count too.
    """
    if SettingsKey.TRANSCRIPT_CLEANUP_ENABLED.read(settings):
        return True
    if SettingsKey.QUICK_RECORD_PROFILE.read(settings):
        return True
    if any(profile.hotkey for profile in load_cleanup_profiles(settings)):
        return True
    hotkeys = SettingsKey.HOTKEYS.read(settings)
    if hotkeys is not None and hotkeys.get("command_mode"):
        return True
    from services.cleanup.text_transforms import load_transforms

    return any(transform.hotkey for transform in load_transforms(settings))


def normalize_hotkey(hotkey: str) -> str:
    return format_hotkey(*parse_hotkey(hotkey.replace("kp_", "kp ")))


def profile_hotkey_conflict(
    hotkey: str,
    settings: dict,
    *,
    exclude_id: str = "",
    standard_hotkeys: dict | None = None,
) -> str:
    """Return the action, profile or transform already using this shortcut."""
    # hotkey_conflicts imports this module.
    from services.input.hotkey_conflicts import PROFILE, hotkey_conflict

    return hotkey_conflict(
        hotkey,
        settings,
        exclude=(PROFILE, exclude_id),
        standard_hotkeys=standard_hotkeys,
    )


def validate_profile(profile: CleanupProfile, settings: dict) -> None:
    if not profile.name.strip():
        raise ValueError("Give the profile a name.")
    if len(profile.name.strip()) > 80:
        raise ValueError("Use a name with 80 characters or fewer.")
    if not profile.instructions.strip():
        raise ValueError("Add instructions for the output you want.")
    if any(
        p.id != profile.id and p.name.casefold() == profile.name.strip().casefold()
        for p in (STANDARD_CLEANUP, *load_cleanup_profiles(settings))
    ):
        raise ValueError("A profile with that name already exists.")
    assigned = {
        target.casefold(): (target, other.name)
        for other in load_cleanup_profiles(settings) if other.id != profile.id
        for target in other.targets
    }
    conflicts = catalog.overlapping_targets(profile.targets, assigned)
    for key in assigned:
        if key in conflicts:
            target, name = assigned[key]
            raise ValueError(f"{target} already uses {name}. Remove it there first.")
    conflict = profile_hotkey_conflict(profile.hotkey, settings, exclude_id=profile.id)
    if conflict:
        raise ValueError(
            f"That shortcut is already used by {conflict}. Choose another."
        )


def save_cleanup_profile(settings: dict, profile: CleanupProfile) -> None:
    """Mutate inside SettingsManager.mutate_settings to preserve concurrent edits."""
    validate_profile(profile, settings)
    profiles = load_cleanup_profiles(settings)
    index = next(
        (i for i, p in enumerate(profiles) if p.id == profile.id), len(profiles)
    )
    profiles[index : index + 1] = [profile]
    settings[SettingsKey.TRANSCRIPT_CLEANUP_PROFILES] = [p.to_dict() for p in profiles]


def delete_cleanup_profile(settings: dict, profile_id: str) -> None:
    settings[SettingsKey.TRANSCRIPT_CLEANUP_PROFILES] = [
        p.to_dict() for p in load_cleanup_profiles(settings) if p.id != profile_id
    ]
    if SettingsKey.QUICK_RECORD_PROFILE.read(settings) == profile_id:
        settings[SettingsKey.QUICK_RECORD_PROFILE] = ""


def compose_profile_prompt(profile: CleanupProfile, rules: list[str]) -> str:
    prompt = (
        "Transform this speech-to-text dictation into the requested output. "
        "Fix punctuation, remove fillers, and preserve meaning, names, and facts. "
        f"{config.TRANSCRIPT_CLEANUP_SPOKEN_CORRECTIONS} "
        "Do not invent missing details. Return only the finished text, without "
        "commentary or surrounding code fences.\n\n"
        f"Output instructions:\n{profile.instructions}"
    )
    if profile.use_learned_rules and rules:
        prompt = compose_transcript_cleanup_prompt(prompt, rules)
        prompt += (
            "\nIf a learned formatting rule conflicts with the output instructions, "
            "follow the output instructions. Keep learned spellings and terminology."
        )
    return prompt
