"""LrC 16.0 startup watcher: once per Classic process, click Scripts > Apply verified performance fixes
(APPLY16.lua, installed as Scripts menu entry 02) through the already-authorized Lightroom Performance Helper,
then read the run's receipts. Never clicks again while a request may still be pending.

Paths come from lrc16_watcher.private.json next to this file (or $LRC16_WATCHER_CONFIG):
  state        folder with MANIFEST.json, AUTOMATION-AUTHORIZED.json, runs/ and lifecycle/
  helper_root  folder where the helper app reads HELPER-REQUEST.txt and writes HELPER-RESPONSE.txt
  helper_app   the Accessibility-authorized helper app
  catalog      the .lrcat the installer is built for; only read here (its Sync queue, every 5 min)
MANIFEST.json pins this file by absolute path and SHA-256; re-pin after any edit. Its application_version is a
prefix: "16" accepts 16.0, 16.0.1, 16.1 and so on. See README.md."""
from pathlib import Path
import argparse, datetime, fcntl, hashlib, json, os, plistlib, re, subprocess, time, uuid
CONFIG = Path(os.environ.get('LRC16_WATCHER_CONFIG') or Path(__file__).resolve().with_name('lrc16_watcher.private.json'))
_cfg = {k: Path(v).expanduser() for k, v in json.loads(CONFIG.read_text()).items()}
ROOT, HELPER_ROOT, HELPER_APP = _cfg['state'], _cfg['helper_root'], _cfg['helper_app']
CATALOG = _cfg.get('catalog')
SYNC_LOG = Path.home() / 'Library/Logs/Adobe/Lightroom/LrClassicLogs/LrCatDownloadOperations.log'
APP = Path('/Applications/Adobe Lightroom Classic/Adobe Lightroom Classic.app')
EXE = str(APP / 'Contents/MacOS/Adobe Lightroom Classic')
PHASES = ('trigger', 'point', 'mapcount', 'finish')
GOOD = {'true', 'ALREADY_ACTIVE'}
def good(phase, res): return res in GOOD or phase == 'finish' and re.match(r'(NOTHING|SUBMITTED|HELD)\b', res)
SYNC_CHECK_EVERY = 300   # read the catalog's Sync queue at most this often
STUCK_AFTER = 1800       # a record 'updating' this long in the current process gets a popup (quit and reopen)
MIN_UPTIME = 90          # let the catalog open before the first click
MAX_CLICKS = 3           # total clicks per Classic process (only for WAIT_TRANSACTION retries)
RETRY_AFTER = 180
WAIT_BACKOFF_FIRST, WAIT_BACKOFF_MAX, WAIT_MAX_ATTEMPTS = 60, 1800, 20
MAIN_CATALOG_WAIT_LIMIT = 3  # a different catalog cannot become the main one inside one process; allow for slow opening
RENEW_MIN_INTERVAL, RENEW_MAX = 3600, 200  # re-click after a clean expiry of point/mapcount in a long-lived process
NATIVE_TIMEOUT = 1800    # only reported; a missing callback never permits another click

def sha(p): return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def save(p, v):
    tmp = p.with_suffix('.temporary'); tmp.write_text(json.dumps(v, indent=2)); os.replace(tmp, p)
def utc(): return datetime.datetime.now(datetime.timezone.utc).isoformat()

def version_ok(installed, pinned): return installed == pinned or installed.startswith(pinned + '.')

def outcome(ui, native):
    if 'WRONG_CATALOG nil' in ui: return 'retry_no_catalog_yet', {}
    if 'WRONG_CATALOG' in ui: return 'wrong_catalog', {}
    if 'PREVIOUS_REQUEST_PENDING' in ui: return 'previous_request_pending', {}
    if 'actual server error=' in ui: return 'failed_native', {}
    if 'native callback result=' not in ui: return 'waiting_native_callback', {}
    phases = {m.group(1): (m.group(2), m.group(3)) for m in re.finditer(r'PHASE (\w+) ok=(\w+) result=(.*)', native)}
    if set(phases) != set(PHASES): return 'failed_phase_receipt', phases
    if all(ok == 'true' and good(p, res) for p, (ok, res) in phases.items()): return 'verified', phases
    if all(ok == 'true' and (good(p, res) or res == 'WAIT_TRANSACTION') for p, (ok, res) in phases.items()): return 'retry_wait_transaction', phases
    return 'failed_phase', phases

def after_helper(state, answer, now):
    if answer == 'CLICK_SUBMITTED': return
    if answer == 'WAIT_FOR_MAIN_CATALOG':
        n = state.get('main_catalog_waits', 0) + 1; state['main_catalog_waits'] = n
        if n >= MAIN_CATALOG_WAIT_LIMIT: state['phase'] = 'skipped_not_main_catalog'; return
    if answer.startswith('WAIT_FOR_'):
        n = state.get('wait_attempts', 0) + 1; state['wait_attempts'] = n
        if n >= WAIT_MAX_ATTEMPTS: state['phase'] = 'gave_up_' + answer; return
        state['phase'] = 'not_dispatched'; state['clicks'] -= 1
        state['next_attempt_epoch'] = now + min(WAIT_BACKOFF_FIRST * 2 ** (n - 1), WAIT_BACKOFF_MAX); return
    state['phase'] = 'blocked_' + answer

def ended_phases(runs, first_run):
    """(clean, bad): point/mapcount phases whose newest INSTALLED/RESTORED line in this process's runs says they ended,
    split into clean bound expiries and everything else (mismatch, error, failed restore)."""
    out, bad = [], []
    for phase in ('point', 'mapcount'):
        last = None
        for run in runs.iterdir():
            f = run / phase / 'native.txt'
            if not run.is_dir() or run.name < first_run or not f.exists(): continue
            text = f.read_text(errors='replace')
            if 'NOT_RESTORED' in text and phase not in bad: bad.append(phase)
            for m in re.finditer(r'^(\d+\.\d+) (INSTALLED |RESTORED reason=)(.*)$', text, re.M):
                if last is None or float(m.group(1)) > last[0]: last = (float(m.group(1)), m.group(2), m.group(3))
        if last and last[1].startswith('RESTORED'):
            if not re.match(r'(bound reached|final timer)', last[2]) or 'mismatches=0' not in last[2] or re.search(r'errors=[1-9]', last[2]):
                if phase not in bad: bad.append(phase)
            else: out.append(phase)
    return out, bad

QUIET = {'not_dispatched', 'click_submitted', 'verified', 'skipped_not_main_catalog', 'wrong_catalog'}  # no failure popup

def alert_for(version, pinned, key, state, bad, hung=()):
    """(once-only key, text) of the popup this tick should show, or None."""
    ask = '\n\nAsk Claude Code to recheck the LrC launcher.'
    if not version_ok(version, pinned):
        return f'unsupported-{version}', f'Lightroom Classic is now {version}. The performance fixes are made for {pinned}.x and were NOT applied.' + ask
    if state['phase'] not in QUIET:
        return f'{key}-{state["phase"]}', f'The performance fixes did not go in on Lightroom Classic {version} ({state["phase"]}).' + ask
    if state.get('slow_reported'):
        return f'{key}-slow', f'Lightroom Classic {version} has not answered the performance-fix request for {NATIVE_TIMEOUT // 60} minutes.' + ask
    if bad:
        return f'{key}-bad-{"-".join(bad)}', f'A performance fix turned itself off on Lightroom Classic {version} after an error or a wrong answer: {", ".join(bad)}.' + ask
    done = state.get('finish_done_epoch')  # only judge rows seen after the finish run answered, plus 2 min
    left = [d for d in state.get('finish_tried', []) if d in state.get('still_updating', [])] if done and state.get('sync_checked', 0) > done + 120 else []
    if left:
        return f'{key}-unfinished-{"-".join(left)}', f'Sync is still stuck on {len(left)} record(s) after the launcher asked Lightroom Classic to finish them.' + ask
    if hung:
        return f'{key}-hung-{"-".join(hung)}', (f'Sync has been stuck on {len(hung)} record(s) for over {STUCK_AFTER // 60} minutes. '
            'Quit and reopen Lightroom Classic; the launcher will then finish them.\n\nIf it stays stuck, ask Claude Code to recheck the LrC launcher.')
    if state['phase'] == 'verified' and f'new-{version}' not in shown():
        return f'new-{version}', f'Lightroom Classic {version} is new here. All performance fixes went in.' + ask
    return None

def shown():
    f = ROOT / 'popups.json'; return json.loads(f.read_text()) if f.exists() else {}

def popup_once(alert):
    """Recorded before it is shown, so a popup can never repeat."""
    seen = shown()
    if not alert or alert[0] in seen: return
    seen[alert[0]] = utc(); save(ROOT / 'popups.json', seen)
    script = ('on run argv\ndisplay dialog (item 1 of argv) with title "Lightroom launcher" buttons {"OK"} '
              'default button 1 with icon caution giving up after 600\nend run')
    subprocess.run(['/usr/bin/osascript', '-e', script, alert[1]], capture_output=True)

def updating_rows():
    """{ozDocId: revId} of AgPendingOzDocs rows in state 'updating'; None if the catalog could not be read now."""
    import sqlite3
    try:
        from urllib.parse import quote
        c = sqlite3.connect(f'file:{quote(str(CATALOG))}?mode=ro', uri=True, timeout=2)
        try:
            c.execute('PRAGMA query_only = 1')
            return dict(c.execute("SELECT ozDocId, revId FROM AgPendingOzDocs WHERE state = 'updating'").fetchall())
        finally: c.close()
    except sqlite3.Error: return None

def processing_started(doc):
    """Epoch of the last 'starting processAssetReadyPayload <doc>' in Lightroom's Sync log, or None if it is absent
    or a later 'Ending processAssetReadyPayload <doc>' exists."""
    r = subprocess.run(['/usr/bin/grep', '-a', '-F', 'processAssetReadyPayload ' + doc, str(SYNC_LOG)], capture_output=True, text=True)
    last = None
    for line in r.stdout.splitlines():
        m = re.match(r'(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\.\d+([+-]\d\d:\d\d)', line)
        if not m: continue
        t = datetime.datetime.fromisoformat(m.group(1) + m.group(2)).timestamp()
        last = (t, 'starting' in line.split('processAssetReadyPayload')[0])
    return last[0] if last and last[1] else None

def check_sync(state, launch_epoch, now):
    """Records to finish (left 'updating' by an earlier process) and records hung in this process."""
    if not CATALOG or now - state.get('sync_checked', 0) < SYNC_CHECK_EVERY: return None
    rows = updating_rows()
    if rows is None: return None
    state['sync_checked'] = now
    orphans, hung = {}, []
    for doc, rev in rows.items():
        start = processing_started(doc)
        if start is None: continue
        if start < launch_epoch: orphans[doc] = rev
        elif now - start > STUCK_AFTER: hung.append(doc)
    state['still_updating'] = sorted(set(orphans) | set(hung))
    return orphans, hung

def classic_pid():
    ps = subprocess.run(['/bin/ps', '-axo', 'pid=,etime=,comm='], capture_output=True, text=True, check=True).stdout
    rows = [l.split(None, 2) for l in ps.splitlines() if l.strip().endswith(EXE)]
    if len(rows) != 1: return None
    pid, etime = int(rows[0][0]), rows[0][1]
    d, _, hms = etime.rpartition('-'); parts = [int(x) for x in hms.split(':')]
    while len(parts) < 3: parts.insert(0, 0)
    up = (int(d) if d else 0) * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]
    start = subprocess.run(['/bin/ps', '-p', str(pid), '-o', 'lstart='], capture_output=True, text=True, check=True).stdout.strip()
    return pid, start, up

def main():
    ap = argparse.ArgumentParser(); ap.add_argument('--dry-run', action='store_true'); args = ap.parse_args()
    if not (ROOT / 'AUTOMATION-AUTHORIZED.json').exists() and not args.dry_run: return
    lock = (ROOT / 'watcher.lock').open('a')
    try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError: return
    manifest = json.loads((ROOT / 'MANIFEST.json').read_text())
    for path, h in manifest['sha256'].items():
        if sha(path) != h: raise RuntimeError('Pinned file changed: ' + path)
    version = plistlib.loads((APP / 'Contents/Info.plist').read_bytes())['CFBundleShortVersionString']
    found = classic_pid()
    if not found: return
    if not version_ok(version, manifest['application_version']):
        if not args.dry_run: popup_once(alert_for(version, manifest['application_version'], '', {}, []))
        return
    pid, start, up = found
    key = hashlib.sha256((str(pid) + ':' + start).encode()).hexdigest()[:24]
    folder = ROOT / 'lifecycle' / key; folder.mkdir(parents=True, exist_ok=True); statefile = folder / 'state.json'
    state = json.loads(statefile.read_text()) if statefile.exists() else {'pid': pid, 'launch_time': start, 'app_version': version, 'phase': 'not_dispatched', 'clicks': 0, 'history': []}
    runs = ROOT / 'runs'; runs.mkdir(exist_ok=True)
    bad = ended_phases(runs, Path(state['history'][0]['run']).name)[1] if state['phase'] == 'verified' and state['history'] else []
    launch_epoch = time.time() - up
    checked = check_sync(state, launch_epoch, time.time())
    orphans, hung = checked or ({}, [])
    if checked and not args.dry_run: save(statefile, state)
    new = {d: v for d, v in orphans.items() if d not in state.get('finish_tried', [])}
    if new and state['phase'] in ('verified', 'not_dispatched') and not args.dry_run:
        (ROOT / 'FINISH-REQUEST.txt').write_text(''.join(f'{d} {v}\n' for d, v in new.items()))
        state.setdefault('finish_tried', []).extend(new); state['phase'] = 'not_dispatched'; state['clicks'] = 0
        state.setdefault('history_finish', []).append({'utc': utc(), 'docs': new}); save(statefile, state)
    if args.dry_run and (orphans or hung): print(json.dumps({'finish': orphans, 'hung_in_this_process': hung}))
    if not args.dry_run: popup_once(alert_for(version, manifest['application_version'], key, state, bad, hung))
    if state['phase'] == 'click_submitted':
        fresh = sorted(x.name for x in runs.iterdir() if x.is_dir() and x.name not in state['prior_runs'])
        if len(fresh) > 1: state['phase'] = 'ambiguous_native_receipts'; save(statefile, state); return
        if len(fresh) == 1:
            run = runs / fresh[0]
            ui = (run / 'UI.txt').read_text() if (run / 'UI.txt').exists() else ''
            native = (run / 'native.txt').read_text() if (run / 'native.txt').exists() else ''
            result, phases = outcome(ui, native)
            if result == 'waiting_native_callback':
                if time.time() - state['click_epoch'] > NATIVE_TIMEOUT and not state.get('slow_reported'):
                    state['slow_reported'] = utc(); save(statefile, state)
                return  # never click again while the request may be pending
            state['history'].append({'run': str(run), 'result': result, 'phases': phases, 'observed_utc': utc()})
            if (ROOT / 'FINISH-REQUEST.txt').exists():
                (ROOT / 'FINISH-REQUEST.txt').unlink(); state['finish_done_epoch'] = time.time()
            if result in ('retry_wait_transaction', 'retry_no_catalog_yet') and state['clicks'] < MAX_CLICKS:
                state['phase'] = 'not_dispatched'; state['next_attempt_epoch'] = time.time() + RETRY_AFTER
            else:
                state['phase'] = 'gave_up_' + result if result.startswith('retry_') else result
            save(statefile, state)
        return
    if state['phase'] == 'verified' and state['history'] and state.get('renewals', 0) < RENEW_MAX and time.time() - state.get('click_epoch', 0) > RENEW_MIN_INTERVAL:
        gone = [] if bad else ended_phases(runs, Path(state['history'][0]['run']).name)[0]
        if args.dry_run: print(json.dumps({'pid': pid, 'expired_cleanly': gone}))
        if gone and not args.dry_run:
            state.update(phase='not_dispatched', clicks=0, renewals=state.get('renewals', 0) + 1); state.setdefault('renewal_log', []).append({'utc': utc(), 'expired': gone})
            save(statefile, state)
    if state['phase'] != 'not_dispatched': return
    if up < MIN_UPTIME or time.time() < state.get('next_attempt_epoch', 0): return
    if args.dry_run:
        print(json.dumps({'pid': pid, 'launch_time': start, 'uptime': up, 'app_version': version, 'would_dispatch': True, 'pins_verified': True})); return
    state.update(phase='click_submitted', prior_runs=sorted(x.name for x in runs.iterdir() if x.is_dir()), click_epoch=time.time(), intent_utc=utc())
    state['clicks'] += 1; save(statefile, state)
    nonce = uuid.uuid4().hex
    (HELPER_ROOT / 'HELPER-REQUEST.txt').write_text(str(pid) + '\n' + nonce + '\n' + str(int(time.time()) + 120))
    state['helper_nonce'] = nonce; save(statefile, state)
    r = subprocess.run(['/usr/bin/open', '-W', '-g', '-n', str(HELPER_APP)], capture_output=True, text=True)
    resp = (HELPER_ROOT / 'HELPER-RESPONSE.txt').read_text().splitlines() if (HELPER_ROOT / 'HELPER-RESPONSE.txt').exists() else []
    answer = resp[1].strip() if r.returncode == 0 and len(resp) == 2 and resp[0] == nonce else 'UNVERIFIED_HELPER_RESPONSE'
    state.update(helper_exit=r.returncode, helper_answer=answer, helper_error=r.stderr.strip())
    if r.returncode: state['phase'] = 'failed_ui_automation'
    else: after_helper(state, answer, time.time())
    save(statefile, state)

if __name__ == '__main__': main()
