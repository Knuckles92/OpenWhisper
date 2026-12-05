"""Unit and integration tests for local and Host Mode custom save directories."""
from __future__ import annotations

import json
import os
import shutil
import wave
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pytest

from meeting.persist.data_lifecycle import delete_meeting_data
from meeting.persist.repository import SqlMeetingRepository
from services import storage_paths
from services.database import DatabaseManager
from services.history_manager import HistoryManager
from services.remote_asr.service import RemoteEngineService
from services.remote_records.kinds import (
    DictationRecords,
    MeetingRecords,
    WalkthroughRecords,
)
from services.remote_records.storage_inspector import inspect_host_storage
from services.settings import SettingsKey, settings_manager
from services.walkthrough.storage import captures_root
from tests.fakes.remote import FakeEngine, no_real_tailscale  # noqa: F401

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x33" * 64


def _write_wav(path: Path, seconds: float = 0.25, rate: int = 16000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    samples = (0.1 * np.sin(np.arange(int(seconds * rate)) / 8) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples.tobytes())
    return path


def _make_walkthrough(root: Path, record_id: str, title: str = "Guide") -> Path:
    folder = root / record_id
    folder.mkdir(parents=True, exist_ok=True)
    manifest = {
        "version": 1,
        "started_at": "2026-12-03T10:00:00",
        "duration_s": 12.0,
        "number": 1,
        "sections": [{"text": "Do step one.", "shot": "shot-1.png", "kept_at_s": 1.0, "notes": []}],
    }
    (folder / "walkthrough.json").write_text(json.dumps(manifest), encoding="utf-8")
    (folder / "walkthrough.md").write_text(f"# {title}\n\nDo step one.\n", encoding="utf-8")
    (folder / "walkthrough.pdf").write_bytes(b"%PDF-1.4\n%ok\n")
    (folder / "shot-1.png").write_bytes(PNG_BYTES)
    return folder


def _import_client_dictation(
    dict_kind: DictationRecords,
    tmp_path: Path,
    rid: str,
    dev: dict,
) -> int:
    stage = tmp_path / f"stage-dict-{rid}"
    wav = _write_wav(stage / "audio" / f"{rid}.wav")
    size = wav.stat().st_size
    now = datetime.now(timezone.utc).isoformat()
    record = {
        "kind": "dictation",
        "format": 1,
        "entry": {
            "id": rid,
            "text": f"Dictation {rid}",
            "raw_text": f"Dictation {rid}",
            "timestamp": now,
            "model": "parakeet-v3",
            "transcription_time": 0.1,
            "audio_duration": 0.25,
            "file_size": size,
            "cleanup_provider": None,
            "cleanup_model": None,
            "source_name": None,
            "title": None,
        },
        "entry_ext": {},
        "audio": f"audio/{rid}.wav",
    }
    dict_kind.import_record(rid, str(stage), record, dev)
    return size


def _import_client_meeting(
    meet_kind: MeetingRecords,
    tmp_path: Path,
    rid: str,
    dev: dict,
) -> None:
    stage = tmp_path / f"stage-meet-{rid}"
    wav = _write_wav(stage / "audio" / "mic_00000.wav")
    now = datetime.now(timezone.utc).isoformat()
    record = {
        "kind": "meeting",
        "format": 1,
        "update": False,
        "session": {
            "id": rid,
            "title": f"Meeting {rid}",
            "status": "ended",
            "started_at": now,
            "ended_at": now,
            "paused_total_s": 0.0,
            "cloud_enabled": False,
            "asr_model": "parakeet-v3",
            "state_json": json.dumps({"title": f"Meeting {rid}"}),
        },
        "chunks": [
            {
                "id": 1,
                "channel": "mic",
                "seq": 0,
                "file_path": "mic_00000.wav",
                "start_s": 0.0,
                "duration_s": 0.25,
                "sample_rate": 16000,
                "asr_status": "done",
            }
        ],
        "segments": [],
        "participants": [],
        "state_items": [],
        "questions": [],
        "events": [],
        "files": {"audio/mic_00000.wav": wav.stat().st_size},
    }
    meet_kind.import_record(rid, str(stage), record, dev)


def _import_client_walkthrough(
    wt_kind: WalkthroughRecords,
    tmp_path: Path,
    rid: str,
    dev: dict,
) -> None:
    src_root = tmp_path / f"wt-src-{rid}"
    _make_walkthrough(src_root, rid)
    bundle = WalkthroughRecords(str(src_root)).bundle(None, rid)
    stage = tmp_path / f"wt-stage-{rid}"
    for rel_name, file_path in bundle.files.items():
        dst = stage / Path(*rel_name.split("/"))
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(file_path, dst)
    wt_kind.import_record(rid, str(stage), bundle.record, dev)


def test_validate_directory_path_rejects_invalid_and_files(tmp_path):
    assert storage_paths.validate_directory_path("", allow_empty=True) == ""
    with pytest.raises(ValueError):
        storage_paths.validate_directory_path("", allow_empty=False)
    with pytest.raises(ValueError):
        storage_paths.validate_directory_path("relative/folder")
    with pytest.raises(ValueError):
        storage_paths.validate_directory_path(str(tmp_path / "bad\x00dir"))

    a_file = tmp_path / "not_a_dir.txt"
    a_file.write_text("hi", encoding="utf-8")
    with pytest.raises(ValueError):
        storage_paths.validate_directory_path(str(a_file))

    valid = tmp_path / "good_dir"
    assert storage_paths.ensure_writable_directory(str(valid)) == os.path.abspath(str(valid))
    assert valid.is_dir()


def test_local_save_directory_hierarchy_and_overrides(tmp_path):
    # Default points under data_root (conftest isolates to tmp_path)
    assert storage_paths.save_directory() == ""
    assert storage_paths.same_path(storage_paths.recordings_dir(), storage_paths.default_recordings_dir())
    assert storage_paths.same_path(storage_paths.meetings_dir(), storage_paths.default_meetings_dir())
    assert storage_paths.same_path(str(captures_root()), storage_paths.default_captures_dir())

    # Setting main SAVE_DIRECTORY redirects all three categories
    main_dir = tmp_path / "MyOpenWhisper"
    storage_paths.apply_local_save_directory(str(main_dir))
    assert storage_paths.same_path(storage_paths.recordings_dir(), str(main_dir / "recordings"))
    assert storage_paths.same_path(storage_paths.meetings_dir(), str(main_dir / "meetings"))
    assert storage_paths.same_path(str(captures_root()), str(main_dir / "captures"))

    # Individual category override wins over main SAVE_DIRECTORY
    custom_rec = tmp_path / "OnlyRecordings"
    storage_paths.apply_local_category_directory("recordings", str(custom_rec))
    assert storage_paths.same_path(storage_paths.recordings_dir(), str(custom_rec))
    assert storage_paths.same_path(storage_paths.meetings_dir(), str(main_dir / "meetings"))
    assert storage_paths.same_path(str(captures_root()), str(main_dir / "captures"))

    # Resetting category override falls back to main SAVE_DIRECTORY
    storage_paths.apply_local_category_directory("recordings", "")
    assert storage_paths.same_path(storage_paths.recordings_dir(), str(main_dir / "recordings"))


def test_local_save_directory_moves_and_preserves_files(tmp_path):
    db = DatabaseManager(db_path=str(tmp_path / "local.db"))
    repo = SqlMeetingRepository(db=db)

    # Seed local recording + a client file in devices/ (which must NOT be moved by local move)
    default_rec = Path(storage_paths.recordings_dir())
    default_rec.mkdir(parents=True, exist_ok=True)
    local_wav = _write_wav(default_rec / "recording_20261205_010000.wav")
    client_wav = _write_wav(default_rec / "devices" / "devA" / "client.wav")
    db.add_history_entry(
        entry_id="local-rec-1",
        text="hello",
        timestamp="2026-12-05T01:00:00",
        model="parakeet-v3",
        audio_file=local_wav.name,
    )

    # Seed local meeting
    default_meet = Path(storage_paths.meetings_dir())
    spool = default_meet / "meetlocal001"
    spool.mkdir(parents=True, exist_ok=True)
    chunk_wav = _write_wav(spool / "mic_00000.wav")
    now = datetime.now(timezone.utc).isoformat()
    repo.create_meeting(
        id="meetlocal001",
        title="Local standup",
        status="ended",
        started_at=now,
        ended_at=now,
        host_token="h",
        guest_token="g",
        spool_dir=str(spool),
        state_json="{}",
        asr_model="parakeet-v3",
    )
    repo.register_chunk(
        meeting_id="meetlocal001",
        channel="mic",
        seq=0,
        file_path=str(chunk_wav),
        start_s=0.0,
        duration_s=0.25,
        sample_rate=16000,
        asr_status="done",
    )

    # Seed local walkthrough & screenshot + client walkthrough (must NOT move)
    default_cap = Path(storage_paths.captures_dir())
    _make_walkthrough(default_cap, "2026-12-05_01-00-00")
    shot = default_cap / "screenshots" / "2026-12-05_01-00-01.png"
    shot.parent.mkdir(parents=True, exist_ok=True)
    shot.write_bytes(PNG_BYTES)
    _make_walkthrough(default_cap / "devices" / "devA", "client-wt-1")

    # Move everything to a new main save directory
    target_main = tmp_path / "CustomMain"
    res = storage_paths.apply_local_save_directory(
        str(target_main), move_existing=True, database=db, repository=repo
    )
    assert res["moved_recordings"] == 1
    assert res["moved_meetings"] == 1
    assert res["moved_captures"] == 2  # walkthrough + screenshot

    assert (target_main / "recordings" / local_wav.name).is_file()
    assert not local_wav.exists()
    assert client_wav.is_file()  # untouched

    moved_meeting = repo.get_meeting("meetlocal001")
    assert storage_paths.same_path(
        os.path.dirname(moved_meeting["spool_dir"]), str(target_main / "meetings")
    )
    assert os.path.isdir(moved_meeting["spool_dir"])
    rows = repo.export_meeting_rows("meetlocal001")
    assert os.path.isfile(rows["chunks"][0]["file_path"])
    assert storage_paths.is_same_or_inside(
        rows["chunks"][0]["file_path"], str(target_main / "meetings")
    )

    assert (target_main / "captures" / "2026-12-05_01-00-00" / "walkthrough.json").is_file()
    assert (target_main / "captures" / "screenshots" / "2026-12-05_01-00-01.png").is_file()
    assert (default_cap / "devices" / "devA" / "client-wt-1" / "walkthrough.json").is_file()

    # Now switch recordings folder WITHOUT moving existing files -> old recording stays playable!
    second_rec = tmp_path / "SecondRecordings"
    storage_paths.apply_local_category_directory(
        "recordings", str(second_rec), move_existing=False, database=db
    )
    entry = db.get_history_entry_by_id("local-rec-1")
    assert entry is not None and os.path.isabs(entry.audio_file)
    assert os.path.isfile(entry.audio_file)
    hm = HistoryManager()
    assert storage_paths.same_path(hm.recordings_folder, str(second_rec))
    assert hm.get_recording_path(entry.audio_file) == entry.audio_file

    # Moved meeting can still be cleanly deleted via delete_meeting_data
    assert delete_meeting_data(
        repo,
        "meetlocal001",
        storage_paths.meetings_dir(),
        allowed_roots=(storage_paths.default_meetings_dir(),),
    )
    assert not os.path.exists(moved_meeting["spool_dir"])
    db.close()


def test_host_main_client_folder_and_per_client_overrides(tmp_path, monkeypatch):
    root = tmp_path / "host_env"
    root.mkdir(parents=True, exist_ok=True)
    db = DatabaseManager(db_path=str(root / "openwhisper.db"))
    repo = SqlMeetingRepository(db=db)
    rec_dir = root / "recordings"
    meet_dir = root / "meetings"
    cap_dir = root / "captures"
    records_root = root / "remote_records"

    dict_kind = DictationRecords(str(rec_dir), database=db)
    meet_kind = MeetingRecords(str(meet_dir), repository=repo)
    wt_kind = WalkthroughRecords(str(cap_dir))

    service = RemoteEngineService(
        lambda: FakeEngine(),
        identity_dir=str(root / "identity"),
        records_root=str(records_root),
        bind="127.0.0.1",
        extra_record_kinds={
            "dictation": dict_kind,
            "meeting": meet_kind,
            "walkthrough": wt_kind,
        },
    )
    try:
        dev_a, _tok_a = service._registry.add("Alice Laptop")
        dev_b, _tok_b = service._registry.add("Bob Desktop")

        # Initially both store in default layout
        _import_client_dictation(dict_kind, tmp_path, "dict-a1", dev_a)
        _import_client_meeting(meet_kind, tmp_path, "meeta0000001", dev_a)
        _import_client_walkthrough(wt_kind, tmp_path, "wt-a1", dev_a)

        _import_client_dictation(dict_kind, tmp_path, "dict-b1", dev_b)
        _import_client_meeting(meet_kind, tmp_path, "meetb0000001", dev_b)
        _import_client_walkthrough(wt_kind, tmp_path, "wt-b1", dev_b)

        # 1. Set a main host save folder and move existing client files into it
        host_main = tmp_path / "HostClientHub"
        res_main = service.set_host_save_directory(str(host_main), move_existing=True)
        assert res_main["path"] == os.path.abspath(str(host_main))
        assert res_main["moved"] == {"dictations": 2, "meetings": 2, "walkthroughs": 2}

        assert (host_main / dev_a["id"] / "recordings" / "dict-a1.wav").is_file()
        assert (host_main / dev_a["id"] / "meetings" / "meeta0000001" / "mic_00000.wav").is_file()
        assert (host_main / dev_a["id"] / "captures" / "wt-a1" / "walkthrough.json").is_file()
        assert (host_main / dev_b["id"] / "recordings" / "dict-b1.wav").is_file()

        # New imports from Alice go directly into <host_main>/<dev_a>
        _import_client_dictation(dict_kind, tmp_path, "dict-a2", dev_a)
        assert (host_main / dev_a["id"] / "recordings" / "dict-a2.wav").is_file()

        # 2. Override individual save location for Bob ONLY (move Bob's files there)
        bob_custom = tmp_path / "BobSpecialDrive"
        res_bob = service.set_client_save_directory(
            dev_b["id"], str(bob_custom), move_existing=True
        )
        assert res_bob["moved"] == {"dictations": 1, "meetings": 1, "walkthroughs": 1}
        assert (bob_custom / "recordings" / "dict-b1.wav").is_file()
        assert (bob_custom / "meetings" / "meetb0000001" / "mic_00000.wav").is_file()
        assert (bob_custom / "captures" / "wt-b1" / "walkthrough.json").is_file()

        # Alice is still in host_main!
        assert (host_main / dev_a["id"] / "recordings" / "dict-a1.wav").is_file()

        # New imports from Bob land in bob_custom
        _import_client_dictation(dict_kind, tmp_path, "dict-b2", dev_b)
        assert (bob_custom / "recordings" / "dict-b2.wav").is_file()

        # 3. Changing main host save folder moves Alice (inheriting), NOT Bob (custom)!
        host_main_2 = tmp_path / "HostClientHub2"
        res_main_2 = service.set_host_save_directory(str(host_main_2), move_existing=True)
        assert res_main_2["moved"] == {"dictations": 2, "meetings": 1, "walkthroughs": 1}
        assert (host_main_2 / dev_a["id"] / "recordings" / "dict-a1.wav").is_file()
        assert (host_main_2 / dev_a["id"] / "recordings" / "dict-a2.wav").is_file()
        # Bob stayed untouched in bob_custom!
        assert (bob_custom / "recordings" / "dict-b1.wav").is_file()
        assert (bob_custom / "recordings" / "dict-b2.wav").is_file()

        # 4. Inspector accurately reports main folder, per-client custom folder, and totals
        snap = inspect_host_storage(service, database_path=str(root / "openwhisper.db"))
        assert storage_paths.same_path(snap.host_save_directory, str(host_main_2))
        by_id = {c.device_id: c for c in snap.clients}
        assert not by_id[dev_a["id"]].uses_custom_folder
        assert storage_paths.same_path(
            by_id[dev_a["id"]].primary_folder, str(host_main_2 / dev_a["id"])
        )
        assert by_id[dev_a["id"]].total_records == 4  # 2 dictations + 1 meeting + 1 walkthrough
        assert by_id[dev_b["id"]].uses_custom_folder
        assert storage_paths.same_path(by_id[dev_b["id"]].custom_folder, str(bob_custom))
        assert storage_paths.same_path(by_id[dev_b["id"]].primary_folder, str(bob_custom))
        assert by_id[dev_b["id"]].total_records == 4  # 2 dictations + 1 meeting + 1 walkthrough

        # 5. Export & delete work cleanly on custom client folder
        export_dir = tmp_path / "export_check"
        export_dir.mkdir()
        exported = dict_kind.export(dev_b["id"], "dict-b2", str(export_dir))
        assert exported and os.path.isfile(next(iter(exported.values())))
        assert dict_kind.delete(dev_b["id"], "dict-b2")
        assert not (bob_custom / "recordings" / "dict-b2.wav").exists()

        # 6. Unpairing Bob with keep records retains his custom folder so orphan stays discoverable
        service.remove_device(dev_b["id"], delete_records=False)
        snap_orphan = inspect_host_storage(service, database_path=str(root / "openwhisper.db"))
        assert len(snap_orphan.orphaned_clients) == 1
        orphan = snap_orphan.orphaned_clients[0]
        assert orphan.device_id == dev_b["id"]
        assert orphan.total_records == 3
        assert storage_paths.same_path(orphan.custom_folder, str(bob_custom))

        # Deleting orphaned records removes files and prunes custom directory entry
        service.delete_orphaned_records(dev_b["id"])
        assert dev_b["id"] not in storage_paths.host_client_directories()
        assert not (bob_custom / "recordings" / "dict-b1.wav").exists()
        assert not (bob_custom / "meetings" / "meetb0000001").exists()
        assert not (bob_custom / "captures" / "wt-b1").exists()

        # 7. Resetting main host save folder back to default moves Alice back cleanly
        res_reset = service.set_host_save_directory("", move_existing=True)
        assert res_reset["path"] == ""
        assert (rec_dir / "devices" / dev_a["id"] / "dict-a1.wav").is_file()
        assert (cap_dir / "devices" / dev_a["id"] / "wt-a1" / "walkthrough.json").is_file()
    finally:
        service.shutdown()
        db.close()
