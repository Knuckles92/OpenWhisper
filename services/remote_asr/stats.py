"""Read-only host usage snapshots exchanged over the paired speech connection."""

from pydantic import TypeAdapter

from services.settings import SettingsKey
from services.storage import host_stats

_summary = TypeAdapter(host_stats.HostStatsSummary)


def snapshot(device_id: str) -> dict:
    """Apply the host's name preference before sending the report to a paired client."""
    if not device_id:
        raise ValueError("Missing paired device")
    hide_names = SettingsKey.REMOTE_HOST_HIDE_STATS_NAMES.read()
    report = host_stats.load_summary(anonymize_for=device_id if hide_names else None)
    return _summary.dump_python(
        report, mode="json",
        exclude={"periods": {"__all__": {"top_clients": {"__all__": {"device_id", "last_active"}}}}},
    )


def read_snapshot(data: dict) -> host_stats.HostStatsSummary:
    """Restore dates and nested dataclasses and check the chart dimensions."""
    report = _summary.validate_python(data)
    if tuple((p.key, p.days) for p in report.periods) != host_stats.PERIODS:
        raise ValueError("Incomplete host stats")
    for period in report.periods:
        if len(period.grid) != 7 or any(len(day) != 24 for day in period.grid):
            raise ValueError("Invalid host activity grid")
    return report
