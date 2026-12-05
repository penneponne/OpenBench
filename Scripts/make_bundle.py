#!/usr/bin/env python3

# Publish the prebuilt files of a local: engine as a worker bundle on a GitHub release, so any
# worker can play it without --local-engine (Client/worker.py: bundle_fetch, prepare_bundle_nets).
#
#   python3 Scripts/make_bundle.py OWNER/REPO TAG [--exe FILE]... [--net DIR]... [--book FILE]... [--dry]
#
# Then set the engine's build path (admin, EngineConfig) to gh:OWNER/REPO/TAG.
#
# Binaries keep their file name (the test's dev / base name plus .exe on Windows); a net DIR (the
# EvalDir of the test options) becomes <dirname>.zip with its files at the zip root; books keep
# their name (local:<file>). SHA256SUMS is merged with the release's current one and uploaded last,
# so a worker never sees a listed file that is not there yet. An existing file is never replaced
# with different content: workers that hold the old one would fail their checksum. Needs the gh
# command line tool, signed in with write access to OWNER/REPO.

import argparse, hashlib, os, re, shutil, subprocess, sys, tempfile, zipfile

def sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as fin:
        while chunk := fin.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()

def gh(*args, check=True):
    return subprocess.run(['gh', *args], capture_output=True, text=True, check=check)

def main():

    p = argparse.ArgumentParser()
    p.add_argument('repo'); p.add_argument('tag')
    p.add_argument('--exe' , action='append', default=[])
    p.add_argument('--net' , action='append', default=[])
    p.add_argument('--book', action='append', default=[])
    p.add_argument('--dry' , action='store_true')
    a = p.parse_args()

    stage = tempfile.mkdtemp(prefix='bundle-')
    files = [os.path.abspath(f) for f in a.exe + a.book]

    for net in a.net: # Zip each net directory, files at the root, as the worker unpacks it beside the binary
        net  = os.path.abspath(net.rstrip('/\\'))
        dest = os.path.join(stage, os.path.basename(net) + '.zip')
        with zipfile.ZipFile(dest, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for name in sorted(os.listdir(net)):
                if os.path.isfile(os.path.join(net, name)):
                    zf.write(os.path.join(net, name), name)
        files.append(dest)

    for f in files: # Names the worker accepts: Client/worker.py LOCAL_NAME
        assert re.fullmatch(r'[\w.+-]+', os.path.basename(f)), 'bad file name ' + f

    exists = gh('release', 'view', a.tag, '-R', a.repo, check=False).returncode == 0
    sums   = {}
    listed = exists and 'SHA256SUMS' in gh('release', 'view', a.tag, '-R', a.repo, '--json', 'assets', '--jq', '.assets[].name').stdout.split()
    if listed: # A failed read must stop the run: an upload from an empty list would drop every other file of the release
        r = gh('release', 'download', a.tag, '-R', a.repo, '-p', 'SHA256SUMS', '-D', stage, check=False)
        if r.returncode:
            sys.exit('could not read SHA256SUMS of %s, nothing uploaded: %s' % (a.tag, r.stderr.strip()))
        for line in open(os.path.join(stage, 'SHA256SUMS')).read().splitlines():
            if line.strip():
                sha, name = line.split(None, 1); sums[name.strip().lstrip('*')] = sha.lower()

    upload = []
    for f in files:
        name, sha = os.path.basename(f), sha256(f)
        if sums.get(name) == sha:
            print('same   %s %s' % (sha[:12], name)); continue
        if name in sums:
            sys.exit('%s is in the release with sha256 %s, not %s: give the new file a new name' % (name, sums[name][:12], sha[:12]))
        print('add    %s %s (%.1f MB)' % (sha[:12], name, os.path.getsize(f) / 1e6))
        sums[name] = sha; upload.append(f)

    with open(os.path.join(stage, 'SHA256SUMS'), 'w', newline='\n') as fout:
        fout.writelines('%s *%s\n' % (sums[name], name) for name in sorted(sums))

    if a.dry or not upload:
        print('nothing uploaded' + (' (--dry)' if a.dry else '')); shutil.rmtree(stage); return

    if not exists:
        gh('release', 'create', a.tag, '-R', a.repo, '--latest=false', '--title', 'Worker bundle ' + a.tag,
           '--notes', 'Prebuilt engine files that OpenBench workers download (engine build path gh:%s/%s), '
                      'each checked against SHA256SUMS.' % (a.repo, a.tag))

    gh('release', 'upload', a.tag, '-R', a.repo, *upload)
    gh('release', 'upload', a.tag, '-R', a.repo, '--clobber', os.path.join(stage, 'SHA256SUMS'))
    shutil.rmtree(stage)
    print('build path: gh:%s/%s' % (a.repo, a.tag))

if __name__ == '__main__':
    main()
