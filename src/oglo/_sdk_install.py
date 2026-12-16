"""Install only the pinned universal wheel into this Python's existing environment."""
from __future__ import annotations

from email.parser import BytesParser
from importlib import metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import sysconfig
import tempfile
import zipfile

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet

from ._sdk_guard import SDKUpdateError, _RESTART, _SITE, installation_lock


def check_target(*, automatic=False):
    from . import __version__

    if automatic and sys.prefix == sys.base_prefix and not (Path(sys.prefix) / 'conda-meta').is_dir():
        raise SDKUpdateError('Automatic SDK installation needs a virtual or Conda environment.')
    source_error = ('Cannot update a source checkout or editable install. '
                    'Update the checkout or use an installed OGLO wheel.')
    if _SITE != Path(sysconfig.get_path('purelib')).resolve():
        if _SITE.name in ('site-packages', 'dist-packages'):
            raise SDKUpdateError('OGLO is outside the current Python package directory. '
                                 'Use a project environment with its own installation.')
        raise SDKUpdateError(source_error)
    try:
        dist = metadata.distribution('oglo')
    except metadata.PackageNotFoundError:
        raise SDKUpdateError(source_error) from None
    direct = json.loads(dist.read_text('direct_url.json') or '{}')
    if (direct.get('dir_info', {}).get('editable') or
            Path(dist.locate_file('oglo/__init__.py')).resolve() != _SITE / 'oglo/__init__.py'):
        raise SDKUpdateError(source_error)
    if dist.version != __version__:
        raise SDKUpdateError(_RESTART)


def _validate_wheel(wheel, release):
    with zipfile.ZipFile(wheel) as archive:
        root = f'oglo-{release.version}.dist-info'
        files = archive.namelist()
        if ('oglo/__init__.py' not in files or f'{root}/RECORD' not in files or
                len(set(files)) != len(files) or
                any(not name.startswith(('oglo/', root + '/')) or '\\' in name or
                    '..' in name.split('/') for name in files) or
                sum(f.file_size for f in archive.infolist()) > 96 * 1024 * 1024 or
                archive.testzip() is not None):
            raise SDKUpdateError('Invalid OGLO SDK wheel contents.')
        meta = BytesParser().parsebytes(archive.read(f'{root}/METADATA'))
    if meta.get_all('Name') != ['oglo'] or meta.get_all('Version') != [release.version]:
        raise SDKUpdateError('The wheel does not match the requested SDK version.')
    if '.'.join(map(str, sys.version_info[:3])) not in SpecifierSet(meta['Requires-Python']):
        raise SDKUpdateError('The new SDK does not support this Python version.')
    # Research environments own their dependencies. Even an opt-in update must
    # not silently replace numpy, a driver or an optional camera stack.
    for value in meta.get_all('Requires-Dist', []):
        requirement = Requirement(value)
        if requirement.marker and not requirement.marker.evaluate({'extra': ''}):
            continue
        try:
            if not requirement.url and metadata.version(requirement.name) in requirement.specifier:
                continue
        except metadata.PackageNotFoundError:
            pass
        raise SDKUpdateError(f'Install {requirement} in this environment first. No SDK files changed.')


def _run(directory, args, *, action, lock=None):
    # Do not inherit a pip --target, prefix, index, user site or configuration
    # from another project. No commands or package names come from the feed.
    env = {key: val for key, val in os.environ.items()
           if not key.upper().startswith(('PIP_', 'PYTHON'))}
    env['PIP_CONFIG_FILE'] = os.devnull
    kwargs = {}
    if lock is not None and os.name == 'posix':
        kwargs['pass_fds'] = (lock.fileno(),)
    result = subprocess.run([sys.executable, '-I', *args], cwd=directory, env=env,
                            stdin=subprocess.DEVNULL, capture_output=True, **kwargs)
    if result.returncode:
        if b"No module named 'pip'" in result.stderr:
            raise SDKUpdateError('This Python environment needs pip to update the SDK.')
        raise SDKUpdateError(f'OGLO {action} failed in {sys.executable} (exit {result.returncode}).')


def _probe(directory, version, wheel=None):
    script = """import importlib.metadata as metadata, os, sys
if sys.argv[3]:
    import pip
    sys.path.insert(0, sys.argv[3])
import oglo
if not sys.argv[3] and not os.path.samefile(oglo.__file__, sys.argv[2]):
    raise SystemExit('unexpected source')
if oglo.__version__ != sys.argv[1] or metadata.version('oglo') != sys.argv[1]:
    raise SystemExit('unexpected version')
"""
    _run(directory, ['-c', script, version, str(_SITE / 'oglo/__init__.py'),
                     str(wheel) if wheel else ''], action='wheel check' if wheel else 'installation check')


def install(release, *, automatic):
    from . import __version__

    # Never hold the exclusive lock while waiting on the network. A recording
    # begun during download wins, and a concurrent upgrade invalidates our plan.
    with tempfile.TemporaryDirectory(prefix='oglo-sdk-') as tmp:
        wheel = Path(tmp) / release.filename
        wheel.write_bytes(release.download())
        _validate_wheel(wheel, release)
        _probe(tmp, release.version, wheel)
        with installation_lock() as lock:
            check_target(automatic=automatic)
            if automatic:
                from ._sdk_updates import get_update_mode
                if get_update_mode() != 'auto':
                    return False
            _probe(tmp, __version__)
            _run(tmp, ['-m', 'pip', '--isolated', '--disable-pip-version-check', 'install',
                       '--no-input', '--no-index', '--no-deps', '--no-user', '--upgrade', str(wheel)],
                 action='wheel installation', lock=lock)
            _probe(tmp, release.version)
    return True
