"""Tiny subprocess owner for cutover interruption tests; no native or trial data."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from obs.pilots import index_cutover, _index_inputs


def main():
    root, mode = Path(sys.argv[1]), sys.argv[2]
    frozen = root / 'frozen'
    frozen.mkdir(exist_ok=True)
    initial, judgments = frozen / 'initial', frozen / 'judgments'
    initial.write_bytes(b'opaque starting database')
    judgments.write_bytes(b'')
    dependencies = {'judgments': index_cutover._descriptor(judgments)}
    manifest = {'fixed': {'source_home': '/original', 'now_ms': 1, 'hostname': 'test'},
                'builds': {'old': {'route': 'decoder'}, 'new': {'route': 'decoder'}},
                'starting_index': index_cutover._descriptor(initial), 'archive_roots': [],
                'schedules': [{'name': 'full', 'steps': [{'capture': 0}]}]}
    identities = {'old': {'tree': 'old'}, 'new': {'tree': 'new'}, 'inputs_sha256': 'inputs'}
    index_cutover._validate = lambda *args, **kwargs: (
        manifest, [{'roots': [], 'files': []}], dependencies, identities, Path(args[1]))

    def environment(output, layout, deps):
        env = _index_inputs.environment(layout['home'])
        env['FROZEN_REFUSALS'] = str(output / 'refusals')
        return env, deps

    index_cutover._environment = environment
    index_cutover.WORKER = root / 'worker.py'
    original_popen = subprocess.Popen

    def popen(*args, **kwargs):
        process = original_popen(*args, **kwargs)
        with (root / 'spawned').open('a') as handle:
            handle.write(str(process.pid) + '\n')
        hasher = args[0] == ['/usr/bin/sha256sum']
        inject = ((mode in ('launch-pipeline', 'launch-producer') and not hasher)
                  or (mode == 'launch-hasher' and hasher))
        if inject:
            # The real child exists, but production has not received or registered its handle.
            os.kill(os.getpid(), int(sys.argv[3]))
        if inject or (mode == 'launch-hasher' and not hasher):
            deadline = time.monotonic() + 5
            while not (root / 'started').exists() and time.monotonic() < deadline:
                time.sleep(.01)
        if not (root / 'succeed').exists():
            blocked = next(line.split()[1] for line in Path('/proc/' + str(process.pid) + '/status').read_text().splitlines()
                           if line.startswith('SigBlk:'))
            with (root / 'child-masks').open('a') as handle:
                handle.write(blocked + '\n')
        return process

    subprocess.Popen = popen
    if mode in ('blind', 'launch-producer', 'launch-hasher'):
        def job(job, path, **kwargs):
            path.write_text(json.dumps(job))
            return index_cutover._blind([sys.executable, '-B', '-S', str(root / 'worker.py'), str(path)],
                                       env=job['env'], cwd=path.parent)
        index_cutover._job = job
    result = index_cutover.run(frozen / 'inputs', root / 'output', old_checkout=root / 'old',
        new_checkout=root / 'new', decoder_revision='d' * 40, now_ms=1, hostname='test',
        jobs=['old/full'], resume=(root / 'succeed').exists(),
        worker_timeout=1 if mode == 'pipeline-timeout' else 18000)
    print(json.dumps(result))


if __name__ == '__main__':
    main()
