"""Rebuild case metadata from local card checkpoints. Never contacts Qdrant."""
import argparse
import gzip
import json
import re
from collections import Counter
from pathlib import Path

from scripts.mgs_cards import cache_path, pilot
from scripts.mgs_documents import save
from scripts.mgs_metadata import parse_case
from scripts.pilot_mosgorsud import atomic_write, compact, html


def extract(case, directory):
    pages = []
    issues = []
    for card in case['cards']:
        url = card['url']
        path = cache_path(directory,url)
        if not path.exists():
            issues.append([url,'missing_card'])
            continue
        tree = html.fromstring(gzip.decompress(path.read_bytes()).decode('utf-8-sig'))
        heading = re.search(r'№\s*(\S+)', compact(tree.xpath('string(//h1)')))
        if not heading or heading[1] != card['number']:
            issues.append([url,'number_mismatch'])
            continue
        title = compact(tree.xpath('string(//title)')).split('|')
        court = title[-2].strip() if len(title)>=2 else card['court']
        pages.append((tree,url,card['number'],card['level'],court))
    data,warnings = parse_case(case,pages)
    issues.extend(warnings)
    for k,v in data.items():
        if not v:
            issues.append([case['case_url'],'missing_'+k])
    for item in data['instances']:
        for key in ('date','result','court'):
            if not item[key]:
                issues.append([item['card_url'],'missing_instance_'+key])
    return dict(case_id=case['case_id'],uid=case['uid'],**data),issues


def export(folder, directory, small=False, partial=False):
    with (folder/'cases.jsonl').open(encoding='utf8') as f:
        cases = list(map(json.loads,f))
    if small:
        cases=pilot(cases)
    rows,errors = [],[]
    for case in cases:
        if partial and any(not cache_path(directory,c['url']).exists() for c in case['cards']):
            continue
        try:
            row,issues = extract(case,directory)
            rows.append(row)
        except (ValueError,OSError) as exc:
            issues = [[case['case_url'],str(exc)]]
        errors.extend(dict(case_id=case['case_id'],url=url,reason=reason) for url,reason in issues)
    prefix='pilot_' if small else 'partial_' if partial else ''
    save(directory/(prefix+'cases_metadata.jsonl'),rows)
    save(directory/(prefix+'errors.jsonl'),errors)
    stats=dict(cases=len(rows),instances=sum(len(r['instances']) for r in rows),
               events=sum(len(r['status_history']) for r in rows),
               issues=Counter(e['reason'] for e in errors),
               levels=Counter(x['level'] for r in rows for x in r['instances']))
    print(stats)
    atomic_write(directory/(prefix+'collection_summary.json'),json.dumps(stats,ensure_ascii=False,indent=2).encode())
    if not partial and (len(rows)!=len(cases) or any(not r['current_state'] for r in rows)
                        or any(e['reason'] in ('missing_card','number_mismatch','uid_mismatch') for e in errors)):
        raise ValueError('Incomplete export. Inspect errors.jsonl before use.')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--folder',type=Path,default=Path('data/mgs_2000'))
    parser.add_argument('--out',type=Path,default=Path('data/mgs_2000_enrichment'))
    parser.add_argument('--pilot',action='store_true')
    parser.add_argument('--partial',action='store_true')
    args=parser.parse_args()
    export(args.folder,args.out,args.pilot,args.partial)
