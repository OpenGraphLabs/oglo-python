"""Pin an SDK wheel for review or check the exact CI download before publication."""
from __future__ import annotations

import argparse
from email.parser import BytesParser
import hashlib
import json
from pathlib import Path
import zipfile

from packaging.specifiers import SpecifierSet
from packaging.version import Version


INDEX = Path(__file__).resolve().parents[1] / 'sdk-releases.json'


def prepare(wheel: Path, index: Path, *, summary=None):
    with zipfile.ZipFile(wheel) as archive:
        metadata, = [name for name in archive.namelist() if name.endswith('.dist-info/METADATA')]
        meta = BytesParser().parsebytes(archive.read(metadata))
    version = Version(meta['Version'])
    if (meta['Name'] != 'oglo' or version.local or version.epoch or len(version.release) != 3 or
            wheel.name != f'oglo-{version}-py3-none-any.whl'):
        raise ValueError('expected the official universal oglo wheel')
    entry = dict(version=str(version), sha256=hashlib.sha256(wheel.read_bytes()).hexdigest(),
                 size=wheel.stat().st_size, requires_python=str(SpecifierSet(meta['Requires-Python'])))
    data = json.loads(index.read_text(encoding='utf-8'))
    if data['schema'] != 1:
        raise ValueError('unexpected SDK index format')
    others = [x for x in data['releases'] if x['version'] != str(version)]
    if summary is None:
        matches = [x for x in data['releases'] if x['version'] == str(version)]
        if len(matches) != 1 or any(matches[0][k] != v for k, v in entry.items()):
            raise ValueError('CI wheel does not match the reviewed SDK release. Do not publish.')
        return
    if not summary.isprintable() or not 0 < len(summary.strip()) <= 180:
        raise ValueError('write one printable line of at most 180 characters')
    entry['summary'] = summary.strip()
    data['releases'] = [entry, *others]
    index.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('wheel', type=Path)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--summary', help='write an entry for review with this one-line description')
    action.add_argument('--check', action='store_true', help='check an existing pin without modifying it')
    args = parser.parse_args()
    prepare(args.wheel, INDEX, summary=args.summary)
