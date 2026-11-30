"""Exercise held-file indexing with the pinned command and isolated test environment."""
from support.harness_metadata import DECLARATIONS
import os
import tempfile
from pathlib import Path
from obs import decoder
from obs.decoder.index import IndexClient
from obs.harness.index import IndexAdapter
from obs.index import db

CHECKOUT = Path(__file__).resolve().parents[2]


def index_sample(conn, path, now_ms, **kwargs):
    return index_harness(conn, 'claude-code', path, now_ms, **kwargs)


def index_harness(conn, harness, path, now_ms, **kwargs):
    path = Path(path)
    with tempfile.TemporaryDirectory() as home:
        env = {'PATH': os.defpath, 'HOME': home,
               'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}
        with IndexClient(env, CHECKOUT, decoder.pinned_revision(CHECKOUT),
                         roots=[{'harness': harness, 'path': str(path.parent)}],
                         harnesses=(harness,)) as client:
            return db.index_file(conn, harness, path, None, now_ms,
                                 adapter_factory=lambda source: IndexAdapter(
                                     client, source, declaration=DECLARATIONS[harness], harness=harness), **kwargs)


def map_pinned(name, cuts=()):
    """Decode an unmodified HQ sample, optionally resuming at exact byte cuts."""
    import hashlib
    import json
    root = CHECKOUT / 'tests/fixtures/harness-evidence/index/native'
    provenance = json.loads((root / 'SOURCE.json').read_text())
    data = (root / name).read_bytes()
    assert hashlib.sha256(data).hexdigest() == provenance['files'][name]['sha256']
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        path = home / name
        env = {'PATH': os.defpath, 'HOME': str(home)}
        with IndexClient(env, CHECKOUT, decoder.pinned_revision(CHECKOUT),
                         roots=[{'harness': 'claude-code', 'path': str(home)}], harnesses=('claude-code', 'codex')) as client:
            state, result = {}, []
            for cut in (*cuts, len(data)):
                path.write_bytes(data[:cut])
                info = path.stat()
                source = {'path': str(path), 'size': info.st_size,
                          'identity': {'device': info.st_dev, 'inode': info.st_ino}}
                rows = list(IndexAdapter(client, source, declaration=DECLARATIONS['claude-code']).parse([], state))
                result.append((rows, json.loads(json.dumps(state))))
            return result
