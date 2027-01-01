"""Version 3 is found through the move file and never installed as an update."""

import json
import urllib.error

import pytest

from services.settings import SettingsKey, SettingsManager
from services.update import app_update
from services.update.app_update import (
    ApplyMode,
    InstallChannel,
    UpdateStatus,
    parse_release_payload,
    resolve_release_apply_mode,
    select_newest_release,
)
from services.update.move_file import (
    MAX_MOVE_FILE_BYTES,
    MOVE_FILE_URL,
    parse_move_file,
)
from tests.fakes.http_response import Response

DIGEST = "ab" * 32


def _release(version, tag=None, *, prerelease=False):
    tag = tag or f"v{version}"
    names = (
        f"OpenWhisper-Setup-{version}.exe",
        f"OpenWhisper-{version}-win64.tar.xz",
        f"OpenWhisper-{version}-macos-arm64.dmg",
    )
    return {
        "tag_name": tag,
        "prerelease": prerelease,
        "assets": [
            {
                "name": name,
                "size": 4096,
                "state": "uploaded",
                "digest": f"sha256:{DIGEST}",
                "browser_download_url": (
                    f"{app_update.RELEASES_PAGE_URL}/download/{tag}/{name}"
                ),
            }
            for name in names
        ],
    }


def _move_file(**changes):
    return {
        "schema_version": 1,
        "version": "3.0.0",
        "repo": "Knuckles92/RustyWhisper",
        "tag": "v3.0.0",
        "audience": "everyone",
        "packages": {
            "full": {
                "windows": {
                    "name": "RustyWhisper-Setup-3.0.0.exe",
                    "size": 4096,
                    "sha256": DIGEST,
                }
            },
            "client": {},
        },
        **changes,
    }


def _parse(payload, *, edition="full", beta_track=False):
    return parse_move_file(
        json.dumps(payload).encode(), edition=edition, beta_track=beta_track
    )


@pytest.mark.parametrize("platform_name", ["win32", "darwin", "linux"])
def test_version_3_is_never_installable_as_an_update(monkeypatch, platform_name):
    monkeypatch.setattr("platform.machine", lambda: "arm64")
    release = parse_release_payload(_release("3.0.0"), edition="full")

    assert release.version == "3.0.0"
    assert (
        resolve_release_apply_mode(
            InstallChannel.INSTALLER, release, platform_name=platform_name
        )
        == ApplyMode.NOTIFY_ONLY
    )


def test_last_version_2_release_is_still_installable():
    release = parse_release_payload(_release("2.99.99"), edition="full")
    assert release.setup_asset and release.native_asset and release.macos_asset


def test_beta_track_passes_over_version_3():
    offered = select_newest_release(
        [_release("3.0.0", prerelease=True), _release("2.9.40")], edition="full"
    )
    assert offered.version == "2.9.40"
    assert offered.setup_asset is not None


@pytest.mark.parametrize(
    ("repo", "tag"),
    [
        ("Knuckles92/RustyWhisper", "v3.0.0"),
        ("Knuckles92/OpenWhisper", "rusty-v3.0.0"),
    ],
)
def test_version_3_may_live_in_either_repository(repo, tag):
    offer = _parse(_move_file(repo=repo, tag=tag))

    assert offer.version == "3.0.0"
    assert offer.release_url == f"https://github.com/{repo}/releases/tag/{tag}"
    package = offer.packages["windows"]
    assert package.url == (
        f"https://github.com/{repo}/releases/download/{tag}/RustyWhisper-Setup-3.0.0.exe"
    )
    assert (package.size_bytes, package.sha256) == (4096, DIGEST)


def test_an_edition_without_packages_gets_only_the_link():
    offer = _parse(_move_file(), edition="client")
    assert not offer.packages
    assert offer.release_url


def test_beta_audience_reaches_only_the_beta_track():
    payload = _move_file(audience="beta")
    assert _parse(payload) is None
    assert _parse(payload, beta_track=True) is not None


def _package(**changes):
    entry = {"name": "Setup.exe", "size": 1, "sha256": DIGEST, **changes}
    return {"packages": {"full": {"windows": entry}}}


@pytest.mark.parametrize(
    "changes",
    [
        {"schema_version": 2},
        {"version": "2.9.99"},
        {"version": "3.0.0-beta.1"},
        {"repo": "someone/RustyWhisper"},
        {"repo": "Knuckles92/RustyWhisper/../../someone/else"},
        {"tag": "../v3.0.0"},
        {"audience": "nobody"},
        {"packages": None},
        {"packages": {"pro": {}}},
        {"packages": {"full": {"beos": {}}}},
        _package(name="../Setup.exe"),
        _package(name="Setup.exe?x=1"),
        _package(size=0),
        _package(size=True),
        _package(sha256="abc"),
        _package(sha256=None),
    ],
)
def test_a_bad_move_file_is_refused_whole(changes):
    with pytest.raises(ValueError):
        _parse(_move_file(**changes))


# Windows cannot hold the oversized value in pytest's current-test variable.
@pytest.mark.parametrize(
    "raw",
    [b"[]", b"\xff", b"{", b" " * (MAX_MOVE_FILE_BYTES + 1)],
    ids=["not-an-object", "not-utf8", "not-json", "too-large"],
)
def test_an_unreadable_move_file_is_refused(raw):
    with pytest.raises(ValueError):
        parse_move_file(raw, edition="full", beta_track=False)


class TestDuringTheUpdateCheck:
    @pytest.fixture
    def github(self, tmp_path, monkeypatch):
        manager = SettingsManager(str(tmp_path / "settings.json"))
        monkeypatch.setattr(app_update, "settings_manager", manager)
        monkeypatch.delenv(app_update.UPDATE_FEED_ENV, raising=False)
        monkeypatch.setattr(app_update, "__version__", "2.9.28")
        monkeypatch.setattr(app_update, "current_edition", lambda: "full")
        monkeypatch.setattr(
            app_update, "detect_channel", lambda: InstallChannel.INSTALLER
        )
        state = {"move": None, "calls": [], "settings": manager}

        def open_url(url, extra_headers=None, *, method="GET"):
            state["calls"].append(url)
            if url != MOVE_FILE_URL:
                return Response(json.dumps(_release("2.9.30")).encode(), url=url)
            if isinstance(state["move"], Exception):
                raise state["move"]
            if state["move"] is None:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
            return Response(state["move"], url=url)

        monkeypatch.setattr(app_update, "_open", open_url)
        return state

    def test_offer_arrives_beside_the_ordinary_update(self, github):
        github["move"] = json.dumps(_move_file()).encode()
        result = app_update.check_for_update()
        assert result.move_offer.version == "3.0.0"
        assert result.release.version == "2.9.30"
        assert result.status == UpdateStatus.UPDATE_AVAILABLE

    @pytest.mark.parametrize(
        "move",
        [None, b"not json", urllib.error.URLError("offline"), TimeoutError()],
    )
    def test_a_missing_or_bad_file_leaves_the_check_alone(self, github, move):
        github["move"] = move
        result = app_update.check_for_update()
        assert result.move_offer is None
        assert result.release.version == "2.9.30"
        stored = github["settings"].load_all_settings()
        assert stored.get(SettingsKey.UPDATE_LAST_CHECK_AT)
        assert not stored.get(SettingsKey.UPDATE_LAST_FAILED_CHECK_AT)

    def test_source_copies_do_not_ask(self, github, monkeypatch):
        monkeypatch.setattr(app_update, "detect_channel", lambda *_: InstallChannel.GIT)
        assert app_update.check_for_update().move_offer is None
        assert MOVE_FILE_URL not in github["calls"]

    def test_the_local_test_feed_never_asks_github(self, github, monkeypatch):
        monkeypatch.setenv(
            app_update.UPDATE_FEED_ENV, "http://127.0.0.1:8765/releases/latest"
        )
        app_update.check_for_update()
        assert MOVE_FILE_URL not in github["calls"]


def test_the_move_file_address_passes_the_updater_url_check():
    assert app_update._redirect_url_allowed(MOVE_FILE_URL, MOVE_FILE_URL)
