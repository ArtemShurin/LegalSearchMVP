"""Cache case cards locally, rate-limited and resumable. No Qdrant writes."""
import argparse
import gzip
import hashlib
import json
import logging
import re
import http.client
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from scripts import pilot_mosgorsud as m


def cache_path(directory, url):
    return directory / "checkpoints" / (hashlib.sha256(url.encode()).hexdigest() + ".html.gz")


def pilot(cases):
    sample = [cases[0]]
    for size, limit in [(1, 6), (2, 10), (3, 5), (4, 2), (5, 1)]:
        group = [c for c in cases[1:] if len(c["cards"]) == size]
        sample.extend(group[::max(1, len(group)//limit)][:limit])
    return sample


class Connection:
    """Reuse one HTTPS connection. Delegate transport failures to the collector."""
    def __init__(self):
        self.conn = http.client.HTTPSConnection(m.SOURCE, timeout=30)

    def read(self, url):
        for attempt in range(5):
            time.sleep(1)
            try:
                self.conn.request("GET", urlsplit(url).path)
                response = self.conn.getresponse()
                body = response.read(5_000_001)
                if response.status == 200 and 0 < len(body) <= 5_000_000:
                    return body
                if response.status in (401, 403, 429):
                    raise m.StopCollection(f"HTTP {response.status}")
                if response.status in (301,302,303,307,308):
                    dest = urljoin(url, response.getheader("Location") or "")
                    if not m.allowed(dest) or '/details/' not in urlsplit(dest).path:
                        raise m.FetchError("unexpected redirect")
                    url = dest
                    continue
                break
            except (OSError, http.client.HTTPException) as exc:
                self.conn.close()
                logging.warning("Connection interrupted: %s", exc)
                time.sleep(2**attempt)
        self.conn.close()
        return m.get(url)


def collect(folder, directory, small=False):
    with (folder / "cases.jsonl").open(encoding="utf8") as f:
        cases = list(map(json.loads, f))
    if small:
        cases = pilot(cases)
    urls = dict.fromkeys(card["url"] for case in cases for card in case["cards"])
    # Prefer the current spelling of the court when the export contains both.
    urls = sorted(urls, key=lambda u: '/savyolovskij/' in u or '/cheryomushkinskij/' in u)
    (directory / "checkpoints").mkdir(parents=True, exist_ok=True)
    failures = 0
    connection = Connection()
    mirrors = {urlsplit(u).path.rsplit('/',1)[-1]:cache_path(directory,u)
               for u in urls if cache_path(directory,u).exists()}
    with m.run_guard(directory):
        for i, url in enumerate(urls, 1):
            target = cache_path(directory, url)
            key = urlsplit(url).path.rsplit('/',1)[-1]
            if target.exists():
                mirrors[key] = target
                continue
            if key in mirrors:
                m.atomic_write(target, mirrors[key].read_bytes())
                continue
            u = urlsplit(url)
            if u.scheme != 'https' or u.netloc != m.SOURCE or '/details/' not in u.path:
                raise ValueError(url)
            try:
                raw = connection.read(url)
                tree = m.html.fromstring(raw.decode("utf-8-sig"))
                if not re.search(r"№\s*\S", tree.xpath("string(//h1)")):
                    raise m.FetchError("missing case heading")
                m.atomic_write(target, gzip.compress(raw, compresslevel=2))
                mirrors[key] = target
                failures = 0
            except (m.FetchError, m.CaseServerError) as exc:
                logging.warning("Failed %s %s", url, exc)
                failures += 1
                if failures >= 3:
                    raise
            if i % 100 == 0 or i == len(urls):
                print(i, len(urls), flush=True)
    connection.conn.close()
    print("missing", sum(not cache_path(directory, url).exists() for url in urls))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--folder", type=Path, default=Path("data/mgs_2000"))
    parser.add_argument("--out", type=Path, default=Path("data/mgs_2000_enrichment"))
    parser.add_argument("--pilot", action="store_true")
    args = parser.parse_args()
    collect(args.folder, args.out, args.pilot)
