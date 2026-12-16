"""No real network, pip changes or hardware in these tests."""
from __future__ import annotations

import errno
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace
import zipfile

import pytest

import oglo
from fake_serial import CFG_V6, FakeSerial
from oglo import _sdk_guard as guard, _sdk_install as installer
from oglo import _sdk_release as channel, _sdk_updates as updates


def entry(version='1.0.0', **changes):
    item = dict(version=version, requires_python='>=3.10', size=4,
                sha256=hashlib.sha256(b'test').hexdigest(), summary='Reduced preview delay.')
    return {**item, **changes}


def index(*items):
    return {'schema': 1, 'releases': list(items)}


def candidate():
    return channel.select_release(index(entry()), '0.1.0')


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv('OGLO_STATE_DIR', str(tmp_path / 'state'))
    monkeypatch.delenv('OGLO_SDK_UPDATES', raising=False)
    monkeypatch.setattr(updates, '_pending', None)
    monkeypatch.setattr(updates, '_worker_pid', os.getpid())  # no incidental background threads
    monkeypatch.setattr(guard, '_LOCK', tmp_path / 'activity.lock')
    monkeypatch.setattr(channel, '_read', lambda *a, **kw: pytest.fail('unexpected download'))
    monkeypatch.setattr(installer, '_run', lambda *a, **kw: pytest.fail('unexpected pip'))


@pytest.fixture
def target(monkeypatch, tmp_path):
    site = tmp_path / 'site-packages'
    (site / f'oglo-{oglo.__version__}.dist-info').mkdir(parents=True)
    monkeypatch.setattr(guard, '_SITE', site)
    monkeypatch.setattr(installer, 'check_target', lambda **kwargs: None)
    monkeypatch.setattr(channel, 'discover', lambda installed: candidate())


@pytest.mark.parametrize('current, offered, expected', [
    ('0.1.0rc8.dev9', ['0.1.0rc8.dev10', '0.1.0rc8.dev8'], '0.1.0rc8.dev10'),
    ('0.1.0rc8.dev10', ['0.1.0rc8.dev9', '0.1.0rc8.dev10'], None),
    ('0.1.0rc8.dev10', ['0.1.0', '0.1.0rc8', '0.1.0rc8.dev11'], '0.1.0'),
    ('0.1.0', ['0.1.1rc1', '1.0.0.dev1'], None),
    ('0.1.0', ['0.1.1', '0.1.2', '0.1.3rc1'], '0.1.2'),
    ('0.1.0', [], None),
])
def test_version_order(current, offered, expected):
    release = channel.select_release(index(*(entry(v) for v in offered)), current)
    assert (release.version if release else None) == expected


def test_incompatible_python_does_not_mask_a_compatible_upgrade():
    data = index(entry('2.0.0', requires_python='>=77'), entry())
    assert channel.select_release(data, '0.1.0') == candidate()


@pytest.mark.parametrize('bad', [
    None, {}, {'schema': True, 'releases': []}, index(None), index(entry(), entry()),
    index(entry('../escape')), index(entry('1.0.0+local')), index(entry('01.0.0')),
    index(entry(size=-1)), index(entry(size=True)), index(entry(size=21 * 1024 * 1024)),
    index(entry(sha256='a'*63)), index(entry(summary='warning\x1b[2J')),
    index(entry(requires_python='bad')), index(entry(requires_python=None)),
    index(entry(requires_python='')), index(entry(summary='  ')), index(entry(sha256=None)), index({}),
])
def test_bad_index_rejected(bad):
    with pytest.raises(ValueError):
        channel.select_release(bad, '0.1.0')


def test_release_urls_are_derived_from_version_and_checked_twice(monkeypatch):
    release = candidate()
    sources = {
        channel._INDEX: json.dumps(index(entry(url='https://example.invalid/anything'))).encode(),
        release.base_url + '/SHA256SUMS.txt': f'{release.sha256}  {release.filename}\n'.encode(),
        release.base_url + '/' + release.filename: b'test',
    }
    monkeypatch.setattr(channel, '_read', lambda url, *a, **kw: sources[url])
    assert channel.discover('0.1.0').download() == b'test'
    sources[release.base_url + '/' + release.filename] = b'fail'
    with pytest.raises(oglo.SDKUpdateError, match='checksum'):
        release.download()
    for sums in (b'', b'invalid', sources[release.base_url + '/SHA256SUMS.txt'] * 2):
        sources[release.base_url + '/SHA256SUMS.txt'] = sums
        with pytest.raises(oglo.SDKUpdateError, match='approved'):
            channel.discover('0.1.0')


@pytest.mark.parametrize('url', ['http://github.com/a', 'https://example.invalid/x',
                                 'https://github.com@example.invalid/x', 'file:///tmp/other'])
def test_untrusted_redirect_never_followed(url):
    with pytest.raises(oglo.SDKUpdateError):
        channel._ReleaseRedirects().redirect_request(None, None, 302, '', {}, url)


def test_default_background_check_is_quiet_offline_and_emits_to_stderr_once(monkeypatch, capsys):
    assert oglo.get_update_mode() == 'notify'
    calls = []
    def offline(installed):
        raise TimeoutError('offline')
    monkeypatch.setattr(channel, 'discover', offline)
    updates._quiet_check()
    assert capsys.readouterr() == ('', '')
    monkeypatch.setattr(channel, 'discover', lambda v: calls.append(v) or candidate())
    updates._check()
    updates._check()
    assert calls == [oglo.__version__]
    out, err = capsys.readouterr()
    assert not out and oglo.__version__ in err and '1.0.0' in err and 'oglo.update()' in err
    monkeypatch.setattr(updates, '_CHECK_INTERVAL', 0)
    updates._check()
    assert len(calls) == 2 and capsys.readouterr() == ('', '')
    monkeypatch.setattr(channel, 'discover', lambda v: channel.select_release(index(entry('2.0.0')), v))
    updates._check()
    assert '2.0.0' in capsys.readouterr().err


def test_modes_are_per_environment_and_firmware_state_is_separate(monkeypatch, tmp_path):
    from oglo import _firmware_package
    path = _firmware_package.settings_path()
    path.write_bytes(b'unchanged')
    oglo.set_update_mode('off')
    updates._check()
    assert oglo.get_update_mode() == 'off' and path.read_bytes() == b'unchanged'
    monkeypatch.setattr(sys, 'prefix', str(tmp_path / 'second-env'))
    assert oglo.get_update_mode() == 'notify'
    with pytest.raises(ValueError):
        oglo.set_update_mode(True)
    with pytest.raises(ValueError):
        oglo.set_update_mode('enabled')
    monkeypatch.setenv('OGLO_SDK_UPDATES', 'off')
    with pytest.raises(oglo.SDKUpdateError, match='disabled'):
        oglo.update()
    with pytest.raises(oglo.SDKUpdateError, match='Unset'):
        oglo.set_update_mode('auto')
    assert oglo.get_update_mode() == 'off'


def test_corrupt_mode_file_never_opts_into_auto():
    updates._path('settings.json').write_text('{')
    assert oglo.get_update_mode() == 'off'
    updates._quiet_check()
    oglo.set_update_mode('notify')
    assert oglo.get_update_mode() == 'notify'


def test_successful_connection_is_nonblocking_even_if_network_waits(target, monkeypatch):
    started, release = threading.Event(), threading.Event()
    def delayed(installed):
        started.set()
        assert release.wait(5)
    callbacks = []
    monkeypatch.setattr(updates, 'atexit', SimpleNamespace(register=lambda *args: callbacks.append(args)))
    monkeypatch.setattr(updates, '_worker_pid', None)
    monkeypatch.setattr(channel, 'discover', delayed)
    monkeypatch.setattr(oglo, 'open_serial', lambda device: FakeSerial(dict(CFG_V6)))
    try:
        with oglo.connect(port='sim', firmware_policy=False), oglo.connect(port='sim2', firmware_policy=False):
            assert started.wait(2)
            assert len(callbacks) == 1
            assert callbacks[0][2].is_alive()
    finally:
        release.set()
        for _, _, worker in callbacks:
            worker.join(3)
    assert not callbacks[0][2].is_alive()


def test_only_a_complete_pair_schedules_a_check(target, monkeypatch):
    candidates = [SimpleNamespace(device=d) for d in ('a', 'b')]
    checks = []
    monkeypatch.setattr(oglo, 'list_candidates', lambda: candidates)
    monkeypatch.setattr(updates, 'schedule_check', lambda: checks.append(True))
    config = {d: dict(CFG_V6) for d in ('a', 'b')}
    monkeypatch.setattr(oglo, 'open_serial', lambda device: FakeSerial(config[device]))
    with pytest.raises(oglo.UsbError, match='same side'):
        oglo.connect_pair(firmware_policy=False)
    assert not checks
    guard.ensure_idle()
    config['b'].update(side='right', serial='OGLO-R-TEST02')
    left, right = oglo.connect_pair(firmware_policy=False)
    try:
        assert checks == [True]
    finally:
        left.close()
        right.close()
    guard.ensure_idle()


def test_lock_failure_during_glove_creation_releases_port(target, monkeypatch):
    serial = FakeSerial(dict(CFG_V6))
    monkeypatch.setattr(oglo, 'open_serial', lambda device: serial)
    def failure():
        raise oglo.SDKUpdateError('failed to acquire')
    monkeypatch.setattr(oglo._device, 'session_lock', failure)
    with pytest.raises(oglo.SDKUpdateError, match='failed to acquire'):
        oglo.connect(port='fixture', firmware_policy=False)
    assert serial.closed
    guard.ensure_idle()


@pytest.mark.parametrize('error', [errno.EROFS, errno.EACCES, errno.EPERM])
def test_read_only_installations_can_collect(target, monkeypatch, error):
    original = os.open
    def readonly(path, *args, **kwargs):
        if path == guard._LOCK:
            raise OSError(error, 'read-only')
        return original(path, *args, **kwargs)
    monkeypatch.setattr(os, 'open', readonly)
    with guard.capture_session():
        with pytest.raises(oglo.SDKUpdateError, match='read-only'):
            oglo.update()


def test_import_has_no_updater_side_effects(tmp_path):
    script = """import sys, threading
def deny(event, args):
    if event.startswith(('socket.connect', 'socket.getaddrinfo', 'subprocess.Popen')):
        raise AssertionError(event)
sys.addaudithook(deny)
import oglo
assert not any(t.name == 'oglo-sdk-check' for t in threading.enumerate())
assert 'oglo._sdk_release' not in sys.modules
assert 'oglo._sdk_install' not in sys.modules
"""
    state = tmp_path / 'import-state'
    env = dict(os.environ, OGLO_STATE_DIR=str(state),
               PYTHONPATH=str(Path(oglo.__file__).resolve().parents[1]))
    subprocess.run([sys.executable, '-c', script], cwd=tmp_path, env=env, check=True)
    assert not state.exists()


def test_off_cannot_contact_network_or_start_workers(target, monkeypatch):
    monkeypatch.setattr(updates, '_worker_pid', None)
    monkeypatch.setenv('OGLO_SDK_UPDATES', 'off')
    monkeypatch.setattr(updates.threading, 'Thread', lambda **kw: pytest.fail('worker started'))
    updates.schedule_check()
    assert updates._worker_pid is None


def test_manual_noop_success_and_offline_error(target, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(installer, 'install', lambda r, automatic: calls.append((r, automatic)))
    assert oglo.update() == '1.0.0'
    assert calls == [(candidate(), False)] and 'Restart Python' in capsys.readouterr().err
    monkeypatch.setattr(channel, 'discover', lambda v: None)
    assert oglo.update() == oglo.__version__
    def fail(v):
        raise OSError('offline')
    monkeypatch.setattr(channel, 'discover', fail)
    with pytest.raises(oglo.SDKUpdateError, match='offline'):
        oglo.update()
    assert len(calls) == 1


def test_no_install_until_last_glove_is_closed(target, monkeypatch):
    monkeypatch.setattr(oglo, 'open_serial', lambda device: FakeSerial(dict(CFG_V6)))
    calls = []
    monkeypatch.setattr(channel, 'discover', lambda v: calls.append(v))
    first = oglo.connect(port='first', firmware_policy=False)
    second = oglo.connect(port='second', firmware_policy=False)
    try:
        for glove in (second, first):
            with pytest.raises(oglo.SDKUpdateError, match='finish recording'):
                oglo.update()
            glove.close()
            glove.close()
        assert calls == []
        assert oglo.update() == oglo.__version__
    finally:
        first.close()
        second.close()


def test_capture_protected_even_with_external_adapter(target):
    class Adapter:
        def _begin_recording(self):
            oglo.update()
    with pytest.raises(oglo.SDKUpdateError, match='finish recording'):
        oglo.record('unused', seconds=1, glove=Adapter())
    with guard.installation_lock():
        with pytest.raises(oglo.SDKUpdateError, match='updating'):
            oglo.record('unused', seconds=1, glove=Adapter())


def test_advisory_lock_crosses_processes(target, monkeypatch, tmp_path):
    code = """import sys, pathlib
from oglo import _sdk_guard as g
g._LOCK = pathlib.Path(sys.argv[1])
try:
    with g.installation_lock():
        print('free')
except g.SDKUpdateError:
    print('busy')
"""
    def probe():
        env = dict(os.environ, OGLO_STATE_DIR=str(tmp_path / 'other-state'),
                   PYTHONPATH=str(Path(oglo.__file__).resolve().parents[1]))
        return subprocess.check_output([sys.executable, '-c', code, str(guard._LOCK)],
                                       env=env, text=True).strip()
    with guard.capture_session():
        assert probe() == 'busy'
    assert probe() == 'free'


def test_auto_install_only_at_exit_and_without_live_recording(target, monkeypatch):
    calls = []
    def installed(release, automatic):
        calls.append((release, automatic))
        return True
    monkeypatch.setattr(installer, 'install', installed)
    oglo.set_update_mode('auto')
    worker = SimpleNamespace(is_alive=lambda: False)
    updates._check()
    assert not calls
    updates._on_exit(os.getpid() + 1, worker)
    assert not calls
    with guard.capture_session():
        updates._on_exit(os.getpid(), worker)
    assert not calls
    oglo.set_update_mode('notify')
    updates._on_exit(os.getpid(), worker)
    assert not calls
    oglo.set_update_mode('auto')
    updates._on_exit(os.getpid(), worker)
    assert calls == [(candidate(), True)]


def test_withdrawn_release_is_not_installed_at_exit(target, monkeypatch):
    oglo.set_update_mode('auto')
    updates._check()
    assert updates._pending is not None
    monkeypatch.setattr(channel, 'discover', lambda v: None)
    monkeypatch.setattr(installer, 'install', lambda *a, **kw: pytest.fail('withdrawn release'))
    updates._on_exit(os.getpid(), SimpleNamespace(is_alive=lambda: False))


def test_manual_upgrade_cancels_pending_automatic_work(target, monkeypatch):
    oglo.set_update_mode('auto')
    updates._check()
    calls = []
    monkeypatch.setattr(installer, 'install', lambda r, automatic: calls.append(automatic) or True)
    assert oglo.update() == candidate().version
    updates._on_exit(os.getpid(), SimpleNamespace(is_alive=lambda: False))
    assert calls == [False]


def test_background_failure_does_not_escape(target, monkeypatch, capsys):
    oglo.set_update_mode('auto')
    updates._check()
    def fail(*args, **kw):
        raise OSError('disk')
    monkeypatch.setattr(installer, 'install', fail)
    updates._on_exit(os.getpid(), SimpleNamespace(is_alive=lambda: False))
    assert 'skipped' in capsys.readouterr().err


def test_editable_shadow_and_wrong_version_rejected(monkeypatch):
    monkeypatch.setattr(installer.sysconfig, 'get_path', lambda name: str(installer._SITE))
    dist = SimpleNamespace(version=oglo.__version__, locate_file=lambda name: installer._SITE / name,
                           read_text=lambda name: '{"dir_info":{"editable":true}}')
    monkeypatch.setattr(metadata, 'distribution', lambda name: dist)
    with pytest.raises(oglo.SDKUpdateError, match='editable'):
        oglo.update()
    dist.read_text = lambda name: None
    dist.version = '0.0.1'
    with pytest.raises(oglo.SDKUpdateError, match='Restart'):
        oglo.update()
    dist.version = oglo.__version__
    dist.locate_file = lambda name: installer._SITE / 'other' / name
    with pytest.raises(oglo.SDKUpdateError, match='checkout'):
        oglo.update()


def fake_wheel(tmp_path, *, name='oglo', version='1.0.0', python='>=3.10',
               requirement='numpy', path='oglo/sample.py'):
    release = candidate()
    wheel = tmp_path / release.filename
    root = 'oglo-1.0.0.dist-info'
    with zipfile.ZipFile(wheel, 'w') as archive:
        archive.writestr('oglo/__init__.py', '')
        archive.writestr(path, '')
        archive.writestr(f'{root}/RECORD', '')
        archive.writestr(f'{root}/METADATA',
                         f'Name: {name}\nVersion: {version}\nRequires-Python: {python}\n'
                         f'Requires-Dist: {requirement}\n')
    return wheel


@pytest.mark.parametrize('options', [
    {'name': 'another'}, {'version': '1.1.0'}, {'python': '>=77'},
    {'requirement': 'numpy>=8000'}, {'requirement': 'missing-oglo-test-dependency'},
    {'path': 'oglo/../escape.py'}, {'path': 'other.pth'},
])
def test_incompatible_or_unsafe_wheels_rejected(tmp_path, options):
    with pytest.raises(oglo.SDKUpdateError):
        installer._validate_wheel(fake_wheel(tmp_path, **options), candidate())


def test_capture_begun_during_download_prevents_install(target, tmp_path, monkeypatch):
    data = fake_wheel(tmp_path).read_bytes()
    locks = []
    def download(release):
        locks.append(guard.session_lock())
        return data
    monkeypatch.setattr(channel.Release, 'download', download)
    monkeypatch.setattr(installer, '_probe', lambda *a: None)
    try:
        with pytest.raises(oglo.SDKUpdateError, match='finish recording'):
            oglo.update()
    finally:
        for lock in locks:
            lock.close()


def test_auto_rechecks_consent_after_download(target, tmp_path, monkeypatch):
    data = fake_wheel(tmp_path).read_bytes()
    oglo.set_update_mode('auto')
    def download(release):
        oglo.set_update_mode('off')
        return data
    monkeypatch.setattr(channel.Release, 'download', download)
    monkeypatch.setattr(installer, '_probe', lambda *a: None)
    assert not installer.install(candidate(), automatic=True)
