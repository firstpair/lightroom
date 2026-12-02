"""Click Scripts 02 (APPLY16) once through the authorized helper for the given Classic PID; wait for that run's DONE.
Usage: lrc16_click_once.py PID. Uses the same lrc16_watcher.private.json as lrc16_watcher.py."""
import json, os, sys, time, subprocess, uuid, pathlib
CONFIG = pathlib.Path(os.environ.get('LRC16_WATCHER_CONFIG') or pathlib.Path(__file__).resolve().with_name('lrc16_watcher.private.json'))
_cfg = {k: pathlib.Path(v).expanduser() for k, v in json.loads(CONFIG.read_text()).items()}
PID = int(sys.argv[1]); B, H = _cfg['state'], _cfg['helper_root']
before = set(os.listdir(B / 'runs')); nonce = uuid.uuid4().hex
(H / 'HELPER-REQUEST.txt').write_text(f'{PID}\n{nonce}\n{int(time.time()) + 120}')
subprocess.run(['/usr/bin/open', '-W', '-g', '-n', str(_cfg['helper_app'])])
resp = (H / 'HELPER-RESPONSE.txt').read_text().splitlines(); print('helper', resp, flush=True)
if resp != [nonce, 'CLICK_SUBMITTED']: sys.exit(1)
t0 = time.time(); run = None
while time.time() - t0 < 600:
    new = set(os.listdir(B / 'runs')) - before
    if new: run = B / 'runs' / sorted(new)[-1]
    if run and (run / 'native.txt').exists() and 'DONE' in (run / 'native.txt').read_text(): break
    time.sleep(5)
print(run); [print(open(f).read()) for f in [run / 'UI.txt', run / 'native.txt'] if f.exists()]
