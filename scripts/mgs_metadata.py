"""Case-level facts from Moscow court cards. No network or database access."""
import re
from datetime import datetime
from urllib.parse import urlsplit


def text(node):
    return ' '.join(node.text_content().split())


def date(value):
    match = re.search(r'\b\d{2}\.\d{2}\.\d{4}\b', value or '')
    if match:
        try:
            return datetime.strptime(match[0], '%d.%m.%Y').date().isoformat()
        except ValueError:
            return None


def fields(tree):
    result = {}
    for row in tree.xpath('//div[div[@class="left"] and div[@class="right"]]'):
        name = text(row.xpath('./div[@class="left"]')[0]).replace('Cудья','Судья')
        result.setdefault(name, row.xpath('./div[@class="right"]')[0])
    return result


def parties(node):
    if node is None:
        return []
    items = []
    role = None
    for child in node:
        if child.tag == 'p':
            role = text(child)
        name = ' '.join((child.tail or '').split())
        if role and name:
            items.append(dict(role=role, name=name))
    return items


def history(tree):
    for table in tree.xpath('//table'):
        if [text(h) for h in table.xpath('.//th')][:2] != ['Дата','Состояние']:
            continue
        events = []
        for row in table.xpath('.//tr[td]'):
            cells = row.xpath('./td')
            if len(cells) >= 2 and text(cells[1]):
                events.append(dict(date=date(text(cells[0])),status=text(cells[1])))
        return events
    return []


def result_and_date(value):
    match = re.search(r',\s*(\d{2}\.\d{2}\.\d{4})$', value or '')
    if match:
        return value[:match.start()].strip() or None, date(match[1])
    return value or None, None


def review_date(tree, values):
    """Only use end date if supported by an appellate ruling published that day."""
    end = date(values.get('Дата окончания'))
    if end:
        for row in tree.xpath('//table//tr[td]'):
            cells = row.xpath('./td')
            if (len(cells) >= 2 and date(text(cells[0])) == end
                    and text(cells[1]).lower() in ('определение суда апелляционной инстанции',
                                                   'апелляционное определение')):
                return end


def linked_appeal(tree):
    links = tree.xpath('//div[div[@class="left" and contains(.,"Номер дела в суде вышестоящей инстанции")]]'
                       '//a[contains(@href,"/details/")]')
    outcomes = tree.xpath('//div[div[@class="left" and normalize-space(.)="Решение апелляции"]]/div[@class="right"]')
    if len(links) == len(outcomes) == 1:
        link = links[0]
        return (urlsplit(link.get('href')).path.rstrip('/').split('/')[-1],
                text(link), *result_and_date(text(outcomes[0])))


def parse_case(case, pages):
    """Use only the original card for case history, each review for its own outcome."""
    data = {}
    seen = set()
    instances = []
    warnings = []
    linked = None
    for tree, url, number, stage, court in pages:
        path = urlsplit(url).path.rstrip('/')
        key = path.split('/')[-1]
        if key in seen:
            continue
        nodes = fields(tree)
        values = {k:text(v) for k,v in nodes.items()}
        uid = values.get('Уникальный идентификатор дела','').split()
        if uid and case.get('uid') and uid[0] != case['uid']:
            warnings.append([url,'uid_mismatch'])
            continue
        if not uid:
            warnings.append([url,'uid_missing'])
        seen.add(key)
        if url == case['case_url']:
            linked = linked_appeal(tree)
            if not (urlsplit(url).hostname=='mos-gorsud.ru' and
                    re.fullmatch(r'/(?:rs/[^/]+|mgs)/services/cases/(?:first-)?civil/details/[^/]+',path)
                    and (court=='Московский городской суд' or (court or '').endswith('районный суд'))):
                raise ValueError(f'Unrecognized court or proceeding: {url}')
            data.update(filing_date=date(values.get('Дата поступления')),
                        parties=parties(nodes.get('Стороны')),judge=values.get('Судья') or None,
                        current_state=values.get('Текущее состояние') or None,
                        legal_force_date=date(values.get('Дата вступления решения в силу')),
                        status_history=history(tree),region='Москва',
                        jurisdiction='общая юрисдикция',proceeding_type='гражданское')
        first = stage == 'первая'
        label = 'Решение первой инстанции' if first else 'Результат рассмотрения'
        outcome, decided = result_and_date(values.get(label))
        if stage == 'апелляция':
            decided = decided or review_date(tree,values)
            if linked and linked[:2] == (key,number):
                if decided and linked[3] and decided != linked[3]:
                    warnings.append([url,'appeal_date_mismatch'])
                else:
                    outcome = outcome or linked[2]
                    decided = decided or linked[3]
        hearing = date(values.get('Дата рассмотрения дела в первой инстанции')) if first else None
        if hearing and decided and hearing != decided:
            warnings.append([url,'date_mismatch'])
        instances.append(dict(level='первая инстанция' if first else stage, case_number=number,
                              court=court,date=hearing or decided,result=outcome,card_url=url))
    if not data:
        raise ValueError('Missing or mismatched main card')
    data['instances'] = sorted(instances,key=lambda x:x['date'] or '9999-12-31')
    return data,warnings
