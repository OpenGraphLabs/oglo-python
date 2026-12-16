"""Record tactile, IMU, and magnetometer streams without resampling.

Each episode contains meta.json and backend-compatible JSONL per stream, preserving timestamps,
sequence numbers, and loss counters. See `docs/04_recording.md` for the format.
"""

from __future__ import annotations

import json
import math
import os
import queue
import shutil
import threading
import time
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import asdict
from numbers import Real
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, NoReturn, Optional
from uuid import uuid4

from ._config import _fw_at_least
from ._frame import Frame, ImuSample, MagSample
from ._jsonl import (make_row, stream_filename, baseline_for, calibration_document,
                     derive_clean, validate_clock)
from ._replay import Episode, ReplayError
from ._sdk_guard import capture_session
from ._wire import classify_seq

SCHEMA = 3
_STREAM_STALL_TIMEOUT_S = 5.0


class RecordError(RuntimeError):
    pass


def _write_chunk(path: Path, rows: tuple[str, ...]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_text(path, "".join(rows))


class _ChunkWriter:
    """Bound disk latency without blocking the thread that drains USB/BLE.

    At most eight sealed blocks wait behind the one being written. Each block
    owns a copy of its rows, so a live buffer can immediately be reused. If disk
    cannot keep up even with this reserve, fail explicitly instead of blocking
    reception, growing memory without limit, or silently dropping a block.
    """

    def __init__(self) -> None:
        self._queue: queue.Queue = queue.Queue(maxsize=8)
        self._thread: Optional[threading.Thread] = None
        self._error: Optional[BaseException] = None
        self._closed = False
        self._closing = False

    def check(self) -> None:
        if self._error is not None:
            raise RecordError(f"recording storage failed: {self._error}") from self._error

    def submit(self, path: Path, rows: tuple[str, ...]) -> None:
        self.check()
        if self._closed or self._closing:
            raise RecordError("recording storage is already closed")
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="oglo-record-storage", daemon=True)
            self._thread.start()
        try:
            self._queue.put_nowait((path, rows))
        except queue.Full:
            raise RecordError("recording storage backlog is full; stopping capture") from None

    def _run(self) -> None:
        while True:
            job = self._queue.get()
            try:
                if job is None:
                    return
                if self._error is None:
                    try:
                        _write_chunk(*job)
                    except BaseException as exc:
                        self._error = exc
            finally:
                self._queue.task_done()
                del job

    def close(self, *, check: bool = True) -> None:
        # This wait belongs after capture has stopped, never in add()/read_batch().
        if not self._closed:
            if self._thread is not None:
                if not self._closing:
                    self._queue.put(None)
                    self._closing = True
                self._thread.join()
            self._closed = True
        if check:
            self.check()


def next_episode_dir(root: Path) -> Path:
    """Atomically reserve ``ep_0001``, ``ep_0002``, ... without overwriting."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    n = 1
    while True:
        candidate = root / f"ep_{n:04d}"
        try:
            candidate.mkdir()
            return candidate
        except FileExistsError:
            n += 1


class _Buffer:
    """A fixed-size batch of JSONL rows, spilled to episode-local chunks."""

    def __init__(self, work_dir: Path, name: str, info: Any, *,
                 clock_domain: str, uncertainty_ns: int, writer: _ChunkWriter, cap: int = 4096) -> None:
        if cap <= 0:
            raise ValueError("recording chunk size must be positive")
        self.n = 0
        self.cap = cap
        self.name = name
        self.info = info
        self.clock_domain = clock_domain
        self.uncertainty_ns = uncertainty_ns
        self._rows: List[str] = []
        self._chunk_count = 0
        self._work_dir = work_dir
        self._sealed = False
        self._writer = writer
        self.missing_raw = 0
        self._seq: Optional[int] = None
        self._device_us: Optional[int] = None
        self._host_ns: Optional[int] = None
        self.timeline_error: Optional[str] = None

    @property
    def live_samples(self) -> int:
        return len(self._rows)

    @property
    def chunk_count(self) -> int:
        return self._chunk_count

    def _flush(self) -> None:
        if not self._rows:
            return
        final = self._work_dir / f"chunk_{self._chunk_count:08d}.jsonl"
        self._writer.submit(final, tuple(self._rows))
        self._chunk_count += 1
        self._rows.clear()

    def add(self, seq, t_us, device_time_us, host_t, host_t_ns, host_received_ns,
            dropped, a, b=None, raw=None) -> None:
        if self._sealed:
            raise RecordError("cannot add samples after this recording was finalized")
        self._writer.check()
        row = make_row(self.name, self.info, self.n, {
            "seq": seq, "t_us": t_us, "device_time_us": device_time_us,
            "host_t": host_t, "host_t_ns": host_t_ns,
            "host_received_ns": host_received_ns, "dropped": dropped,
        }, a, b, raw, clock_domain=self.clock_domain, uncertainty_ns=self.uncertainty_ns)
        sample = row["oglo"]
        transition = classify_seq(self._seq, sample["seq"])
        # These invariants apply to partial replay too. Reject a malformed row
        # before appending it, leaving the accepted prefix intact.
        if self._seq is not None and transition.missing != sample["dropped"]:
            raise RecordError(
                f"{self.name} row {self.n} sequence transition requires "
                f"dropped={transition.missing}, got {sample['dropped']}"
            )
        if (sample["device_time_us"] & 0xFFFFFFFF) != sample["t_us"]:
            raise RecordError(f"{self.name} t_us disagrees with device_time_us")
        if (sample["host_t_ns"] != sample["host_received_ns"]
                or abs(sample["host_t"] - sample["host_t_ns"] / 1e9) > 1e-9
                or (self._host_ns is not None and sample["host_t_ns"] < self._host_ns)):
            raise RecordError(f"{self.name} row {self.n} has inconsistent host timestamps")
        line = json.dumps(row, allow_nan=False, separators=(",", ":")) + "\n"
        if self.live_samples == self.cap:
            self._flush()
        self._rows.append(line)
        # Keep anomalous wire data for diagnosis. Only a complete episode
        # promises a continuous timeline. Compare unwrapped, per-stream clocks.
        if self.timeline_error is None:
            if self._device_us is not None and sample["device_time_us"] < self._device_us:
                self.timeline_error = f"{self.name} device_time_us moved backward at row {self.n}"
            elif sample["dropped"] or transition.kind in ("duplicate", "backward"):
                self.timeline_error = f"{self.name} sequence discontinuity at row {self.n}"
        if transition.kind in ("first", "forward", "wrap"):
            self._seq = sample["seq"]
        self._device_us = sample["device_time_us"]
        self._host_ns = sample["host_t_ns"]
        if self.name != "tactile" and raw is None:
            self.missing_raw += 1
        self.n += 1

    def write_to(self, output) -> None:
        for index in range(self._chunk_count):
            with (self._work_dir / f"chunk_{index:08d}.jsonl").open(encoding="utf-8") as chunk:
                shutil.copyfileobj(chunk, output)
        output.writelines(self._rows)

    def seal(self) -> None:
        self._sealed = True

    def __len__(self) -> int:
        return self.n


class Recorder:
    """Collects samples, then writes them. Use `oglo.record()` unless you need this."""

    def __init__(self, glove: Any, path: Path, *, chunk_samples: int = 4096,
                 calibration: Optional[Dict[str, Any]] = None,
                 clock_domain: str = "local_host", uncertainty_ns: int = 500_000) -> None:
        self.glove = glove
        # Metadata describes the semantics at capture start. Reading glove.info at
        # finalization let a later RAW/CLEAN/threshold/rate change retroactively
        # relabel earlier rows. Info is frozen, but its list/dict members are not.
        self.info = deepcopy(glove.info)
        validate_clock(clock_domain, uncertainty_ns)
        self.clock_domain = clock_domain
        self.uncertainty_ns = uncertainty_ns
        self.calibration = deepcopy(calibration)
        self.baseline = baseline_for(self.info, self.calibration)
        self.dir = Path(path)
        self._work = self.dir / f".recording-{uuid4().hex}"
        chunks = self._work / "chunks"
        self._writer = _ChunkWriter()
        options = {"clock_domain": clock_domain, "uncertainty_ns": uncertainty_ns,
                   "cap": chunk_samples, "writer": self._writer}
        self._t = _Buffer(chunks / "tactile", "tactile", self.info, **options)
        self._i = _Buffer(chunks / "imu", "imu", self.info, **options)
        self._m = _Buffer(chunks / "mag", "mag", self.info, **options)
        self._started_wall: Optional[float] = None
        self._started_mono: Optional[float] = None
        self._ended_wall: Optional[float] = None
        self._ended_mono: Optional[float] = None
        self._finalized = False
        self._marker_published = False
        self.status_start: Optional[Dict[str, Any]] = None
        self.status_end: Optional[Dict[str, Any]] = None
        self.dropped_start: Optional[Dict[str, int]] = None
        self.dropped_end: Optional[Dict[str, int]] = None
        self._last_added_mono: Dict[str, Optional[float]] = {
            "tactile": None, "imu": None, "mag": None,
        }

    def add_tactile(self, f: Frame) -> None:
        self._stamp()
        self._last_added_mono["tactile"] = int(f.host_received_ns) / 1_000_000_000.0
        self._t.add(f.seq, f.t_us, f.device_time_us, f.host_t, f.host_t_ns,
                    f.host_received_ns, f.dropped, f.counts)

    def add_imu(self, s: ImuSample) -> None:
        self._stamp()
        self._last_added_mono["imu"] = int(s.host_received_ns) / 1_000_000_000.0
        self._i.add(s.seq, s.t_us, s.device_time_us, s.host_t, s.host_t_ns,
                    s.host_received_ns, s.dropped, s.accel, s.gyro, raw=s.raw)

    def add_mag(self, m: MagSample) -> None:
        self._stamp()
        self._last_added_mono["mag"] = int(m.host_received_ns) / 1_000_000_000.0
        self._m.add(m.seq, m.t_us, m.device_time_us, m.host_t, m.host_t_ns,
                    m.host_received_ns, m.dropped, m.field, raw=m.raw)

    def _stamp(self) -> None:
        self.begin_capture()

    def begin_capture(self) -> None:
        """Start the measurement clock after any blocking storage preparation."""
        if self._ended_wall is not None:
            raise RecordError("cannot add samples after the capture end was marked")
        if self._started_wall is None:
            self.prepare()
            self._started_wall = time.time()
            self._started_mono = time.monotonic()

    def prepare(self) -> None:
        """Reserve a fail-closed marker while the transport is still quiet."""
        if not self._marker_published:
            # Publish before the first row can spill into hidden disk chunks. A
            # process/power failure then leaves an explicitly incomplete episode,
            # never an unexplained directory of private implementation files.
            self.dir.mkdir(parents=True, exist_ok=True)
            marker = self._meta()
            marker.update(
                complete=False,
                stop_reason="recording",
                error="capture did not reach finalization",
            )
            _atomic_text(self.dir / "meta.json", json.dumps(marker, indent=1) + "\n")
            self._marker_published = True

    def finish_capture(self) -> None:
        """Freeze capture-end clocks before status reads and file publication."""
        if self._ended_wall is None:
            self._ended_wall = time.time()
            self._ended_mono = time.monotonic()

    @property
    def has_data(self) -> bool:
        return bool(len(self._t) or len(self._i) or len(self._m))

    def write(self, *, complete: bool = True, error: Optional[str] = None,
              stop_reason: str = "requested") -> Path:
        if not len(self._t) and not len(self._i) and not len(self._m):
            raise RecordError("nothing was captured; refusing to write an empty episode")
        if self._finalized:
            raise RecordError("this recording was already finalized")
        stage = self._work / f"publish-{uuid4().hex}"
        hidden_meta = self.dir / f".meta.json.{uuid4().hex}.stage"
        meta: Optional[Dict[str, Any]] = None
        rejection = None
        try:
            self.finish_capture()
            self._writer.close()
            self.dir.mkdir(parents=True, exist_ok=True)
            meta = self._meta()
            meta.update(
                complete=bool(complete),
                stop_reason=stop_reason,
                error=error,
            )

            # Readers may discover a reserved episode while it is being finalized.
            # A fail-closed marker is published first, and complete=true only becomes
            # visible after every JSONL file has been staged and atomically replaced.
            marker = dict(meta)
            marker.update(
                complete=False,
                stop_reason=stop_reason if not complete else "finalizing",
                error=error if not complete else "episode finalization is in progress",
            )
            _atomic_text(self.dir / "meta.json", json.dumps(marker, indent=1) + "\n")
            stage.mkdir(parents=True)
            files = []
            for name, buffer in (("tactile", self._t), ("imu", self._i), ("mag", self._m)):
                filename = stream_filename(name, self.info)
                _write_buffer_jsonl(stage / filename, buffer)
                files.append(filename)
            if self.calibration is not None:
                filename = f"tactile_{self.info.side}.calibration.json"
                document = calibration_document(self.info, self.calibration, self.baseline)
                _atomic_text(stage / filename, json.dumps(document, allow_nan=False, indent=2) + "\n")
                files.append(filename)
            if not self.info.stream_clean and self.baseline is not None:
                filename = f"tactile_{self.info.side}.jsonl"
                derive_clean(stage / stream_filename("tactile", self.info),
                             stage / filename, self.baseline, self.info.stream_thr)
                files.append(filename)
            _atomic_text(stage / "meta.json", json.dumps(meta, indent=1) + "\n")
            if complete:
                # Episode opens only metadata and calibration. Stream rows were
                # checked incrementally, so this stays bounded even for long runs.
                try:
                    Episode(stage)
                    for buffer in (self._t, self._i, self._m):
                        if buffer.timeline_error:
                            raise ReplayError(buffer.timeline_error)
                        if buffer.missing_raw:
                            raise ReplayError(f"missing raw {buffer.name} samples")
                except ReplayError as exc:
                    rejection = f"recording failed replay validation: {exc}"
                    meta.update(complete=False, stop_reason="device_health", error=rejection)
                    _atomic_text(stage / "meta.json", json.dumps(meta, indent=1) + "\n")

            # Publish data files first and the authoritative metadata last. If any
            # replace fails, the marker remains complete=false and replay cannot
            # mistake a mixed set for a complete episode.
            for name in files:
                os.replace(stage / name, self.dir / name)
            os.replace(stage / "meta.json", hidden_meta)
            shutil.rmtree(self._work)
            os.replace(hidden_meta, self.dir / "meta.json")
        except BaseException as exc:
            try:
                hidden_meta.unlink()
            except FileNotFoundError:
                pass
            failure = dict(meta or {
                "schema": SCHEMA,
                "started_wall": self._started_wall,
                "started_monotonic": self._started_mono,
                "ended_wall": self._ended_wall,
                "ended_monotonic": self._ended_mono,
                "counts": {
                    "tactile": len(self._t), "imu": len(self._i), "mag": len(self._m),
                },
            })
            detail = f"{type(exc).__name__}: {exc}"
            failure.update(
                complete=False,
                stop_reason="write_error",
                error=(f"{error}; finalization failed: {detail}" if error
                       else f"episode finalization failed: {detail}"),
            )
            try:
                _atomic_text(
                    self.dir / "meta.json", json.dumps(failure, indent=1) + "\n"
                )
            except Exception:
                pass
            try:
                setattr(exc, "partial_episode", self.dir)
            except Exception:
                pass
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            wrapped = RecordError(f"could not finalize episode {self.dir}: {detail}")
            wrapped.partial_episode = self.dir
            raise wrapped from exc

        for buffer in (self._t, self._i, self._m):
            buffer.seal()
        self._finalized = True
        if rejection is not None:
            failure = RecordError(rejection)
            failure.partial_episode = self.dir
            raise failure
        return self.dir

    def _meta(self) -> Dict[str, Any]:
        from . import __version__

        info = self.info
        status_start = self.status_start or {}
        status_end = self.status_end or {}

        def delta(name: str) -> Optional[int]:
            a, b = status_start.get(name), status_end.get(name)
            if not isinstance(a, int) or not isinstance(b, int) or b < a:
                return None
            return b - a

        dropped_start = self.dropped_start or {}
        dropped_end = self.dropped_end or {}
        dropped_during_capture = _counter_deltas(dropped_start, dropped_end)

        return {
            "schema": SCHEMA,
            "clock_domain": self.clock_domain,
            "uncertainty_ns": self.uncertainty_ns,
            "calibration": (f"tactile_{info.side}.calibration.json"
                            if self.calibration is not None else None),
            "clean_file": (f"tactile_{info.side}.jsonl"
                           if info.stream_clean or self.baseline is not None else None),
            "sdk_version": __version__,
            # Identity. A dataset that cannot say which board and which firmware
            # produced it cannot be compared with another one.
            "serial": info.serial,
            "side": info.side,
            "hw_rev": info.hw_rev,
            "fw_rev": info.fw_rev,
            "firmware_verification": deepcopy(info.firmware_verification),
            "channels": list(info.channels),
            "has_mag": info.has_mag,
            "transport": info.transport,
            # The calibration IN FORCE AT CAPTURE TIME. `stream_thr` is mutable on the
            # device, so asking the board later returns today's value, not the one
            # this data was taken under. Without it the counts cannot be interpreted.
            "stream_clean": info.stream_clean,
            "stream_thr": info.stream_thr,
            "zero_valid": info.zero_valid,
            "rate_hz": info.rate_hz,
            "imu_period_ms": info.imu_period_ms,
            # Two clocks. `t_us` counts from the board's own power-on and is unrelated
            # between gloves; `host_t` is monotonic on this machine; `started_wall` is
            # the only one that means a date. All three, because each answers a
            # question the others cannot.
            "started_wall": self._started_wall,
            "started_monotonic": self._started_mono,
            "ended_wall": self._ended_wall,
            "ended_monotonic": self._ended_mono,
            "counts": {
                "tactile": len(self._t), "imu": len(self._i), "mag": len(self._m)
            },
            # Capture-window deltas, not lifetime totals from a glove that happened
            # to be streaming before record() was called.
            "dropped": dropped_during_capture,
            "dropped_start": dropped_start,
            "dropped_end": dropped_end,
            "device_dropped_at_connect": int(getattr(info, "device_dropped", 0)),
            "status_start": self.status_start,
            "status_end": self.status_end,
            "device_counters_during_capture": {
                "tag_dropped": delta("tag_dropped"),
                "tag_short_writes": delta("tag_short_writes"),
                "deadline_misses": delta("deadline_misses"),
            },
        }


def _write_buffer_jsonl(path: Path, buffer: _Buffer) -> None:
    """Join finished chunks and the live tail without loading the whole stream."""
    with path.open("x", encoding="utf-8") as output:
        buffer.write_to(output)
        output.flush()
        os.fsync(output.fileno())


def _atomic_text(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with tmp.open("x", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


@capture_session()
def record(path: Any, seconds: Optional[float] = None, *, glove: Any = None,
           serial: Optional[str] = None, stop_event: Optional[threading.Event] = None,
           calibration: Optional[Dict[str, Any]] = None,
           clock_domain: str = "local_host", uncertainty_ns: int = 500_000,
           on_tactile: Optional[Callable[[Frame], None]] = None,
           resume_stream: bool = True) -> Path:
    """Capture an episode. Returns the directory written.

    With no `glove`, one is opened and closed for you. `seconds=None` records until
    interrupted, which is what a person at a keyboard wants; a script should pass a
    number. A ``threading.Event`` passed as ``stop_event`` allows another thread
    to request a clean stop. Its episode has ``stop_reason="cancelled"`` and may
    be shorter than ``seconds``; data-integrity checks still apply.
    If a fitted stream delivers no samples for five seconds, capture fails and
    preserves any partial data instead of waiting for the requested duration.

    USB reads the existing GET ZERO recipe automatically. Custom adapters can
    supply that recipe with ``calibration``. RAW recordings require a valid
    recipe to create the backend CLEAN file. ``clock_domain`` labels the host;
    ``uncertainty_ns`` is the adapter timing assumption, not measured accuracy.

    ``on_tactile`` observes only the newest frame in each drained batch after
    the recorder accepts all rows. It is for lossy live previews, not a second
    recording stream. Callback errors are ignored to protect capture.

    A supplied glove resumes streaming by default. Pass ``resume_stream=False``
    when no reader is ready during postprocessing. The next sample request
    will start a fresh stream.
    """
    if seconds is not None and (
        isinstance(seconds, bool)
        or not isinstance(seconds, Real)
        or not math.isfinite(float(seconds))
        or float(seconds) <= 0
    ):
        raise ValueError("seconds must be None or a finite real number greater than zero")
    if stop_event is not None and not isinstance(stop_event, threading.Event):
        raise TypeError("stop_event must be a threading.Event or None")
    if on_tactile is not None and not callable(on_tactile):
        raise TypeError("on_tactile must be callable or None")
    if not isinstance(resume_stream, bool):
        raise TypeError("resume_stream must be a boolean")
    validate_clock(clock_domain, uncertainty_ns)
    own = glove is None
    resume = resume_stream and not own
    if own:
        from . import connect

        glove = connect(serial)
    rec = None
    recording_guard = False
    try:
        begin_recording = getattr(glove, "_begin_recording", None)
        if begin_recording is not None:
            begin_recording()
            recording_guard = True
        # A preview may already be streaming. Keep it quiet through preflight,
        # directory creation and the initial durable marker, then resume without
        # resetting its lifetime loss counters. Idle gloves start only afterwards.
        pause = getattr(glove, "_paused", None)
        live = pause is not None and getattr(glove, "_started", False)
        try:
            with pause() if live else nullcontext():
                start_status, calibration = _prepare_recording(glove, calibration)
                target = next_episode_dir(Path(path))
                rec = Recorder(glove, target, calibration=calibration,
                               clock_domain=clock_domain, uncertainty_ns=uncertainty_ns)
                rec.status_start = asdict(start_status)
                rec.prepare()
            if hasattr(glove, "start"):
                glove.start()
            # A stopped Glove resets transport counters on start.
            rec.dropped_start = dict(getattr(glove, "dropped", {}) or {})
            rec.begin_capture()
        except BaseException:
            if rec is not None:
                _discard_empty_reservation(rec.dir, rec)
            raise
        preview = getattr(glove, "_preview", nullcontext)
        add = {"tactile": rec.add_tactile, "imu": rec.add_imu, "mag": rec.add_mag}

        def drain_once() -> List[str]:
            if hasattr(glove, "read_batch"):
                ready = glove.read_batch().as_dict()
            else:
                ready = glove._drain_ready()
            for name, items in ready.items():
                fn = add[name]
                for item in items:
                    fn(item)
            if on_tactile is not None and ready["tactile"]:
                try:
                    # The preview runs inline after all rows in this batch have
                    # been accepted. It cannot consume samples from the glove.
                    with preview():
                        on_tactile(ready["tactile"][-1])
                except Exception:
                    pass
            return [name for name, items in ready.items() if items]

        deadline = None if seconds is None else time.monotonic() + seconds
        stop_reason = "duration" if seconds is not None else "requested"
        required = ("tactile", "imu") + (("mag",) if rec.info.has_mag else ())
        last_progress = {name: rec._started_mono for name in required}
        try:
            while deadline is None or time.monotonic() < deadline:
                if stop_event is not None and stop_event.is_set():
                    stop_reason = "cancelled"
                    break
                # Take everything each stream has ready, not one from each in turn.
                # One-each throttles every stream to the slowest: the IMU produces
                # twice what tactile does, so half of it would be lost to queue
                # overflow and the episode would come back with three equal counts.
                received = drain_once()
                # Poll before checking age: a descheduled host may have healthy
                # bytes waiting in the OS buffer. A silent endpoint (or just one
                # missing modality) must not leave a long/indefinite capture
                # waiting until its eventual final-status check.
                now = time.monotonic()
                for name in received:
                    last_progress[name] = now
                stalled = [
                    name for name in required
                    if now - last_progress[name] > _STREAM_STALL_TIMEOUT_S
                ]
                if stalled:
                    raise RecordError(
                        "stream stalled: " + ", ".join(stalled)
                        + f"; no samples received for over {_STREAM_STALL_TIMEOUT_S:g}s"
                    )
                if not received:
                    time.sleep(0.0005)
            # A busy host can be descheduled across the deadline while USB bytes
            # accumulate. Do one final non-blocking transport read before freezing
            # the capture clock; otherwise the deadline check wins without a poll
            # and a healthy buffered tail is misreported as every modality stopping.
            drain_once()
        except KeyboardInterrupt:
            stop_reason = "keyboard_interrupt"
        except BaseException as exc:
            return _finish_recording(rec, start_status, resume=resume, stop_reason="error",
                                     capture_error=exc)
        return _finish_recording(rec, start_status, resume=resume, stop_reason=stop_reason)
    finally:
        if rec is not None:
            rec._writer.close(check=False)
        if recording_guard:
            glove._end_recording()
        if own:
            glove.close()


def _prepare_recording(glove, calibration):
    """Read a stable calibration and a healthy status before reserving an episode."""
    if calibration is None:
        read_calibration = getattr(glove, "_read_recording_calibration", None)
        if read_calibration is not None:
            calibration = read_calibration()
        elif hasattr(glove, "send"):
            reply = glove.send("GET ZERO", expect="#TZERO ", timeout=4.0)
            calibration = json.loads(reply.removeprefix("#TZERO "))
    baseline_for(glove.info, calibration)

    try:
        start_status = glove.status()
    except Exception as exc:
        raise RecordError(f"refusing to record without a readable device status: {exc}") from exc
    start_issues = _status_issues(start_status, has_mag=bool(glove.info.has_mag))
    if start_issues:
        raise RecordError(
            "refusing to record while device health is bad: " + ", ".join(start_issues)
        )
    return start_status, calibration


def _fail_recording(rec: Recorder, capture_error: Optional[BaseException], *,
                    status_error: Optional[BaseException] = None,
                    issues: Optional[List[str]] = None) -> NoReturn:
    """Preserve the accepted prefix and the original acquisition error."""
    if status_error is not None:
        rec.status_end = {"error": f"{type(status_error).__name__}: {status_error}"}
    if capture_error is not None:
        reason, failure = "error", capture_error
        message = f"{type(capture_error).__name__}: {capture_error}"
    elif status_error is not None:
        reason = "status_error"
        message = f"capture ended but final device status could not be read: {status_error}"
        failure = (status_error if isinstance(status_error, (KeyboardInterrupt, SystemExit))
                   else RecordError(message))
    else:
        reason = "device_health"
        message = "capture ended with unhealthy device state: " + ", ".join(issues or [])
        failure = RecordError(message)

    if rec.has_data:
        try:
            rec.write(complete=False, error=message, stop_reason=reason)
        except Exception as save_error:
            combined = RecordError(f"{message}; the partial episode could not be saved: {save_error}")
            combined.partial_episode = rec.dir
            raise combined from save_error
        try:
            failure.partial_episode = rec.dir
        except Exception:
            pass
    else:
        _discard_empty_reservation(rec.dir, rec)
    if status_error is not None and failure is not status_error and capture_error is None:
        raise failure from status_error
    raise failure


def _finish_recording(rec: Recorder, start_status: Any, *, resume: bool, stop_reason: str,
                      capture_error: Optional[BaseException] = None) -> Path:
    """Keep the stream stopped from final status through publication, even on error."""
    rec.finish_capture()
    glove = rec.glove
    pause = getattr(glove, "_paused", None)
    entered = saved = False
    try:
        rec.dropped_end = dict(getattr(glove, "dropped", {}) or {})
        with pause(resume=resume) if pause is not None else nullcontext():
            entered = True
            try:
                end_status = glove.status()
                rec.status_end = asdict(end_status)
                issues = _capture_issues(rec, start_status, end_status) if capture_error is None else []
            except BaseException as exc:
                _fail_recording(rec, capture_error, status_error=exc)
            if capture_error is not None or issues:
                _fail_recording(rec, capture_error, issues=issues)
            path = rec.write(complete=True, stop_reason=stop_reason)
            saved = True
        return path
    except BaseException as exc:
        if not entered:
            # A lost link can prevent even the initial stop. Disk is independent.
            _fail_recording(rec, capture_error, status_error=exc)
        if not saved:
            # Storage errors and incomplete episodes already own their outcome.
            raise
        # Only a restart can fail here. Never invalidate or republish the files.
        failure = exc if isinstance(exc, (KeyboardInterrupt, SystemExit)) else RecordError(
            f"episode saved at {rec.dir} but streaming could not resume: {exc}"
        )
        failure.published_path = failure.partial_episode = rec.dir
        if failure is exc:
            raise
        raise failure from exc


def _capture_issues(rec: Recorder, start_status: Any, end_status: Any) -> List[str]:
    glove = rec.glove
    device_reset = end_status.uptime_ms < start_status.uptime_ms
    end_issues = _status_issues(end_status, has_mag=bool(glove.info.has_mag))
    retry_only = _fw_at_least(glove.info.fw_rev, (0, 9, 16))
    for name in ("tag_dropped", "tag_short_writes", "deadline_misses"):
        delta = getattr(end_status, name) - getattr(start_status, name)
        if delta < 0:
            end_issues.append(f"device_counter_reset={name}")
        elif delta and not (name == "tag_short_writes" and retry_only):
            end_issues.append(f"new_{name}={delta}")
    if device_reset:
        end_issues.append("device_reset=true")

    # A nominally successful capture must contain every fitted stream. There is
    # deliberately no ultra-short exception: asking for a duration too short to
    # observe one sample of each sensor is not evidence of a complete episode.
    missing_streams = []
    if not len(rec._t):
        missing_streams.append("tactile")
    if not len(rec._i):
        missing_streams.append("imu")
    if glove.info.has_mag and not len(rec._m):
        missing_streams.append("mag")
    if missing_streams:
        end_issues.append("missing_streams=" + ",".join(missing_streams))
    too_short_to_check = []
    for name, buffer in (("tactile", rec._t), ("imu", rec._i), ("mag", rec._m)):
        if buffer.timeline_error:
            end_issues.append(buffer.timeline_error)
        if name == "mag" and not rec.info.has_mag:
            continue
        if 0 < len(buffer) < 2:
            too_short_to_check.append(f"{name}:{len(buffer)}")
    if too_short_to_check:
        end_issues.append(
            "insufficient_stream_samples=" + ",".join(too_short_to_check)
        )
    end_issues.extend(_modality_freshness_issues(rec))
    for name, buffer in (("imu", rec._i), ("mag", rec._m)):
        if buffer.missing_raw:
            end_issues.append(f"missing_raw_{name}={buffer.missing_raw}")
    if not rec.info.stream_clean and rec.baseline is None:
        end_issues.append("missing_valid_calibration_for_clean_tactile")

    host_deltas = _counter_deltas(rec.dropped_start or {}, rec.dropped_end or {})
    for name, value in host_deltas.items():
        if not _is_strict_loss_counter(name):
            continue
        if value is None:
            end_issues.append(f"host_counter_reset={name}")
        elif value > 0:
            end_issues.append(f"host_loss_{name}={value}")
    return end_issues


def _status_issues(status: Any, *, has_mag: bool) -> List[str]:
    """Health predicates that depend on the fitted hardware configuration."""
    issues: List[str] = []
    if not status.imu_ok:
        issues.append("imu_ok=false")
    if has_mag and not status.mag_ok:
        issues.append("mag_ok=false")
    if not status.sensor_ok:
        issues.append("sensor_ok=false")
    if status.error_flags:
        issues.append(f"error_flags={status.error_flags}")
    return issues


def _modality_freshness_issues(recorder: Recorder) -> List[str]:
    """Detect a modality that stopped while the other streams kept arriving.

    Supported firmware does not expose sensor read-failure counters. A final STATUS can
    therefore remain healthy after USB IMU packets stop.  This host-side guard is
    deliberately lenient (at least three expected periods and never below 0.1 s) so
    scheduler/USB jitter does not reject good captures, while a sustained silent
    modality cannot be labelled complete.
    """
    start = recorder._started_mono
    end = recorder._ended_mono
    if start is None or end is None:
        return []
    info = recorder.info
    limits = {
        "tactile": max(0.1, 3.0 / max(1, int(info.rate_hz))),
        "imu": max(
            0.1,
            3.0 * ((info.imu_period_ms if info.imu_period_ms is not None else 2) / 1000.0),
        ),
        "mag": 0.1,
    }
    required = ["tactile", "imu"] + (["mag"] if info.has_mag else [])
    issues: List[str] = []
    for name in required:
        limit = limits[name]
        last = recorder._last_added_mono[name]
        # Missing streams have a clearer, separate error. Short captures also
        # cannot prove sustained freshness and are handled by the presence gate.
        if last is None or end - start < limit:
            continue
        age = end - last
        if age > limit:
            issues.append(f"stale_{name}_for={age:.3f}s")
    return issues


def _discard_empty_reservation(target: Path, recorder: Recorder) -> None:
    """Remove only files owned by an empty, never-finalized recorder."""
    if recorder.has_data:
        return
    shutil.rmtree(recorder._work, ignore_errors=True)
    for path in target.iterdir() if target.exists() else ():
        if path.name == "meta.json" or path.name.startswith(".meta.json."):
            try:
                path.unlink()
            except OSError:
                pass
    try:
        target.rmdir()
    except OSError:
        pass


def _counter_deltas(before: Mapping[str, int],
                    after: Mapping[str, int]) -> Dict[str, Optional[int]]:
    """Strict capture-window deltas; a counter moving backward is not zero loss."""
    out: Dict[str, Optional[int]] = {}
    for name in sorted(set(before) | set(after)):
        start = int(before.get(name, 0))
        end = int(after.get(name, 0))
        out[name] = end - start if end >= start else None
    return out


def _is_strict_loss_counter(name: str) -> bool:
    """Counters that prove samples or decodable transport input were discarded."""
    return (
        name.startswith("wire_")
        or name.startswith("overflow_")
        or name.startswith("transport_")
        or name.startswith("duplicate_")
        or name.startswith("backward_")
        or name == "unrouted_packets"
    )
