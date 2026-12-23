import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from scripts import pilot_mosgorsud as m


def row(key, year=2024):
    return dict(year=year, number=key, uid=key, url=f"https://mos-gorsud.ru/{key}",
                publishingState="Вступило в силу", dateLegal="2024-12-01",
                upper=[])


def other(*docs):
    return [(date, title, "other-" + name) for date, title, name in docs]


def card(key, *docs, state=None, link=True):
    rows = "".join(f'<tr><td>{date}</td><td>{title}</td><td>'
                   f'<a href="/cases/docs/content/{name}">акт</a></td></tr>'
                   for date, title, name in docs)
    appeal = key == "33" or key.startswith("appeal-")
    if state is None:
        state = "Завершено, 02.02.2025" if appeal else "Вступило в силу, 02.02.2025"
    header = f'<div><div class="left">Текущее состояние</div><div class="right">{state}</div></div>'
    if link and not appeal and any("Апелляционное" in title for _, title, _ in docs):
        header += f'<a href="/services/cases/appeal-civil/details/appeal-{key}">апелляция</a>'
    return f"<h1>№ {key}</h1>{header}<table>{rows}</table>".encode()


FIRST = ("01.02.2024", "Решение", "first")
APPEAL = ("02.02.2025", "Апелляционное определение", "appeal")


class Collector(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "export"
        self.archive = Path(tmp.name) / "pilot.zip"
        self.pages = {}
        self.fetch = self.enterContext(patch.object(m, "get", side_effect=self.get))
        self.extract = self.enterContext(patch.object(m, "text_from", return_value="текст " * 100))

    def get(self, url):
        if "/content/" in url:
            return b"%PDF" + url.encode()
        key = url.split("/")[-1]
        if key.startswith("appeal-"):
            return card(key)
        result = self.pages[key]
        if isinstance(result, Exception):
            raise result
        return result

    def prepare(self, *rows):
        with zipfile.ZipFile(self.archive, "w") as z:
            z.writestr("data.json", b"[\n" + b",".join(map(m.encode, rows)) + b"]")

    def collect(self, n, **kwargs):
        kwargs.setdefault("quota_file", None)
        kwargs.setdefault("history_path", self.archive.parent / "history.sqlite3")
        return m.collect(self.archive, self.out, None, n, **kwargs)

    def read(self, name):
        return [json.loads(line) for line in (self.out / name).read_bytes().splitlines()]

    def test_future_hearing_and_pending_appeal(self):
        self.prepare(row("future"), row("appeal"), row("later"))
        self.pages["future"] = card("future", FIRST) + (
            "<table><tr><td>12.01.2099 10:00</td><td>5</td><td>Судебное заседание</td><td>Назначено</td></tr></table>"
        ).encode()
        for key in ["appeal", "later"]:
            docs = [FIRST, APPEAL] if key == "later" else [FIRST]
            self.pages[key] = card(key, *docs) + (
                "<table><tr><td>12.04.2025</td><td>Апелляционная жалоба</td><td></td></tr></table>"
            ).encode()
        self.assertFalse(self.collect(1))
        self.assertEqual(self.read("summary.json")[0]["unconfirmed"], 3)
        self.assertFalse(any("/content/" in c.args[0] for c in self.fetch.call_args_list))

    def test_finished_appeal_with_earlier_complaint(self):
        self.prepare(row("a"))
        self.pages["a"] = card("a", FIRST, APPEAL) + (
            "<table><tr><td>12.04.2024</td><td>Апелляционная жалоба</td><td></td></tr></table>"
        ).encode()
        self.assertTrue(self.collect(1))
        self.assertEqual(self.read("cases.jsonl")[0]["coverage"], "all_visible_levels")

    def test_budget_reserve_and_growth(self):
        import sqlite3
        plan = self.out.parent / "plan.json"
        plan.write_bytes(m.encode({"groups":[dict(name="A",weight=100,categories=[dict(code="1",name="A")])]}))
        rows = [dict(row(str(i)), category="1 - A", upper=[dict(number="appeal-"+str(i))]) for i in range(20)]
        self.prepare(*rows)
        for i in range(20):
            first = (FIRST[0],FIRST[1],str(i)+"first")
            upper = (APPEAL[0],APPEAL[1],str(i)+"upper")
            self.pages[str(i)] = card(str(i), first, upper)
            if 5 <= i <= 11:
                self.pages[str(i)] = card(str(i),first) + f'<a href="/services/cases/appeal-civil/details/appeal-{i}">верх</a>'.encode()
        self.assertTrue(self.collect(10, quota_file=plan))
        summary = self.read("summary.json")[0]
        self.assertEqual((summary["multi"],summary["inspected"],summary["reserve"]),(5,11,1))
        db = sqlite3.connect(self.archive.parent / "history.sqlite3")
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM checks WHERE status='reserve'").fetchone()[0],1)
        self.fetch.reset_mock()
        self.assertTrue(self.collect(20, quota_file=plan))
        self.assertEqual(db.execute("SELECT COUNT(*) FROM checks WHERE status='reserve'").fetchone()[0],0)
        self.assertEqual(self.read("summary.json")[0]["cases"],20)
        self.assertFalse(any(c.args[0]==row("10")["url"] for c in self.fetch.call_args_list))

    def test_broken_appeal_replaced_and_skipped_on_resume(self):
        import sqlite3
        plan = self.out.parent / "groups.json"
        plan.write_bytes(m.encode({"groups": [dict(name="A", weight=100, categories=[dict(code="1",name="A")])]}))
        self.prepare(*(dict(row(k), category="1 - A") for k in ("bad", "good")))
        self.pages["bad"] = card("bad", FIRST, APPEAL)
        self.pages["good"] = card("good", *other(FIRST, APPEAL))

        def reject_appeal(url):
            if url.endswith("/content/appeal"):
                raise m.CaseServerError(url, "HTTP 500, байт 982")
            return self.get(url)

        self.fetch.side_effect = reject_appeal
        self.assertFalse(self.collect(1, max_inspect=1, quota_file=plan))
        self.assertEqual(self.read("acts.jsonl"), [])
        self.fetch.reset_mock()
        self.assertTrue(self.collect(1, resume=True, quota_file=plan))
        self.assertNotIn(row("bad")["url"], [call.args[0] for call in self.fetch.call_args_list])
        self.assertEqual([a["case_number"] for a in self.read("acts.jsonl")], ["good","good"])
        self.assertEqual(self.read("summary.json")[0]["server_error_cases"], 1)
        db = sqlite3.connect(self.archive.parent / "history.sqlite3")
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT status FROM checks WHERE case_id=?", (m.SOURCE+":bad",)).fetchone()[0], "server_error")

    @patch.object(m.time, "sleep")
    def test_server_outage_then_next_case(self, sleep):
        self.prepare(*(row(k) for k in "abcdef"))
        for k in "abcd":
            self.pages[k] = m.CaseServerError(row(k)["url"], "HTTP 500")
        self.pages["e"] = card("e")
        self.pages["f"] = card("f", FIRST, APPEAL)
        self.assertTrue(self.collect(1))
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [30,60])

    @patch.object(m.time, "sleep")
    def test_server_outage_has_a_limit(self, sleep):
        self.prepare(*(row(k) for k in "abcdefghij"))
        for k in "abcdefghij":
            self.pages[k] = m.CaseServerError(row(k)["url"], "HTTP 500")
        self.assertFalse(self.collect(1))
        self.assertEqual(self.fetch.call_count, 9)
        self.assertEqual(sleep.call_count, 6)
        self.assertIn("HTTP 500", self.read("summary.json")[0]["reason"])

    def test_current_state_required(self):
        self.prepare(row("pending"), row("blank"), row("ok"))
        self.pages["pending"] = card("pending", FIRST, state="Обжаловано, 05.03.2025") + "<td>Рассмотрение завершено</td>".encode()
        self.pages["blank"] = card("blank", FIRST, state="")
        self.pages["ok"] = card("ok", FIRST, APPEAL)
        self.assertTrue(self.collect(1))
        self.assertEqual(self.read("summary.json")[0]["unconfirmed"], 2)
        self.assertEqual(self.read("cases.jsonl")[0]["number"], "ok")

    def test_legal_force_does_not_close_later_cassation(self):
        self.prepare(row("a"))
        self.pages["a"] = card("a", FIRST, state="Вступило в силу, 12.08.2024") + (
            "<table><tr><td>04.09.2024</td><td>Обжаловано в кассации</td><td></td></tr></table>"
        ).encode()
        self.assertFalse(self.collect(1))
        self.assertEqual(self.read("summary.json")[0]["unconfirmed"], 1)
        self.fetch.assert_called_once_with(row("a")["url"])

    def test_active_or_missing_appeal(self):
        self.prepare(dict(row("x"), upper=[dict(number="33")]), row("y"), row("z"))
        self.pages["x"] = card("x", FIRST)
        self.pages["y"] = card("y", FIRST) + b'<a href="/services/cases/appeal-civil/details/33">33</a>'
        self.pages["33"] = card("33", state="Рассмотрение, 01.01.2025")
        self.pages["z"] = card("z", APPEAL, link=False)
        self.assertFalse(self.collect(1))
        self.assertEqual(self.read("summary.json")[0]["unconfirmed"], 3)
        self.assertFalse(any("/content/" in c.args[0] for c in self.fetch.call_args_list))

    def test_quota_and_chronology(self):
        self.prepare(row("old", 2021), row("new", 2025), row("empty"), row("a"), row("a"), row("b"))
        self.pages.update(empty=card("empty"), a=card("a", FIRST), b=card("b", *other(APPEAL, FIRST)))
        self.assertTrue(self.collect(2))
        cases = self.read("cases.jsonl")
        self.assertEqual({c["number"] for c in cases}, {"a", "b"})
        self.assertEqual(len(self.read("acts.jsonl")), 3)
        self.assertTrue(cases[0]["decision_then_review"])
        self.assertEqual(cases[0]["chronology"], [a["doc_id"] for a in self.read("acts.jsonl")[:2]])

    def test_false_pair(self):
        self.prepare(row("a"))
        self.pages["a"] = card("a", FIRST, ("02.02.2024", "Мотивированное решение", "second"))
        self.assertFalse(self.collect(1))
        self.assertFalse(self.read("cases.jsonl")[0]["multi"])

    def test_interrupt_resume_and_repair(self):
        self.prepare(row("a"), row("b"))
        self.pages.update(a=card("a", FIRST, APPEAL), b=m.StopCollection("403"))
        self.assertFalse(self.collect(2))
        self.pages["b"] = card("b", *other(FIRST, APPEAL))
        self.fetch.reset_mock()
        self.assertTrue(self.collect(2, resume=True))
        self.assertEqual(self.fetch.call_count, 4)
        (self.out / self.read("acts.jsonl")[0]["file"]).write_bytes(b"broken")
        self.assertTrue(self.collect(2, resume=True))
        self.assertEqual(len(self.read("cases.jsonl")), 2)
        self.assertEqual(self.fetch.call_count, 7)

    def test_budget_and_bad_text(self):
        self.prepare(row("a"), row("b"))
        self.pages.update(a=card("a", FIRST), b=card("b", *other(APPEAL, FIRST)))
        self.extract.return_value = "123"
        self.assertFalse(self.collect(1, max_inspect=1))
        self.assertEqual(self.read("acts.jsonl"), [])
        self.assertEqual(self.read("summary.json")[0]["errors"], {"extraction": 1})

    def test_mirrors(self):
        self.prepare(row("a"))
        self.pages["a"] = card("a", FIRST, APPEAL, link=False) + b'<a href="/services/cases/appeal-civil/details/33">33</a>'
        self.pages["33"] = card("33", APPEAL)
        self.assertTrue(self.collect(1))
        acts = self.read("acts.jsonl")
        self.assertEqual(len(acts), 2)
        self.assertEqual(acts[1]["card_number"], "33")
        self.assertEqual(acts[1]["source_doc_id"], "appeal")
        self.assertEqual(acts[1]["source"], m.SOURCE)

    def test_retry_after(self):
        self.assertEqual(m.retry_delay(b"Retry-After: 34\r\n", 0), 34)
        self.assertFalse(m.allowed("https://mos-gorsud.ru.other.test/a"))

    def test_skip_secondary_card_and_publication_across_runs(self):
        secondary = "services/cases/appeal-civil/details/33"
        self.prepare(row("a"), row(secondary), row("b"), row("c"))
        self.pages["a"] = card("a", FIRST) + f'<a href="/{secondary}">33</a>'.encode()
        self.pages["33"] = card("33", APPEAL)
        self.pages["b"] = card("b", FIRST).replace(b"/first", b"/first?copy=1")
        self.pages["c"] = card("c", *other(FIRST, APPEAL))
        self.assertTrue(self.collect(1))
        self.fetch.reset_mock()
        self.assertTrue(self.collect(2))
        self.assertEqual(self.fetch.call_count, 5)
        self.assertEqual(len(self.read("acts.jsonl")), 4)
        self.fetch.reset_mock()
        self.assertTrue(self.collect(2))
        self.fetch.assert_not_called()

    def test_mid_case_stop(self):
        self.prepare(row("a"))
        self.pages["a"] = card("a", FIRST, APPEAL)
        def interrupt(url):
            if url.endswith("/appeal"):
                raise m.StopCollection("403")
            return self.get(url)
        self.fetch.side_effect = interrupt
        self.assertFalse(self.collect(1))
        self.fetch.reset_mock()
        self.fetch.side_effect = self.get
        self.assertTrue(self.collect(1))
        self.assertEqual(self.fetch.call_count, 3)

    def test_same_bytes_different_publications(self):
        self.prepare(row("a"), row("b"))
        self.pages.update(a=card("a", FIRST), b=card("b", APPEAL))
        self.fetch.side_effect = lambda url: b"%PDFsame" if "/content/" in url else self.get(url)
        self.assertFalse(self.collect(2))
        self.assertEqual(len(self.read("acts.jsonl")), 1)

    def test_seed_other_export(self):
        self.prepare(row("a"))
        self.pages["a"] = card("a", FIRST, APPEAL)
        self.assertTrue(self.collect(1))
        previous = self.out
        self.out = self.out.parent / "new"
        self.fetch.reset_mock()
        self.assertTrue(self.collect(1, reuse_from=[previous], history_path=self.out.parent / "separate.sqlite3"))
        self.assertEqual(self.fetch.call_count, 2)

    def test_cpu_forbidden(self):
        from scripts import index_mosgorsud as idx
        from types import SimpleNamespace
        with self.assertRaisesRegex(RuntimeError, "CUDA"):
            idx.index(None, None, SimpleNamespace(device=SimpleNamespace(type="cpu")))

    def test_missing_files_do_not_block_progress_or_resume(self):
        self.prepare(*(row(k) for k in "abcd"))
        for k in "abc":
            self.pages[k] = card(k, FIRST)
        self.pages["d"] = card("d", *other(FIRST, APPEAL))

        def missing(url):
            if url.endswith("/first"):
                raise m.FetchError("HTTP 404, байт 0")
            return self.get(url)

        self.fetch.side_effect = missing
        self.assertFalse(self.collect(1, max_inspect=3))
        self.fetch.reset_mock()
        self.assertTrue(self.collect(1))
        self.assertEqual(self.fetch.call_count, 4)
        self.assertEqual(self.read("summary.json")[0]["without_acts"], 3)

    def test_strict_groups_resume_and_shortage(self):
        plan = self.out.parent / "groups.json"
        plan.write_bytes(m.encode({"groups": [
            dict(name=key, weight=50, categories=[dict(code="213", name=key)])
            for key in ("Долги", "Наследство")]}))
        self.prepare(*(dict(row(k), category="213 – " + label)
                       for k, label in zip("abcde", ["Другое", "Долги", "Долги", "Долги", "Наследство"])))
        self.pages["b"] = card("b")
        self.pages["c"] = card("c", FIRST, APPEAL)
        self.pages["e"] = card("e", *other(FIRST))
        self.assertFalse(self.collect(2, quota_file=plan, max_inspect=2))
        summary = self.read("summary.json")[0]
        self.assertEqual(summary["groups"]["Наследство"]["missing"], 1)
        self.assertFalse(summary["minimum_met"])
        from scripts.index_mosgorsud import verify_quotas
        with self.assertRaises(ValueError):
            verify_quotas(self.out)
        self.assertTrue(self.collect(2, quota_file=plan))
        verify_quotas(self.out)
        self.assertEqual([c["number"] for c in self.read("cases.jsonl")], ["c", "e"])
        self.assertEqual(len(self.read("acts.jsonl")), 3)
        self.fetch.reset_mock()
        self.assertTrue(self.collect(2, quota_file=plan))
        self.fetch.assert_not_called()
        with self.assertRaises(ValueError):
            self.collect(2, quota_file=m.DEFAULT_CONFIG)


    def test_exclude_previous_export(self):
        self.extract.side_effect = lambda path, _: "текст " * 100 + path.stem
        self.prepare(row("a"))
        self.pages["a"] = card("a", FIRST, APPEAL)
        self.assertTrue(self.collect(1))
        previous = self.out
        self.out = self.out.parent / "second"
        self.prepare(*(row(k) for k in "abcd"))
        self.pages["b"] = card("b", FIRST, *other(APPEAL))
        self.pages["c"] = card("c", (FIRST[0], FIRST[1], "mirror"))
        self.pages["d"] = card("d", *other(FIRST, APPEAL))
        self.fetch.reset_mock()
        self.fetch.side_effect = lambda url: self.get(url.replace("/mirror", "/first"))
        self.assertTrue(self.collect(1, exclude_from=[previous]))
        self.assertEqual(self.read("cases.jsonl")[0]["number"], "d")
        self.assertEqual(self.read("summary.json")[0]["excluded_seen"], 3)
        self.assertEqual(self.fetch.call_count, 8)
        with self.assertRaises(ValueError):
            self.collect(1)


    def test_project_history_rejected_and_accepted(self):
        self.prepare(*(row(k) for k in ("empty", "open", "unknown", "bad", "ok")))
        self.pages.update(empty=card("empty"), open=card("open", FIRST, state="Рассмотрение"),
                          unknown=card("unknown", state=""), bad=card("bad", FIRST),
                          ok=card("ok", *other(FIRST, APPEAL)))
        self.extract.side_effect = ["", "текст " * 100, "текст " * 100]
        self.assertTrue(self.collect(1))
        self.out = self.out.parent / "new"
        self.fetch.reset_mock()
        self.assertFalse(self.collect(1))
        self.fetch.assert_not_called()
        self.assertEqual(self.read("summary.json")[0]["history_skips"],
                         dict(no_documents=1, unfinished=1, unconfirmed=1, invalid_document=1, accepted=1))
        self.out = self.out.parent / "recheck"
        self.extract.side_effect = None
        self.assertFalse(self.collect(1, recheck_rejected=True))
        self.assertEqual(self.read("summary.json")[0]["history_skips"], {"accepted": 1})
        self.assertNotIn(row("ok")["url"], [c.args[0] for c in self.fetch.call_args_list])

    def test_network_failure_does_not_blacklist(self):
        self.prepare(row("a"))
        self.pages["a"] = m.StopCollection("TLS")
        self.assertFalse(self.collect(1))
        self.out = self.out.parent / "retry"
        self.pages["a"] = card("a", FIRST, APPEAL)
        self.assertTrue(self.collect(1))

    def test_same_court_number_or_linked_card(self):
        self.prepare(dict(row("a"), courtName="Court"))
        self.pages["a"] = card("a", FIRST, APPEAL)
        self.assertTrue(self.collect(1))
        self.prepare(dict(row("b"), courtName="Court", number="a"),
                     row("services/cases/appeal-civil/details/appeal-a"))
        self.out = self.out.parent / "new"
        self.fetch.reset_mock()
        self.assertFalse(self.collect(1))
        self.fetch.assert_not_called()


class QuotaTests(unittest.TestCase):
    def test_approved_distribution(self):
        config = json.loads(m.DEFAULT_CONFIG.read_bytes())
        q = m.Quotas(2000, config)
        limits = [500, 400, 300, 300, 200, 100, 100, 100]
        self.assertEqual(list(q.limits.values()), limits)
        records = {}
        for group, limit in zip(config["groups"], limits):
            category = group["categories"][0]
            label = category["code"] + " - " + category["name"]
            for i in range(limit + 100):
                multi = i < (limit // 2 if limit == 500 else limit)
                case = dict(category=label, original_count=2 if multi else 1, multi=multi,
                            decision_then_review=multi, review_before_first=False)
                q.add(case)
                records[len(records)] = case
        selected, groups = q.select(records)
        self.assertTrue(q.ready())
        self.assertEqual(len(set(selected)), 2000)
        self.assertEqual([g["cases"] for g in groups.values()], limits)
        self.assertEqual(sum(records[i]["multi"] for i in selected), 1400)
        self.assertIsNone(q.group("213 - Об установлении факта принятия наследства"))

    def test_no_substitution(self):
        config = json.loads(m.DEFAULT_CONFIG.read_bytes())
        q = m.Quotas(2000, config)
        records = {}
        for i in range(2100):
            case = dict(category="213 - О взыскании сумм по договору займа, кредитному договору",
                        original_count=1, multi=False)
            q.add(case)
            records[i] = case
        self.assertFalse(q.ready())
        selected, report = q.select(records)
        self.assertEqual(len(selected), 500)
        self.assertEqual(sum(x["missing"] for x in report.values()), 1500)


class AutoRecovery(unittest.TestCase):
    @patch.object(m.time, "sleep")
    @patch.object(m.subprocess, "run")
    def test_http_500_only_three_requests(self, run, sleep):
        run.return_value = m.subprocess.CompletedProcess([], 0, b"x"*982+b"500", b"")
        with self.assertRaises(m.CaseServerError) as err:
            m.get(row("a")["url"])
        self.assertEqual(err.exception.url, row("a")["url"])
        self.assertEqual(run.call_count, 3)
        self.assertTrue(all(call.args[0] < 30 for call in sleep.call_args_list))

    @patch.object(m.time, "sleep")
    @patch.object(m.subprocess, "run")
    def test_transient_500_can_recover(self, run, sleep):
        error = m.subprocess.CompletedProcess([], 0, b"fail500", b"")
        run.side_effect = [error,error,m.subprocess.CompletedProcess([],0,b"document200",b"")]
        self.assertEqual(m.get(row("a")["url"]), b"document")

    @patch.object(m.time, "sleep")
    @patch.object(m.subprocess, "run")
    def test_tls_recovery(self, run, sleep):
        tls = m.subprocess.CompletedProcess([], 35, b"000", b"TLS")
        ok = m.subprocess.CompletedProcess([], 0, b"body200", b"")
        run.side_effect = [tls] * 3 + [ok]
        self.assertEqual(m.get(row("a")["url"]), b"body")
        self.assertEqual(run.call_count, 4)
        sleep.assert_any_call(30)

    @patch.object(m.time, "sleep")
    @patch.object(m, "fetch_with_retries")
    def test_retry_after_and_timeout(self, fetch, sleep):
        fetch.side_effect = [m.TemporaryOutage("HTTP 429", 320),
                             m.subprocess.TimeoutExpired("curl", 45), b"ok"]
        self.assertEqual(m.get(row("a")["url"]), b"ok")
        self.assertEqual([x.args[0] for x in sleep.call_args_list], [320, 60])

    @patch.object(m.time, "sleep")
    @patch.object(m, "fetch_with_retries")
    def test_bounded_outage(self, fetch, sleep):
        fetch.side_effect = m.TemporaryOutage("HTTP 503", 8)
        with self.assertRaisesRegex(m.StopCollection, "исчерпан"):
            m.get(row("a")["url"])
        self.assertEqual(sleep.call_count, 6)

    @patch.object(m.time, "sleep")
    @patch.object(m.subprocess, "run")
    def test_no_retry_for_access_denied(self, run, sleep):
        run.return_value = m.subprocess.CompletedProcess([], 0, b"403", b"")
        with self.assertRaisesRegex(m.StopCollection, "403"):
            m.get(row("a")["url"])
        self.assertEqual(run.call_count, 1)
