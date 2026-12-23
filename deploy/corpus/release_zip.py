"""Publish the single-snapshot ML ZIP without a second unpacked staging file."""
import hashlib
import http.client
import json
import re
import secrets
import shutil
import sys
import zipfile

import release


def restore(name, meta):
    filename = name + '.snapshot'
    with zipfile.ZipFile(release.ROOT / (filename+'.zip')) as z:
        if z.namelist() != [filename] or meta['name'] != name:
            raise ValueError('Wrong archive')
        size = z.getinfo(filename).file_size
        if shutil.disk_usage(release.ROOT).free < size * 3:
            raise RuntimeError('Insufficient space')
        with z.open(filename) as src:
            if hashlib.file_digest(src,'sha256').hexdigest() != meta['sha256']:
                raise ValueError('Checksum mismatch')
        boundary = secrets.token_hex(24)
        header = (f'--{boundary}\r\nContent-Disposition: form-data; name="snapshot"; '
                  f'filename="{filename}"\r\nContent-Type: application/octet-stream\r\n\r\n').encode()
        tail = f'\r\n--{boundary}--\r\n'.encode()
        conn = http.client.HTTPConnection('127.0.0.1',16334,timeout=1800)
        try:
            conn.putrequest('POST',f'/collections/{name}/snapshots/upload?priority=snapshot&wait=true')
            conn.putheader('api-key',release.keys['ADMIN_KEY'])
            conn.putheader('Content-Type','multipart/form-data; boundary='+boundary)
            conn.putheader('Content-Length',str(len(header)+size+len(tail)))
            conn.endheaders(header)
            with z.open(filename) as src:
                conn.send(src)
            conn.send(tail)
            response = conn.getresponse()
            if response.status != 200 or json.load(response)['result'] is not True:
                raise RuntimeError(f'Import failed: HTTP {response.status}')
        finally:
            conn.close()


if __name__ == '__main__':
    import fcntl
    name, previous = sys.argv[1:]
    if not re.fullmatch(r'corpus_[0-9]{13}',name):
        raise ValueError('Invalid version')
    root = release.ROOT
    release.keys = dict(line.split('=',1) for line in (root/'.env').read_text().splitlines() if '=' in line)
    with (root/'.publish.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
        if release.active()!=previous or any(c['name']==name for c in release.api('/collections')['collections']):
            raise RuntimeError('Check existing versions')
        restore(name,json.loads((root/(name+'.snapshot.json')).read_text()))
        release.release(name,True)
