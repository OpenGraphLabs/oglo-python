"""Exercise real pip upgrades inside check_installer's disposable environment."""
from __future__ import annotations

import base64
import csv
import hashlib
import importlib.metadata
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import zipfile


_PRIOR = '0.0.0.dev1'


def previous_wheel(wheel, directory):
    """Build an earlier updater-enabled test wheel without editing an installation."""
    original = wheel.name.split('-')[1]
    prior = directory / f'oglo-{_PRIOR}-py3-none-any.whl'
    record = io.StringIO()
    rows = csv.writer(record)
    prefix = f'oglo-{original}.dist-info/'
    target = f'oglo-{_PRIOR}.dist-info/'
    with zipfile.ZipFile(wheel) as src, zipfile.ZipFile(prior, 'x', zipfile.ZIP_DEFLATED) as dst:
        for name in src.namelist():
            if name == prefix + 'RECORD':
                continue
            data = src.read(name)
            if name in ('oglo/__init__.py', prefix + 'METADATA'):
                data = data.replace(original.encode(), _PRIOR.encode(), 1)
            name = name.replace(prefix, target)
            dst.writestr(name, data)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip('=')
            rows.writerow((name, 'sha256=' + digest, len(data)))
        rows.writerow((target + 'RECORD', '', ''))
        dst.writestr(target + 'RECORD', record.getvalue())
    return prior


def exercise(root, wheel, mode):
    import oglo
    from oglo import _sdk_release, _sdk_updates
    from oglo._firmware_package import settings_path

    if (sys.prefix == sys.base_prefix or Path(sys.prefix).resolve() != root / 'venv'
            or Path(os.environ['OGLO_STATE_DIR']).resolve() != root / 'state'
            or not Path(oglo.__file__).resolve().is_relative_to(root / 'venv')
            or oglo.__version__ != _PRIOR or importlib.metadata.version('oglo') != _PRIOR):
        raise SystemExit('Use tools/check_installer.py with its disposable test wheel.')
    original = wheel.name.split('-')[1]
    saved_firmware = settings_path().read_bytes()
    data = wheel.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    release = dict(version=original, size=len(data), sha256=sha, requires_python='>=3.10',
                   summary='Test release')
    responses = {
        _sdk_release._INDEX: json.dumps({'schema': 1, 'releases': [release]}).encode(),
        f'{_sdk_release._DOWNLOADS}/v{original}/SHA256SUMS.txt': f'{sha}  {wheel.name}'.encode(),
        f'{_sdk_release._DOWNLOADS}/v{original}/{wheel.name}': data,
    }
    _sdk_release._read = lambda url, *a, **kw: responses[url]
    if mode == 'manual':
        result = oglo.update()
        assert result == original == importlib.metadata.version('oglo')
    else:
        oglo.set_update_mode('auto')
        _sdk_updates.schedule_check()
        assert importlib.metadata.version('oglo') == _PRIOR
    assert settings_path().read_bytes() == saved_firmware


def check(python, wheel, root, env):
    env = {k: v for k, v in env.items() if not k.upper().startswith('PIP_')}
    env['PIP_CONFIG_FILE'] = os.devnull
    env.pop('OGLO_SDK_UPDATES', None)
    prior = previous_wheel(wheel, root)
    # Confirm the next interpreter sees the actual CI wheel in both modes.
    verify = '''import oglo, sys, importlib.metadata as m
from oglo._firmware_package import auto_update_enabled
assert auto_update_enabled()
assert oglo.__version__ == m.version('oglo') == sys.argv[1]
print('SDK UPGRADE CHECK PASSED:', sys.argv[2], oglo.__version__)
'''
    for mode in ('manual', 'auto'):
        subprocess.run([str(python), '-I', '-m', 'pip', 'install', '--no-index', '--no-deps',
                        '--no-input', str(prior)], cwd=root, env=env, check=True)
        subprocess.run([str(python), '-I', '-B', str(Path(__file__).resolve()),
                        str(root), str(wheel), mode], cwd=root, env=env, check=True)
        subprocess.run([str(python), '-I', '-c', verify, wheel.name.split('-')[1], mode],
                       cwd=root, env=env, check=True)


if __name__ == '__main__':
    exercise(Path(sys.argv[1]).resolve(), Path(sys.argv[2]), sys.argv[3])
