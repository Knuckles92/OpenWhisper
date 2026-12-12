"""The v1 single-file plugin format and the user's installed snapshots.

Only the JSON comment is parsed here. The app never imports plugin code.
Approval covers only the exact bytes reviewed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

from services.automation.catalog import PUBLIC_TYPES
from services.automation.models import STAGES
from services.settings import SettingsKey

logger = logging.getLogger(__name__)
MAX_BYTES = 32 * 1024
MAX_PLUGINS = 16
INTEGER_LIMITS = (-1_000_000, 1_000_000)
KEY = SettingsKey.AUTOMATION_PLUGINS
Option = str | int | bool


class PluginError(ValueError):
    """A message safe to show without revealing source, paths or responses."""


@dataclass(frozen=True)
class Plugin:
    id: str
    name: str
    version: str
    description: str
    triggers: tuple[str, ...]
    options: dict[str, Option] = field(repr=False)
    ranges: dict[str, tuple[int, int]] = field(repr=False)
    source: str = field(repr=False)
    origin: str
    digest: str
    enabled: bool = False

    @property
    def label(self) -> str:
        return f"{self.id}@{self.version} [{self.digest[:12]}]"

    def row(self) -> dict:
        return dict(
            source=self.source,
            origin=self.origin,
            options=self.options,
            approved_sha256=self.digest if self.enabled else "",
        )


def safe_mode() -> bool:
    return os.environ.get("OPENWHISPER_DISABLE_PLUGINS") == "1"


def _valid_option(value: object) -> bool:
    if type(value) is int:
        return INTEGER_LIMITS[0] <= value <= INTEGER_LIMITS[1]
    return isinstance(value, bool) or (
        isinstance(value, str) and len(value) <= 1000 and value.isprintable()
    )


def _options(plugin: Plugin, values: object) -> dict:
    if (
        not isinstance(values, dict)
        or values.keys() != plugin.options.keys()
        or any(
            type(values[key]) is not type(default) or not _valid_option(values[key])
            for key, default in plugin.options.items()
        )
    ):
        raise PluginError("Check the plugin's options and try again.")
    for key, (low, high) in plugin.ranges.items():
        if not low <= values[key] <= high:
            raise PluginError(f"Set {key} between {low} and {high}.")
    return dict(values)


def parse(raw: bytes, origin: str = "Local file") -> Plugin:
    if len(raw) > MAX_BYTES:
        raise PluginError("Choose a plugin no larger than 32 KB.")
    try:
        source = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise PluginError("Save the plugin as UTF-8 text.") from None
    lines = source.splitlines()
    if not lines or lines[0] != "# /// openwhisper" or "# ///" not in lines or "\0" in source:
        raise PluginError("Choose a Python plugin with an OpenWhisper header.")
    end = lines.index("# ///")
    if any(not line.startswith("# ") for line in lines[1:end]):
        raise PluginError("Each header line must start with # and a space.")
    try:
        meta = json.loads("\n".join(line[2:] for line in lines[1:end]))
    except (ValueError, RecursionError):
        raise PluginError("The plugin header must contain valid JSON.") from None
    if not isinstance(meta, dict) or type(meta.get("api")) is not int or meta["api"] != 1:
        raise PluginError("This version of OpenWhisper supports plugin API 1.")
    if meta.keys() - {
        "api",
        "id",
        "name",
        "version",
        "description",
        "triggers",
        "options",
        "ranges",
    }:
        raise PluginError("The plugin header has an unknown field.")
    if not any(line.startswith("def handle(") for line in lines[end + 1 :]):
        raise PluginError("The plugin needs a handle(request, options) function.")

    def string(key: str, limit: int) -> str:
        value = meta.get(key, "")
        if not isinstance(value, str) or not value.isprintable() or len(value) > limit:
            raise PluginError(f"Check the {key} in the plugin header.")
        return value.strip()

    plugin_id, version, name = string("id", 64), string("version", 32), string("name", 80)
    if not re.fullmatch(r"[a-z][a-z0-9._-]*", plugin_id):
        raise PluginError(
            "Use a lowercase plugin ID with letters, digits, dots, dashes or underscores."
        )
    if not name or "<" in name or not re.fullmatch(r"[0-9][a-zA-Z0-9.+-]*", version):
        raise PluginError("Give the plugin a name and a version starting with a number.")
    triggers = meta.get("triggers")
    if (
        not isinstance(triggers, list)
        or not triggers
        or any(t not in (*STAGES, *PUBLIC_TYPES) for t in triggers)
        or len(triggers) != len(set(triggers))
    ):
        raise PluginError("List one or more distinct, supported triggers.")
    defaults = meta.get("options", {})
    if (
        not isinstance(defaults, dict)
        or len(defaults) > 12
        or any(
            not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", key) or not _valid_option(value)
            for key, value in defaults.items()
        )
    ):
        raise PluginError("Use up to 12 named options with text, integer or true/false defaults.")
    ranges = meta.get("ranges", {})
    if not isinstance(ranges, dict) or any(
        type(defaults.get(key)) is not int
        or not isinstance(bounds, list)
        or len(bounds) != 2
        or any(type(v) is not int or not _valid_option(v) for v in bounds)
        or not bounds[0] <= defaults[key] <= bounds[1]
        for key, bounds in ranges.items()
    ):
        raise PluginError("Each range needs an integer minimum and maximum covering the default.")
    return Plugin(
        plugin_id,
        name,
        version,
        string("description", 300),
        tuple(triggers),
        defaults,
        {k: tuple(v) for k, v in ranges.items()},
        source,
        origin,
        hashlib.sha256(raw).hexdigest(),
    )


def from_file(path: Path) -> Plugin:
    try:
        if path.suffix.lower() != ".py" or not path.is_file():
            raise PluginError("Choose one .py plugin file.")
        with path.open("rb") as stream:
            return parse(stream.read(MAX_BYTES + 1))
    except OSError:
        raise PluginError("Couldn't read that file. Check its location and permissions.") from None


def github_url(url: str) -> str:
    """Construct a raw GitHub URL using only plain repository and path segments."""
    url = url.strip()
    match = re.fullmatch(
        r"https://(github\.com|raw\.githubusercontent\.com)/([A-Za-z0-9-]+)/([\w.-]+)(?:/(.*))?",
        url,
        re.ASCII,
    )
    if not match or len(url) > 500:
        raise PluginError("Paste an HTTPS GitHub repository or .py file URL.")
    host, owner, repo, path = match.groups()
    if host == "github.com":
        if not path:
            repo = repo.removesuffix(".git")
            path = "HEAD/openwhisper_plugin.py"
        elif path.startswith("blob/"):
            path = path[5:]
        else:
            raise PluginError("Open the plugin file on GitHub and copy its URL.")
    parts = (path or "").split("/")
    if (
        len(parts) < 2
        or not parts[-1].endswith(".py")
        or any(
            item in (".", "..") or not re.fullmatch(r"[\w.+-]+", item, re.ASCII)
            for item in (repo, *parts)
        )
    ):
        raise PluginError("Use a GitHub repository or a direct link to a .py file.")
    return f"https://raw.githubusercontent.com/{owner}/{repo}/{path}"


def from_github(url: str) -> Plugin:
    """Download once, off the Qt thread. No credentials, redirects or automatic updates."""
    import time

    import httpx

    from services.system.http_tls import new_verified_context

    target = github_url(url)
    raw = bytearray()
    try:
        with httpx.stream(
            "GET",
            target,
            verify=new_verified_context(),
            follow_redirects=False,
            timeout=10,
            headers={"Accept-Encoding": "identity"},
        ) as response:
            if response.status_code != 200:
                raise PluginError(
                    f"GitHub returned HTTP {response.status_code}. Check the public plugin URL."
                )
            deadline = time.monotonic() + 15
            for chunk in response.iter_raw():
                if time.monotonic() > deadline:
                    raise PluginError("GitHub took too long. Try again or choose a local file.")
                if len(raw) + len(chunk) > MAX_BYTES:
                    raise PluginError("Choose a plugin no larger than 32 KB.")
                raw.extend(chunk)
    except (httpx.HTTPError, OSError):
        raise PluginError(
            "Couldn't reach GitHub. Check the connection or choose a local file."
        ) from None
    return parse(bytes(raw), url.strip())


def installed(settings: Mapping) -> list[Plugin]:
    """Invalid rows never run. An edited snapshot loses its approval."""
    result: dict[str, Plugin] = {}
    for row in KEY.read(settings)[:MAX_PLUGINS]:
        if not isinstance(row, dict) or not isinstance(row.get("source"), str):
            continue
        try:
            origin = row.get("origin")
            if not isinstance(origin, str):
                continue
            if origin != "Local file":
                github_url(origin)
            plugin = parse(row["source"].encode("utf-8"), origin)
            options = _options(plugin, row.get("options"))
        except ValueError:
            continue
        result.setdefault(
            plugin.id,
            replace(plugin, options=options, enabled=row.get("approved_sha256") == plugin.digest),
        )
    return list(result.values())


def install(manager, plugin: Plugin) -> None:
    def add(settings):
        items = installed(settings)
        if any(p.id == plugin.id for p in items):
            raise PluginError("This plugin ID is already installed. Remove the old copy first.")
        if len(items) >= MAX_PLUGINS:
            raise PluginError(f"Remove a plugin first. You can install up to {MAX_PLUGINS}.")
        settings[KEY] = [p.row() for p in items] + [replace(plugin, enabled=False).row()]

    manager.mutate_settings(add)
    logger.info("Plugin %s installed disabled", plugin.label)


def update(
    manager,
    plugin: Plugin,
    *,
    enabled: bool | None = None,
    options: dict | None = None,
    remove: bool = False,
) -> None:
    def edit(settings):
        items = installed(settings)
        if plugin not in items:
            raise PluginError("This plugin changed. Review the current copy and try again.")
        if remove:
            items.remove(plugin)
        else:
            items[items.index(plugin)] = replace(
                plugin,
                enabled=plugin.enabled if enabled is None else enabled,
                options=plugin.options if options is None else _options(plugin, options),
            )
        settings[KEY] = [p.row() for p in items]

    manager.mutate_settings(edit)
    action = "removed" if remove else "configured"
    if enabled is not None and not remove:
        action = "enabled" if enabled else "disabled"
    logger.info("Plugin %s %s", plugin.label, action)


def disable_all(manager) -> None:
    def disable(settings):
        for row in KEY.read(settings):
            if isinstance(row, dict):
                row.pop("approved_sha256", None)

    manager.mutate_settings(disable)
    logger.info("Disabled all plugins")
