import pytest
import os
import wave
import numpy as np
from datetime import datetime
from unittest.mock import patch

from services.audio.recorder import AudioRecorder
from services.audio.wav_metadata import read_bext_origination, read_info_icrd, read_info_isft
from config import config


class TestAudioRecorder:
    @pytest.fixture(autouse=True)
    def _setup(self, tmp_path):
        self.temp_dir = str(tmp_path)
        self.test_audio_file = os.path.join(self.temp_dir, "test_audio.wav")

        # Mock sounddevice to avoid actual audio hardware
        self.sd_patcher = patch('services.audio.recorder.sd.InputStream')
        self.mock_sd_stream = self.sd_patcher.start()

        self.recorder = AudioRecorder()

    @pytest.fixture(autouse=True)
    def _teardown(self):
        yield
        self.sd_patcher.stop()

        if os.path.exists(self.test_audio_file):
            os.remove(self.test_audio_file)

        if hasattr(self.recorder, 'cleanup'):
            self.recorder.cleanup()

    def test_initialization(self):
        assert not self.recorder.is_recording
        assert not self.recorder.has_recording_data()
        assert self.recorder.chunk == config.CHUNK_SIZE
        assert self.recorder.channels == config.CHANNELS
        assert self.recorder.rate == config.SAMPLE_RATE
        assert self.recorder.dtype == config.AUDIO_FORMAT

    def test_start_recording(self):
        result = self.recorder.start_recording()
        assert result
        assert self.recorder.is_recording
        assert not self.recorder.has_recording_data()

    def test_start_recording_already_recording(self):
        self.recorder.is_recording = True
        result = self.recorder.start_recording()
        assert not result

    def test_start_recording_fails_when_stream_cannot_open(self):
        """Start must fail before Recording if the input stream cannot open."""
        self.mock_sd_stream.side_effect = Exception("Error querying device -1")
        result = self.recorder.start_recording()
        assert not result
        assert not self.recorder.is_recording
        assert self.recorder.last_start_error == "No audio device available"
        assert self.recorder.stream is None

    def test_stop_recording(self):
        self.recorder.start_recording()

        result = self.recorder.stop_recording()
        assert result
        # Note: is_recording may still be True briefly during post-roll

    def test_stop_recording_not_recording(self):
        result = self.recorder.stop_recording()
        assert not result

    def test_has_recording_data(self):
        assert not self.recorder.has_recording_data()

        audio = np.arange(16, dtype=np.int16)
        self._feed(audio)
        assert self.recorder.has_recording_data()

    def test_clear_recording_data(self):
        audio = np.arange(16, dtype=np.int16)
        self._feed(audio)

        self.recorder.clear_recording_data()
        assert not self.recorder.has_recording_data()

    def test_get_recording_duration(self):
        assert self.recorder.get_recording_duration() == 0.0

        audio = np.arange(1000, dtype=np.int16)
        self._feed(audio)
        expected_duration = len(audio) / config.SAMPLE_RATE
        assert self.recorder.get_recording_duration() == expected_duration

    def test_save_recording_no_data(self):
        result = self.recorder.save_recording(self.test_audio_file)
        assert not result
        assert not os.path.exists(self.test_audio_file)

    def test_save_recording_with_data(self):
        audio = np.arange(500, dtype=np.int16)
        self._feed(audio)
        when = datetime(2026, 9, 19, 13, 5, 7)

        with patch("services.audio.recorder.datetime") as mock_datetime:
            mock_datetime.now.return_value = when
            result = self.recorder.save_recording(self.test_audio_file)

        assert result
        assert os.path.exists(self.test_audio_file)

        with wave.open(self.test_audio_file, 'rb') as wf:
            assert wf.getnchannels() == config.CHANNELS
            assert wf.getframerate() == config.SAMPLE_RATE
            assert wf.getsampwidth() == np.dtype(config.AUDIO_FORMAT).itemsize
            assert wf.readframes(len(audio)) == audio.tobytes()
        assert read_info_icrd(self.test_audio_file) == "2026-09-19"
        assert read_info_isft(self.test_audio_file) == "OpenWhisper"
        assert read_bext_origination(self.test_audio_file) == (
            "2026-09-19",
            "13:05:07",
        )

    def test_capture_loss_requires_explicit_partial_save(self):
        self.recorder = AudioRecorder(output_file=self.test_audio_file)
        audio = np.arange(500, dtype=np.int16)
        self._feed(audio)
        self.recorder.dropped_frames = 128
        assert self.recorder.save_recording(self.test_audio_file) is False
        assert self.recorder.last_capture_error
        assert not os.path.exists(self.test_audio_file)
        assert self.recorder._audio_spool.path.exists()

        assert self.recorder.save_recording(
            self.test_audio_file, allow_incomplete=True
        ) is True
        with wave.open(self.test_audio_file, "rb") as wav_file:
            assert wav_file.readframes(len(audio)) == audio.tobytes()

    def test_storage_error_refuses_even_partial_save_and_keeps_journal(self):
        self.recorder = AudioRecorder(output_file=self.test_audio_file)
        self._feed(np.arange(500, dtype=np.int16))
        self.recorder._audio_spool.error = "Storage stopped writing"
        assert self.recorder.save_recording(
            self.test_audio_file, allow_incomplete=True
        ) is False
        assert self.recorder.last_capture_error == "Storage stopped writing"
        assert not os.path.exists(self.test_audio_file)
        assert self.recorder._audio_spool.path.exists()

    def test_save_recording_keeps_wav_when_metadata_stamp_fails(self):
        audio = np.arange(32, dtype=np.int16)
        self._feed(audio)

        with patch(
            "services.audio.recorder.append_origination",
            side_effect=OSError("disk full"),
        ):
            assert self.recorder.save_recording(self.test_audio_file)

        with wave.open(self.test_audio_file, "rb") as wf:
            assert wf.readframes(len(audio)) == audio.tobytes()
        assert read_info_icrd(self.test_audio_file) is None

    def test_save_recording_writes_the_tagged_wav_once(self):
        self._feed(np.arange(500, dtype=np.int16))
        native_replace, native_fsync = os.replace, os.fsync
        replaced, synced = [], []

        def counting_replace(source, target):
            replaced.append(target)
            return native_replace(source, target)

        def counting_fsync(fd):
            synced.append(fd)
            return native_fsync(fd)

        # The journal's own checkpoint is not part of the save.
        assert self.recorder._audio_spool.finish()
        with patch("os.replace", counting_replace), patch("os.fsync", counting_fsync):
            assert self.recorder.save_recording(self.test_audio_file)

        assert replaced == [self.test_audio_file]
        assert len(synced) == 1
        assert read_info_icrd(self.test_audio_file) is not None

    def test_save_recording_default_filename(self):
        audio = np.arange(32, dtype=np.int16)
        self._feed(audio)

        result = self.recorder.save_recording()

        assert result
        assert os.path.exists(config.RECORDED_AUDIO_FILE)

        if os.path.exists(config.RECORDED_AUDIO_FILE):
            os.remove(config.RECORDED_AUDIO_FILE)

    def test_audio_level_callback(self):
        callback_values = []

        def test_callback(level):
            callback_values.append(level)

        self.recorder.set_audio_level_callback(test_callback)
        assert self.recorder.audio_level_callback == test_callback

        test_data = np.array([1000, -1000, 2000, -2000], dtype=np.int16)
        self.recorder._calculate_and_report_level(test_data)

        assert len(callback_values) == 1
        assert isinstance(callback_values[0], float)
        assert callback_values[0] >= 0.0
        assert callback_values[0] <= 1.0

    def test_audio_callback(self):
        fake_audio = np.array([100, -100, 200, -200], dtype=np.int16)

        self._feed(fake_audio)

        assert self.recorder.has_recording_data()
        assert self.recorder._recorded_bytes == len(fake_audio.tobytes())
        assert self.recorder.read_recorded_bytes(0) == fake_audio.tobytes()

    def _feed(self, audio):
        if self.recorder._audio_spool is None:
            assert self.recorder.start_recording()
        self.recorder._audio_callback(audio, len(audio), None, None)
        self.recorder._audio_spool._queue.join()

    def test_recording_is_journaled_to_disk_and_streams_to_wav(self):
        recorder = AudioRecorder(output_file=self.test_audio_file)
        try:
            assert recorder.start_recording()
            audio = np.arange(256, dtype=np.int16)
            recorder._audio_callback(audio, len(audio), None, None)
            assert recorder.save_recording()
            assert recorder._audio_spool.path.read_bytes() == audio.tobytes()
            with wave.open(self.test_audio_file, "rb") as wf:
                assert wf.readframes(len(audio)) == audio.tobytes()
        finally:
            recorder.cleanup()
