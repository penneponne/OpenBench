#!/usr/bin/env python3

# Moves datagen rows (PSV) out of the server's buffer into the owner's storage: a local store, then a Hugging Face
# dataset repo. Workers upload their rows to the server (clientSubmitPSV); the server keeps them only until this relay
# took them, so the storage credentials live here and never on a worker.
#
#   python psv_relay.py --server URL --login login.json --store DIR --repo USER/NAME [--every 120] [--once | --for-min M]
#
# login.json: {"username": .., "password": ..} of a superuser of the server. The Hugging Face token is the usual one
# (HF_TOKEN or `hf auth login`), or --token-file, e.g. of a separate account so the dataset's commits do not name the
# owner; --repo '' keeps the rows local only (closed shards wait in <store>/<test>/ready/ for a later --repo).
#
# Each cycle: list the buffer; fetch each file; check it (xz, size = rows x 40, sha256 named in the file name, every
# row's move legal in its position, result in -1..1); append it to <store>/<test>/open.psv.xz, a chain of xz streams
# that unpacks as one PSV file, with a line in open.jsonl; then delete it on the server. A file that fails the check
# goes to <store>/bad/. A shard closes at --shard-mb of xz or --shard-h hours, and is committed to the repo as
# t<id>/<utc>-<sha12>.xz with its manifest (.json); local shards stay in <store>/<test>/sent/. The repo names neither
# the game nor the row format (owner's wish); the format is the one above.

import argparse, datetime, hashlib, json, lzma, os, re, sys, time
import requests

os.environ.setdefault('HF_HUB_DISABLE_PROGRESS_BARS', '1') # One log line per event, not bars

PSV_ROW = 40
NAME    = re.compile(r'^(\d+)/(\d+)\.(\d+)\.(\d+)\.([0-9a-f]{12})\.psv\.xz$')

def log(*args):
    print(time.strftime('%m-%d %H:%M:%S'), *args, flush=True)

class Server:

    def __init__(self, url, login):
        self.url, self.login, self.session = url.rstrip('/'), login, None

    def connect(self):
        s = requests.Session()
        s.get(self.url + '/admin/login/', timeout=60)
        s.post(self.url + '/admin/login/', allow_redirects=False, timeout=60,
               headers={ 'Referer' : self.url + '/admin/login/' },
               data={ **self.login, 'next' : '/admin/', 'csrfmiddlewaretoken' : s.cookies.get('csrftoken', '') })
        self.session = s

    def call(self, method, action, **kwargs):
        for attempt in range(2):
            if not self.session: self.connect()
            r = self.session.request(method, '%s/api/psv/%s/' % (self.url, action), timeout=300,
                                     headers={ 'Referer' : self.url + '/', 'X-CSRFToken' : self.session.cookies.get('csrftoken', '') }, **kwargs)
            if r.headers.get('content-type', '').startswith('application/json') and 'error' in r.json():
                if attempt == 0 and 'session' in r.json()['error']:
                    self.session = None
                    continue
                raise RuntimeError('%s: %s' % (action, r.json()['error']))
            r.raise_for_status()
            return r

def check_rows(raw):

    # Every row: the move legal in its position, result -1, 0 or 1. Needs numpy and cshogi
    import numpy as np, cshogi
    psv = np.frombuffer(raw, np.dtype([('sfen', 'u1', 32), ('score', '<i2'), ('move', '<u2'), ('ply', '<u2'), ('result', 'i1'), ('pad', 'u1')]))
    if not np.isin(psv['result'], (-1, 0, 1)).all():
        return 'result outside -1..1'
    board = cshogi.Board()
    for i in range(len(psv)):
        board.set_psfen(psv['sfen'][i])
        if not board.is_legal(board.move_from_psv(int(psv['move'][i]))):
            return 'row %d: illegal move' % (i)
    return None

class Store:

    def __init__(self, root):
        self.root = root
        os.makedirs(os.path.join(root, 'bad'), exist_ok=True)
        self.taken_path = os.path.join(root, 'taken.txt')
        self.taken = set(open(self.taken_path).read().split()) if os.path.isfile(self.taken_path) else set()
        for test in self.tests():
            self.repair(test)

    def tests(self):
        return sorted(d for d in os.listdir(self.root) if d.isdigit())

    def paths(self, test):
        d = os.path.join(self.root, test)
        return os.path.join(d, 'open.psv.xz'), os.path.join(d, 'open.jsonl')

    def entries(self, test):
        _, jpath = self.paths(test)
        return [json.loads(line) for line in open(jpath)] if os.path.isfile(jpath) else []

    def repair(self, test):
        # A crash between the append and its manifest line leaves bytes no line covers: cut them
        xpath, _ = self.paths(test)
        entries  = self.entries(test)
        self.taken.update(e['name'] for e in entries)
        size = sum(e['bytes'] for e in entries)
        if os.path.isfile(xpath) and os.path.getsize(xpath) != size:
            log('repair', xpath, os.path.getsize(xpath), '->', size)
            with open(xpath, 'r+b') as f: f.truncate(size)

    def add(self, name, blob, rows, sha):
        test = name.split('/')[0]
        os.makedirs(os.path.join(self.root, test), exist_ok=True)
        xpath, jpath = self.paths(test)
        for path, data in ((xpath, blob), (jpath, (json.dumps({ 'name' : name, 'bytes' : len(blob), 'rows' : rows, 'sha256' : sha, 't' : int(time.time()) }) + '\n').encode())):
            with open(path, 'ab') as f:
                f.write(data); f.flush(); os.fsync(f.fileno())
        with open(self.taken_path, 'a') as f:
            f.write(name + '\n')
        self.taken.add(name)

    def close_shards(self, shard_bytes, shard_s):
        # A closed shard: <test>/ready/<utc>-<sha12>.psv.xz + .json
        for test in self.tests():
            xpath, jpath = self.paths(test)
            entries = self.entries(test)
            if not entries: continue
            age = time.time() - entries[0]['t']
            if os.path.getsize(xpath) < shard_bytes and age < shard_s: continue
            sha = hashlib.sha256()
            with open(xpath, 'rb') as f:
                for chunk in iter(lambda: f.read(1 << 20), b''): sha.update(chunk)
            stem = '%s-%s' % (datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ'), sha.hexdigest()[:12])
            ready = os.path.join(self.root, test, 'ready')
            os.makedirs(ready, exist_ok=True)
            meta = { 'test' : int(test), 'rows' : sum(e['rows'] for e in entries), 'bytes' : os.path.getsize(xpath),
                     'sha256' : sha.hexdigest(), 'format' : '40-byte rows in concatenated xz streams',
                     'files' : entries }
            with open(os.path.join(ready, stem + '.json'), 'w') as f: json.dump(meta, f, indent=1)
            os.replace(xpath, os.path.join(ready, stem + '.psv.xz'))
            os.remove(jpath)
            log('shard', test, stem, meta['rows'], 'rows', meta['bytes'], 'bytes')

def push_shards(store, repo, api):
    from huggingface_hub import CommitOperationAdd
    for test in store.tests():
        ready = os.path.join(store.root, test, 'ready')
        sent  = os.path.join(store.root, test, 'sent')
        for meta in sorted(f for f in (os.listdir(ready) if os.path.isdir(ready) else []) if f.endswith('.json')):
            stem = meta[:-5]
            ops  = [CommitOperationAdd('t%s/%s' % (test, dst), os.path.join(ready, src))
                    for src, dst in ((stem + '.psv.xz', stem + '.xz'), (meta, meta))]
            api.create_commit(repo, ops, commit_message='t%s %s' % (test, stem), repo_type='dataset')
            os.makedirs(sent, exist_ok=True)
            for f in (stem + '.psv.xz', meta): os.replace(os.path.join(ready, f), os.path.join(sent, f))
            log('pushed', repo, test, stem)

def cycle(server, store, args):

    files = server.call('GET', 'list').json()['files']
    done  = []
    for f in files:
        name = f['name']
        m    = NAME.match(name)
        if not m: continue
        if name in store.taken:
            done.append(name); continue
        blob = server.call('GET', 'get', params={ 'name' : name }).content
        rows, sha12 = int(m.group(4)), m.group(5)
        try:
            raw  = lzma.decompress(blob)
            sha  = hashlib.sha256(raw).hexdigest()
            why  = 'size %d != %d rows' % (len(raw), rows) if len(raw) != rows * PSV_ROW else \
                   'sha256 %s' % (sha[:12]) if sha[:12] != sha12 else check_rows(raw)
        except lzma.LZMAError as error:
            why = 'xz: %s' % (error)
        if why:
            with open(os.path.join(store.root, 'bad', name.replace('/', '.')), 'wb') as fout: fout.write(blob)
            log('bad', name, why)
        else:
            store.add(name, blob, rows, sha)
        done.append(name)

    for i in range(0, len(done), 50):
        server.call('POST', 'delete', data={ 'name' : done[i:i + 50] })
    if done:
        log('took', len(done), 'files', sum(f['size'] for f in files if f['name'] in done), 'bytes')

    store.close_shards(args.shard_mb << 20, args.shard_h * 3600)
    if args.repo:
        from huggingface_hub import HfApi
        api = HfApi(token=open(args.token_file).read().strip() if args.token_file else None)
        api.create_repo(args.repo, repo_type='dataset', private=True, exist_ok=True)
        push_shards(store, args.repo, api)

def main():

    p = argparse.ArgumentParser()
    p.add_argument('--server',   required=True)
    p.add_argument('--login',    required=True, help='json file: username, password of a superuser')
    p.add_argument('--store',    required=True, help='local directory that keeps every row')
    p.add_argument('--repo',     default='', help='Hugging Face dataset repo (private when created here); empty = local only')
    p.add_argument('--token-file', default='', help='file with the Hugging Face token to commit with (default: HF_TOKEN / hf auth login)')
    p.add_argument('--every',    type=int, default=120, help='seconds between cycles')
    p.add_argument('--shard-mb', type=int, default=1024)
    p.add_argument('--shard-h',  type=float, default=6)
    p.add_argument('--once',     action='store_true')
    p.add_argument('--for-min',  type=float, default=0, help='stop after this many minutes, printing PSV-RELAY-NEXT (for a queue that runs it again)')
    args = p.parse_args()

    with open(args.login) as f:
        login = { k : v for k, v in json.load(f).items() if k in ('username', 'password') }
    server, store = Server(args.server, login), Store(args.store)

    start = time.time()
    while True:
        try: cycle(server, store, args)
        except Exception as error: log('cycle failed:', repr(error)[:300])
        if args.once: break
        if args.for_min and time.time() - start + args.every > args.for_min * 60:
            log('PSV-RELAY-NEXT')
            break
        time.sleep(args.every)

if __name__ == '__main__':
    main()
