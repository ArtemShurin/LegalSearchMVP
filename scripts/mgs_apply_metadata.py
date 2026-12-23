"""Apply verified Moscow metadata locally, or audit a published collection."""
import argparse
import json
import os
import uuid
from pathlib import Path

import requests

BASE = Path('data/mgs_2000_enrichment')
FIELDS = ('filing_date parties judge current_state legal_force_date instances '
          'status_history region jurisdiction proceeding_type').split()


def load():
    def rows(name):
        with (BASE / (name+'_metadata.jsonl')).open(encoding='utf8') as f:
            yield from map(json.loads, f)
    cases = {c['case_id']: c for c in rows('cases')}
    docs = {}
    for d in rows('documents'):
        c = cases[d['case_id']]
        if c['uid'] != d['uid'] or not c['current_state'] or not c['instances']:
            raise ValueError('Case identity or content')
        payload = {k:c[k] for k in FIELDS}
        payload.update(total_pages=d['total_pages'], total_chunks=d['total_chunks'])
        ids = [str(uuid.uuid5(uuid.NAMESPACE_URL, f"{d['doc_id']}:{i}"))
               for i in range(d['total_chunks'])]
        docs[d['doc_id']] = d, payload, ids
    if (len(cases),len(docs),sum(len(v[2]) for v in docs.values())) != (2000,3764,31206):
        raise ValueError('Incomplete Moscow metadata')
    return docs


def run(target, version, apply, snapshot):
    docs = load()
    session = requests.Session()
    session.trust_env = False
    if target == 'server':
        if apply or snapshot:
            raise ValueError('Read access only')
        session.verify = '.venv/corpus-export/server.crt'
        session.headers['api-key'] = os.environ['QDRANT_READ_API_KEY']
        host = os.environ['QDRANT_URL'].rstrip('/')
        if not host.startswith('https://'):
            raise ValueError('QDRANT_URL must use HTTPS for server audits')
    else:
        host = 'http://127.0.0.1:' + ('16333' if target=='local' else '16335')
    url = host+'/collections/'+(version if target=='copy' else 'public_docs')

    def post(path, body):
        r = session.post(url+path,json=body,timeout=900,allow_redirects=False)
        r.raise_for_status()
        return r.json()['result']

    def audit(check):
        total = post('/points/count',{'exact':True})['count']
        if total != (1312954 if target=='local' else 1312948):
            raise ValueError(total)
        seen = set()
        all_ids = [i for _,_,ids in docs.values() for i in ids]
        for start in range(0,len(all_ids),256):
            page = post('/points',dict(ids=all_ids[start:start+256],with_vector=False,
                with_payload=True))
            for point in page:
                p = point['payload']
                d, extra, ids = docs[p['doc_id']]
                if (p['source']!='mos-gorsud.ru' or point['id'] in seen or p['chunk_idx']<0 or ids[p['chunk_idx']]!=point['id']
                        or any(p[k]!=d[k] for k in ('case_id','uid','source_doc_id'))
                        or any(p.get(k)!=v for k,v in extra.items() if check or k in p)
                        or (check and len(p)!=42)):
                    raise ValueError((point['id'],list(p)))
                seen.add(point['id'])
        if len(seen)!=31206:
            raise ValueError(len(seen))
        print(target,total,len(seen),'verified' if check else 'ready',flush=True)

    if apply:
        audit(False)
        ops = [{'set_payload':dict(payload=p,points=ids)} for _,p,ids in docs.values()]
        for i in range(0,len(ops),64):
            batch = ops[i:i+64]
            result = post('/points/batch?wait=true',{'operations':batch})
            if len(result)!=len(batch) or any(r['status']!='completed' for r in result):
                raise ValueError('Incomplete write')
    audit(True)
    if snapshot and target=='copy':
        print(post('/snapshots',{}),flush=True)


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('target',choices=['local','copy','server'])
    parser.add_argument('--version',default='corpus_1797561000123')
    parser.add_argument('--apply',action='store_true')
    parser.add_argument('--snapshot',action='store_true')
    run(**vars(parser.parse_args()))
