"""Local cross-run ledger for Moscow court collection. No texts or parties stored."""
import argparse
import json
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_HISTORY = Path(__file__).resolve().parents[1] / "data" / "mosgorsud_history.sqlite3"


def card_alias(url):
    return "url:" + urlsplit(url).path.rstrip("/").casefold()


def aliases(case, acts):
    keys = {"id:" + case["case_id"], card_alias(case["case_url"])}
    if case.get("court") and case.get("number"):
        keys.add("number:" + " ".join((case["court"] + "|" + case["number"]).casefold().split()))
    for card in case.get("cards", []):
        keys.add(card_alias(card["url"]))
    for act in acts:
        keys.add("sha:" + act["sha256"])
        for url in act.get("publication_urls") or [act["act_url"]]:
            keys.add("pub:" + urlsplit(url).path.rstrip("/").split("/")[-1])
    return keys


def outcome(case):
    if case.get("pair_status") == "server_error":
        return "server_error"
    if case["original_count"]:
        return "accepted"
    if case.get("pair_status") == "unconfirmed":
        for card in case.get("cards", []):
            if card.get("current_state", "").startswith((
                "Рассмотрение", "Назначено", "Обжаловано", "Приостановлено", "Зарегистрировано"
            )):
                return "unfinished"
        return "unconfirmed"
    if "extraction" in case["errors"]:
        return "invalid_document"
    if case["errors"]:
        missing = sum(len(g) == 2 and g[1].startswith(("HTTP 404,", "HTTP 410,")) for g in case["gaps"])
        if missing != len(case["errors"]):
            return "network_error"
    return "no_documents"


class History:
    def __init__(self, path=DEFAULT_HISTORY):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30)
        self.db.execute("""CREATE TABLE IF NOT EXISTS checks (
            run TEXT NOT NULL, case_id TEXT NOT NULL, checked_ns INTEGER NOT NULL,
            status TEXT NOT NULL, aliases TEXT NOT NULL,
            PRIMARY KEY (run, case_id, checked_ns))""")
        self.blocked = {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.db.close()

    def load(self, out, recheck=False):
        self.blocked.clear()
        for status, keys in self.db.execute(
            "SELECT status, aliases FROM checks WHERE run != ? AND status != 'network_error' ORDER BY checked_ns",
            (str(out.resolve()),)
        ):
            if recheck and status not in {"accepted","reserve"}:
                continue
            for key in json.loads(keys):
                if self.blocked.get(key) != "accepted":
                    self.blocked[key] = status

    def record(self, out, case, acts=(), status=None, stamp=None):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO checks VALUES(?,?,?,?,?)", (
                str(out.resolve()), case["case_id"], stamp or time.time_ns(),
                status or outcome(case), json.dumps(sorted(aliases(case, acts)), ensure_ascii=False)))

    def checkpoint(self, path, case, acts):
        self.record(path.parent.parent, case, acts, stamp=path.stat().st_mtime_ns)

    def finalize(self, out, records, selected):
        # A larger target in the same folder reuses all local checkpoints.
        rows = [("accepted" if path in selected else "reserve", str(out.resolve()),
                 case["case_id"], path.stat().st_mtime_ns)
                for path, case in records.items() if case["original_count"]]
        with self.db:
            self.db.executemany("UPDATE checks SET status=? WHERE run=? AND case_id=? AND checked_ns=?", rows)

    def backfill(self, out):
        files = list((out / "checkpoints").glob("*.json"))
        if not files:
            raise ValueError(f"Нет контрольных точек в {out}")
        for path in files:
            case, acts = json.loads(path.read_bytes())
            if case["source"] != "mos-gorsud.ru" or case["original_count"] != len(acts):
                raise ValueError(f"Неверная запись в {path}")
            self.checkpoint(path, case, acts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folders", type=Path, nargs="+")
    args = parser.parse_args()
    with History() as history:
        for folder in args.folders:
            history.backfill(folder)
        print(history.db.execute("SELECT COUNT(*), COUNT(DISTINCT case_id) FROM checks").fetchone())
        print(history.db.execute("SELECT status, COUNT(DISTINCT case_id) FROM checks GROUP BY status").fetchall())
