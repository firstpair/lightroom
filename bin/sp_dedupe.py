#!/usr/bin/python3 -I
"""Swap Cloud proxies that are byte-identical to a Classic Smart Preview for APFS clones of it.

  scan                 read-only; writes pairs.tsv (identical files that do not share blocks yet)
  apply [--limit N]    swap the next N pairs; the old Cloud inode is kept under retained/
  rollback             swap every journaled file back to its retained inode
  purge --yes          delete retained inodes; this is what actually frees the space
  auto                 one unattended pass: purge what Cloud has already accepted, scan, apply.
                       Exits quietly (code 0) if Lightroom (Cloud) is running.

Never opens a catalog. Only Cloud's proxies/ tree changes; Classic files are only read.
Changes are refused while Lightroom (Cloud) is running; Classic may stay open, because its
Smart Previews are only read and every file is re-hashed at the swap. Safe to rerun.

Paths come from sp_dedupe.private.json next to this script (or $SP_DEDUPE_CONFIG):
  {"classic": ".../<Catalog> Smart Previews.lrdata",
   "library": ".../Lightroom Library.lrlibrary/<catalog id>",
   "state":   "a directory on the same volume as the library"}
The state directory holds pairs.tsv, journal.jsonl and retained/. See README.md.
"""
import collections, concurrent.futures as cf, ctypes, fcntl, hashlib, json, os, shutil, struct, subprocess, sys, time

CONFIG = os.environ.get("SP_DEDUPE_CONFIG") or os.path.join(os.path.dirname(os.path.realpath(__file__)), "sp_dedupe.private.json")
try:
    with open(CONFIG) as fh:
        _cfg = {k: os.path.expanduser(v) for k, v in json.load(fh).items()}
    CLASSIC, LIBRARY, BASE = _cfg["classic"], _cfg["library"], _cfg["state"]
except (OSError, KeyError, ValueError) as e:
    sys.exit(f"{CONFIG}: {e!r}; it must be JSON with the keys classic, library and state (see README.md)")
for _d in (CLASSIC, f"{LIBRARY}/proxies", BASE):
    if not os.path.isdir(_d):
        sys.exit(f"{CONFIG}: not a directory: {_d}")
if os.stat(BASE).st_dev != os.stat(f"{LIBRARY}/proxies").st_dev or os.stat(CLASSIC).st_dev != os.stat(BASE).st_dev:
    sys.exit("classic, library and state must be on the same APFS volume")
CLOUD = f"{LIBRARY}/proxies"
PAIRS, JOURNAL, RETAINED = f"{BASE}/pairs.tsv", f"{BASE}/journal.jsonl", f"{BASE}/retained"
PROVENANCE = "com.apple.provenance"
MIN_FREE = 20 * 2**30

L = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
L.clonefile.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
L.renameatx_np.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
L.copyfile.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_uint32]
L.listxattr.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
L.listxattr.restype = ctypes.c_ssize_t
L.getxattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
L.getxattr.restype = ctypes.c_ssize_t
L.setxattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
L.removexattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
L.getattrlist.argtypes = L.setattrlist.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_ulong]


class AttrList(ctypes.Structure):
    _fields_ = [("n", ctypes.c_uint16), ("r", ctypes.c_uint16), ("common", ctypes.c_uint32), ("vol", ctypes.c_uint32),
                ("dir", ctypes.c_uint32), ("file", ctypes.c_uint32), ("fork", ctypes.c_uint32)]


class Timespec(ctypes.Structure):
    _fields_ = [("sec", ctypes.c_long), ("nsec", ctypes.c_long)]


def err(what):
    raise OSError(ctypes.get_errno(), what)


def xattrs(path):
    raw = os.fsencode(path)
    n = L.listxattr(raw, None, 0, 1)
    if n < 0:
        err("listxattr")
    names = ctypes.create_string_buffer(n)
    if n and L.listxattr(raw, names, n, 1) != n:
        err("listxattr changed")
    out = {}
    for name in [x for x in names.raw.split(b"\0") if x]:
        size = L.getxattr(raw, name, None, 0, 0, 1)
        value = ctypes.create_string_buffer(size)
        if L.getxattr(raw, name, value, size, 0, 1) != size:
            err("getxattr")
        out[name.decode()] = value.raw.hex()
    return out


def meta(path):
    s = os.stat(path, follow_symlinks=False)
    return {"mode": s.st_mode & 0o7777, "uid": s.st_uid, "gid": s.st_gid, "flags": s.st_flags, "size": s.st_size,
            "mtime_ns": s.st_mtime_ns, "birthtime": s.st_birthtime, "xattrs": xattrs(path)}


def strip(m):
    return {**m, "xattrs": {k: v for k, v in m["xattrs"].items() if k != PROVENANCE}}


def preserve(cloud, stage):
    """Give stage exactly Cloud's metadata. macOS may refuse to set its provenance marker; that alone is recorded."""
    want = meta(cloud)
    if L.copyfile(os.fsencode(cloud), os.fsencode(stage), None, 7 | (1 << 18) | (1 << 19)):  # ACL|STAT|XATTR
        err("copyfile metadata")
    for name in set(xattrs(stage)) - set(want["xattrs"]) - {PROVENANCE}:
        if L.removexattr(os.fsencode(stage), name.encode(), 1):
            err("removexattr")
    for name, value in want["xattrs"].items():
        if name == PROVENANCE:
            continue
        b = bytes.fromhex(value)
        if L.setxattr(os.fsencode(stage), name.encode(), ctypes.create_string_buffer(b), len(b), 0, 1):
            err("setxattr")
    attr = AttrList(5, 0, 0x200, 0, 0, 0, 0)  # ATTR_CMN_CRTIME
    buf = ctypes.create_string_buffer(20)
    if L.getattrlist(os.fsencode(cloud), ctypes.byref(attr), buf, 20, 1):
        err("getattrlist")
    sec, nsec = struct.unpack_from("=qq", buf.raw, 4)
    value = Timespec(sec, nsec)
    if L.setattrlist(os.fsencode(stage), ctypes.byref(attr), ctypes.byref(value), ctypes.sizeof(value), 1):
        err("setattrlist")
    got = meta(stage)
    assert strip(got) == strip(want), f"metadata differs for {cloud}: {strip(got)} != {strip(want)}"
    return want, got["xattrs"].get(PROVENANCE) == want["xattrs"].get(PROVENANCE)


def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def phys(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        return struct.unpack("=Iqq", fcntl.fcntl(fd, 49, struct.pack("=Iqq", 0, 0, 0)))[2]
    finally:
        os.close(fd)


def cloud_running():
    return subprocess.run(["pgrep", "-x", "Adobe Lightroom"], capture_output=True).returncode == 0


def apps_closed():
    if cloud_running():
        sys.exit("STOP: Adobe Lightroom is running")


def store_closed():
    r = subprocess.run(["lsof", f"{LIBRARY}/Managed Catalog.wfindex", f"{LIBRARY}/Managed Catalog.mcat"], capture_output=True, text=True)
    if r.stdout.strip():
        sys.exit("STOP: Cloud catalog is open:\n" + r.stdout)


def walk(root):
    stack, out = [root], []
    while stack:
        with os.scandir(stack.pop()) as it:
            for e in it:
                if e.is_dir(follow_symlinks=False):
                    stack.append(e.path)
                elif e.is_file(follow_symlinks=False):
                    s = e.stat(follow_symlinks=False)
                    if s.st_size:
                        out.append((e.path, s.st_size))
    return out


def scan():
    def probe(p):
        return p, sha(p), block[p]
    classic = [x for x in walk(CLASSIC) if x[0].lower().endswith(".dng")]
    cloud = walk(CLOUD)
    sizes = collections.defaultdict(lambda: ([], []))
    for p, s in classic:
        sizes[s][0].append(p)
    for p, s in cloud:
        sizes[s][1].append(p)
    # Cheap pass first: a Cloud file whose first block already belongs to a same-size Classic file is shared.
    same = [(a, b) for a, b in sizes.values() if a and b]
    with cf.ThreadPoolExecutor(8) as ex:
        every = [p for a, b in same for p in a + b]
        block = dict(zip(every, ex.map(phys, every, chunksize=256)))
    want, shared = [], 0
    for a, b in same:
        have = {block[p] for p in a}
        loose = [p for p in b if block[p] not in have]
        shared += len(b) - len(loose)
        if loose:
            want += a + loose
    with cf.ThreadPoolExecutor(8) as ex:
        info = {p: (h, b) for p, h, b in ex.map(probe, want, chunksize=64)}
    src = collections.defaultdict(list)
    for p, _ in classic:
        if p in info:
            src[info[p][0]].append(p)
    n = bytes_ = 0
    with open(PAIRS + ".tmp", "w") as f:
        for p, s in sorted(cloud):
            if p in info and info[p][0] in src:
                sources = src[info[p][0]]
                if info[p][1] not in {info[q][1] for q in sources}:
                    f.write(f"{p}\t{sources[0]}\t{info[p][0]}\t{s}\n")
                    n += 1
                    bytes_ += s
    os.replace(PAIRS + ".tmp", PAIRS)
    out = {"classic": len(classic), "cloud": len(cloud), "already_shared": shared, "hashed": len(want),
           "pairs": n, "pair_bytes": bytes_, "gib": round(bytes_ / 2**30, 2)}
    print(json.dumps(out), flush=True)
    return out


def journaled():
    if not os.path.exists(JOURNAL):
        return []
    with open(JOURNAL) as f:
        return [json.loads(x) for x in f]


def open_swaps():
    """Swaps still in force: the latest journal entry for that Cloud file is its swap.

    A file can be swapped, purged, replaced by Cloud and swapped again; the new swap reuses the
    same retained path, so older swap entries must not be acted on again.
    """
    last = {}
    for r in journaled():
        last[r["cloud"]] = r
    return [r for r in last.values() if r["event"] == "swapped"]


def apply(limit):
    apps_closed()
    store_closed()
    since = os.path.getmtime(PAIRS)  # a file swapped before this scan and listed again was replaced by Cloud
    done = {r["cloud"] for r in journaled() if r["event"] == "swapped" and r["utc"] > since}
    todo = [x.rstrip("\n").split("\t") for x in open(PAIRS)]
    todo = [t for t in todo if t[0] not in done][:limit]
    os.makedirs(RETAINED, exist_ok=True)
    swapped = marker_diff = 0
    with open(JOURNAL, "a") as j:
        for i, (cloud, source, digest, size) in enumerate(todo):
            if i % 200 == 0:
                apps_closed()
                if shutil.disk_usage(BASE).free < MIN_FREE:
                    sys.exit("STOP: under the 20 GiB reserve")
            assert os.path.getsize(cloud) == int(size) and os.stat(cloud).st_nlink == 1, cloud
            assert sha(cloud) == digest == sha(source), f"bytes changed since the scan: {cloud}"
            folder = f"{RETAINED}/{hashlib.sha256(cloud.encode()).hexdigest()[:3]}"
            os.makedirs(folder, exist_ok=True)
            stage = f"{folder}/{hashlib.sha256(cloud.encode()).hexdigest()}"
            assert not os.path.lexists(stage), stage
            if L.clonefile(os.fsencode(source), os.fsencode(stage), 0):
                err("clonefile")
            want, marker_same = preserve(cloud, stage)
            assert sha(stage) == digest
            if L.renameatx_np(-2, os.fsencode(stage), -2, os.fsencode(cloud), 2):  # RENAME_SWAP
                err("renameatx_np")
            assert strip(meta(cloud)) == strip(want) and sha(cloud) == digest and sha(stage) == digest
            assert phys(cloud) == phys(source), f"clone does not share blocks: {cloud}"
            j.write(json.dumps({"event": "swapped", "cloud": cloud, "source": source, "retained": stage, "sha256": digest,
                                "size": int(size), "provenance_marker_same": marker_same, "utc": time.time()}) + "\n")
            j.flush()
            os.fsync(j.fileno())
            swapped += 1
            marker_diff += not marker_same
    print(json.dumps({"swapped": swapped, "provenance_marker_differs": marker_diff, "total_done": len(done) + swapped}), flush=True)


def rollback():
    apps_closed()
    store_closed()
    n = 0
    with open(JOURNAL, "a") as j:
        for r in open_swaps():
            if os.path.exists(r["retained"]):
                assert sha(r["retained"]) == r["sha256"]
                if L.renameatx_np(-2, os.fsencode(r["retained"]), -2, os.fsencode(r["cloud"]), 2):
                    err("renameatx_np")
                os.unlink(r["retained"])
                j.write(json.dumps({"event": "rolled_back", "cloud": r["cloud"], "utc": time.time()}) + "\n")
                n += 1
    print(json.dumps({"rolled_back": n}))


def cloud_last_ran():
    names = ("Managed Catalog.wfindex", "Managed Catalog.wfindex-wal", "Managed Catalog.mcat", "Managed Catalog.mcat-wal")
    return max(os.path.getmtime(f"{LIBRARY}/{x}") for x in names if os.path.exists(f"{LIBRARY}/{x}"))


def purge(before=None):
    """before: only purge swaps made before this time (auto uses the last time Cloud ran, so Cloud has seen them)."""
    assert before is not None or "--yes" in sys.argv
    apps_closed()
    n = gone = 0
    with open(JOURNAL, "a") as j:
        for r in open_swaps():
            if os.path.exists(r["retained"]) and (before is None or r["utc"] < before):
                assert os.path.commonpath([r["retained"], RETAINED]) == RETAINED
                if os.path.exists(r["cloud"]):
                    assert sha(r["cloud"]) == r["sha256"], r["cloud"]
                else:  # Cloud deleted the asset; its bytes still live in the Classic Smart Preview
                    assert sha(r["source"]) == r["sha256"], r["source"]
                    gone += 1
                os.unlink(r["retained"])
                j.write(json.dumps({"event": "purged", "cloud": r["cloud"], "cloud_present": os.path.exists(r["cloud"]),
                                    "utc": time.time()}) + "\n")
                n += 1
    print(json.dumps({"purged": n, "cloud_asset_deleted": gone}), flush=True)


def free_kb():
    return int(subprocess.run(["df", "-k", BASE], capture_output=True, text=True).stdout.splitlines()[-1].split()[3])


def auto():
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    if cloud_running():
        print(f"{stamp} skipped: Lightroom (Cloud) is running", flush=True)
        return
    lock = open(f"{BASE}/auto.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print(f"{stamp} skipped: another pass is running", flush=True)
        return
    before = free_kb()
    print(f"{stamp} start free_kb={before}", flush=True)
    store_closed()
    purge(before=cloud_last_ran())
    if scan()["pairs"]:
        apply(10**9)
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} done free_kb={free_kb()} change_kb={free_kb() - before}", flush=True)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd not in ("scan", "apply", "rollback", "purge", "auto"):
        sys.exit(__doc__)
    if cmd == "scan":
        scan()
    elif cmd == "apply":
        apply(int(sys.argv[3]) if len(sys.argv) > 3 else 10**9)
    elif cmd == "rollback":
        rollback()
    elif cmd == "purge":
        purge()
    elif cmd == "auto":
        auto()
