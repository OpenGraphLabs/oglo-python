"""Select an approved SDK wheel. No installer or URL comes from release text."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
import sys
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener, Request

from packaging.specifiers import SpecifierSet
from packaging.version import Version

from ._sdk_guard import SDKUpdateError


_INDEX = 'https://raw.githubusercontent.com/OpenGraphLabs/oglo-python/main/sdk-releases.json'
_DOWNLOADS = 'https://github.com/OpenGraphLabs/oglo-python/releases/download'
_MAX_WHEEL = 20 * 1024 * 1024
_MAX_INDEX = 64 * 1024
_RELEASE_HOSTS = {'github.com', 'objects.githubusercontent.com',
                  'release-assets.githubusercontent.com', 'github-releases.githubusercontent.com'}


class _ReleaseRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = urlsplit(newurl)
        if url.scheme != 'https' or url.netloc not in _RELEASE_HOSTS:
            raise SDKUpdateError('Unexpected OGLO SDK download redirect.')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _read(url, limit, *, timeout=5):
    request = Request(url, headers={'User-Agent': 'oglo-sdk-updater'})
    with build_opener(_ReleaseRedirects()).open(request, timeout=timeout) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise SDKUpdateError('SDK download exceeds its size limit.')
    return data


@dataclass(frozen=True)
class Release:
    version: str
    sha256: str
    size: int
    summary: str

    @property
    def filename(self):
        return f'oglo-{self.version}-py3-none-any.whl'

    @property
    def base_url(self):
        return f'{_DOWNLOADS}/v{self.version}'

    def download(self):
        data = _read(f'{self.base_url}/{self.filename}', self.size, timeout=45)
        if len(data) != self.size or hashlib.sha256(data).hexdigest() != self.sha256:
            raise SDKUpdateError('SDK wheel checksum failed. Nothing was installed.')
        return data


def select_release(index, installed):
    """Stay on stable for stable users. Development releases can advance to stable."""
    current = Version(installed)
    python = '.'.join(map(str, sys.version_info[:3]))
    if (not isinstance(index, dict) or type(index.get('schema')) is not int or
            index['schema'] != 1 or not isinstance(index.get('releases'), list)):
        raise ValueError('invalid SDK release index')
    choices = {}
    seen = set()
    for item in index['releases']:
        if not isinstance(item, dict):
            raise ValueError('invalid SDK release entry')
        name = item.get('version')
        if not isinstance(name, str) or not re.fullmatch(r'\d+\.\d+\.\d+(?:a\d+|b\d+|rc\d+)?(?:\.post\d+)?(?:\.dev\d+)?', name):
            raise ValueError('invalid SDK version')
        version = Version(name)
        if str(version) != name or version in seen:
            raise ValueError('duplicate or noncanonical SDK version')
        seen.add(version)
        requires = item.get('requires_python')
        release = Release(name, item.get('sha256'), item.get('size'), item.get('summary'))
        if (type(release.size) is not int or not 0 < release.size <= _MAX_WHEEL or
                not isinstance(release.sha256, str) or not re.fullmatch('[0-9a-f]{64}', release.sha256) or
                not isinstance(release.summary, str) or not release.summary.isprintable() or
                not release.summary.strip() or len(release.summary) > 180 or
                not isinstance(requires, str) or not requires.strip()):
            raise ValueError('invalid SDK wheel metadata')
        supported = SpecifierSet(requires)
        if (version > current and (current.is_prerelease or not version.is_prerelease)
                and python in supported):
            choices[version] = release
    return choices[max(choices)] if choices else None


def discover(installed):
    """A main-branch pin must also be live in the official public release."""
    index = json.loads(_read(_INDEX, _MAX_INDEX))
    release = select_release(index, installed)
    if release:
        sums = _read(f'{release.base_url}/SHA256SUMS.txt', 16 * 1024).decode('ascii')
        entries = [s for s in sums.splitlines() if s.endswith('  ' + release.filename)]
        if entries != [f'{release.sha256}  {release.filename}']:
            raise SDKUpdateError('The public SDK wheel does not match the approved release.')
    return release
