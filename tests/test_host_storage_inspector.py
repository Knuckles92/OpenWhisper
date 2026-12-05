"""Unit and integration tests for Host Mode storage quotas, cleanup, and inspector."""
from __future__ import annotations

import ast
import hashlib
import json
import os
import shutil
import time
import wave
from collections import namedtuple
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pytest

from meeting.persist.repository import SqlMeetingRepository
from services.storage.database import DatabaseManager
from services.storage.models import MeetingParticipant, MeetingSegment, TranscriptionHistory
from services.remote_asr import settings as remote_settings
from services.remote_asr.client import RemoteConnection, pair_with_host
from services.remote_asr.service import RemoteEngineService
from services.remote_records import storage_inspector
from services.remote_records.host_store import (
    FREE_SPACE_MARGIN,
    MANIFEST,
    HostRecordStore,
    file_sha256,
)
from services.remote_records.kinds import (
    DictationRecords,
    MeetingRecords,
    WalkthroughRecords,
)
from services.remote_records.storage_inspector import (
    BYTES_PER_GB,
    LOW_SPACE_WARNING_BYTES,
    inspect_host_storage,
)
from services.settings import SETTING_DEFAULTS, SettingsKey, settings_manager
from tests.fakes.remote import FakeEngine, no_real_tailscale  # noqa: F401

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x11" * 64


def _write_wav(path: Path, seconds: float = 0.25, rate: int = 16000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    samples = (0.1 * np.sin(np.arange(int(seconds * rate)) / 8) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples.tobytes())
    return path


def _make_walkthrough_dir(root: Path, record_id: str, *, title: str = "Setup Guide") -> Path:
    folder = root / record_id
    folder.mkdir(parents=True, exist_ok=True)
    manifest = {
        "version": 1,
        "started_at": "2026-12-01T09:30:00",
        "duration_s": 18.0,
        "number": 1,
        "sections": [
            {"text": "Open settings.", "shot": "shot-1.png", "kept_at_s": 2.0, "notes": []},
        ],
    }
    (folder / "walkthrough.json").write_text(json.dumps(manifest), encoding="utf-8")
    (folder / "walkthrough.md").write_text(f"# {title}\n\nOpen settings.\n", encoding="utf-8")
    (folder / "walkthrough.pdf").write_bytes(b"%PDF-1.4\n%guide\n")
    (folder / "shot-1.png").write_bytes(PNG_BYTES)
    return folder


def _import_client_dictation(
    dictation_kind: DictationRecords,
    tmp_path: Path,
    record_id: str,
    device: dict,
    *,
    text: str = "Dictated from client",
    seconds: float = 0.25,
) -> int:
    stage = tmp_path / f"stage-dict-{record_id}"
    wav_path = _write_wav(stage / "audio" / f"{record_id}.wav", seconds=seconds)
    wav_size = wav_path.stat().st_size
    now = datetime.now(timezone.utc).isoformat()
    record = {
        "kind": "dictation",
        "format": 1,
        "entry": {
            "id": record_id,
            "text": text,
            "raw_text": text,
            "timestamp": now,
            "model": "parakeet-v3",
            "transcription_time": 0.1,
            "audio_duration": seconds,
            "file_size": wav_size,
            "cleanup_provider": None,
            "cleanup_model": None,
            "source_name": None,
            "title": None,
        },
        "entry_ext": {},
        "audio": f"audio/{record_id}.wav",
    }
    dictation_kind.import_record(record_id, str(stage), record, device)
    return wav_size


def _create_meeting_in_repo(
    repository: SqlMeetingRepository,
    db: DatabaseManager,
    meetings_root: Path,
    meeting_id: str,
    *,
    origin_id: str | None = None,
    origin_name: str | None = None,
    seconds: float = 0.3,
) -> tuple[Path, int]:
    spool = meetings_root / meeting_id[:12]
    spool.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc).isoformat()
    state = {
        "meeting_id": meeting_id,
        "title": f"Meeting {meeting_id}",
        "topic": {"current": "Architecture"},
        "finalization": {"status": "completed"},
    }
    repository.create_meeting(
        id=meeting_id,
        title=f"Meeting {meeting_id}",
        status="ended",
        started_at=now,
        ended_at=now,
        host_token="h-tok",
        guest_token="g-tok",
        spool_dir=str(spool),
        state_json=json.dumps(state),
        asr_model="parakeet-v3",
        origin_device_id=origin_id,
        origin_device_name=origin_name,
    )
    wav_a = _write_wav(spool / "mic_00000.wav", seconds=seconds)
    wav_b = _write_wav(spool / "mic_session.wav", seconds=seconds)
    meta_path = spool / "mic_session.json"
    meta_path.write_text(json.dumps({"sample_rate": 16000}), encoding="utf-8")
    chunk_id = repository.register_chunk(
        meeting_id=meeting_id,
        channel="mic",
        seq=0,
        file_path=str(wav_a),
        start_s=0.0,
        duration_s=seconds,
        sample_rate=16000,
        asr_status="done",
    )
    with db.get_session() as session:
        session.add(
            MeetingParticipant(
                id=f"p_{meeting_id}",
                meeting_id=meeting_id,
                display_name="Speaker",
                kind="me",
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            MeetingSegment(
                id=f"sg_{meeting_id}",
                meeting_id=meeting_id,
                chunk_id=chunk_id,
                channel="mic",
                start_s=0.0,
                end_s=seconds,
                text="Important decision",
                speaker_participant_id=f"p_{meeting_id}",
                created_at=now,
            )
        )
    spool_bytes = wav_a.stat().st_size + wav_b.stat().st_size + meta_path.stat().st_size
    return spool, spool_bytes


def _import_client_walkthrough(
    wt_kind: WalkthroughRecords,
    tmp_path: Path,
    record_id: str,
    device: dict,
    *,
    title: str = "Client Walkthrough",
) -> int:
    src_root = tmp_path / f"wt-src-{record_id}"
    _make_walkthrough_dir(src_root, record_id, title=title)
    src_wt = WalkthroughRecords(str(src_root))
    bundle = src_wt.bundle(None, record_id)
    stage = tmp_path / f"wt-stage-{record_id}"
    for rel_name, src in bundle.files.items():
        dst = stage / Path(*rel_name.split("/"))
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    wt_kind.import_record(record_id, str(stage), bundle.record, device)
    return wt_kind.summary(device["id"])["bytes"]


# ---- 1. Typed Settings & Service Setters ----


def test_host_storage_quota_settings_defaults_validation_and_setters(tmp_path):
    assert SettingsKey.REMOTE_HOST_MAX_STORAGE_GB not in SETTING_DEFAULTS
    assert SettingsKey.REMOTE_HOST_MAX_CLIENT_STORAGE_GB not in SETTING_DEFAULTS

    assert SettingsKey.REMOTE_HOST_MAX_STORAGE_GB.read({}) == 0
    assert SettingsKey.REMOTE_HOST_MAX_CLIENT_STORAGE_GB.read({}) == 0

    assert SettingsKey.REMOTE_HOST_MAX_STORAGE_GB.read({"remote_host_max_storage_gb": 250}) == 250
    assert SettingsKey.REMOTE_HOST_MAX_STORAGE_GB.read({"remote_host_max_storage_gb": -1}) == 0
    assert SettingsKey.REMOTE_HOST_MAX_STORAGE_GB.read({"remote_host_max_storage_gb": 100_001}) == 0
    assert SettingsKey.REMOTE_HOST_MAX_STORAGE_GB.read({"remote_host_max_storage_gb": "bad"}) == 0

    assert SettingsKey.REMOTE_HOST_MAX_CLIENT_STORAGE_GB.read(
        {"remote_host_max_client_storage_gb": 50}
    ) == 50
    assert SettingsKey.REMOTE_HOST_MAX_CLIENT_STORAGE_GB.read(
        {"remote_host_max_client_storage_gb": -10}
    ) == 0
    assert SettingsKey.REMOTE_HOST_MAX_CLIENT_STORAGE_GB.read(
        {"remote_host_max_client_storage_gb": 500_000}
    ) == 0

    assert remote_settings.host_max_storage_gb({"remote_host_max_storage_gb": 40}) == 40
    assert remote_settings.host_max_client_storage_gb({"remote_host_max_client_storage_gb": 12}) == 12

    events: list[str] = []
    service = RemoteEngineService(
        lambda: FakeEngine(),
        identity_dir=str(tmp_path / "id"),
        records_root=str(tmp_path / "records"),
        bind="127.0.0.1",
    )
    service.add_listener(events.append)
    try:
        assert service.host_state()["max_storage_gb"] == 0
        assert service.host_state()["max_client_storage_gb"] == 0

        service.set_host_max_storage_gb(120)
        service.set_host_max_client_storage_gb(25)
        assert remote_settings.host_max_storage_gb() == 120
        assert remote_settings.host_max_client_storage_gb() == 25
        state = service.host_state()
        assert state["max_storage_gb"] == 120
        assert state["max_client_storage_gb"] == 25

        # Negative values clamp to 0 (unlimited); huge values clamp to 100_000.
        service.set_host_max_storage_gb(-5)
        service.set_host_max_client_storage_gb(999_999)
        assert remote_settings.host_max_storage_gb() == 0
        assert remote_settings.host_max_client_storage_gb() == 100_000
        assert events.count("state") >= 4
    finally:
        settings_manager.save_setting(SettingsKey.REMOTE_HOST_MAX_STORAGE_GB, 0)
        settings_manager.save_setting(SettingsKey.REMOTE_HOST_MAX_CLIENT_STORAGE_GB, 0)
        service.shutdown()


# ---- 2. HostRecordStore Quotas, Resumed Uploads & Temporary Cleanup ----


def test_host_record_store_enforces_per_client_and_total_quotas_and_resume(tmp_path):
    db = DatabaseManager(db_path=str(tmp_path / "host.db"))
    repo = SqlMeetingRepository(db=db)
    recordings = tmp_path / "recordings"
    meetings = tmp_path / "meetings"
    captures = tmp_path / "captures"
    dict_kind = DictationRecords(str(recordings), database=db)
    meet_kind = MeetingRecords(str(meetings), repository=repo)
    wt_kind = WalkthroughRecords(str(captures))

    limits = {"total": 0, "device": 0}
    owners_map: dict[str, list[str]] = {}
    store = HostRecordStore(
        str(tmp_path / "remote_records"),
        {"dictation": dict_kind, "meeting": meet_kind, "walkthrough": wt_kind},
        max_total_bytes=lambda: limits["total"],
        max_device_bytes=lambda: limits["device"],
        device_owners=lambda dev_id: owners_map.get(dev_id, [dev_id]),
    )
    try:
        dev1_bytes = _import_client_dictation(
            dict_kind, tmp_path, "rec_dev1", {"id": "dev1", "name": "Laptop"}
        )
        dev2_bytes = _import_client_dictation(
            dict_kind, tmp_path, "rec_dev2", {"id": "dev2", "name": "Mini"}
        )
        assert store.device_stored_bytes("dev1") == dev1_bytes
        assert store.all_stored_bytes() == dev1_bytes + dev2_bytes

        # Unlimited (0) allows uploads freely.
        res = store.begin("dev1", "dictation", "up_ok", {"files": 1, "bytes": 4096})
        assert res == {"received": {}, "done": []}
        store.abort("dev1", "dictation", "up_ok")

        # Per-client quota: dev1 already holds dev1_bytes; allow +2000, reject +2001.
        limits["device"] = dev1_bytes + 2000
        with pytest.raises(RuntimeError, match="storage limit on the host"):
            store.begin("dev1", "dictation", "too_big", {"files": 1, "bytes": 2001})
        # Rejected fresh upload must not leave staging directories behind.
        assert store.staged_usage("dev1") == (0, 0)

        # Attached recovered owner bytes also count toward dev1's device quota.
        orphan_bytes = _import_client_dictation(
            dict_kind, tmp_path, "rec_old", {"id": "old_dev", "name": "Old Laptop"}
        )
        owners_map["dev1"] = ["dev1", "old_dev"]
        assert store.device_stored_bytes("dev1") == dev1_bytes + orphan_bytes
        with pytest.raises(RuntimeError, match="storage limit on the host"):
            store.begin("dev1", "dictation", "after_attach", {"files": 1, "bytes": 100})
        owners_map.pop("dev1", None)

        # Host-wide total quota across all clients.
        limits["device"] = 0
        total_stored = store.all_stored_bytes()
        limits["total"] = total_stored + 3000
        with pytest.raises(RuntimeError, match="client storage limit is full"):
            store.begin("dev2", "dictation", "host_full", {"files": 1, "bytes": 3001})
        assert store.staged_usage("dev2") == (0, 0)

        # Resumed upload of the same record must NOT double-count already staged bytes!
        payload_part1 = b"a" * 1500
        payload_full = payload_part1 + b"b" * 1000
        sha_full = hashlib.sha256(payload_full).hexdigest()
        manifest_bytes = json.dumps({"kind": "dictation"}).encode("utf-8")
        sha_manifest = hashlib.sha256(manifest_bytes).hexdigest()
        record_total = len(payload_full) + len(manifest_bytes)

        limits["total"] = total_stored + record_total
        limits["device"] = dev2_bytes + record_total

        store.begin("dev2", "dictation", "resumable", {"files": 2, "bytes": record_total})
        put1 = store.put(
            "dev2",
            "dictation",
            "resumable",
            {"name": "audio/clip.wav", "size": len(payload_full), "sha256": sha_full, "offset": 0},
            payload_part1,
        )
        assert put1 == {"received": 1500, "done": False}
        assert store.staged_usage("dev2")[0] == 1

        # Re-beginning the exact same interrupted upload succeeds within tight quota.
        resumed = store.begin(
            "dev2", "dictation", "resumable", {"files": 2, "bytes": record_total}
        )
        assert resumed["received"] == {"audio/clip.wav": 1500}

        # Concurrent second upload on dev2 sees the staged upload and exceeds quota.
        with pytest.raises(RuntimeError, match="storage limit on the host"):
            store.begin("dev2", "dictation", "concurrent_extra", {"files": 1, "bytes": 1200})

        # Completing the resumed upload and re-calling begin with still_needed == 0 succeeds.
        store.put(
            "dev2",
            "dictation",
            "resumable",
            {
                "name": "audio/clip.wav",
                "size": len(payload_full),
                "sha256": sha_full,
                "offset": 1500,
            },
            b"b" * 1000,
        )
        store.put(
            "dev2",
            "dictation",
            "resumable",
            {
                "name": MANIFEST,
                "size": len(manifest_bytes),
                "sha256": sha_manifest,
                "offset": 0,
            },
            manifest_bytes,
        )
        done_begin = store.begin(
            "dev2", "dictation", "resumable", {"files": 2, "bytes": record_total}
        )
        assert set(done_begin["done"]) == {"audio/clip.wav", MANIFEST}
    finally:
        db.close()


def test_clean_temporary_respects_age_and_skips_symlinks(tmp_path):
    db = DatabaseManager(db_path=str(tmp_path / "temp.db"))
    dict_kind = DictationRecords(str(tmp_path / "recordings"), database=db)
    store = HostRecordStore(
        str(tmp_path / "remote_records"),
        {"dictation": dict_kind},
    )
    try:
        _import_client_dictation(dict_kind, tmp_path, "rec1", {"id": "dev1", "name": "Laptop"})
        # Create an active export and two staged uploads (one old, one recent).
        store.open("dev1", "dictation", "rec1")
        store.begin("dev1", "dictation", "old_up", {"files": 1, "bytes": 128})
        store.begin("dev2", "dictation", "new_up", {"files": 1, "bytes": 256})

        old_dir = Path(store.root) / "staging" / "dev1" / "dictation-old_up"
        old_time = time.time() - 7200
        os.utime(old_dir, (old_time, old_time))

        # Plant a symlink pointing outside store.root to ensure symlinks are never traversed.
        outside = tmp_path / "outside_secret"
        outside.mkdir()
        secret_file = outside / "keep.txt"
        secret_file.write_bytes(b"do-not-delete" * 100)
        symlink_dir = Path(store.root) / "staging" / "dev1" / "symlink-trap"
        try:
            os.symlink(outside, symlink_dir)
            has_symlink = True
        except OSError:
            has_symlink = False

        assert store.staged_usage()[0] == 2
        assert store.exports_usage()[0] == 1

        # Age-filtered cleanup removes only old_up; keeps new_up and recent export.
        partial = store.clean_temporary(max_staging_age_s=3600.0, max_export_age_s=3600.0)
        assert partial["removed_dirs"] == 1
        assert partial["freed_bytes"] > 0
        assert not old_dir.exists()
        assert store.staged_usage("dev2")[0] == 1
        assert store.exports_usage("dev1")[0] == 1

        if has_symlink:
            os.unlink(symlink_dir)

        # Immediate cleanup (0.0) removes all remaining staging & export directories and empty device dirs.
        expected_remaining = store.staged_usage()[1] + store.exports_usage()[1]
        full = store.clean_temporary()
        assert full["removed_dirs"] == 2
        assert full["freed_bytes"] == expected_remaining
        assert store.staged_usage() == (0, 0)
        assert store.exports_usage() == (0, 0)
        assert not (Path(store.root) / "staging" / "dev2").exists()
        assert secret_file.exists()
    finally:
        db.close()


# ---- 3. Storage Inspector & RemoteEngineService Integration ----


def test_storage_inspector_module_is_pure_python_without_gui_imports():
    source = Path(storage_inspector.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    assert not any(name.startswith(("PyQt", "PySide", "ui_")) for name in imported)


def test_host_storage_snapshot_separates_client_and_host_data_and_tracks_live_and_orphans(
    tmp_path, monkeypatch
):
    host_root = tmp_path / "host_env"
    host_root.mkdir(parents=True, exist_ok=True)
    db_path = host_root / "openwhisper.db"
    db = DatabaseManager(db_path=str(db_path))
    repo = SqlMeetingRepository(db=db)
    recordings_dir = host_root / "recordings"
    meetings_dir = host_root / "meetings"
    captures_dir = host_root / "captures"
    records_root = host_root / "remote_records"
    invite_cache_dir = host_root / "invite_cache"
    identity_dir = host_root / "identity"

    dict_kind = DictationRecords(str(recordings_dir), database=db)
    meet_kind = MeetingRecords(str(meetings_dir), repository=repo)
    wt_kind = WalkthroughRecords(str(captures_dir))

    service = RemoteEngineService(
        lambda: None,
        identity_dir=str(identity_dir),
        records_root=str(records_root),
        bind="127.0.0.1",
        extra_record_kinds={
            "dictation": dict_kind,
            "meeting": meet_kind,
            "walkthrough": wt_kind,
        },
    )
    fake_engine = FakeEngine()
    monkeypatch.setattr(service, "_engine", lambda: fake_engine)

    conn1 = None
    conn2 = None
    try:
        service.set_keep_records(True)
        service.set_model_management(True)
        service.set_host_max_storage_gb(2)
        service.set_host_max_client_storage_gb(1)
        service.set_host_enabled(True)
        assert service.host_state()["running"] is True

        host_port = service.host_state()["port"]
        # Pair two clients ("laptop" and "studio") and an "old-tablet" that will be unpaired.
        paired_laptop = pair_with_host("127.0.0.1", host_port, service.open_pairing(), "Work Laptop")
        paired_studio = pair_with_host("127.0.0.1", host_port, service.open_pairing(), "Studio Mac")
        paired_tablet = pair_with_host("127.0.0.1", host_port, service.open_pairing(), "Old Tablet")

        # Connect Work Laptop twice (simulating dictation + meeting channels) and mark one busy.
        conn1 = RemoteConnection(
            "127.0.0.1", host_port, paired_laptop.token, paired_laptop.fingerprint
        )
        conn1.connect()
        conn2 = RemoteConnection(
            "127.0.0.1", host_port, paired_laptop.token, paired_laptop.fingerprint
        )
        conn2.connect()
        # Mark one live client entry busy on the host to verify busy aggregation.
        with service._host._lock:
            live_entries = [
                c for c in service._host._clients.values() if c.device_id == paired_laptop.device_id
            ]
            assert len(live_entries) == 2
            live_entries[0].busy = True

        # --- Populate HOST'S OWN local data (must count in host_own_bytes, NOT client_records_bytes) ---
        local_wav = _write_wav(recordings_dir / "host_own_take.wav", seconds=0.4)
        db.put_history_entry(
            TranscriptionHistory(
                id="local_hist_1",
                text="Host local note",
                timestamp=datetime.now(timezone.utc).isoformat(),
                model="parakeet-v3",
                audio_file="host_own_take.wav",
                origin_device_id=None,
            )
        )
        _local_spool, local_meeting_bytes = _create_meeting_in_repo(
            repo, db, meetings_dir, "m_local_host01", origin_id=None
        )
        local_wt_dir = _make_walkthrough_dir(captures_dir, "2026-12-01_08-00-00", title="Host Own")
        local_shot = captures_dir / "screenshots" / "2026-12-01_08-05-00.png"
        local_shot.parent.mkdir(parents=True, exist_ok=True)
        local_shot.write_bytes(PNG_BYTES)

        # --- Populate CLIENT data ---
        laptop_dev = {"id": paired_laptop.device_id, "name": "Work Laptop"}
        tablet_dev = {"id": paired_tablet.device_id, "name": "Old Tablet"}

        laptop_dict_bytes = _import_client_dictation(
            dict_kind, tmp_path, "lap_d1", laptop_dev, seconds=0.3
        )
        laptop_spool, laptop_meet_bytes = _create_meeting_in_repo(
            repo,
            db,
            meetings_dir,
            "m_client_lap01",
            origin_id=paired_laptop.device_id,
            origin_name="Work Laptop",
            seconds=0.35,
        )
        laptop_wt_bytes = _import_client_walkthrough(
            wt_kind, tmp_path, "2026-12-02_10-00-00", laptop_dev
        )

        # Stage an in-progress upload for Studio Mac.
        store = service.record_store()
        staged_payload = b"x" * 2048
        staged_sha = hashlib.sha256(staged_payload).hexdigest()
        store.begin(paired_studio.device_id, "dictation", "staged_1", {"files": 2, "bytes": 4096})
        store.put(
            paired_studio.device_id,
            "dictation",
            "staged_1",
            {"name": "audio/part.wav", "size": 3000, "sha256": staged_sha, "offset": 0},
            staged_payload,
        )

        # Populate Old Tablet records, then unpair Old Tablet WITH delete_records=False -> orphaned!
        orphan_dict_bytes = _import_client_dictation(
            dict_kind, tmp_path, "tab_d1", tablet_dev, seconds=0.2
        )
        orphan_wt_bytes = _import_client_walkthrough(
            wt_kind, tmp_path, "2026-12-03_11-00-00", tablet_dev
        )
        assert service.remove_device(paired_tablet.device_id, delete_records=False) is True

        # Populate LAN invite installer cache (2 installers + SHA256SUMS.txt).
        invite_cache_dir.mkdir(parents=True, exist_ok=True)
        inst_win = invite_cache_dir / "OpenWhisper-Client-Setup-1.0.0.exe"
        inst_mac = invite_cache_dir / "OpenWhisper-Client-1.0.0-macos-arm64.dmg"
        sums_txt = invite_cache_dir / "SHA256SUMS.txt"
        inst_win.write_bytes(b"MZ" + b"\x00" * 4000)
        inst_mac.write_bytes(b"DMG" + b"\x00" * 3000)
        sums_txt.write_text(
            f"{file_sha256(str(inst_win))}  {inst_win.name}\n",
            encoding="utf-8",
        )
        expected_cache_bytes = (
            inst_win.stat().st_size + inst_mac.stat().st_size + sums_txt.stat().st_size
        )

        # Mock disk_usage to verify low-space warning & fullness ratios deterministically.
        FakeUsage = namedtuple("usage", ["total", "used", "free"])
        # 4 GiB total free -> usable_free = 3 GiB (< 5 GiB LOW_SPACE_WARNING_BYTES -> warning True!)
        fake_total = 100 * BYTES_PER_GB
        fake_used = 96 * BYTES_PER_GB
        fake_free = 4 * BYTES_PER_GB
        monkeypatch.setattr(
            storage_inspector.shutil,
            "disk_usage",
            lambda _p: FakeUsage(fake_total, fake_used, fake_free),
        )

        snap = service.host_storage_snapshot(
            invite_cache_dir=str(invite_cache_dir),
            database_path=str(db_path),
        )

        assert snap.sharing_enabled is True
        assert snap.sharing_running is True
        assert snap.port == host_port
        assert snap.engine_label == "Fake Parakeet"
        assert snap.engine_device == "cuda"
        assert snap.engine_available is True
        assert snap.capabilities["keep_records"] is True
        assert snap.capabilities["model_management"] is True
        assert snap.paired_count == 2
        assert snap.connected_count == 1
        assert snap.busy_count == 1
        assert snap.orphaned_count == 1
        assert snap.total_client_records == 5  # 3 on laptop + 2 on orphaned tablet

        # Verify DiskCapacityInfo accounting & separation of host vs. client data.
        expected_client_stored = (
            laptop_dict_bytes
            + laptop_meet_bytes
            + laptop_wt_bytes
            + orphan_dict_bytes
            + orphan_wt_bytes
        )
        assert snap.disk.client_records_bytes == expected_client_stored
        assert snap.disk.staging_bytes > 2048
        assert snap.disk.invite_cache_bytes == expected_cache_bytes
        assert snap.disk.database_bytes >= db_path.stat().st_size
        assert snap.disk.reserve_bytes == FREE_SPACE_MARGIN
        assert snap.disk.usable_free_bytes == fake_free - FREE_SPACE_MARGIN
        assert snap.disk.usable_free_bytes < LOW_SPACE_WARNING_BYTES
        assert snap.disk.low_space_warning is True
        assert snap.disk.host_quota_bytes == 2 * BYTES_PER_GB
        assert snap.disk.client_quota_bytes == 1 * BYTES_PER_GB
        assert snap.disk.host_quota_ratio == pytest.approx(
            (expected_client_stored + snap.disk.staging_bytes) / (2 * BYTES_PER_GB)
        )
        assert snap.disk.effective_capacity_bytes == 2 * BYTES_PER_GB

        local_wt_bytes = sum(f.stat().st_size for f in local_wt_dir.iterdir() if f.is_file())
        expected_host_own = (
            local_wav.stat().st_size
            + local_meeting_bytes
            + local_wt_bytes
            + local_shot.stat().st_size
            + snap.disk.database_bytes
        )
        assert snap.disk.host_own_bytes == expected_host_own

        # Verify the 6 folder summaries.
        folders = {f.key: f for f in snap.folders}
        assert list(folders) == [
            "dictation_audio",
            "meeting_spools",
            "walkthrough_captures",
            "staging_exports",
            "invite_cache",
            "database",
        ]
        assert folders["dictation_audio"].bytes == laptop_dict_bytes + orphan_dict_bytes
        assert folders["dictation_audio"].item_count == 2
        # Client meeting spools MUST exclude host's own local_meeting_bytes!
        assert folders["meeting_spools"].bytes == laptop_meet_bytes
        assert folders["meeting_spools"].item_count == 1
        assert "local host meeting" in folders["meeting_spools"].description
        assert folders["walkthrough_captures"].bytes == laptop_wt_bytes + orphan_wt_bytes
        assert folders["walkthrough_captures"].item_count == 2
        assert folders["staging_exports"].bytes == snap.disk.staging_bytes
        assert folders["staging_exports"].item_count == 1
        assert folders["staging_exports"].cleanable is True
        # Invite cache excludes SHA256SUMS.txt from installer count (2) while summing all 3 files!
        assert folders["invite_cache"].item_count == 2
        assert folders["invite_cache"].bytes == expected_cache_bytes
        assert folders["invite_cache"].cleanable is True
        assert folders["database"].item_count == 3  # 2 remote dictations + 1 remote meeting
        assert folders["database"].cleanable is False

        # Verify paired client details.
        by_id = {c.device_id: c for c in snap.clients}
        lap = by_id[paired_laptop.device_id]
        assert lap.connected is True
        assert lap.busy is True
        assert lap.connections == 2
        assert lap.address != ""
        assert lap.orphaned is False
        assert lap.total_records == 3
        assert lap.kinds["dictation"].count == 1
        assert lap.kinds["dictation"].bytes == laptop_dict_bytes
        assert lap.kinds["meeting"].count == 1
        assert lap.kinds["meeting"].bytes == laptop_meet_bytes
        assert lap.kinds["meeting"].folder == str(laptop_spool)
        assert lap.kinds["walkthrough"].count == 1
        assert lap.kinds["walkthrough"].bytes == laptop_wt_bytes
        assert lap.quota_ratio is not None and lap.quota_ratio > 0

        stu = by_id[paired_studio.device_id]
        assert stu.connected is False
        assert stu.busy is False
        assert stu.staging_uploads == 1
        assert stu.staging_bytes == snap.disk.staging_bytes
        assert stu.primary_folder == stu.staging_folder

        # Verify orphaned client detail.
        assert len(snap.orphaned_clients) == 1
        orph = snap.orphaned_clients[0]
        assert orph.device_id == paired_tablet.device_id
        assert orph.name == "Old Tablet"
        assert orph.orphaned is True
        assert orph.total_records == 2
        assert orph.total_bytes == orphan_dict_bytes + orphan_wt_bytes

        # Recover orphaned records to Studio Mac -> orphan disappears, Studio Mac combines both!
        service.recover_device_records(paired_tablet.device_id, paired_studio.device_id)
        snap_recovered = inspect_host_storage(
            service,
            invite_cache_dir=str(invite_cache_dir),
            database_path=str(db_path),
        )
        assert snap_recovered.orphaned_count == 0
        assert snap_recovered.orphaned_clients == ()
        stu_after = {c.device_id: c for c in snap_recovered.clients}[paired_studio.device_id]
        assert paired_tablet.device_id in stu_after.record_owner_ids
        assert stu_after.total_records == 2
        assert stu_after.kinds["dictation"].bytes == orphan_dict_bytes
        assert stu_after.kinds["walkthrough"].bytes == orphan_wt_bytes
    finally:
        if conn1 is not None:
            conn1.close()
        if conn2 is not None:
            conn2.close()
        settings_manager.save_setting(SettingsKey.REMOTE_HOST_ENABLED, False)
        settings_manager.save_setting(SettingsKey.REMOTE_HOST_KEEP_RECORDS, False)
        settings_manager.save_setting(SettingsKey.REMOTE_HOST_MODEL_MANAGEMENT, False)
        settings_manager.save_setting(SettingsKey.REMOTE_HOST_MAX_STORAGE_GB, 0)
        settings_manager.save_setting(SettingsKey.REMOTE_HOST_MAX_CLIENT_STORAGE_GB, 0)
        service.shutdown()
        db.close()


# ---- 4. Service Cleanup & Orphan Deletion Guards ----


def test_service_cleanup_invite_cache_and_delete_orphaned_records(tmp_path):
    host_root = tmp_path / "cleanup_env"
    host_root.mkdir(parents=True, exist_ok=True)
    db_path = host_root / "openwhisper.db"
    db = DatabaseManager(db_path=str(db_path))
    repo = SqlMeetingRepository(db=db)
    recordings_dir = host_root / "recordings"
    meetings_dir = host_root / "meetings"
    captures_dir = host_root / "captures"
    records_root = host_root / "remote_records"
    cache_dir = host_root / "invite_cache"

    dict_kind = DictationRecords(str(recordings_dir), database=db)
    meet_kind = MeetingRecords(str(meetings_dir), repository=repo)
    wt_kind = WalkthroughRecords(str(captures_dir))

    notifications: list[str] = []
    service = RemoteEngineService(
        lambda: FakeEngine(),
        identity_dir=str(host_root / "identity"),
        records_root=str(records_root),
        bind="127.0.0.1",
        extra_record_kinds={
            "dictation": dict_kind,
            "meeting": meet_kind,
            "walkthrough": wt_kind,
        },
    )
    service.add_listener(notifications.append)
    try:
        # Pair one active client and one client to become orphaned.
        active_dev, _tok1 = service._registry.add("Active Desktop")
        orphan_dev, _tok2 = service._registry.add("Retired Laptop")

        _import_client_dictation(dict_kind, tmp_path, "act_d1", active_dev)
        _import_client_dictation(dict_kind, tmp_path, "orp_d1", orphan_dev)
        _create_meeting_in_repo(
            repo,
            db,
            meetings_dir,
            "m_orphan_0001",
            origin_id=orphan_dev["id"],
            origin_name=orphan_dev["name"],
        )
        _import_client_walkthrough(wt_kind, tmp_path, "2026-12-03_15-00-00", orphan_dev)

        # Unpair Retired Laptop keeping its records -> becomes orphaned.
        assert service.remove_device(orphan_dev["id"], delete_records=False) is True
        assert [g["id"] for g in service.recoverable_record_owners()] == [orphan_dev["id"]]

        # Stage temporary upload + open export, then clean via service.clean_host_temporary_files().
        store = service.record_store()
        store.begin(active_dev["id"], "dictation", "tmp_up", {"files": 1, "bytes": 512})
        store.open(active_dev["id"], "dictation", "act_d1")
        assert store.staged_usage()[0] == 1
        assert store.exports_usage()[0] == 1

        cleaned = service.clean_host_temporary_files()
        assert cleaned["removed_dirs"] == 2
        assert cleaned["freed_bytes"] > 0
        assert store.staged_usage() == (0, 0)
        assert store.exports_usage() == (0, 0)
        assert "records" in notifications

        # Populate invite cache with regular files + a subdirectory + a symlink.
        cache_dir.mkdir(parents=True, exist_ok=True)
        f1 = cache_dir / "OpenWhisper-Client-1.0.0-linux-amd64.deb"
        f2 = cache_dir / "SHA256SUMS.txt"
        f1.write_bytes(b"DEB" * 500)
        f2.write_bytes(b"checksums\n")
        nested_dir = cache_dir / "keep_subdir"
        nested_dir.mkdir()
        outside_target = tmp_path / "keep_outside.bin"
        outside_target.write_bytes(b"outside")
        try:
            os.symlink(outside_target, cache_dir / "link_outside")
        except OSError:
            pass

        expected_freed = f1.stat().st_size + f2.stat().st_size
        notifications.clear()
        cache_res = service.clear_invite_cache(cache_dir=str(cache_dir))
        assert cache_res == {"removed_files": 2, "freed_bytes": expected_freed}
        assert not f1.exists() and not f2.exists()
        assert nested_dir.exists()
        assert outside_target.exists()
        assert "state" in notifications

        # Guard: delete_orphaned_records MUST reject paired devices and unknown IDs!
        with pytest.raises(ValueError, match="not orphaned"):
            service.delete_orphaned_records(active_dev["id"])
        with pytest.raises(ValueError, match="not orphaned"):
            service.delete_orphaned_records("nonexistent_device")
        # Active device's dictation is untouched!
        assert dict_kind.summary(active_dev["id"])["count"] == 1

        # Deleting the real orphaned owner removes all 3 records (dictation + meeting + walkthrough).
        notifications.clear()
        deleted_count = service.delete_orphaned_records(orphan_dev["id"])
        assert deleted_count == 3
        assert "records" in notifications
        assert service.recoverable_record_owners() == []
        assert dict_kind.summary(orphan_dev["id"]) == {"count": 0, "bytes": 0}
        assert meet_kind.summary(orphan_dev["id"]) == {"count": 0, "bytes": 0}
        assert wt_kind.summary(orphan_dev["id"]) == {"count": 0, "bytes": 0}

        # Subsequent delete on the already-deleted orphan raises ValueError.
        with pytest.raises(ValueError, match="not orphaned"):
            service.delete_orphaned_records(orphan_dev["id"])
    finally:
        service.shutdown()
        db.close()
