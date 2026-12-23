"""A host tells paired computers when its engine changes, and says what it shares.

On the Arch laptop in the report, DESKTOP-LS3A1VL paired while the host ran
Parakeet; the host moved to Whisper turbo on the GPU and nothing told the
client until its next request. The host now closes idle connections still
on the old engine, which the client's link watch notices and reconnects
from, and the share line names the compute type like the main window.
Real TLS WebSockets on 127.0.0.1; only the engine is fake.
"""
# Pytest resolves the imported fixtures by name in test parameters.
# ruff: noqa: F811
from __future__ import annotations

import threading
from types import SimpleNamespace

import numpy as np
import pytest

from services.remote_asr import protocol
from services.remote_asr.client import RemoteConnection, RemoteEngineError, pair_with_host
from services.remote_asr.engines import HostEngine, SpeechWorkerEngine, WhisperEngine
from tests.fakes.remote import (  # noqa: F401
    _wait_for,
    host,
    identity,
    no_real_tailscale,
    store,
)


class SwitchableEngine(HostEngine):
    def __init__(self):
        self.model = "parakeet-v3"
        self.release = threading.Event()
        self.release.set()
        self.started = threading.Event()

    @property
    def identity(self):
        return ("fake", self.model)

    def describe(self):
        return {"family": "fake", "model": self.model, "label": self.model,
                "device": "cuda", "streaming": False, "available": True, "status": "ready"}

    def transcribe(self, audio, language):
        self.started.set()
        self.release.wait(5)
        return {"text": "ok", "segments": []}


@pytest.fixture
def engine():
    return SwitchableEngine()


def _connected(host) -> RemoteConnection:
    result = pair_with_host("127.0.0.1", host.port, host.open_pairing(), "DESKTOP-LS3A1VL")
    connection = RemoteConnection("127.0.0.1", host.port, result.token, result.fingerprint)
    connection.connect()
    assert _wait_for(lambda: len(host.connected_clients()) == 1)
    return connection


def _tone():
    return (0.1 * np.sin(np.arange(16000, dtype=np.float32) / 8)).astype(np.float32)


def test_an_idle_client_is_told_the_engine_changed(host, engine):
    connection = _connected(host)
    try:
        assert host.engine_changed() == 0  # same engine: nothing to say

        engine.model = "turbo"
        assert host.engine_changed() == 1

        assert _wait_for(lambda: not connection.alive)
        assert connection.closed_for_engine_change
    finally:
        connection.close()


def test_the_reason_is_known_while_the_socket_is_still_closing():
    """The link check reads the reason as soon as the connection isn't alive,
    which is before the TCP connection ends and ``close_code`` is set."""
    from websockets.client import ClientProtocol
    from websockets.frames import Close, Frame, Opcode
    from websockets.protocol import State
    from websockets.uri import parse_uri

    websocket = ClientProtocol(parse_uri("wss://127.0.0.1:47821/"), state=State.OPEN)
    connection = RemoteConnection("127.0.0.1", 47821, "token", "fingerprint")
    connection._ws = SimpleNamespace(protocol=websocket)
    assert connection.alive and not connection.closed_for_engine_change

    reason = Close(protocol.CLOSE_ENGINE_CHANGED, "engine changed").serialize()
    websocket.receive_data(Frame(Opcode.CLOSE, reason).serialize(mask=False))

    assert websocket.state is State.CLOSING and websocket.close_code is None
    assert not connection.alive
    assert connection.closed_for_engine_change


@pytest.mark.parametrize("phase", ["before_registration", "before_ready"])
def test_engine_change_during_handshake_never_leaves_a_stale_client(
    host, engine, monkeypatch, phase
):
    paired = pair_with_host("127.0.0.1", host.port, host.open_pairing(), "laptop")
    changed = []
    if phase == "before_registration":
        original = host._model_list

        def change_before_registration():
            engine.model = "turbo"
            changed.append(host.engine_changed())
            return original()

        monkeypatch.setattr(host, "_model_list", change_before_registration)
    else:
        original_send = host._send

        def change_before_ready(ws, message):
            if message.get("type") == "ready":
                engine.model = "turbo"
                changed.append(host.engine_changed())
            original_send(ws, message)

        monkeypatch.setattr(host, "_send", change_before_ready)
    connection = RemoteConnection(
        "127.0.0.1", host.port, paired.token, paired.fingerprint
    )
    try:
        with pytest.raises(RemoteEngineError, match="closed"):
            connection.connect()
        expected = 0 if phase == "before_registration" else 1
        assert _wait_for(lambda: changed == [expected])
        assert _wait_for(lambda: not host.connected_clients())
    finally:
        connection.close()


def test_a_reconnect_hands_the_client_the_new_engine(host, engine):
    connection = _connected(host)
    engine.model = "turbo"
    host.engine_changed()
    assert _wait_for(lambda: not connection.alive)
    connection.close()

    again = _connected(host)
    try:
        assert again.ready["engine"]["model"] == "turbo"
    finally:
        again.close()


def test_a_client_in_the_middle_of_a_request_keeps_its_connection(host, engine):
    connection = _connected(host)
    engine.release.clear()
    replies = []
    worker = threading.Thread(
        target=lambda: replies.append(connection.request("transcribe", audio=_tone())),
        daemon=True,
    )
    try:
        worker.start()
        assert engine.started.wait(3)
        engine.model = "turbo"

        assert host.engine_changed() == 0

        engine.release.set()
        worker.join(5)
        assert replies and replies[0]["text"] == "ok"
    finally:
        engine.release.set()
        connection.close()


def test_the_client_says_the_host_switched_rather_than_stopped(monkeypatch):
    from transcriber.remote_backend import RemoteSpeechBackend

    backend = RemoteSpeechBackend()
    closed = []
    backend._process = SimpleNamespace(
        alive=False, closed_for_engine_change=True, where="jed:47821",
        close=lambda: closed.append(True),
    )
    backend.host_name = "jed"

    assert backend.check_link()

    assert backend.last_error == "jed switched engines. Reconnecting..."
    assert closed


def test_whisper_identity_counts_the_device_and_compute_type():
    backend = SimpleNamespace(last_loaded_model="turbo", model_name="turbo", device="cpu",
                              compute_type="int8", is_available=lambda: True,
                              device_info="turbo | cpu (int8)")
    engine = WhisperEngine(backend)
    on_cpu = engine.identity

    backend.device, backend.compute_type = "cuda", "int8_float32"

    assert engine.identity != on_cpu
    assert engine.describe()["compute_type"] == "int8_float32"


def test_worker_identity_counts_the_device():
    backend = SimpleNamespace(backend_id="parakeet", model_name="parakeet-v3", device="cpu")
    engine = SpeechWorkerEngine(backend)
    on_cpu = engine.identity

    backend.device = "cuda"

    assert engine.identity != on_cpu


def test_share_line_names_the_compute_type():
    from ui_qt.dialogs.settings_remote import _engine_phrase

    assert _engine_phrase({"label": "Whisper turbo", "device": "cuda",
                           "compute_type": "int8_float32"}) == "Whisper turbo on cuda (int8_float32)"
    # Engines without one (and hosts from before) read as they did.
    assert _engine_phrase({"label": "Parakeet v3", "device": "cpu"}) == "Parakeet v3 on cpu"


def test_service_refreshes_the_page_and_pushes_the_change(tmp_path, monkeypatch):
    from services.remote_asr.service import RemoteEngineService

    service = RemoteEngineService(lambda: None, identity_dir=str(tmp_path / "id"), bind="127.0.0.1")
    heard = []
    service.add_listener(heard.append)
    pushed = threading.Event()
    service._host = SimpleNamespace(running=True, engine_changed=pushed.set)

    service.engine_changed()

    assert heard == ["engine"]
    assert pushed.wait(2)


def test_host_state_labels_a_vpn_address(tmp_path, monkeypatch):
    from services.system import lan_address
    from services.remote_asr.service import RemoteEngineService

    service = RemoteEngineService(lambda: None, identity_dir=str(tmp_path / "id"), bind="127.0.0.1")
    service._host = SimpleNamespace(
        running=True, port=47821, identity=SimpleNamespace(fingerprint="AB"),
        pairing_status=lambda: None, connected_clients=lambda: [],
        registry=SimpleNamespace(list=lambda: []),
        pending_request=lambda: None, discovery=SimpleNamespace(error=""),
    )
    service._engine = lambda: SimpleNamespace(describe=lambda: {})
    monkeypatch.setattr(
        lan_address, "best_lan_address",
        lambda: lan_address.LocalAddress("10.2.0.2", "proton0", lan_address.VPN),
    )

    state = service.host_state()

    assert (state["address"], state["address_kind"]) == ("10.2.0.2", "vpn")
    # And it isn't handed to clients as a LAN address to fall back on.
    assert "10.2.0.2" not in service._host_addresses()
