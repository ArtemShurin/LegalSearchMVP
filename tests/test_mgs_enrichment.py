import unittest
from lxml import html
from scripts.mgs_metadata import parse_case, result_and_date


ROOT = "https://mos-gorsud.ru/rs/example/services/cases/civil/details/main"
UPPER = "https://mos-gorsud.ru/mgs/services/cases/appeal-civil/details/"


def row(label, value):
    return f'<div class="row"><div class="left">{label}</div><div class="right">{value}</div></div>'


def page(content, uid="test"):
    return html.fromstring('<main>'+row('Уникальный идентификатор дела',uid)+content+'</main>')


def appeal(key, result, uid="test"):
    return (page(row("Результат рассмотрения",result),uid), UPPER+key, key,
            "апелляция", "Московский городской суд")


def parse(extra, *reviews):
    tree = page(row('Дата поступления','01.02.2024')+
                row('Решение первой инстанции','Частично, в части, 15.03.2024')+extra)
    return parse_case(dict(case_url=ROOT,uid='test'),
                      [(tree,ROOT,'1','первая','Тестовый районный суд'),*reviews])


class TestMetadata(unittest.TestCase):
    def test_parties_judge_and_same_day(self):
        data,_=parse(row('Стороны','<p>Истец</p>А<br/>Б<br/><p>Ответчик</p>В')+
                     row('Cудья','Фамилия И.О.')+
                     '<table><tr><th>Дата</th><th>Состояние</th><th>Документ</th></tr>'
                     '<tr><td>12.02.2024</td><td>Принято</td><td>Акт</td></tr>'
                     '<tr><td>12.02.2024</td><td>Подготовка</td><td></td></tr></table>')
        self.assertEqual(data['parties'],[dict(role='Истец',name='А'),dict(role='Истец',name='Б'),
                                          dict(role='Ответчик',name='В')])
        self.assertEqual(data['judge'],'Фамилия И.О.')
        self.assertEqual(data['status_history'],[dict(date='2024-02-12',status='Принято'),
                                                 dict(date='2024-02-12',status='Подготовка')])
        self.assertIsNone(data['legal_force_date'])
        self.assertEqual(data['instances'][0]['level'],'первая инстанция')
        self.assertEqual(data['instances'][0]['result'],'Частично, в части')

    def test_mirrors_repeat_and_sort(self):
        one = appeal("a","Результат, 11.07.2024")
        two = appeal("b","Результат, 10.04.2024")
        data,_ = parse("",one,two,one)
        self.assertEqual([x['case_number'] for x in data['instances']],['1','b','a'])

    def test_mismatch_and_absent_result(self):
        data, warnings = parse("",appeal("a","",uid="wrong"),appeal("b",""))
        self.assertEqual(len(data['instances']),2)
        self.assertEqual(warnings[0][1],'uid_mismatch')
        self.assertIsNone(data['instances'][-1]['result'])
        self.assertIsNone(data['instances'][-1]['date'])

    def test_result_only_for_matching_link(self):
        extra=row("Номер дела в суде вышестоящей инстанции",f'<a href="{UPPER}a">a</a>')+row(
            "Решение апелляции","Оставлено без изменения, 22.10.2024")
        data,_=parse(extra,appeal('a',''),appeal('b',''))
        self.assertEqual(data['instances'][1]['date'],'2024-10-22')
        self.assertIsNone(data['instances'][2]['result'])

    def test_unknown_date(self):
        self.assertEqual(result_and_date('Отменено'),('Отменено',None))
        self.assertEqual(result_and_date('Решено, 30.02.2024'),('Решено',None))
