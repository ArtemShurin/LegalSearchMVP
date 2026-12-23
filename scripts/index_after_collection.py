"""Wait for this Windows collector process, then validate, embed and verify the full export."""
import argparse
import ctypes
import hashlib
import json
import os
import time
from contextlib import closing
from pathlib import Path
from index_mosgorsud import COLLECTION, index, load_model, verify_quotas
from pilot_mosgorsud import atomic_write, encode, run_guard


def wait_for_collector(pid):
    kernel = ctypes.windll.kernel32
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = kernel.OpenProcess(0x100000 | 0x1000, False, pid)
    if not handle:
        raise ctypes.WinError()
    handle = ctypes.c_void_p(handle)
    try:
        print(f"Waiting for collector PID {pid}", flush=True)
        if kernel.WaitForSingleObject(handle, 0xffffffff) != 0:
            raise ctypes.WinError()
        code = ctypes.c_uint32()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
            raise ctypes.WinError()
        if code.value != 0:
            raise RuntimeError(f"Collector exited with code {code.value}")
    finally:
        kernel.CloseHandle(handle)


def validate(folder, target):
    summary = json.loads((folder / "summary.json").read_bytes())
    if not summary["minimum_met"] or summary["cases"] != target or summary["target"] != target:
        raise ValueError("Incomplete export")
    verify_quotas(folder)
    with (folder / "cases.jsonl").open(encoding="utf8") as f:
        cases = {c["case_id"]: c["chronology"] for c in map(json.loads, f)}
    docs = {}
    with (folder / "acts.jsonl").open(encoding="utf8") as f:
        for a in map(json.loads, f):
            if a["source"] != "mos-gorsud.ru" or not a["act_url"] or a["doc_id"] not in cases[a["case_id"]]:
                raise ValueError("Invalid source or document")
            if hashlib.sha256((folder / a["file"]).read_bytes()).hexdigest() != a["sha256"]:
                raise ValueError("Original checksum mismatch")
            docs[a["doc_id"]] = a["case_id"]
    if len(cases) != target or set(docs) != {doc for chain in cases.values() for doc in chain}:
        raise ValueError("Missing documents")
    return docs


def finish(folder, target):
    from qdrant_client import QdrantClient
    from qdrant_client.http.exceptions import ResponseHandlingException
    import uuid
    docs = validate(folder, target)
    os.environ["HF_HUB_OFFLINE"] = "1"
    model = load_model()
    for attempt in range(4):
        try:
            with closing(QdrantClient(url="http://localhost:6333", timeout=90)) as db:
                added, skipped = index(folder, db, model, batch_size=12)
                ids = {str(uuid.uuid5(uuid.NAMESPACE_URL, f"{doc}:0")): doc for doc in docs}
                keys = list(ids)
                for i in range(0, len(keys), 128):
                    batch = keys[i:i+128]
                    points = db.retrieve(COLLECTION, ids=batch, with_vectors=False,
                                         with_payload=["doc_id","case_id","source"])
                    if len(points) != len(batch):
                        raise RuntimeError("Missing indexed documents")
                    for point in points:
                        doc = ids[str(point.id)]
                        if point.payload != dict(doc_id=doc, case_id=docs[doc], source="mos-gorsud.ru"):
                            raise RuntimeError("Unexpected payload")
            return dict(status="verified", cases=target, acts=len(docs), chunks=added+skipped,
                        added=added, skipped=skipped, device=str(model.device))
        except ResponseHandlingException:
            if attempt == 3:
                raise
            time.sleep(30 * (attempt+1))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    parser.add_argument("pid", type=int, nargs="?", help="Collector PID. Omit for a finished export.")
    parser.add_argument("target", type=int)
    args = parser.parse_args()
    report = args.folder / "index_status.json"
    try:
        if args.pid is not None:
            atomic_write(report, encode(dict(status="waiting", collector_pid=args.pid, target=args.target)))
            wait_for_collector(args.pid)
        with run_guard(args.folder):
            atomic_write(report, encode(dict(status="validating_and_indexing", target=args.target)))
            result = finish(args.folder, args.target)
            atomic_write(report, encode(result))
            print(result, flush=True)
    except Exception as exc:
        atomic_write(report, encode(dict(status="failed", error=str(exc))))
        raise
