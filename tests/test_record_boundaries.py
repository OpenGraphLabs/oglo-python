"""Recording boundary regressions. Real storage, simulated USB and measurement clock."""

import json
import struct
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest

import fake_serial
import oglo
from fake_serial import CFG_V6, tagged_burst
from oglo import _device, _record, _stream, _usb
from oglo._device import DeviceError
from oglo._record import RecordError
from test_record_replay import _RecordingClock, glove


@pytest.fixture
def rig(monkeypatch):
    clock = _RecordingClock()
    for module in (fake_serial, _device, _record, _stream, _usb):
        monkeypatch.setattr(module, "time", clock)
    with glove(dict(CFG_V6, fw_rev="0.9.25"), n=4, hz=250) as g:
        g._t._s.chunk = 8192
        yield g, g._t._s, clock


@pytest.mark.parametrize("preview", [False, True])
def test_slow_marker_is_written_before_streaming_and_outside_capture_clocks(
        tmp_path, rig, monkeypatch, preview):
    g, serial, clock = rig
    if preview:
        g.start()
        g._t.dropped.tactile = 17
    write = _record._atomic_text
    marker = []

    def slow_marker(path, text):
        if path.name == "meta.json" and json.loads(text)["stop_reason"] == "recording":
            marker.append((g._started, serial._streaming))
            clock.sleep(6)  # longer than the recording stall timeout
        return write(path, text)

    monkeypatch.setattr(_record, "_atomic_text", slow_marker)
    episode = oglo.replay(oglo.record(tmp_path, seconds=0.25, glove=g))
    assert marker == [(False, False)]
    assert episode.meta["complete"] and g._started
    assert episode.meta["ended_monotonic"] - episode.meta["started_monotonic"] == pytest.approx(0.25)
    assert episode.meta["dropped_start"]["wire_tactile"] == (17 if preview else 0)
    assert not any(episode.meta["dropped"].values())


@pytest.mark.parametrize("preview", [False, True])
def test_marker_error_leaves_no_empty_episode_and_restores_prior_stream(
        tmp_path, rig, monkeypatch, preview):
    g, serial, _ = rig
    if preview:
        g.start()

    def fail(*args):
        raise OSError("marker I/O failed")

    monkeypatch.setattr(_record, "_atomic_text", fail)
    with pytest.raises(OSError, match="marker I/O failed"):
        oglo.record(tmp_path, seconds=0.1, glove=g)
    assert not list(tmp_path.iterdir())
    assert g._started == serial._streaming == preview
    assert g._recording_owner is None


@pytest.mark.parametrize("owned", [False, True])
@pytest.mark.parametrize("failure", ["stop", "drain", "status"])
def test_stop_failure_preserves_every_accepted_row(tmp_path, rig, monkeypatch, owned, failure):
    g, serial, _ = rig
    monkeypatch.setattr(oglo, "connect", lambda serial: g)
    method = {"stop": "stop", "drain": "drain", "status": "read_status"}[failure]
    original = getattr(g._t, method)

    def disconnect(*args, **kw):
        if "STREAM TAG ON" in serial.commands:
            raise _usb.DisconnectedError("port disappeared")
        return original(*args, **kw)

    monkeypatch.setattr(g._t, method, disconnect)
    received = {name: [] for name in ("tactile", "imu", "mag")}
    read = g.read_batch

    def track():
        batch = read()
        for name, items in batch.as_dict().items():
            received[name].extend(item.seq for item in items)
        return batch

    monkeypatch.setattr(g, "read_batch", track)
    with pytest.raises(RecordError, match="port disappeared") as error:
        oglo.record(tmp_path, seconds=0.25, glove=None if owned else g)
    episode = oglo.replay(error.value.partial_episode)
    assert not episode.meta["complete"] and episode.meta["stop_reason"] == "status_error"
    assert "port disappeared" in episode.meta["error"]
    for name, expected in received.items():
        assert expected and episode.arrays(name)["seq"].tolist() == expected


@pytest.mark.parametrize("owned", [False, True])
def test_no_restart_between_final_status_and_publication(tmp_path, rig, monkeypatch, owned):
    g, serial, _ = rig
    monkeypatch.setattr(oglo, "connect", lambda serial: g)
    write = _record.Recorder.write
    during_write = []

    def log(rec, **kw):
        during_write.append((g._started, serial._streaming, list(serial.commands)))
        return write(rec, **kw)

    monkeypatch.setattr(_record.Recorder, "write", log)
    episode = oglo.replay(oglo.record(tmp_path, seconds=0.25, glove=None if owned else g))
    assert episode.summary()["complete"]
    (started, streaming, commands), = during_write
    assert not started and not streaming
    assert commands[commands.index("STREAM TAG ON"):] == [
        "STREAM TAG ON", "STREAM TAG OFF", "GET STATUS"
    ]
    assert serial.commands.count("STREAM TAG ON") == (1 if owned else 2)


@pytest.mark.parametrize("error", [False, True])
def test_keep_quiet_until_next_read_even_after_a_failed_take(tmp_path, rig, monkeypatch, error):
    g, serial, _ = rig
    if error:
        handle = serial._handle

        def drop(cmd):
            if cmd == "GET STATUS" and "STREAM TAG ON" in serial.commands:
                serial.status["tag_dropped"] += 1
            return handle(cmd)

        monkeypatch.setattr(serial, "_handle", drop)
        with pytest.raises(RecordError, match="new_tag_dropped") as exc:
            oglo.record(tmp_path, seconds=0.25, glove=g, resume_stream=False)
        path = exc.value.partial_episode
    else:
        path = oglo.record(tmp_path, seconds=0.25, glove=g, resume_stream=False)
    assert oglo.replay(path).summary()["complete"] == (not error)
    assert serial.commands.count("STREAM TAG ON") == 1
    assert not g._started and not serial._streaming
    assert g.read_batch(timeout=0.05)
    assert g._started and serial._streaming


def test_invalid_resume_request_is_rejected_before_device_access(tmp_path, monkeypatch):
    monkeypatch.setattr(oglo, "connect", lambda *_: pytest.fail("opened hardware"))
    with pytest.raises(TypeError, match="resume_stream"):
        oglo.record(tmp_path, seconds=1, resume_stream=1)


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("interrupt", [False, True])
def test_cli_reports_the_correct_saved_path_on_failure(tmp_path, monkeypatch, capsys, complete, interrupt):
    from oglo import cli
    error = KeyboardInterrupt() if interrupt else RecordError("capture failed")
    error.partial_episode = tmp_path / "ep_0001"
    if complete:
        error.published_path = error.partial_episode

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(oglo, "record", fail)
    assert cli.main(["record", str(tmp_path)]) == (130 if interrupt else 1)
    text = capsys.readouterr().err
    assert str(error.partial_episode) in text
    assert ("complete episode" if complete else "partial episode") in text
    assert ("partial episode" if complete else "complete episode") not in text


@pytest.mark.parametrize("failure", [_usb.DisconnectedError, KeyboardInterrupt])
def test_resume_failure_reports_the_already_complete_episode(tmp_path, rig, monkeypatch, failure):
    g, _, _ = rig
    start = g._t.start
    starts = 0

    def fail_after_save(**kwargs):
        nonlocal starts
        starts += 1
        if starts == 2:
            raise failure("lost preview")
        return start(**kwargs)

    monkeypatch.setattr(g._t, "start", fail_after_save)
    expected = KeyboardInterrupt if failure is KeyboardInterrupt else RecordError
    with pytest.raises(expected, match="lost preview") as error:
        oglo.record(tmp_path, seconds=0.25, glove=g)
    assert error.value.published_path == tmp_path / "ep_0001"
    assert oglo.replay(error.value.published_path).summary()["complete"]
    assert not g._started and g._recording_owner is None


@pytest.mark.parametrize("failure", ["stop", "status", "resume"])
def test_capture_error_survives_a_second_cleanup_failure(tmp_path, rig, monkeypatch, failure):
    g, serial, _ = rig
    read = g.read_batch
    seen = []
    primary = OSError("original capture failure")

    def read_then_fail():
        if seen:
            raise primary
        batch = read()
        seen.extend(item.seq for item in batch.tactile)
        return batch

    method = {"stop": "stop", "status": "read_status", "resume": "start"}[failure]
    original = getattr(g._t, method)

    def second_error(*args, **kw):
        if seen:
            raise _usb.DisconnectedError("secondary link failure")
        return original(*args, **kw)

    monkeypatch.setattr(g, "read_batch", read_then_fail)
    monkeypatch.setattr(g._t, method, second_error)
    with pytest.raises(OSError, match="original capture failure") as error:
        oglo.record(tmp_path, seconds=0.25, glove=g)
    assert error.value is primary
    episode = oglo.replay(primary.partial_episode)
    assert not episode.meta["complete"]
    assert episode.arrays("tactile")["seq"].tolist() == seen
    assert "original capture failure" in episode.meta["error"]
    if failure != "resume":
        assert "secondary link failure" in episode.meta["status_end"]["error"]


@pytest.mark.parametrize("stream", ["tactile", "imu", "mag"])
@pytest.mark.parametrize("from_thread", [False, True])
def test_old_iterators_and_preview_cannot_drain_a_recording(
        tmp_path, rig, stream, from_thread):
    g, _, _ = rig
    iterator = getattr(g, stream)()
    next(iterator)
    errors = []

    def attempt(fn):
        try:
            fn()
        except DeviceError as exc:
            errors.append(str(exc))

    with ThreadPoolExecutor(max_workers=1) as pool:
        def preview(frame):
            if errors:
                return
            for fn in (lambda: next(iterator), g.read_batch, g.status):
                if from_thread:
                    pool.submit(attempt, fn).result(timeout=2)
                else:
                    attempt(fn)

        path = oglo.record(tmp_path, seconds=0.25, glove=g, on_tactile=preview)
    # record() ignores preview callback exceptions, so assert outside it.
    assert len(errors) == 3
    assert all(("another thread" if from_thread else "preview") in msg for msg in errors)
    assert oglo.replay(path).summary()["complete"]


@pytest.mark.parametrize("stream", ["tactile", "imu", "mag"])
@pytest.mark.parametrize("boundary", ["stop", "restart", "record"])
def test_old_iterators_cannot_restart_or_consume_another_session(tmp_path, rig, stream, boundary):
    g, serial, _ = rig
    iterator = getattr(g, stream)(timeout=0.05)
    if boundary == "record":
        oglo.record(tmp_path, seconds=0.25, glove=g)
    else:
        g.stop()
        if boundary == "restart":
            g.start()
    commands = list(serial.commands)
    with pytest.raises(DeviceError, match="session changed"):
        next(iterator)
    assert serial.commands == commands
    assert g._started == (boundary != "stop")
    assert next(getattr(g, stream)(timeout=0.05)) is not None


@pytest.mark.parametrize("method", ["read_batch", "tactile"])
def test_already_waiting_reader_rechecks_ownership_before_next_poll(monkeypatch, method):
    # Stop a live reader *between* polls, when record() can acquire ownership.
    waiting, proceed = threading.Event(), threading.Event()
    with glove(n=0) as g, ThreadPoolExecutor(max_workers=1) as pool:
        def pause(_):
            waiting.set()
            if not proceed.wait(timeout=2):
                raise TimeoutError("timed out waiting for recording")
        module = _device if method == "read_batch" else _stream
        monkeypatch.setattr(module, "time", SimpleNamespace(
            sleep=pause, monotonic=module.time.monotonic, monotonic_ns=module.time.monotonic_ns))
        work = pool.submit(g.read_batch, timeout=None) if method == "read_batch" else pool.submit(
            next, g.tactile())
        try:
            assert waiting.wait(timeout=2)
            g._begin_recording()
            g._t._s.chunk = 8192
            g._t._s._out += tagged_burst(2)
            proceed.set()
            with pytest.raises(DeviceError, match="another thread"):
                work.result(timeout=2)
            assert g.read_batch().tactile[0].seq == 0
        finally:
            proceed.set()
            g._end_recording()


def test_busy_start_neither_stalls_nor_silently_restarts_during_cleanup(
        tmp_path, rig, monkeypatch):
    g, serial, clock = rig
    handle = serial._handle

    def busy(cmd):
        if cmd == "STREAM TAG ON":
            serial._out += b"#ERR tx_busy\r\n"
        else:
            handle(cmd)

    monkeypatch.setattr(serial, "_handle", busy)
    start = clock.monotonic()
    with pytest.raises(_usb.UsbError, match="tx_busy"):
        oglo.record(tmp_path, seconds=15, glove=g)
    assert clock.monotonic() - start < 1
    assert not list(tmp_path.iterdir())
    assert serial.commands.count("STREAM TAG ON") == 1
    assert not g._started
    monkeypatch.setattr(serial, "_handle", handle)
    assert oglo.replay(oglo.record(tmp_path, seconds=0.25, glove=g)).summary()["complete"]


@pytest.mark.parametrize("name", ["tag_dropped", "deadline_misses", "tag_short_writes"])
def test_counter_decrease_is_not_a_zero_delta(tmp_path, rig, monkeypatch, name):
    g, serial, _ = rig
    serial.status[name] = 9
    handle = serial._handle

    def reset(cmd):
        if cmd == "GET STATUS" and "STREAM TAG ON" in serial.commands:
            serial.status[name] = 0
            serial.status["uptime_ms"] += 500
        handle(cmd)

    monkeypatch.setattr(serial, "_handle", reset)
    with pytest.raises(RecordError, match=f"device_counter_reset={name}") as error:
        oglo.record(tmp_path, seconds=0.25, glove=g)
    episode = oglo.replay(error.value.partial_episode)
    assert episode.meta["device_counters_during_capture"][name] is None
    assert not episode.summary()["complete"]


@pytest.mark.parametrize("timestamp", [1000, 1_000_000_000])
def test_device_time_reversal_preserves_rows_but_refuses_success(tmp_path, rig, timestamp):
    g, serial, _ = rig
    data = bytearray(tagged_burst(12))
    struct.pack_into("<I", data, len(tagged_burst(4)) + 9, timestamp)
    serial._stream = bytes(data)
    serial._next_tactile_seq = 12
    with pytest.raises(RecordError, match="device_time_us") as error:
        oglo.record(tmp_path, seconds=0.25, glove=g)
    episode = oglo.replay(error.value.partial_episode)
    assert not episode.summary()["complete"]
    assert int(episode.arrays("tactile")["t_us"][4]) == timestamp


@pytest.mark.parametrize("bad", [dict(seq=7), dict(host_received_ns=0), dict(t_us=0)])
def test_malformed_adapter_row_keeps_the_replayable_prefix(tmp_path, rig, monkeypatch, bad):
    g, _, _ = rig
    read = g.read_batch

    def bad_read():
        batch = read()
        rows = list(batch.tactile)
        rows[2] = replace(rows[2], **bad)
        return replace(batch, tactile=tuple(rows))

    monkeypatch.setattr(g, "read_batch", bad_read)
    with pytest.raises(RecordError) as error:
        oglo.record(tmp_path, seconds=0.25, glove=g)
    episode = oglo.replay(error.value.partial_episode)
    assert not episode.summary()["complete"]
    assert episode.arrays("tactile")["seq"].tolist() == [0, 1]


@pytest.mark.parametrize("fault", ["counters", "fitted_mag"])
def test_inconsistent_metadata_cannot_be_published_as_complete(tmp_path, rig, monkeypatch, fault):
    g, _, _ = rig
    if fault == "counters":
        monkeypatch.setattr(type(g), "dropped", property(lambda self: {}))
    else:
        status = g.status
        monkeypatch.setattr(g, "status", lambda: replace(status(), mag_required=False))
    with pytest.raises(RecordError, match="replay validation") as error:
        oglo.record(tmp_path, seconds=0.25, glove=g)
    episode = oglo.replay(error.value.partial_episode)
    assert not episode.summary()["complete"]
    assert episode.meta["counts"]["tactile"] > 0


def test_direct_recorder_cannot_publish_tactile_alone_as_complete(tmp_path, rig):
    g, _, _ = rig
    rec = _record.Recorder(g, tmp_path / "ep_0001")
    rec.add_tactile(next(g.tactile()))
    with pytest.raises(RecordError, match="missing a required fitted stream") as error:
        rec.write()
    partial = oglo.replay(error.value.partial_episode)
    assert not partial.summary()["complete"]
    assert partial.arrays("tactile")["seq"].tolist() == [0]
