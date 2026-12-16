"""Python-side SDK updates. No installation or networking at import time."""
from __future__ import annotations

import atexit
import hashlib
import json
import os
from pathlib import Path
import sys
import threading
import time

from ._ownership import DeviceLease, state_directory
from ._sdk_guard import SDKUpdateError, ensure_idle


_CHECK_INTERVAL = 24 * 3600
_schedule_lock = threading.Lock()
_worker_pid = None
_pending = None


def _environment():
    prefix = Path(sys.prefix).resolve()
    # Recreating a venv at the same path should not silently opt it back in.
    try:
        identity = prefix.stat().st_ino
    except OSError:
        identity = 0
    return hashlib.sha256(os.fsencode(prefix) + b'\0' + str(identity).encode()).hexdigest()


def _path(name):
    directory = state_directory() / 'sdk' / _environment()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory / name


def _read_state(name):
    try:
        data = json.loads(_path(name).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError('Bad SDK update settings')
    return data


def _disabled():
    return os.environ.get('OGLO_SDK_UPDATES', '').strip().lower() in ('off', '0', 'false')


def get_update_mode() -> str:
    """Return 'notify' (default), 'off', or 'auto' for this Python environment."""
    if _disabled():
        return 'off'
    try:
        mode = _read_state('settings.json').get('mode', 'notify')
        return mode if mode in ('auto', 'notify') else 'off'
    except (OSError, ValueError):
        return 'off'


def set_update_mode(mode: str) -> None:
    """Set this environment's SDK update mode. This never changes glove firmware.

    'auto' opts into installation at Python exit after closing every glove.
    'notify' only prints notices to stderr. 'off' suppresses background checks.
    OGLO_SDK_UPDATES=off overrides saved settings, including manual downloads.
    """
    if mode not in ('notify', 'off', 'auto'):
        raise ValueError("use 'notify', 'off' or 'auto'")
    if _disabled() and mode != 'off':
        raise SDKUpdateError('Unset OGLO_SDK_UPDATES=off before enabling SDK checks.')
    from ._firmware_journal import atomic_json

    if mode == 'auto':
        from ._sdk_install import check_target
        check_target(automatic=True)
    atomic_json(_path('settings.json'), {'mode': mode})


def _message(text):
    try:
        if sys.stderr is not None and not sys.is_finalizing():
            print(f'[OGLO SDK] {text}', file=sys.stderr)
    except Exception:
        pass


def update() -> str:
    """Install the newest compatible approved wheel. Return the installed version.

    Run after closing all gloves. Restart Python (or your notebook kernel) after
    an upgrade. Raises SDKUpdateError on unsafe, offline or failed installation.
    """
    global _pending
    from . import __version__

    if _disabled():
        raise SDKUpdateError('SDK downloads are disabled by OGLO_SDK_UPDATES=off.')
    try:
        from ._sdk_install import check_target, install
        from ._sdk_release import discover
        check_target()
        ensure_idle()
        release = discover(__version__)
        if release is None:
            _message(f'Already up to date ({__version__}).')
            return __version__
        install(release, automatic=False)
        _pending = None
    except SDKUpdateError:
        raise
    except Exception as exc:
        raise SDKUpdateError(f'Could not update the OGLO SDK: {exc}') from exc
    _message(f'Installed {release.version}. Restart Python or your notebook kernel.')
    return release.version


def _check():
    global _pending
    from . import __version__

    mode = get_update_mode()
    if mode == 'off':
        return
    with DeviceLease('sdk-notices:' + _environment()):
        cache = _read_state('checks.json')
        now = time.time()
        if (cache.get('installed') == __version__ and cache.get('mode') == mode
                and 0 <= now - cache.get('checked', 0) < _CHECK_INTERVAL):
            return
        from ._firmware_journal import atomic_json
        from ._sdk_release import discover
        release = discover(__version__)
        if get_update_mode() != mode:
            return
        if release and mode == 'auto':
            # Keep this only in memory. Never install a target from a local
            # notification cache. A busy or failed exit can retry next run.
            _pending = (os.getpid(), release, _path('settings.json'))
            return
        if release and cache.get('notified') != release.version:
            _message(f'Update available: {__version__} -> {release.version}\n'
                     f'{release.summary}\nClose gloves and run oglo.update() to upgrade.')
            cache['notified'] = release.version
        cache.update(installed=__version__, checked=now, mode=mode)
        atomic_json(_path('checks.json'), cache)


def _quiet_check():
    try:
        _check()
    except Exception:
        # A network outage, another checker or read-only state is never a
        # device error. Explicit update() provides diagnostics on request.
        pass


def _on_exit(pid, worker):
    if pid != os.getpid():
        return
    try:
        if get_update_mode() != 'auto':
            return
        # A short script may be shutting down before discovery completes.
        if worker.is_alive():
            worker.join(timeout=5)
        pending = _pending
        if (not pending or pending[0] != pid or pending[2] != _path('settings.json')
                or get_update_mode() != 'auto'):
            return
        from . import __version__
        from ._sdk_install import check_target, install
        from ._sdk_release import discover
        check_target(automatic=True)
        ensure_idle()
        # A long experiment can outlive a withdrawn or superseded release.
        if discover(__version__) != pending[1]:
            return
        if install(pending[1], automatic=True):
            _message(f'Installed {pending[1].version} for the next Python session.')
    except Exception as exc:
        _message(f'Automatic SDK update skipped: {exc}')


def schedule_check():
    """Called after successful public connections, at most once in each process."""
    global _worker_pid
    if _disabled() or _worker_pid == os.getpid():
        return
    try:
        from ._sdk_guard import _SITE
        if _SITE.name not in ('site-packages', 'dist-packages'):
            return
        with _schedule_lock:
            pid = os.getpid()
            if _worker_pid == pid:
                return
            _worker_pid = pid
            worker = threading.Thread(target=_quiet_check, name='oglo-sdk-check', daemon=True)
            atexit.register(_on_exit, pid, worker)
            worker.start()
    except Exception:
        pass
