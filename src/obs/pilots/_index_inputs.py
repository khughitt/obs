"""Freeze held-handle source versions and reproduce their exact append schedules."""
import hashlib
import json
import os
from pathlib import Path
import shutil


def digest(path):
    value=hashlib.sha256()
    with Path(path).open('rb') as handle:
        for chunk in iter(lambda:handle.read(1<<20),b''):value.update(chunk)
    return value.hexdigest()


def environment(home):
    return {'PATH':os.defpath,'HOME':str(home),'LC_ALL':'C','TZ':'UTC',
            'XDG_CONFIG_HOME':str(Path(home)/'.config'),'XDG_STATE_HOME':str(Path(home)/'.local/state'),
            'PYTHONDONTWRITEBYTECODE':'1','GIT_CONFIG_GLOBAL':'/dev/null','GIT_CONFIG_NOSYSTEM':'1'}


def output_path(output,storage_root,sources):
    output=Path(output).resolve();storage_root=Path(storage_root).resolve(strict=True)
    if output==storage_root or not output.is_relative_to(storage_root):
        raise ValueError('output must be below declared persistent storage root')
    for source in sources:
        source=Path(source).resolve()
        if output.is_relative_to(source) or source.is_relative_to(output):
            raise ValueError('output overlaps a source or live state')
    return output


def load(path):
    value=json.loads(Path(path).read_text())
    if value.get('schema')!='obs-index-pilot/1' or value.get('complete') is not True:
        raise ValueError('incomplete or unknown capture manifest')
    for entry in value['files']:
        if entry['status'] not in ('captured','deleted'):raise ValueError('failed capture source')
        blob=Path(entry['blob'])
        if blob.stat().st_size!=entry['size'] or digest(blob)!=entry['sha256']:raise ValueError('captured bytes changed')
    return value


def _mapping(phases,root):
    """Derive the complete source layout without touching the filesystem."""
    root=Path(root)
    declared=phases[-1].get('roots',[])
    roots=[];root_map={}
    for number,original in enumerate(declared):
        path=Path(original['path'])
        scratch=root/'logical'/str(number)/path.parent.name/path.name
        roots.append({**original,'path':str(scratch)})
        root_map[str(path)]=str(scratch)
    slots={};paths={};read_paths={}
    for phase in phases:
        for entry in phase['files']:
            key=json.dumps([entry['path'],entry['identity']],sort_keys=True)
            token=hashlib.sha256(key.encode()).hexdigest()
            pool=root/'pool'/token
            slots[key]=str(pool)
            original=Path(entry['path'])
            matches=[Path(path) for path in root_map if original.is_relative_to(path)]
            if not matches:raise ValueError('source is outside declared logical roots')
            source_root=max(matches,key=lambda path:len(path.parts))
            logical=Path(root_map[str(source_root)])/original.relative_to(source_root)
            paths[entry['path']]=str(logical)
            physical=root/'archives'/hashlib.sha256(entry['path'].encode()).hexdigest() if entry.get('archive_control') else logical
            read_paths[entry['path']]=str(physical)
    return {'root':str(root),'slots':slots,'paths':paths,'read_paths':read_paths,'roots':roots,
            'root_map':root_map,'original_to_scratch':paths,'scratch_to_original':{value:key for key,value in paths.items()}}


def prepare(phases,root):
    """Freeze a generic root remap and one inode slot per captured source identity."""
    layout=_mapping(phases,root)
    root=Path(root);root.mkdir(parents=True,exist_ok=False)
    (root/'pool').mkdir()
    for declared in layout['roots']:Path(declared['path']).mkdir(parents=True,exist_ok=True)
    for slot in layout['slots'].values():Path(slot).touch()
    for path in [*layout['paths'].values(),*layout['read_paths'].values()]:
        Path(path).parent.mkdir(parents=True,exist_ok=True)
    return layout


def materialize(phase,layout,*,database_output,storage_root):
    selected=[];present=set()
    for entry in phase['files']:
        logical=layout['paths'][entry['path']]
        physical=Path(layout['read_paths'][entry['path']])
        if entry['status']=='deleted':continue
        key=json.dumps([entry['path'],entry['identity']],sort_keys=True)
        pool=Path(layout['slots'][key])
        mode=pool.stat().st_mode & 0o777
        # Only the owned inode slot becomes writable; captured/native files stay unchanged.
        os.chmod(pool,mode | 0o200)
        try:
            with pool.open('wb') as target,Path(entry['blob']).open('rb') as source:shutil.copyfileobj(source,target)
        finally:
            os.chmod(pool,entry.get('mode',mode) & 0o777)
        os.utime(pool,ns=(entry['mtime_ns'],entry['mtime_ns']))
        # rename between two hardlinks to one inode is a no-op and leaves the swap.
        if not physical.exists() or not os.path.samefile(pool,physical):
            swap=physical.with_suffix('.swap');os.link(pool,swap);os.replace(swap,physical)
        info=physical.stat();present.add(str(physical))
        selected.append({**entry,'original_path':entry['path'],'captured_identity':entry['identity'],'path':logical,
                         'read_path':str(physical) if str(physical)!=logical else None,
                         'identity':{'device':info.st_dev,'inode':info.st_ino}})
    for path in layout['read_paths'].values():
        if path not in present:Path(path).unlink(missing_ok=True)
    return {**phase,'roots':layout['roots'],'source_mapping':{'original_to_scratch':layout['original_to_scratch'],
            'scratch_to_original':layout['scratch_to_original'],'root_map':layout['root_map']},
            'output':str(database_output),'storage_root':str(storage_root),'files':selected}


def capture_file(source, blob):
    """Copy one stable held span; refuse a changing source rather than freeze mixed bytes."""
    source, blob = Path(source), Path(blob)
    with source.open('rb') as handle, blob.open('xb') as target:
        before = os.fstat(handle.fileno())
        remaining = before.st_size
        while remaining:
            chunk = handle.read(min(remaining, 1 << 20))
            if not chunk:
                raise ValueError('source shrank during capture')
            target.write(chunk)
            remaining -= len(chunk)
        after = os.fstat(handle.fileno())
    fields = ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns')
    if any(getattr(before, key) != getattr(after, key) for key in fields):
        raise ValueError('source changed during capture')
    with blob.open('rb') as handle:
        records = sum(chunk.count(b'\n') for chunk in iter(lambda: handle.read(1 << 20), b''))
    return {'path': str(source), 'blob': str(blob), 'size': before.st_size,
            'sha256': digest(blob), 'status': 'captured', 'complete_records': records,
            'identity': {'device': before.st_dev, 'inode': before.st_ino},
            'mtime_ns': before.st_mtime_ns, 'mode': before.st_mode & 0o777}


def capture_sqlite(source, blob):
    """Use SQLite backup for a consistent read-only snapshot, including committed WAL."""
    import sqlite3
    from contextlib import closing
    source, blob = Path(source).resolve(strict=True), Path(blob)
    if blob.exists():
        raise ValueError('SQLite snapshot output already exists')
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as reader, \
         closing(sqlite3.connect(blob)) as writer:
        reader.backup(writer)
    return {'path': str(source), 'blob': str(blob), 'sha256': digest(blob),
            'size': blob.stat().st_size}
