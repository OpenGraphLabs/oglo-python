"""Keep package replacement outside OGLO connection and recording lifetimes."""
from __future__ import annotations

from contextlib import closing, contextmanager, ExitStack
from contextvars import ContextVar
import errno
from functools import wraps
from pathlib import Path
import os


class SDKUpdateError(RuntimeError):
    """An SDK update could not be performed safely in this interpreter."""


# Put the advisory lock beside the package, outside pip's replacement set.
# Changing OGLO_STATE_DIR or opting out of notices must not bypass a recording.
_SITE = Path(__file__).resolve().parents[1]
_LOCK = _SITE / '.oglo-sdk.lock'
_RESTART = 'The installed OGLO SDK changed. Restart Python or your notebook kernel.'
_BUSY = 'Close all gloves and finish recording in this environment before updating OGLO.'
_CONNECTING = ContextVar('oglo_connecting', default=False)


def _lock(*, exclusive):
    import portalocker

    try:
        flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
        handle = os.fdopen(os.open(_LOCK, flags, 0o644), 'r+b')
    except OSError as exc:
        if exc.errno not in (errno.EROFS, errno.EACCES, errno.EPERM):
            raise
        if exclusive:
            raise SDKUpdateError('This SDK installation is read-only.') from None
        # A managed, read-only installation can still collect data.
        try:
            handle = _LOCK.open('rb')
        except (FileNotFoundError, PermissionError):
            return ExitStack()
    try:
        kind = portalocker.LOCK_EX if exclusive else portalocker.LOCK_SH
        portalocker.lock(handle, kind | portalocker.LOCK_NB)
    except BaseException as exc:
        handle.close()
        if isinstance(exc, (OSError, portalocker.exceptions.LockException)):
            reason = _BUSY if exclusive else 'OGLO is updating. Retry after installation.'
            raise SDKUpdateError(reason) from exc
        raise
    return handle


def session_lock():
    """Hold a shared lock until close, including for each member of a pair."""
    from . import __version__

    if _SITE.name not in ('site-packages', 'dist-packages'):
        return ExitStack()  # Source trees cannot be upgraded in place.
    handle = _lock(exclusive=False)
    if not (_SITE / f'oglo-{__version__}.dist-info').is_dir():
        handle.close()
        raise SDKUpdateError(_RESTART)
    return handle


@contextmanager
def capture_session():
    # Covers custom record adapters, acquisition startup, and file publication.
    with closing(session_lock()):
        yield


def connection(function):
    @wraps(function)
    def connect(*args, **kwargs):
        # Pair discovery and transport fallback can call connect() internally.
        # A partial pair must not count as a successful connection.
        if _CONNECTING.get():
            return function(*args, **kwargs)
        token = _CONNECTING.set(True)
        try:
            with capture_session():
                result = function(*args, **kwargs)
        finally:
            _CONNECTING.reset(token)
        # Only successfully opened devices trigger notices. Never let an
        # optional check invalidate a working connection or leak its port.
        from ._sdk_updates import schedule_check
        schedule_check()
        return result
    return connect


def installation_lock():
    return closing(_lock(exclusive=True))


def ensure_idle():
    """Reject a busy environment before making a download request."""
    with installation_lock():
        pass
