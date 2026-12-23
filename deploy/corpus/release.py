"""Publish a prepared snapshot on the corpus host or switch to a previous release."""
import hashlib
import json
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
URL = "http://127.0.0.1:16334"
ALIAS = "public_docs"


def api(path, body=None, key="ADMIN_KEY"):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(URL + path, data, {"api-key": keys[key], "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=960) as r:
        return json.load(r)["result"]


def active():
    return next((a["collection_name"] for a in api("/aliases")["aliases"]
                 if a["alias_name"] == ALIAS), None)


def switch(previous, target):
    actions = [{"delete_alias": {"alias_name": ALIAS}}] if previous else []
    actions.append({"create_alias": {"alias_name": ALIAS, "collection_name": target}})
    api("/collections/aliases", {"actions": actions})


def release(name, rollback):
    if not re.fullmatch(r"corpus_[0-9]{13}", name):
        raise ValueError("Invalid version")
    file = ROOT / (name + ".snapshot")
    meta = json.loads(Path(str(file) + ".json").read_text())
    if meta["name"] != name or meta["total"] <= 0 or sum(meta["counts"].values()) != meta["total"]:
        raise ValueError("Invalid manifest")
    previous = active()
    path = "/collections/" + name
    exists = any(c["name"] == name for c in api("/collections")["collections"])
    if not exists:
        if rollback:
            raise ValueError("Missing version")
        with file.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != meta["sha256"]:
            raise ValueError("Checksum mismatch")
        if shutil.disk_usage(ROOT).free < file.stat().st_size * 3:
            raise RuntimeError("Insufficient free space")
        # curl streams multipart without loading the complete file into memory.
        subprocess.run(["curl", "-fsS", "-H", "@-", "-F", "snapshot=@"+str(file),
                        URL+path+"/snapshots/upload?priority=snapshot&wait=true"],
                       input="api-key: "+keys["ADMIN_KEY"]+"\n", text=True, check=True)
    for _ in range(360):
        info = api(path)
        if info["status"] == "green":
            break
        time.sleep(5)
    else:
        raise RuntimeError("Collection not ready")
    vectors = info["config"]["params"]["vectors"]
    if vectors["size"] != 1024 or not vectors.get("on_disk") or vectors["distance"] != "Cosine":
        raise ValueError("Unexpected vector settings")
    if api(path+"/points/count", {"exact": True})["count"] != meta["total"]:
        raise ValueError("Incomplete import")
    private = {"should": [{"must_not":[{"is_empty":{"key":"company_id"}}]},
                          {"key":"source","match":{"value":"company_upload"}}]}
    if api(path+"/points/count?timeout=900", {"exact":True,"filter":private})["count"]:
        raise ValueError("Company documents detected")
    if previous != name:
        switch(previous, name)
        try:
            base = "/collections/"+ALIAS+"/points/"
            if api(base+"count", {"exact":True}, "READ_KEY")["count"] != meta["total"]:
                raise ValueError("Alias mismatch")
            if not api(base+"search", {"vector":[1.0]+[0.0]*1023,"limit":1}, "READ_KEY"):
                raise ValueError("Empty search")
        except Exception:
            if previous:
                switch(name, previous)
            else:
                api("/collections/aliases", {"actions":[{"delete_alias":{"alias_name":ALIAS}}]})
            raise
    print("Active:", name, "points:", meta["total"], "previous:", previous)


if __name__ == "__main__":
    import fcntl
    keys = dict(line.split("=", 1) for line in (ROOT/".env").read_text().splitlines() if "=" in line)
    if sys.argv[1:] == ["--status"]:
        print("Active:", active())
        print("Versions:", [c["name"] for c in api("/collections")["collections"]])
        sys.exit()
    with (ROOT/".publish.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        release(sys.argv[1], "--rollback" in sys.argv)
