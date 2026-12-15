"""Digest, clean environment, output containment, and SQLite snapshot helpers for index_window."""
from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3


def digest(path):
    value = hashlib.sha256()
    with Path(path).open('rb') as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b''):
            value.update(chunk)
    return value.hexdigest()


def environment(home):
    return {'PATH': os.defpath, 'HOME': str(home), 'LC_ALL': 'C', 'TZ': 'UTC',
            'XDG_CONFIG_HOME': str(Path(home) / '.config'),
            'XDG_STATE_HOME': str(Path(home) / '.local/state'),
            'PYTHONDONTWRITEBYTECODE': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
            'GIT_CONFIG_NOSYSTEM': '1'}


def output_path(output, storage_root, sources):
    output = Path(output).resolve()
    storage_root = Path(storage_root).resolve(strict=True)
    if output == storage_root or not output.is_relative_to(storage_root):
        raise ValueError('output must be below declared persistent storage root')
    for source in sources:
        source = Path(source).resolve()
        if output.is_relative_to(source) or source.is_relative_to(output):
            raise ValueError('output overlaps a source or live state')
    return output


def capture_sqlite(source, blob):
    """Use SQLite backup for a consistent read-only snapshot, including committed WAL."""
    source, blob = Path(source).resolve(strict=True), Path(blob)
    if blob.exists():
        raise ValueError('SQLite snapshot output already exists')
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as reader, \
         closing(sqlite3.connect(blob)) as writer:
        reader.backup(writer)
    return {'path': str(source), 'blob': str(blob), 'sha256': digest(blob),
            'size': blob.stat().st_size}
