"""Makes a Fetch TV box look like an HDHomeRun tuner with an XMLTV guide."""

import os
import re
import shutil
import subprocess
from importlib.metadata import version
from pathlib import Path


def _release_version(tag):
    """Convert git describe output to a Python package version."""
    match = re.fullmatch(r'v?(\d+\.\d+\.\d+)(?:-(\d+)-(g[0-9a-f]+))?', tag)
    if not match:
        return '0.0.0+unknown'
    release, distance, commit = match.groups()
    return f'{release}.post{distance}+{commit}' if distance else release


def _version():
    root = Path(__file__).resolve().parents[1]
    if not (root / 'pyproject.toml').is_file():
        # Installed wheels carry the version resolved at build time.
        return version('fetchtv-pvr')
    if tag := os.getenv('FETCHTV_PVR_VERSION'):
        return _release_version(tag)
    if (root / '.git').exists() and (git := shutil.which('git')):
        try:
            return _release_version(subprocess.check_output(  # noqa: S603
                [git, 'describe', '--tags', '--match', 'v[0-9]*'],
                cwd=root, stderr=subprocess.DEVNULL, text=True, timeout=5,
            ).strip())
        except (OSError, subprocess.SubprocessError):
            pass
    # Source distributions contain the already resolved version.
    metadata = root / 'PKG-INFO'
    if metadata.is_file():
        for line in metadata.read_text(encoding='utf-8').splitlines():
            if line.startswith('Version: '):
                return line.removeprefix('Version: ')
    return _release_version('$Format:%(describe:tags,match=v[0-9]*)$')


__version__ = _version()
