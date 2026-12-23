"""Upload a prepared public snapshot over SSH, resume after disconnect, or roll back."""
import argparse
import getpass
import hashlib
import json
import re
import shlex
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import paramiko

ROOT = Path(__file__).resolve().parents[1]
EXPORT = ROOT / ".venv/corpus-export"
REMOTE = "/opt/legal-corpus"


def ml_package(host):
    """Include the public certificate and client only. Never include API keys."""
    import ipaddress
    address = f"https://{ipaddress.IPv4Address(host)}:443"
    src = ROOT/"deploy/corpus"
    with ZipFile(EXPORT/"LegalSearch-ML.zip", "w", ZIP_DEFLATED) as archive:
        archive.write(EXPORT/"server.crt", "server.crt")
        archive.write(ROOT/"ml/corpus.py", "ml/corpus.py")
        archive.writestr("ml/__init__.py", "")
        archive.writestr("requirements.txt", "qdrant-client==1.12.1\nhttpx==0.28.1\n")
        archive.writestr("README.md", (src/"ML.md").read_text("utf8").replace("https://SERVER_IP:443", address))
        archive.write(src/"FIELDS.md", "FIELDS.md")
        archive.write(src/"check_access.py", "check_access.py")
        archive.writestr("endpoint.txt", address)


def run(client, command):
    _, stdout, stderr = client.exec_command(command)
    result = stdout.read().decode()
    errors = stderr.read().decode()
    if stdout.channel.recv_exit_status():
        raise RuntimeError(errors or result)
    return result.strip()


def upload(sftp, file, remote):
    try:
        offset = sftp.stat(remote).st_size
    except FileNotFoundError:
        offset = 0
    size = file.stat().st_size
    if offset > size:
        raise ValueError("Remote file is larger than expected")
    if offset:
        print(f"Resuming at {offset:,} / {size:,}")
    with file.open("rb") as src, sftp.open(remote, "ab") as dst:
        src.seek(offset)
        dst.set_pipelined(True)
        while chunk := src.read(1024 * 1024):
            dst.write(chunk)
            print(f"\r{src.tell()/size:.1%}", end="", flush=True)
    print()
    if sftp.stat(remote).st_size != size:
        raise IOError("Incomplete transfer")


def upload_blocks(args, file, remote):
    """Write independent ranges of a staging snapshot, retry only mismatched ranges."""
    block = 128 * 1024 * 1024
    size = file.stat().st_size
    ssh = ["ssh", "-i", str(Path.home()/".ssh/legalsearch_corpus"),
           "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
           "-o", "BatchMode=yes", "-o", "ServerAliveInterval=20", "-o", "ConnectTimeout=12",
           "-p", str(args.port), f"{args.user}@{args.host}"]

    def send(start):
        length = min(block, size-start)
        with file.open("rb") as src:
            src.seek(start)
            data = src.read(length)
        checksum = hashlib.sha256(data).hexdigest()
        # The VPS reads only the selected range. A complete block requires no transfer.
        code = f"""
import sys,hashlib
with open({remote!r}, 'r+b') as out:
    out.seek({start})
    if hashlib.sha256(out.read({length})).hexdigest() == '{checksum}':
        print('ok',flush=True)
    else:
        print('send',flush=True)
        out.seek({start})
        buf = sys.stdin.buffer.read({length})
        if hashlib.sha256(buf).hexdigest() != '{checksum}':
            raise ValueError('Incomplete block')
        out.write(buf)
"""
        with subprocess.Popen(ssh+["python3 -c "+shlex.quote(code)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
            response = proc.stdout.readline().strip()
            if response == b"send":
                proc.stdin.write(data)
            proc.stdin.close()
            if proc.wait() or response not in (b"send", b"ok"):
                raise IOError(f"Block {start} failed. Retry publish.")
        return length

    def retry(start):
        for attempt in range(5):
            try:
                return send(start)
            except OSError:
                if attempt == 4:
                    raise
                time.sleep(2**attempt)

    transferred = 0
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = [pool.submit(retry, start) for start in range(0,size,block)]
        try:
            for job in as_completed(jobs):
                transferred += job.result()
                print(f"{transferred/size:.1%}", flush=True)
        except BaseException:
            for job in jobs:
                job.cancel()
            raise


def deploy(client, args):
    EXPORT.mkdir(parents=True, exist_ok=True)
    if args.action == "check":
        print(run(client, "id -un; uname -m; df -h /; free -h; python3 -V; docker compose version"))
        return
    if args.action == "install":
        import ipaddress
        ip = str(ipaddress.IPv4Address(args.host))
        run(client, f"install -d -m 700 {REMOTE}")
        with client.open_sftp() as sftp:
            for name in ("api.conf","compose.yaml","install.sh","release.py"):
                data = (ROOT/"deploy/corpus"/name).read_bytes().replace(b"\r\n", b"\n")
                with sftp.open(f"{REMOTE}/{name}", "wb") as handle:
                    handle.write(data)
        print(run(client, f"cd {REMOTE} && sh install.sh {ip}"))
        with client.open_sftp() as sftp:
            sftp.get(REMOTE+"/tls/server.crt", str(EXPORT/"server.crt"))
        ml_package(ip)
        return
    if args.action == "status":
        print(run(client, f"cd {REMOTE} && docker compose ps && df -h . && python3 release.py --status"))
        return
    if args.action == "rollback":
        if not re.fullmatch(r"corpus_[0-9]{13}", args.version or ""):
            raise ValueError("Specify a previous corpus_... version")
        print(run(client,f"cd {REMOTE} && python3 release.py {args.version} --rollback"))
        return
    if args.version:
        file = Path(args.version).resolve()
    else:
        manifests = sorted(EXPORT.glob("corpus_*.snapshot.json"))
        if not manifests:
            raise FileNotFoundError("No verified public snapshots")
        file = manifests[-1].with_suffix("")
    if not re.fullmatch(r"corpus_[0-9]{13}\.snapshot",file.name):
        raise ValueError("Use the snapshot created by public_snapshot.mjs")
    manifest = file.with_suffix(".snapshot.json")
    meta = json.loads(manifest.read_text())
    if meta["name"] != file.stem or set(meta["counts"]) - {"legacy","mos-gorsud.ru","kad.arbitr.ru","pravo.gov.ru"}:
        raise ValueError("Unexpected corpus")
    with file.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != meta["sha256"]:
        raise ValueError("Local checksum mismatch")
    if args.archive:
        archive = Path(args.archive).resolve()
        with ZipFile(archive) as z:
            if z.namelist() != [file.name]:
                raise ValueError("Unexpected ZIP content")
            with z.open(file.name) as src:
                if hashlib.file_digest(src, "sha256").hexdigest() != digest:
                    raise ValueError("ZIP checksum mismatch")
        previous = args.previous
        if not re.fullmatch(r"corpus_[0-9]{13}", previous or ""):
            raise ValueError("Specify the current release with --previous")
        remote = REMOTE+"/"+file.name+".zip"
        free = int(run(client, f"df -B1 --output=avail {REMOTE} | tail -1"))
        run(client, "umask 077; touch "+shlex.quote(remote))
        existing = int(run(client, "du -B1 "+shlex.quote(remote)).split()[0])
        if free + existing < file.stat().st_size * 3 + archive.stat().st_size:
            raise RuntimeError("Insufficient free space on VPS")
        upload_blocks(args,archive,remote)
        with client.open_sftp() as sftp:
            sftp.put(str(manifest),remote[:-4]+".json")
            sftp.put(str(ROOT/"deploy/corpus/release_zip.py"),REMOTE+"/release_zip.py")
        print(run(client,f"cd {REMOTE} && python3 release_zip.py {file.stem} {previous}"))
        return
    remote = REMOTE+"/"+file.name
    with client.open_sftp() as sftp:
        free = int(run(client, f"df -B1 --output=avail {REMOTE} | tail -1"))
        if free < file.stat().st_size * 3:
            raise RuntimeError("Insufficient free space on VPS")
        if args.blocks:
            if args.password or not (Path.home()/".ssh/legalsearch_corpus").is_file():
                raise ValueError("Block upload requires the dedicated key")
            run(client, "umask 077; touch "+shlex.quote(remote))
            upload_blocks(args,file,remote)
        else:
            upload(sftp, file, remote)
        sftp.put(str(manifest), remote+".json")
    if run(client, "sha256sum "+shlex.quote(remote)).split()[0] != digest:
        raise ValueError("Remote checksum mismatch, inspect the partial file before retrying")
    print(run(client, f"cd {REMOTE} && python3 release.py {file.stem}"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check","install","publish","rollback","status"])
    parser.add_argument("version", nargs="?")
    parser.add_argument("--host", required=True)
    parser.add_argument("--user", default="root")
    parser.add_argument("--port", type=int, default=22)
    parser.add_argument("--blocks", action="store_true", help="Parallel SSH upload with block verification")
    parser.add_argument("--archive", help="Upload a verified ML ZIP using the dedicated SSH key")
    parser.add_argument("--previous", help="Expected active version for ZIP publication")
    parser.add_argument("--password", action="store_true", help="Prompt locally instead of using SSH keys")
    args = parser.parse_args()
    key = Path.home() / ".ssh" / "legalsearch_corpus"
    use_key = not args.password and key.is_file()
    if args.archive and (not use_key or args.action != "publish"):
        parser.error("--archive requires publish and the dedicated key")
    with paramiko.SSHClient() as client:
        client.load_system_host_keys()
        client.connect(args.host, port=args.port, username=args.user,
                       key_filename=str(key) if use_key else None,
                       password=getpass.getpass() if args.password else None,
                       look_for_keys=not (args.password or use_key),
                       allow_agent=not (args.password or use_key),
                       timeout=20, banner_timeout=35)
        client.get_transport().set_keepalive(15)
        deploy(client,args)


if __name__ == "__main__":
    main()
