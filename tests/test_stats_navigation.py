"""Stats layout, section navigation and live changes to the app theme."""

from dataclasses import replace
from unittest.mock import Mock

import pytest
from PyQt6.QtCore import QPoint

from services.storage import dictation_stats as local
from services.storage import host_stats as host
from ui_qt.dialogs import stats_dialog as stats
from ui_qt.utils.font_scale import apply_ui_font_scale, apply_ui_theme
from ui_qt.utils.theme_manager import ThemeManager

pytestmark = pytest.mark.qt


@pytest.fixture
def dashboard(monkeypatch, qapp, isolated_app_theme):
    manager = ThemeManager("light")
    apply_ui_font_scale(100, app=qapp, theme_manager=manager)
    personal = local.PeriodStats(
        words=100, top_apps=(("Mail", 100),),
        features=tuple(local.FeatureStats(key=k, count=1) for k in local.FEATURES),
    )
    served = host.HostPeriodStats(
        words=60, requests=12,
        top_clients=(host.ClientUsage(name="Studio", words=60, requests=12),),
        services=tuple(host.HostServiceStats(key=k, count=1) for k in host.SERVICE_KEYS),
    )
    bundle = stats._StatsBundle(
        local=local.StatsSummary(entries=10, periods=(personal, replace(personal, key="all"))),
        host=host.HostStatsSummary(entries=12, periods=(served, replace(served, key="all"))),
        telemetry=host.HostLiveTelemetry(
            sharing_running=True, engine_label="Whisper", connected_count=1,
            connected_names=("Studio",), client_storage_by_name=(("Studio", 1, 1024),),
        ),
    )
    monkeypatch.setattr(stats, "_load_all", lambda service: bundle)
    monkeypatch.setattr(stats, "_run", lambda work, token: stats._relay().loaded.emit(token, work(), ""))
    monkeypatch.setattr(stats, "_is_client_only", lambda: False)
    monkeypatch.setattr(stats, "_is_host_mode_setting", lambda: False)
    return manager


def settle(app):
    for _ in range(6):
        app.processEvents()


def test_sidebar_tracks_both_scopes_through_theme_changes(dashboard, qapp):
    dialog = stats.StatsDialog(initial_scope="local")
    dialog.resize(1020, 720)
    dialog.show()
    colors = []
    for theme in ("light", "dark", "light"):
        apply_ui_theme(theme, app=qapp, theme_manager=dashboard)
        dialog.scope_bar.buttons[0].click()
        settle(qapp)
        assert dialog.navigation.isVisible()
        assert dialog.features_section.x() < dialog.apps_section.x()
        assert dialog.features_section.y() == dialog.apps_section.y()
        assert not dialog.nav_buttons["clients"].isVisible()
        assert not dialog.nav_buttons["breakdown"].isVisible()
        assert dialog.nav_buttons["features"].text() == "Features"
        colors.append(dialog.hero_value.palette().windowText().color().name())
        dialog.nav_buttons["activity"].click()
        bar = dialog.scroll.verticalScrollBar()
        assert bar.value() == bar.maximum() > 0
        assert dialog.nav_buttons["activity"].isChecked()
        assert dialog.period_bar.isVisible()

        dialog.scope_bar.buttons[2].click()
        settle(qapp)
        assert bar.value() == 0
        assert dialog.nav_buttons["overview"].isChecked()
        assert dialog.nav_buttons["features"].text() == "Services"
        assert dialog.nav_buttons["clients"].isVisible()
        assert dialog.apps_section.y() < dialog.features_section.y()
        assert dialog.host_live_section.isAncestorOf(dialog.primary_host_switch)
        switch = dialog.primary_host_switch
        assert switch.isVisible()
        assert dialog.host_live_section.rect().contains(switch.mapTo(dialog.host_live_section, switch.rect().bottomRight()))
        assert dialog.apps_grid.itemAtPosition(1, 6).widget().text() == "Connected"
        dialog.nav_buttons["features"].click()
        assert 0 <= dialog.features_section.mapTo(dialog.scroll.viewport(), QPoint()).y() < 12
        assert dialog.features_section.property("targeted")
        dialog.nav_buttons["overview"].click()
        assert bar.value() == 0
    assert colors[0] == colors[2] != colors[1]
    dialog.close()


def test_compact_host_and_empty_state_keep_controls(dashboard, qapp):
    dialog = stats.StatsDialog(initial_scope="host")
    dialog.show()
    for width in (1020, 460, 1020):
        dialog.resize(width, 720)
        settle(qapp)
        wide = width == 1020
        assert dialog.navigation.isVisible() == wide
        assert dialog.scope_bar.isVisible()
        assert dialog.primary_host_switch.isVisible()
        assert dialog.apps_grid.itemAtPosition(1, 6).widget().isVisible() == wide
        assert dialog.client_telemetry_section.isVisible()
        assert dialog.features_grid.itemAtPosition(0, 0).widget().isVisible()
        assert (dialog.features_grid.itemAtPosition(0, 2) is not None) == wide
    dialog.host_summary = host.HostStatsSummary()
    dialog.set_scope("host")
    settle(qapp)
    assert dialog.primary_host_switch.isVisible()
    assert dialog.empty_action_button.isVisible()
    assert not dialog.period_bar.isVisible()
    assert not dialog.nav_buttons["activity"].isVisible()
    dialog.close()


def test_client_only_cannot_navigate_to_host(dashboard, monkeypatch, qapp):
    monkeypatch.setattr(stats, "_is_client_only", lambda: True)
    dialog = stats.StatsDialog(initial_scope="host")
    dialog.show()
    for width in (1020, 460):
        dialog.resize(width, 720)
        settle(qapp)
        dialog.set_scope("host")
        assert dialog.scope_key == "local"
        assert dialog.scope_bar.isVisible()
        assert [b.text() for b in dialog.scope_bar.buttons] == ["This computer", "Connected host"]
        assert not dialog.primary_host_switch.isVisible()
        assert dialog.period_bar.isVisible()
        dialog.scope_bar.buttons[1].click()
        assert dialog.scope_key == "connected"
        assert "Pair with a host" in dialog.empty_text.text()
        dialog.scope_bar.buttons[0].click()
    dialog.close()


def test_connected_host_is_read_only_and_never_uses_local_telemetry(dashboard, qapp, monkeypatch):
    service = Mock()
    week = host.HostPeriodStats(
        words=240, requests=3,
        top_clients=(host.ClientUsage("This computer", words=240, requests=3),),
        services=(host.HostServiceStats("transcribe", count=3),),
    )
    report = host.HostStatsSummary(
        entries=6, periods=(week, replace(week, key="month", words=320),
                            replace(week, key="all", words=480)),
    )
    service.remote_host_stats.return_value = ("Studio", report)
    dialog = stats.StatsDialog(initial_scope="host", remote_service=service)
    dialog.show()
    settle(qapp)
    assert dialog.host_live_section.isVisible()
    service.remote_host_stats.assert_not_called()
    assert [b.text() for b in dialog.scope_bar.buttons] == ["This computer", "Connected host", "Hosting"]
    dialog.scope_bar.buttons[1].click()
    settle(qapp)
    assert "Studio" in dialog.connected_label.text()
    assert dialog.hero_value.text() == "240 words"
    assert dialog.app_rows == [("This computer", 240)]
    assert dialog.apps_grid.itemAtPosition(1, 6) is None
    assert dialog.feature_rows[0][0] == "host:transcribe"
    assert dialog.client_telemetry_title.text() == "Client performance"
    assert not dialog.host_live_section.isVisible()
    assert not dialog.primary_host_switch.isVisible()
    assert not dialog.reset_button.isVisible()
    prompt = Mock()
    monkeypatch.setattr(stats.QMessageBox, "question", prompt)
    dialog.confirm_reset()
    prompt.assert_not_called()
    dialog.period_bar.buttons[1].click()
    assert dialog.hero_value.text() == "320 words"
    dialog.period_bar.buttons[2].click()
    assert dialog.hero_value.text() == "480 words"
    service.remote_host_stats.assert_called_once()
    dialog.set_scope("host")
    settle(qapp)
    assert dialog.hero_value.text() == "60 words"
    assert dialog.host_live_section.isVisible()
    assert dialog.primary_host_switch.isVisible()
    assert dialog.reset_button.isVisible()
    assert not dialog.refresh_button.isVisible()
    dialog.close()
    service.remove_listener.assert_called_once_with(service.add_listener.call_args.args[0])


def test_connected_host_can_refresh_after_failure_and_drops_late_results(dashboard, qapp, monkeypatch):
    from services.remote_asr.client import RemoteEngineError

    service = Mock()
    service.remote_host_stats.side_effect = [
        RemoteEngineError("Host is offline."), ("Studio", host.HostStatsSummary()),
    ]
    dialog = stats.StatsDialog(initial_scope="connected", remote_service=service)
    dialog.show()
    settle(qapp)
    assert dialog.pages.currentIndex() == 1
    assert dialog.empty_text.text() == "Host is offline."
    assert not dialog.empty_action_button.isVisible()
    dialog.refresh_button.click()
    assert dialog.empty_title.text() == "No requests yet"
    assert dialog.connected_label.isVisible()
    pending = []
    monkeypatch.setattr(stats, "_run", lambda work, token: pending.append(token))
    dialog.refresh_button.click()
    assert not dialog.refresh_button.isEnabled()
    assert dialog.pages.currentIndex() == 0
    dialog.set_scope("local")
    stats._relay().loaded.emit(pending[1], stats._load_all(service), "")
    stats._relay().loaded.emit(pending[0], ("Studio", host.HostStatsSummary(), ""), "")
    assert dialog.hero_value.text() == "100 words"
    assert dialog.pages.currentIndex() == 2
    assert not dialog.connected_label.isVisible()
    dialog.close()
