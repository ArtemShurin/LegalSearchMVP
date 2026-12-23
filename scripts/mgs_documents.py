"""Verify an MGS export against Qdrant (read only) and its UID/PDF archive."""
import argparse
import hashlib
import json
import os
import uuid
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

import fitz
import requests

from scripts.index_mosgorsud import COLLECTION, verify_quotas
from scripts.pilot_mosgorsud import SOURCE, atomic_write


def save(path, records):
    atomic_write(path, ''.join(json.dumps(r, ensure_ascii=False)+'\n' for r in records).encode())


def load_export(folder):
    verify_quotas(folder)
    with (folder/'cases.jsonl').open(encoding='utf8') as f:
        cases = {c['case_id']: c for c in map(json.loads,f)}
    acts = {}
    with (folder/'acts.jsonl').open(encoding='utf8') as f:
        for a in map(json.loads, f):
            case = cases[a['case_id']]
            if (a['source'] != SOURCE or a['uid'] != case['uid']
                    or a['doc_id'] not in case['chronology'] or a['doc_id'] in acts
                    or a['source_doc_id'] != a['act_url'].rstrip('/').split('/')[-1]):
                raise ValueError(f"Broken document link: {a['doc_id']}")
            a.pop('text')
            acts[a['doc_id']] = a
    if set(acts) != {d for c in cases.values() for d in c['chronology']}:
        raise ValueError('Missing documents')
    return acts


def counts(endpoint, collection, cert, acts):
    parsed = urlsplit(endpoint)
    if parsed.scheme != 'https' and parsed.hostname != '127.0.0.1':
        raise ValueError('Only HTTPS or loopback supported')
    indexes = {doc:set() for doc in acts}
    with requests.Session() as session:
        session.trust_env = False
        if cert:
            session.verify = str(cert)
            session.headers['api-key'] = os.environ['QDRANT_READ_API_KEY']
        def read(op, params):
            r = session.post(endpoint.rstrip('/')+'/collections/'+collection+'/points/'+op,
                             json=params, timeout=100, allow_redirects=False)
            r.raise_for_status()
            return r.json()['result']
        total = read('count', {'exact':True})['count']
        offset = None
        while True:
            data = read('scroll', {'limit':512,'offset':offset,'with_vector':False,
                'filter':{'must':[{'key':'source','match':{'value':SOURCE}}]},
                'with_payload':['doc_id','chunk_idx','case_id','uid','source_doc_id','sha256','source']})
            for point in data['points']:
                p = point['payload']
                doc, idx = p['doc_id'], p['chunk_idx']
                if (type(idx) is not int or idx < 0 or idx in indexes[doc]
                        or point['id'] != str(uuid.uuid5(uuid.NAMESPACE_URL,f'{doc}:{idx}'))
                        or any(p[k]!=acts[doc][k] for k in ('uid','case_id','source','source_doc_id','sha256'))):
                    raise ValueError(f'Bad point {point["id"]}')
                indexes[doc].add(idx)
            offset = data['next_page_offset']
            if offset is None:
                break
    if any(not ids or max(ids)+1 != len(ids) for ids in indexes.values()):
        raise ValueError('Empty document or missing chunk index')
    return total, {doc:len(ids) for doc,ids in indexes.items()}


def inspect_files(folder, archive, acts):
    pages = {}
    with zipfile.ZipFile(archive) as z:
        files = [k for k in z.namelist() if k.endswith('.pdf')]
        if len(files)!=len(acts) or len(set(files))!=len(files):
            raise ValueError('PDF archive size or duplicates')
        for doc, a in acts.items():
            path = folder/a['file']
            if hashlib.sha256(path.read_bytes()).hexdigest()!=a['sha256']:
                raise ValueError(f'Original checksum: {doc}')
            data = z.read(f"{a['uid']}/{a['source_doc_id']}.pdf")
            with fitz.open(stream=data,filetype='pdf') as pdf:
                if pdf.needs_pass or pdf.page_count < 1:
                    raise ValueError(f'Unreadable PDF: {doc}')
                pages[doc] = pdf.page_count
    return pages


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--folder',type=Path,default=Path('data/mgs_2000'))
    parser.add_argument('--out',type=Path,default=Path('data/mgs_2000_enrichment'))
    parser.add_argument('--archive',type=Path,default=Path('exports/ML-Transfer/02-Mosgorsud-2000-UID.zip'))
    parser.add_argument('--endpoint',required=True)
    parser.add_argument('--cert',type=Path)
    parser.add_argument('--collection',default=COLLECTION)
    parser.add_argument('--local-check',action='store_true')
    args = parser.parse_args()
    args.out.mkdir(exist_ok=True,parents=True)
    acts = load_export(args.folder)
    total, chunks = counts(args.endpoint,args.collection,args.cert,acts)
    expected = json.loads((args.folder/'index_status.json').read_text())['chunks']
    if expected!=sum(chunks.values()):
        raise ValueError('Unexpected number of MGS points')
    print('points',total,'MGS',expected,'documents',len(acts),flush=True)
    datafile = args.out/'documents_metadata.jsonl'
    if args.local_check:
        with datafile.open(encoding='utf8') as f:
            if chunks!={r['doc_id']:r['total_chunks'] for r in map(json.loads,f)}:
                raise ValueError('Local and published index differ')
    else:
        pages = inspect_files(args.folder,args.archive,acts)
        save(datafile, (dict(case_id=a['case_id'],doc_id=doc,uid=a['uid'],
             source_doc_id=a['source_doc_id'],total_pages=pages[doc],total_chunks=chunks[doc])
             for doc,a in acts.items()))
        print('pages',sum(pages.values()))
    label='local' if args.local_check else 'published'
    atomic_write(args.out/(label+'_check.json'),json.dumps(dict(total=total,
        mgs=expected,documents=len(acts),ids_and_chunk_indexes_verified=True)).encode())


if __name__=='__main__':
    main()
