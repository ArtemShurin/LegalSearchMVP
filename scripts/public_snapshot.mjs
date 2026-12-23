// Node 22+. Build a fresh, disk-backed public collection on a local scratch instance.
import { setTimeout as sleep } from "node:timers/promises";
import { createReadStream } from "node:fs";
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { writeFile } from "node:fs/promises";
import { pathToFileURL } from "node:url";

const known = new Set(["mos-gorsud.ru", "pravo.gov.ru", "kad.arbitr.ru"]);
const legacy = new Set(["doc_id","text","title","chunk_idx","date","doc_type","dedup_key","real_url_id"]);
export function isPublic(p) {
  if ("company_id" in p || p.source === "company_upload" || p.doc_type === "Документ компании") return false;
  if (!p.doc_id || typeof p.text !== "string" || !Number.isInteger(p.chunk_idx)) return false;
  if (known.has(p.source)) return true;
  // Original RusLawOD importer didn't set source. Accept only its known schema.
  return !("source" in p) && typeof p.title === "string" && typeof p.doc_type === "string"
    && typeof p.date === "string" && Object.keys(p).every(k => legacy.has(k));
}

async function api(url, method="GET", body) {
  const res = await fetch(url, {method, headers:{"Content-Type":"application/json"},
    body:JSON.stringify(body), signal:AbortSignal.timeout(1800000)});
  if (!res.ok) throw Error(method+" "+url+" "+res.status);
  return (await res.json()).result;
}

async function build() {
  const source = "http://127.0.0.1:16333/collections/public_docs";
  const name = "corpus_"+Date.now();
  const target = "http://127.0.0.1:16333/collections/"+name;
  const before = (await api(source+"/points/count","POST",{exact:true})).count;
  await api(target,"PUT",{vectors:{size:1024,distance:"Cosine",on_disk:true},
    on_disk_payload:true,hnsw_config:{on_disk:true,max_indexing_threads:2},
    optimizers_config:{indexing_threshold:0,max_optimization_threads:1}});
  console.log(name,before);
  let offset=null, total=0, excluded=0, unknown=0, batches=0;
  const counts={};
  do {
    const page=await api(source+"/points/scroll","POST",{offset,limit:512,with_payload:true,with_vector:true});
    const points=[];
    for (const {id,payload,vector} of page.points) {
      if (typeof id!=="string" && !Number.isSafeInteger(id)) throw Error("Unsafe point ID");
      if (!isPublic(payload)) {
        excluded++;
        if (!("company_id" in payload) && payload.source!=="company_upload") unknown++;
        continue;
      }
      const key=payload.source??"legacy";
      counts[key]=(counts[key]??0)+1;
      points.push({id,payload,vector});
    }
    if(points.length) await api(target+"/points?wait=true","PUT",{points});
    total+=points.length;
    offset=page.next_page_offset;
    if(++batches%100===0 || batches===1) console.log(total,excluded,unknown,counts);
  } while(offset!=null);
  console.log({total,excluded,unknown,counts});
  if(unknown || total+excluded!==before || !total) throw Error("Review unclassified records or changed source");
  for(const field_name of ["doc_id","source","case_id","doc_type","dedup_key","company_id"]) {
    await api(target+"/index?wait=true","PUT",{field_name,field_schema:"keyword"});
  }
  await api(target,"PATCH",{optimizers_config:{indexing_threshold:20000}});
  for(let i=0;i<720;i++){
    await sleep(10000);
    const info=await api(target);
    if(info.status==="green" && (total<20000 || info.indexed_vectors_count>total*.9)) break;
    if(info.status==="red" || i===719) throw Error("Check optimizer");
  }
  if ((await api(target+"/points/count","POST",{exact:true})).count!==total) throw Error("Count mismatch");
  const snap=await api(target+"/snapshots","POST");
  const file=name+".snapshot";
  const container=process.argv[2];
  if(!/^legal-export-[0-9a-f]{32}$/.test(container) || !/^[\w.-]+\.snapshot$/.test(snap.name))
    throw Error("Invalid export location");
  execFileSync("docker",["cp",container+":/qdrant/snapshots/"+name+"/"+snap.name,file]);
  const hash=createHash("sha256");
  for await (const buf of createReadStream(file)) hash.update(buf);
  const sha256=hash.digest("hex");
  if(snap.checksum!==sha256) throw Error("Checksum mismatch");
  await writeFile(file+".json",JSON.stringify({name,total,counts,excluded,sha256}),{flag:"wx"});
  console.log(file,sha256);
}
if(process.argv[1] && import.meta.url===pathToFileURL(process.argv[1]).href) await build();
