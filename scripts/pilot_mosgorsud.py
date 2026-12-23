"""Collect a target number of civil cases with published acts from the Moscow court ZIP."""
import argparse
from contextlib import contextmanager
import logging
import tempfile
import hashlib
import json
import os
import re
import subprocess
import time
import zipfile
from collections import Counter, deque
from datetime import datetime
from email.utils import parsedate_to_datetime
from math import ceil
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import fitz
from lxml import etree, html

if __package__:
    from .mgs_metadata import parse_case
    from .mosgorsud_history import DEFAULT_HISTORY, History, aliases, outcome
    from .mosgorsud_quotas import DEFAULT_CONFIG, Quotas
else:
    from mgs_metadata import parse_case
    from mosgorsud_history import DEFAULT_HISTORY, History, aliases, outcome
    from mosgorsud_quotas import DEFAULT_CONFIG, Quotas

SOURCE = "mos-gorsud.ru"


def set_identifiers(record):
    record["source"] = SOURCE
    case_key = record.get("uid") or urlsplit(record["case_url"]).path.rstrip("/").split("/")[-1]
    record["case_id"] = f"{SOURCE}:{case_key}"
    if "act_url" in record:
        # A file can be mirrored on several cards under different publication IDs.
        record["doc_id"] = f"{record['case_id']}:{record['sha256']}"
        record["source_doc_id"] = urlsplit(record["act_url"]).path.rstrip("/").split("/")[-1]


def compact(value):
    return " ".join(value.split())


def allowed(url):
    try:
        parts = urlsplit(url)
        return parts.scheme == "https" and parts.netloc == SOURCE and "\\" not in url
    except ValueError:
        return False


def candidates(archive, year=2024, years=None):
    # The portal writes one JSON object per line. Skip unrelated years before decoding.
    pattern = re.compile(rb'"year"\s*:\s*"?(\d+)"?')
    with zipfile.ZipFile(archive) as source, source.open("data.json") as lines:
        for i, line in enumerate(lines, 1):
            data = line.strip().strip(b",").strip()
            if data in (b"[", b"]", b""):
                continue
            match = pattern.search(data)
            if years is not None and match and len(match[1]) == 4:
                years.add(int(match[1]))
            if match and match[1] != str(year).encode():
                continue
            try:
                row = json.loads(data)
                if not isinstance(row, dict) or int(row["year"]) != year or year > 2024:
                    continue
                if not row.get("dateLegal") or not str(row.get("publishingState")).startswith("Вступило в силу"):
                    continue
                if not isinstance(row["url"], str) or not allowed(row["url"]) or not row["number"]:
                    raise ValueError("нет номера или неверный URL")
                row["courtName"] = row.get("courtName") or None
                row["upper"] = row.get("upper") or []
                if not isinstance(row["upper"], list) or not isinstance(row.get("uid") or "", str):
                    raise ValueError("неверный uid или upper")
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                logging.warning("Строка %s пропущена: %s", i, exc)
                continue
            yield row


class StopCollection(Exception):
    """Stop instead of consuming more candidates during a portal outage."""


class FetchError(Exception):
    pass


def retry_delay(headers, attempt):
    values = re.findall(rb"(?im)^retry-after:\s*([^\r\n]+)", headers)
    delay = 2 ** (attempt + 1)
    if values:
        try:
            value = values[-1].decode().strip()
            seconds = int(value) if value.isdigit() else parsedate_to_datetime(value).timestamp() - time.time()
            delay = max(delay, seconds)
        except (ValueError, TypeError, OverflowError):
            pass
    return delay


class CaseServerError(Exception):
    """Repeated HTTP 500 for one URL. Never return a partial case."""
    def __init__(self, url, reason):
        super().__init__(reason)
        self.url = url


RETRY_PAUSES = (30, 60, 120, 240, 300, 300)


class TemporaryOutage(StopCollection):
    def __init__(self, reason, delay):
        super().__init__(reason)
        self.delay = ceil(delay)


def get(url):
    # Restart only the interrupted request, keeping the open archive and case in memory.
    pauses = RETRY_PAUSES
    for restart in range(len(pauses) + 1):
        try:
            return fetch_with_retries(url)
        except (TemporaryOutage, subprocess.TimeoutExpired) as exc:
            minimum = getattr(exc, "delay", 0)
            if restart == len(pauses):
                raise StopCollection(
                    f"Лимит сетевых повторов исчерпан: {exc}. Повтор не ранее чем через {max(minimum, 300)} с"
                ) from exc
            pause = max(pauses[restart], minimum)
            logging.warning("Сбой сети (%s). Автоповтор %d/%d через %d с",
                            exc, restart + 1, len(pauses), pause)
            time.sleep(pause)


def fetch_with_retries(url):
    # Follow redirects manually so that every hop is checked.
    for _ in range(5):
        if not allowed(url):
            raise FetchError("внешняя ссылка")
        for attempt in range(3):
            time.sleep(1)
            with tempfile.TemporaryDirectory() as tmp:
                headers = Path(tmp) / "headers"
                command = [os.environ.get("MGS_CURL", "curl.exe"), "-q", "-sS", "--max-time", "35",
                           "--max-filesize", "52428800", "-D", str(headers), "-w", "%{http_code}", "--", url]
                result = subprocess.run(command, capture_output=True, timeout=45)
                head = headers.read_bytes() if headers.exists() else b""
            code = result.returncode
            status = result.stdout[-3:].decode("ascii", "ignore")
            body = result.stdout[:-3]
            if not code and status == "200" and body:
                return body
            if not code and status in {"301", "302", "303", "307", "308"}:
                location = re.findall(rb"(?im)^location:\s*([^\r\n]+)", head)
                if not location:
                    raise FetchError("нет адреса перенаправления")
                url = urljoin(url, location[-1].decode().strip())
                break
            reason = f"curl {code}" if code else f"HTTP {status}, байт {len(body)}"
            if code:
                logging.warning("Попытка %d: %s", attempt + 1,
                                result.stderr.decode("cp1251" if os.name == "nt" else "utf-8", "replace").strip()[:400])
            if not code and status in {"401", "403"}:
                raise StopCollection(reason)
            if code and code not in {5, 6, 7, 16, 18, 28, 35, 52, 55, 56, 63, 92}:
                raise StopCollection(reason)
            if code == 63 or (not code and status not in {"200", "408", "429"} and not status.startswith("5")):
                raise FetchError(reason)
            delay = retry_delay(head, attempt)
            if not code and status == "500" and attempt == 2:
                if re.search(rb"(?im)^retry-after:", head):
                    time.sleep(delay)
                raise CaseServerError(url, reason)
            if attempt == 2 or delay > 90:
                raise TemporaryOutage(reason, delay)
            time.sleep(max(delay, 12) if code == 35 else delay)
    raise FetchError("слишком много перенаправлений")


def atomic_write(path, data):
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(path)


def text_from(path, antiword):
    if path.suffix == ".doc":
        env = dict(os.environ, ANTIWORDHOME=str(antiword.resolve().parents[1] / "share/antiword"))
        raw = subprocess.check_output([str(antiword), "-m", "UTF-8.txt", "-w", "0", str(path)], env=env, timeout=30, stderr=subprocess.PIPE)
        return raw.decode("utf-8").strip()
    if path.suffix == ".pdf":
        with fitz.open(path) as doc:
            return "\n".join(p.get_text() for p in doc).strip()
    with zipfile.ZipFile(path) as doc:
        if doc.getinfo("word/document.xml").file_size > 32_000_000:
            raise ValueError("слишком большой DOCX")
        root = etree.fromstring(doc.read("word/document.xml"), etree.XMLParser(resolve_entities=False))
        return "\n".join("".join(p.itertext()) for p in root.xpath('//*[local-name()="p"]')).strip()


def level_for(title):
    t = title.lower()
    if "апелляцион" in t and ("определение" in t or "постановление" in t) and "жалоб" not in t:
        return "апелляция"
    if "кассацион" in t and ("определение" in t or "постановление" in t) and "жалоб" not in t:
        return "кассация"
    if t in {"решение", "мотивированное решение", "заочное решение",
             "определение о прекращении производства по делу", "определение о передаче дела по подсудности",
             "определение об оставлении заявления без рассмотрения"}:
        return "первая"
    return None


def card_key(url):
    return urlsplit(url).path.rstrip("/")


def publication_key(url):
    return card_key(url).split("/")[-1]


class PreviousSample(Exception):
    """The candidate overlaps an explicitly excluded export."""


class Exclusions:
    def __init__(self, folders):
        self.ids, self.cards, self.numbers = set(), set(), set()
        self.publications, self.hashes, self.texts = set(), set(), set()
        self.signatures = []
        self.skipped = set()
        self.history_skips = Counter()
        for folder in folders:
            digest = hashlib.sha256()
            for filename in ("cases.jsonl", "acts.jsonl"):
                with (folder / filename).open("rb") as stream:
                    for line in stream:
                        digest.update(line)
                        item = json.loads(line)
                        if item["source"] != SOURCE:
                            raise ValueError(f"Другой источник в {folder}")
                        self.ids.add(item["case_id"])
                        self.cards.add(card_key(item["case_url"]))
                        if filename == "cases.jsonl":
                            self.cards.update(card_key(c["url"]) for c in item["cards"])
                            if item.get("court"):
                                self.numbers.add((item["court"], item["number"]))
                        else:
                            self.hashes.add(item["sha256"])
                            self.texts.add(compact(item["text"]))
                            self.publications.add(publication_key(item["act_url"]))
                            self.publications.update(publication_key(u) for u in item.get("publication_urls", []))
            self.signatures.append(digest.hexdigest())

    def matches(self, row, case_id):
        return (case_id in self.ids or card_key(row["url"]) in self.cards or
                (row["courtName"], row["number"]) in self.numbers)


class Registry:
    """One persistent original per publication, even if a run stops mid-case."""

    def __init__(self, out, excluded):
        self.excluded = excluded
        self.out = out
        self.cache = out / "publications"
        self.cache.mkdir(exist_ok=True)
        self.cards = set()
        self.owners = {}

    def pointer(self, url):
        key = hashlib.sha256(publication_key(url).encode()).hexdigest()
        return self.cache / (key + ".json")

    def remember(self, case, acts):
        self.cards.add(card_key(case["case_url"]))
        self.cards.update(card_key(card["url"]) for card in case["cards"])
        for act in acts:
            self.owners[act["sha256"]] = act["doc_id"]
            for url in act.get("publication_urls") or [act["act_url"]]:
                pointer = self.pointer(url)
                if not pointer.exists():
                    atomic_write(pointer, encode(Path(act["file"]).name))

    def seed(self, folder):
        # Reuse known publication IDs from a different export without importing its case quota.
        with (folder / "acts.jsonl").open(encoding="utf8") as stream:
            for act in map(json.loads, stream):
                if act.get("source") != SOURCE:
                    continue
                name = Path(act["file"]).name
                if not re.fullmatch(r"[a-f0-9]{64}\.(?:pdf|docx?)", name):
                    continue
                original = folder / "originals" / name
                if not original.is_file():
                    continue
                raw = original.read_bytes()
                if hashlib.sha256(raw).hexdigest() != original.stem or original.stem != act["sha256"]:
                    continue
                dest = self.out / "originals" / name
                if not dest.exists() or hashlib.sha256(dest.read_bytes()).hexdigest() != original.stem:
                    atomic_write(dest, raw)
                for url in act.get("publication_urls") or [act["act_url"]]:
                    pointer = self.pointer(url)
                    if not pointer.exists():
                        atomic_write(pointer, encode(name))

    def original(self, url):
        if not allowed(url) or not publication_key(url):
            raise FetchError("некорректный адрес акта")
        if publication_key(url) in self.excluded.publications:
            raise PreviousSample
        pointer = self.pointer(url)
        if pointer.is_file():
            name = json.loads(pointer.read_bytes())
            if re.fullmatch(r"[a-f0-9]{64}\.(?:pdf|docx?)", name):
                path = self.out / "originals" / name
                if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == path.stem:
                    return path
        raw = get(url)
        if raw.startswith(b"%PDF"):
            ext = ".pdf"
        elif raw.startswith(bytes.fromhex("d0cf11e0")):
            ext = ".doc"
        elif raw.startswith(b"PK"):
            ext = ".docx"
        else:
            raise ValueError("не распознан формат файла")
        digest = hashlib.sha256(raw).hexdigest()
        if digest in self.excluded.hashes:
            raise PreviousSample
        path = self.out / "originals" / (digest + ext)
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            atomic_write(path, raw)
        atomic_write(pointer, encode(path.name))
        return path


def card_status(page, level):
    # Only the current-state header counts. Hearing results and historical
    # state transitions may refer to a motion or an earlier round.
    fields = {}
    for label in page.xpath('//div[@class="left"]'):
        name = compact(label.text_content())
        if name in {"Текущее состояние", "Результат рассмотрения", "Дата окончания"}:
            values = label.xpath('../div[@class="right"]')
            if len(values) != 1 or name in fields:
                return "", False
            fields[name] = compact(values[0].text_content())
    status = fields.get("Текущее состояние", "")
    match = re.fullmatch(r"(Вступило в силу|Завершено),\s*(\d{2}\.\d{2}\.\d{4})(?:\s*\(.*\))?", status)
    if not match or (level != "первая" and match[1] != "Завершено"):
        return status, False
    try:
        if datetime.strptime(match[2], "%d.%m.%Y").date() > datetime.now().date():
            return status, False
    except ValueError:
        return status, False
    if re.search(r"на ново[еий] |на повторно|направить .*рассмотрени|переда(?:ть|но) по подсудности",
                 status + " " + fields.get("Результат рассмотрения", ""), re.I):
        return status, False
    return status, True


def unresolved_events(pages, cards):
    """Check dated events, not just the current-state header."""
    today = datetime.now().date()
    def date_of(value):
        m = re.search(r"\b\d{2}\.\d{2}\.\d{4}\b", value)
        if m:
            try:
                return datetime.strptime(m[0], "%d.%m.%Y").date()
            except ValueError:
                pass
        return None

    reviews = [date_of(c["current_state"]) for c in cards if c["level"] == "апелляция" and c["terminal"]]
    for page, url, *_ in pages:
        for tr in page.xpath("//tr"):
            cells = [compact(td.text_content()) for td in tr.xpath("./td")]
            if len(cells) < 2:
                continue
            date = date_of(cells[0])
            event = " ".join(cells[1:]).lower()
            if date and date > today and re.search("заседани|бесед|слушани|назначен", event):
                yield [url, "будущее заседание", cells[0]]
            title = cells[1].lower()
            if re.search(r"апелляционн\w* (?:жалоб|представлен)|^обжаловано(?: в апелляции)?$", title):
                if not date or not any(end and end >= date for end in reviews):
                    yield [url, "нет завершённой апелляции после жалобы", cells[0]]


def inspect_case(row, group, out, antiword, registry):
    case = dict(group=group, number=row["number"], uid=row.get("uid"), court=row["courtName"],
                case_url=row["url"], state=row["publishingState"], category=row.get("category"),
                year=int(row["year"]), errors=[], upper=row.get("upper") or [], cards=[], gaps=[], evidence=[])
    try:
        return _inspect_case(row, case, out, antiword, registry)
    except CaseServerError as exc:
        # Keep any files already cached, but never export them as a successful case.
        set_identifiers(case)
        case["errors"].append("server_error")
        case["gaps"].append([exc.url, str(exc)])
        case.update(pair_status="server_error", original_count=0, multi=False, chronology=[],
                    published_levels=[], levels_without_file=[], visible_chain_closed=False)
        classify(case, [])
        logging.warning("HTTP 500: пропущено дело %s, адрес %s", case["number"], exc.url)
        return case, []


def _inspect_case(row, case, out, antiword, registry):
    pages = []
    queue = deque([row["url"]])
    visited, files, acts = set(), set(), []
    while queue:
        url = queue.popleft()
        if url in visited:
            continue
        if card_key(url) in registry.cards:
            case["gaps"].append([url, "карточка уже встречалась"])
            continue
        if len(visited) >= 40:
            case["gaps"].append([url, "лимит связанных карточек"])
            break
        visited.add(url)
        try:
            page = html.fromstring(get(url).decode("utf-8-sig"))
            heading = compact(page.xpath("string(//h1)"))
            match = re.search(r"№\s*([^\s]+)", heading)
            if not match:
                raise ValueError("отсутствует номер дела в заголовке")
        except (FetchError, ValueError, etree.ParserError) as exc:
            case["errors"].append("card")
            case["gaps"].append([url, str(exc)])
            continue
        number = match[1]
        level = "апелляция" if "appeal-" in url else "кассация" if "cass" in url else "первая"
        page_title = compact(page.xpath("string(//title)")).split("|")
        card_court = page_title[-2].strip() if len(page_title) >= 2 else None
        state, confirmed = card_status(page, level)
        case["cards"].append(dict(url=url, number=number, level=level, court=card_court,
                                  current_state=state, terminal=confirmed))
        if not confirmed:
            case["gaps"].append([url, "не подтверждено завершение: " + state])
            break
        pages.append((page, url, number, level, card_court))
        for anchor in page.xpath('//a[contains(@href,"/details/")]'):
            href = urljoin(url, anchor.get("href").strip())
            if not allowed(href):
                continue
            href = urlsplit(href)._replace(query="", fragment="").geturl().rstrip("/")
            if href in visited:
                continue
            if "/services/cases/" in href and urlsplit(href).hostname == SOURCE:
                if card_key(href) in registry.excluded.cards or card_key(href).casefold() in registry.excluded.cards:
                    raise PreviousSample
                queue.append(href)
    numbers = {c["number"] for c in case["cards"] if c["level"] != "первая"}
    unmatched = [u for u in case["upper"] if not isinstance(u, dict) or u.get("number") not in numbers]
    levels_seen = {c["level"] for c in case["cards"]}
    for page, *_ in pages:
        for cell in page.xpath("//tr/td[2]"):
            title = compact(cell.text_content())
            stage = level_for(title)
            if (stage and stage not in levels_seen) or ("кассац" in title.lower() and "кассация" not in levels_seen) or "надзор" in title.lower():
                case["gaps"].append([title, "нет проверенной карточки пересмотра"])
                break
    case["gaps"].extend(unresolved_events(pages, case["cards"]))
    case["completion_checked_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    case["visible_chain_closed"] = bool(pages) and not case["gaps"] and not unmatched
    if not case["visible_chain_closed"]:
        pages.clear()
    for page, url, number, level, card_court in pages:
        for tr in page.xpath("//tr"):
            cells = tr.xpath("./td")
            if len(cells) != 3:
                continue
            date, title, _ = [compact(c.text_content()) for c in cells]
            if not re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", date):
                continue
            try:
                datetime.strptime(date, "%d.%m.%Y")
            except ValueError:
                case["gaps"].append([date, title, "ошибка даты"])
                continue
            if re.search(r"кассац|надзор",title,re.I):
                case["evidence"].append([date,title])
            stage = level_for(title)
            if not stage:
                if cells[2].xpath('.//a[contains(@href,"/cases/docs/content/")]'):
                    case.setdefault("unclassified", []).append([url, date, title])
                continue
            links = cells[2].xpath('.//a[contains(@href,"/cases/docs/content/")]/@href')
            if not links:
                case["gaps"].append([date, title, compact(cells[2].text_content()) or "нет файла"])
                continue
            for href in links:
                act_url = urljoin(url, href.strip())
                known = next((a for a in acts if act_url in a["publication_urls"]), None)
                if known:
                    if stage == level == known["stage"]:
                        known.update(card_number=number, card_url=url, card_court=card_court, act_url=act_url)
                    continue
                try:
                    path = registry.original(act_url)
                    digest = path.stem
                    if digest in registry.excluded.hashes:
                        raise PreviousSample
                    if digest in registry.owners:
                        case.setdefault("duplicate_publications", {})[act_url] = registry.owners[digest]
                        continue
                    if digest in files:
                        # Prefer the issuing instance's card when the same bytes are mirrored below.
                        previous = next(a for a in acts if a["sha256"] == digest)
                        if act_url not in previous["publication_urls"]:
                            previous["publication_urls"].append(act_url)
                        if stage == level and previous["stage"] == stage:
                            previous.update(card_number=number, card_url=url, card_court=card_court, act_url=act_url)
                        continue
                    content = text_from(path, antiword)
                    if len(re.findall("[А-Яа-яЁё]", content)) < 80 or content.count("\ufffd") > len(content) / 100:
                        raise ValueError("недостаточно читаемого текста, проверить OCR")
                    if compact(content) in registry.excluded.texts:
                        raise PreviousSample
                    files.add(digest)
                    acts.append(dict(case_url=row["url"], case_number=row["number"], uid=row.get("uid"),
                                     stage=stage, publication_urls=[act_url], date=date, title=title, card_number=number, card_url=url,
                                     card_court=card_court, act_url=act_url, sha256=digest,
                                     file=path.relative_to(out).as_posix(), text=content.replace("\r","")))
                except FetchError as exc:
                    case["errors"].append("download")
                    case["gaps"].append([act_url, str(exc)])
                except (ValueError, RuntimeError, subprocess.SubprocessError, zipfile.BadZipFile,
                        KeyError, etree.XMLSyntaxError, fitz.FileDataError) as exc:
                    case["errors"].append("extraction")
                    case["gaps"].append([act_url, str(exc)])
    set_identifiers(case)
    acts.sort(key=lambda a: datetime.strptime(a["date"], "%d.%m.%Y"))
    for index, act in enumerate(acts, 1):
        set_identifiers(act)
        act["sequence"] = index
        act["publication_id"] = f"{SOURCE}:{act['source_doc_id']}"
        act["kind"] = ("decision" if "решение" in act["title"].lower() else
                       "procedural" if act["stage"] == "первая" else "review")
    levels = {a["stage"] for a in acts}
    missing = ({"первая"} | {c["level"] for c in case["cards"]}) - levels
    partial = bool(missing or unmatched or case["gaps"])
    status = ("failed" if case["errors"] else "empty") if not acts else (
        "partial" if partial else "unknown" if case.get("unclassified") or (case["evidence"] and "кассация" not in levels) else "complete_visible")
    case.update(published_levels=sorted(levels), levels_without_file=sorted(missing),
                unmatched_upper=unmatched, original_count=len(acts), pair_status=status,
                multi=len(levels) >= 2, chronology=[a["doc_id"] for a in acts])
    if not case["visible_chain_closed"] and not case["errors"]:
        case["pair_status"] = "unconfirmed"
    classify(case, acts)
    if acts and case.get("visible_chain_closed") and pages:
        try:
            metadata, warnings = parse_case(case, pages)
            case.update(metadata)
            if warnings:
                case["metadata_warnings"] = warnings
        except ValueError as exc:
            case["metadata_warnings"] = [[case["case_url"], str(exc)]]
    return case, acts


def classify(case, acts):
    if case["levels_without_file"]:
        case["coverage"] = "partial"
    elif case.get("visible_chain_closed") and not case.get("review_before_first"):
        case["coverage"] = "all_visible_levels"
    else:
        case["coverage"] = "unknown"
    # A linked appeal may concern an earlier round or a procedural order.
    decisions = [a["sequence"] for a in acts if a["kind"] == "decision"]
    reviews = [a["sequence"] for a in acts if a["kind"] == "review"]
    first = [a["sequence"] for a in acts if a["stage"] == "первая"]
    case["decision_then_review"] = bool(decisions and reviews and min(decisions) < max(reviews))
    case["review_before_first"] = bool(first and reviews and min(reviews) < min(first))
    if case["review_before_first"]:
        case["coverage"] = "unknown"
    if case["review_before_first"] and case["pair_status"] == "complete_visible":
        case["pair_status"] = "unknown"


def ordered_rows(archive, need_review):
    years = set()
    year = 2024
    while True:
        preferred = need_review()
        for row in candidates(archive, year, years):
            if not preferred or row["upper"] or not need_review():
                yield row
        if preferred:
            for row in candidates(archive, year):
                if not row["upper"]:
                    yield row
        older = [y for y in years if y < year]
        if not older:
            return
        year = max(older)


def encode(value):
    return (json.dumps(value, ensure_ascii=False) + "\n").encode()


def review_goal(target):
    return max((target + 1) // 2, 7 * target // 10)


def export(out, records, target, reason, quotas=None, excluded=None):
    # The per-case files are authoritative. Rebuild both exports after interruption.
    pairs = [p for p, c in records.items() if c["multi"]]
    pairs.sort(key=lambda p: (not records[p]["decision_then_review"], records[p]["review_before_first"]))
    singles = [p for p, c in records.items() if not c["multi"] and c["original_count"]]
    count = min(target, len(pairs) + len(singles))
    n = min(len(pairs), max(review_goal(target), count - len(singles)))
    selected = pairs[:n] + singles[:count-n]
    if quotas:
        selected, groups = quotas.select(records)
        count = len(selected)
        n = sum(records[p]["multi"] for p in selected)
    stats = dict(decision_then_review=sum(records[p]["decision_then_review"] for p in selected),
                 target=target, inspected=len(records), cases=count, multi=n, acts=0,
                 without_acts=len(records)-len(pairs)-len(singles), reserve=len(pairs)+len(singles)-count,
                 errors=Counter(e for c in records.values() for e in c["errors"]),
                 status=Counter(), kinds=Counter(), categories=Counter(), reason=reason,
                 minimum_met=count == target and n * 2 >= target)
    if quotas:
        stats["groups"] = groups
        stats["minimum_met"] = (stats["minimum_met"] and n <= quotas.goal and
                                all(not g["missing"] for g in groups.values()))
        for name, group in groups.items():
            if group["missing"]:
                print(f"{name} — недобор {group['missing']}")
    stats["server_error_cases"] = sum(c["pair_status"] == "server_error" for c in records.values())
    stats["unconfirmed"] = sum(not c["visible_chain_closed"] and c["pair_status"] != "server_error"
                               for c in records.values())
    if excluded and excluded.signatures:
        stats["excluded_seen"] = len(excluded.skipped)
    if excluded:
        stats["history_skips"] = excluded.history_skips
    if excluded and hasattr(excluded, "history"):
        stats["network_events"] = excluded.history.journal.network_events
    stats["coverage"] = Counter(records[p]["coverage"] for p in selected)
    names = ("cases.jsonl", "acts.jsonl")
    with (out / "cases.jsonl.tmp").open("wb") as cases, (out / "acts.jsonl.tmp").open("wb") as documents:
        for path in selected:
            _, acts = json.loads(path.read_bytes())
            case = records[path]
            cases.write(encode(case))
            stats["status"][case["pair_status"]] += 1
            stats["categories"][str(case["category"])] += 1
            for act in acts:
                documents.write(encode(act))
                stats["acts"] += 1
                stats["kinds"][act["kind"]] += 1
    for name in names:
        (out / (name + ".tmp")).replace(out / name)
    chosen = set(selected)
    if excluded and hasattr(excluded, "history"):
        excluded.history.finalize(out, records, chosen)
    atomic_write(out / "summary.json", encode(stats))
    logging.info("Итог %s", json.dumps(stats, ensure_ascii=False))
    print(f"Дел {count}/{target}, из них с несколькими инстанциями {n}, актов {stats['acts']}. {reason}")
    return stats["minimum_met"]


def missing_publications_only(case):
    errors = case["errors"]
    missing = sum(len(gap) == 2 and gap[1].startswith(("HTTP 404,", "HTTP 410,"))
                  for gap in case["gaps"])
    return bool(errors) and set(errors) == {"download"} and missing == len(errors)


@contextmanager
def run_guard(out):
    out.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger()
    old_level = logger.level
    handler = logging.FileHandler(out.parent / (out.name + ".log"), encoding="utf8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    def count_retries(record):
        if str(record.msg).startswith(("Попытка ", "Сбой сети", "HTTP 500:")):
            handler.network_events += 1
        return True

    handler.network_events = 0
    handler.addFilter(count_retries)
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    restore = None
    try:
        if os.name == "nt":
            import ctypes
            set_state = ctypes.windll.kernel32.SetThreadExecutionState
            set_state.restype = ctypes.c_uint
            restore = set_state(0x80000001)
            if not restore:
                raise OSError("Не удалось предотвратить автоматический сон")
        logging.info("Старт %s, защита от сна Windows: %s", out, bool(restore))
        yield handler
    except Exception:
        logging.exception("Сбой сбора")
        raise
    finally:
        if restore:
            set_state(restore)
        logger.removeHandler(handler)
        logger.setLevel(old_level)
        handler.close()


def collect(archive, out, antiword, target, resume=False, max_inspect=None, reuse_from=(),
            quota_file=DEFAULT_CONFIG, exclude_from=(), history_path=DEFAULT_HISTORY,
            recheck_rejected=False):
    with run_guard(out) as journal, History(history_path) as history:
        history.journal = journal
        history.load(out, recheck_rejected)
        return _collect(archive, out, antiword, target, resume, max_inspect, reuse_from,
                        quota_file, exclude_from, history, recheck_rejected)


def _collect(archive, out, antiword, target, resume, max_inspect, reuse_from,
             quota_file, exclude_from, history, recheck_rejected):
    state = out / "checkpoints"
    meta = out / "run.json"
    with zipfile.ZipFile(archive) as source:
        info = source.getinfo("data.json")
    signature = dict(crc=info.CRC, size=info.file_size, version=3)
    excluded = Exclusions(exclude_from)
    excluded.history = history
    if recheck_rejected:
        signature["recheck_rejected"] = True
    for alias in history.blocked:
        kind, _, value = alias.partition(":")
        if kind == "pub":
            excluded.publications.add(value)
        elif kind == "sha":
            excluded.hashes.add(value)
        elif kind == "url":
            excluded.cards.add(value)
    if exclude_from:
        signature["excluded"] = sorted(excluded.signatures)
    quotas = None
    if quota_file is not None:
        config = json.loads(Path(quota_file).read_bytes())
        quotas = Quotas(target, config)
        signature["quota_config"] = hashlib.sha256(encode(config["groups"])).hexdigest()
    if resume or meta.is_file():
        if (out / "summary.json").exists() and target < json.loads((out / "summary.json").read_bytes())["target"]:
            raise ValueError("При возобновлении нельзя уменьшать размер выборки")
        if not meta.exists() or json.loads(meta.read_bytes()) != signature:
            raise ValueError("Несовместимый прогон. Нужны те же архив, квоты и версия проверки статуса. Для прежней выгрузки используйте новую папку и --reuse-from.")
    else:
        if out.exists() and any(out.iterdir()):
            raise FileExistsError("Укажите пустую папку или --resume")
        out.mkdir(parents=True, exist_ok=True)
        atomic_write(meta, encode(signature))
    state.mkdir(exist_ok=True)
    (out / "originals").mkdir(exist_ok=True)
    rejected = out / "overlaps.json"
    if rejected.exists():
        excluded.skipped.update(json.loads(rejected.read_bytes()))
    registry = Registry(out, excluded)
    for folder in reuse_from:
        registry.seed(folder)
    records, ids = {}, set()
    usable = multi = 0

    def remember(path, case, acts):
        nonlocal usable, multi
        if quotas:
            quotas.add(case)
        records[path] = case
        registry.remember(case, acts)
        ids.add(case["case_id"])
        usable += bool(case["original_count"])
        multi += case["multi"]

    for path in sorted(state.glob("*.json"), key=lambda p: (p.stat().st_mtime_ns, p.name)):
        case, acts = json.loads(path.read_bytes())
        classify(case, acts)
        history.checkpoint(path, case, acts)
        if outcome(case) == "network_error":
            continue
        if any(not (out / a["file"]).is_file() or
               hashlib.sha256((out / a["file"]).read_bytes()).hexdigest() != a["sha256"] for a in acts):
            logging.warning("Повторная загрузка повреждённого дела %s", case["number"])
            continue
        remember(path, case, acts)

    def ready():
        return quotas.ready() if quotas else usable >= target and multi >= goal

    def need_review():
        if quotas:
            _, hi = quotas.capacity()
            return sum(hi.values()) < goal
        return multi < goal

    goal = review_goal(target)
    budget = max_inspect or max(10, target * 5)
    reason = "Архив исчерпан"
    failures = attempts = server_streak = 0
    start = time.monotonic()
    extra = 0
    improve_budget = max(1, ceil(target * 0.1))
    initial = min(usable, target)
    try:
        if ready():
            return export(out, records, target, "Цель достигнута", quotas, excluded)
        for row in ordered_rows(archive, need_review):
            if quotas and not quotas.wants(quotas.group(row.get("category")), row["upper"]):
                continue
            key = dict(case_url=row["url"], uid=row.get("uid"))
            set_identifiers(key)
            if key["case_id"] in excluded.skipped:
                continue
            key.update(court=row["courtName"], number=row["number"])
            blocked = history.blocked.keys() & aliases(key, ())
            if blocked:
                excluded.history_skips[history.blocked[sorted(blocked)[0]]] += 1
                excluded.skipped.add(key["case_id"])
                continue
            if excluded.matches(row, key["case_id"]):
                excluded.skipped.add(key["case_id"])
                continue
            if card_key(row["url"]) in registry.cards or key["case_id"] in ids:
                continue
            if quotas and quotas.minimum_ready():
                if extra >= improve_budget:
                    reason = "Квоты выполнены, исчерпан лимит улучшения доли пересмотров"
                    break
                extra += 1
            if server_streak >= 3:
                pause_idx = server_streak - 3
                if pause_idx >= len(RETRY_PAUSES):
                    raise StopCollection("HTTP 500 на девяти разных делах подряд. Проверьте доступность сайта")
                pause = RETRY_PAUSES[pause_idx]
                logging.warning("HTTP 500 на %d делах подряд. Следующее дело через %d с", server_streak, pause)
                time.sleep(pause)
            group = "с указанием пересмотра" if row["upper"] else "последовательная"
            try:
                case, acts = inspect_case(row, group, out, antiword, registry)
            except (StopCollection, subprocess.TimeoutExpired):
                history.record(out, key, status="network_error")
                raise
            except PreviousSample:
                history.record(out, key, status="duplicate")
                excluded.skipped.add(key["case_id"])
                atomic_write(rejected, encode(sorted(excluded.skipped)))
                continue
            server_error = case["pair_status"] == "server_error"
            server_streak = server_streak + 1 if server_error else 0
            if not server_error and not acts and case["errors"] and not missing_publications_only(case):
                failures += 1
            else:
                failures = 0
            path = state / (hashlib.sha256(case["case_id"].encode()).hexdigest() + ".json")
            atomic_write(path, encode([case, acts]))
            history.checkpoint(path, case, acts)
            remember(path, case, acts)
            attempts += 1
            if failures >= 3:
                raise StopCollection("Три дела подряд с ошибками. Проверьте портал и извлечение текста")
            elapsed = time.monotonic() - start
            count = sum(min(n, quotas.pairs[k]+quotas.singles[k]) for k,n in quotas.limits.items()) if quotas else min(target, usable)
            eta = int(elapsed * (target-count) / (count-initial)) if initial < count < target else None
            progress = dict(cases=count, target=target, percent=round(count*100/target, 1),
                            inspected=len(records), multi_candidates=multi, network_events=history.journal.network_events,
                            skipped=len(excluded.skipped), rejected=len(records)-usable,
                            acts_available=sum(c["original_count"] for c in records.values()),
                            elapsed_seconds=int(elapsed), eta_seconds=eta, extra_checks=extra)
            atomic_write(out / "progress.json", encode(progress))
            logging.info("Прогресс %s", progress)
            eta_label = f"{eta} с" if eta is not None else "уточняется"
            print(f"Проверено {len(records)}, собрано {count}/{target} ({progress['percent']}%), "
                  f"актов {progress['acts_available']}, с пересмотром {multi}, "
                  f"отсеяно {progress['rejected']}, пропущено {progress['skipped']}, "
                  f"сетевых предупреждений {progress['network_events']}, "
                  f"прошло {elapsed:.0f} с, оценка остатка {eta_label}", flush=True)
            if ready():
                reason = "Цель достигнута"
                break
            if attempts >= budget:
                reason = "Лимит проверок за запуск. Можно продолжить с --resume"
                break
    except (StopCollection, subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
        reason = f"Остановка: {exc or 'прервано пользователем'}"
        export(out, records, target, reason, quotas, excluded)
        return False
    return export(out, records, target, reason, quotas, excluded)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("archive", "out", "antiword"):
        parser.add_argument(arg, type=Path)
    parser.add_argument("--target-cases", type=int, default=30)
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--quotas", type=Path, default=DEFAULT_CONFIG, help="Конфигурация строгих квот")
    options.add_argument("--no-quotas", dest="quotas", action="store_const", const=None,
                         help="Продолжить прежний сбор без тематических квот")
    parser.add_argument("--resume", action="store_true", help="Требовать существующую выгрузку. В той же папке продолжение автоматическое")
    parser.add_argument("--recheck-rejected", action="store_true",
                        help="Для нового прогона разрешить перепроверку отклонённых дел, сохранив пропуск принятых")
    parser.add_argument("--exclude-from", type=Path, action="append", default=[], help="Исключить дела и акты предыдущей выборки")
    parser.add_argument("--reuse-from", type=Path, action="append", default=[], help="Загрузить кэш оригиналов из другой выгрузки Мосгорсуда")
    parser.add_argument("--max-inspect", type=int, help="Лимит новых проверок за запуск, по умолчанию 5 целей, минимум 10")
    args = parser.parse_args()
    if args.target_cases < 1 or (args.max_inspect is not None and args.max_inspect < 1):
        parser.error("Лимиты должны быть положительными")
    if not args.antiword.is_file():
        parser.error("Не найден antiword")
    raise SystemExit(0 if collect(args.archive, args.out, args.antiword, args.target_cases,
                                 args.resume, args.max_inspect, args.reuse_from, args.quotas, args.exclude_from,
                                 recheck_rejected=args.recheck_rejected) else 1)
