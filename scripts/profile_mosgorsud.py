"""Profile the local Moscow civil court export using the collector's eligibility rules."""
import csv
import json
import re
import sys
import zipfile
from collections import defaultdict
from pathlib import Path
from pilot_mosgorsud import allowed, card_key


def profile(archive, out):
    counts = defaultdict(lambda: [0]*6)
    seen, urls = set(), set()
    years = defaultdict(list)
    with zipfile.ZipFile(archive) as source, source.open("data.json") as lines:
        for line in lines:
            data = line.strip().strip(b",").strip()
            if data in (b"[", b"]", b""):
                continue
            row = json.loads(data)
            label = (row.get("category") or "").strip()
            match = re.match(r"^(\d+)\s*[-–—]\s*(.*)", label)
            cat = (match[1], match[2].strip()) if match else ("", label)
            c = counts[cat]
            c[0] += 1
            year = int(row.get("year") or 0)
            if not (0 < year <= 2024 and row.get("dateLegal") and
                    str(row.get("publishingState")).startswith("Вступило в силу") and
                    row.get("number") and row.get("url") and allowed(row["url"])):
                continue
            c[1] += 1
            url = card_key(row["url"])
            uid = row.get("uid") or url.split("/")[-1]
            years[year].append((uid, url, c, int(bool(row.get("upper")))))
    for year in sorted(years, reverse=True):
        for uid, url, c, upper in years.pop(year):
            if uid in seen or url in urls:
                continue
            seen.add(uid)
            urls.add(url)
            c[2] += 1
            c[3] += upper
            if year == 2024:
                c[4] += 1
                c[5] += upper
    with out.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream, delimiter=";")
        writer.writerow(["Код","Категория","Строк в архиве","Подходят до дедупликации","Уникальные по 2024","С признаком upper по 2024","Из них 2024","С признаком upper 2024","Доля upper по 2024, %"])
        for cat, values in sorted(counts.items(), key=lambda item:-item[1][2]):
            writer.writerow([*cat,*values, round(100*values[3]/values[2],2) if values[2] else ""])
    print(len(counts), list(map(sum, zip(*counts.values()))))


if __name__ == "__main__":
    profile(Path(sys.argv[1]), Path(sys.argv[2]))
