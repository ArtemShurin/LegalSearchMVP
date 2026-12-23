import test from "node:test";
import assert from "node:assert/strict";
import {isPublic} from "../scripts/public_snapshot.mjs";

const row={doc_id:"42",chunk_idx:0,title:"Тест",text:"Текст",doc_type:"НПА",date:""};

test("RusLawOD and approved public sources",()=>{
  assert.ok(isPublic({...row,real_url_id:"1",dedup_key:"key"}));
  for(const source of ["mos-gorsud.ru","kad.arbitr.ru","pravo.gov.ru"])
    assert.ok(isPublic({...row,source}));
});

test("company markers take precedence over approved sources",()=>{
  for(const company_id of ["id", null, "", []])
    assert.equal(isPublic({...row,source:"mos-gorsud.ru",company_id}),false);
  assert.equal(isPublic({...row,source:"company_upload"}),false);
  assert.equal(isPublic({...row,doc_type:"Документ компании"}),false);
});

test("unrecognized schemas and malformed legacy records fail closed",()=>{
  for(const extra of [{source:"other"},{source:null},{owner:"x"},{chunk_idx:null},{doc_id:""}])
    assert.equal(isPublic({...row,...extra}),false);
});
