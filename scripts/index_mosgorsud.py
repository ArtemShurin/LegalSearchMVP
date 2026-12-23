"""GPU-only embedding and resumable Qdrant upload for pilot_mosgorsud exports."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
import uuid
from pathlib import Path

MODEL = "intfloat/multilingual-e5-large"
COLLECTION = "public_docs"
PREFIX = "passage: "


def load_model():
    import torch
    if not torch.cuda.is_available():
        raise RuntimeError("CUDA недоступна. Индексация остановлена, CPU не используется.")
    from sentence_transformers import SentenceTransformer
    model = SentenceTransformer(MODEL, device="cuda", local_files_only=True)
    if model.device.type != "cuda":
        raise RuntimeError("Модель не на GPU")
    print(torch.cuda.get_device_name(), model.device, flush=True)
    return model


def chunks(model, text):
    # Keep KAD's word overlap, shortening long passages to fit the E5 token limit.
    words = text.split()
    start = 0
    while start < len(words):
        end = min(start + 400, len(words))
        while True:
            part = " ".join(words[start:end])
            size = len(model.tokenizer(PREFIX + part, truncation=False, verbose=False)["input_ids"])
            if size <= model.max_seq_length:
                break
            if end == start + 1:
                raise ValueError("Одно слово превышает лимит модели")
            end = start + max(1, (end - start) * model.max_seq_length // size)
        yield part
        if end == len(words):
            break
        start = end - min(50, (end - start) // 2)


def passages(folder, model):
    with (folder / "cases.jsonl").open(encoding="utf8") as stream:
        cases = {c["case_id"]: c for c in map(json.loads, stream)}
    seen = set()
    with (folder / "acts.jsonl").open(encoding="utf8") as stream:
        for act in map(json.loads, stream):
            case = cases[act["case_id"]]
            if act["doc_id"] not in case["chronology"] or act["source"] != "mos-gorsud.ru":
                raise ValueError("Некорректная связь акта с делом")
            if act["doc_id"] in seen:
                continue
            seen.add(act["doc_id"])
            if hashlib.sha256((folder / act["file"]).read_bytes()).hexdigest() != act["sha256"]:
                raise ValueError(f"Повреждён оригинал {act['file']}")
            for idx, part in enumerate(chunks(model, act["text"])):
                key = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{act['doc_id']}:{idx}"))
                yield key, dict(act, text=part, chunk_idx=idx, instance_level=act["stage"],
                                court=act["card_court"] or case["court"], category=case["category"],
                                category_group=case.get("category_group"), coverage=case["coverage"],
                                completion_checked_at=case["completion_checked_at"],
                                visible_chain_closed=case["visible_chain_closed"], doc_type="Судебное решение")


def verify_closed(case):
    if (not case.get("visible_chain_closed") or not case.get("completion_checked_at")
            or not case.get("cards") or not all(c.get("terminal") for c in case["cards"])):
        raise ValueError("Завершённость дела не подтверждена")


def verify_quotas(folder):
    run = folder / "run.json"
    if not run.exists():
        raise ValueError("Отсутствуют сведения о версии проверки статусов")
    config = json.loads(run.read_bytes())
    if config.get("version") != 3:
        raise ValueError("Выгрузка не прошла актуальную проверку завершённости")
    if "quota_config" not in config:
        with (folder / "cases.jsonl").open(encoding="utf8") as stream:
            for case in map(json.loads, stream):
                verify_closed(case)
        return
    summary = json.loads((folder / "summary.json").read_bytes())
    if not summary.get("minimum_met") or not summary.get("groups"):
        raise ValueError("Квоты или доля дел с пересмотром не выполнены")
    targets = {k: group["target"] for k, group in summary["groups"].items()}
    counts, ids, docs = Counter(), set(), set()
    stages = defaultdict(set)
    with (folder / "cases.jsonl").open(encoding="utf8") as stream:
        for case in map(json.loads, stream):
            verify_closed(case)
            counts[case["category_group"]] += 1
            ids.add(case["case_id"])
    with (folder / "acts.jsonl").open(encoding="utf8") as stream:
        for act in map(json.loads, stream):
            if not act["text"].strip() or act["doc_id"] in docs:
                raise ValueError("Пустой или повторный акт в выгрузке")
            docs.add(act["doc_id"])
            stages[act["case_id"]].add(act["stage"])
    multi = sum(len(levels) >= 2 for levels in stages.values())
    if (counts != Counter(targets) or len(ids) != summary["target"] or ids != set(stages)
            or len(docs) != summary["acts"] or multi != summary["multi"]
            or not (len(ids) <= 2 * multi and multi <= max((len(ids)+1)//2, 7*len(ids)//10))):
        raise ValueError("Выгрузка не соответствует квотам или отчёту")


def index(folder, client, model, batch_size=16):
    from qdrant_client.models import PointStruct
    if model.device.type != "cuda":
        raise RuntimeError("Требуется CUDA")
    verify_quotas(folder)
    vectors = client.get_collection(COLLECTION).config.params.vectors
    if getattr(vectors, "size", None) != model.get_sentence_embedding_dimension():
        raise ValueError("Размерность векторов не совпадает с коллекцией")
    added = skipped = 0
    batch = {}
    stream = iter(passages(folder, model))
    while True:
        batch.clear()
        for _ in range(batch_size):
            item = next(stream, None)
            if item is None:
                break
            batch[item[0]] = item[1]
        if not batch:
            break
        for existing in client.retrieve(COLLECTION, ids=list(batch), with_vectors=False, with_payload=False):
            del batch[str(existing.id)]
            skipped += 1
        if not batch:
            continue
        embeddings = model.encode([PREFIX + p["text"] for p in batch.values()], device="cuda",
                                  normalize_embeddings=True, show_progress_bar=False,
                                  batch_size=batch_size, convert_to_tensor=True)
        if not embeddings.is_cuda:
            raise RuntimeError("Векторы получены вне GPU")
        points = [PointStruct(id=key, vector=vector, payload=payload)
                  for (key, payload), vector in zip(batch.items(), embeddings.tolist(), strict=True)]
        client.upsert(collection_name=COLLECTION, points=points, wait=True)
        added += len(points)
    print(f"Добавлено фрагментов {added}, пропущено {skipped}")
    return added, skipped


if __name__ == "__main__":
    from qdrant_client import QdrantClient
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--batch-size", type=int, default=16)
    args = parser.parse_args()
    if args.batch_size < 1:
        parser.error("Размер пакета должен быть положительным")
    encoder = load_model()
    db = QdrantClient(url="http://localhost:6333", timeout=60)
    try:
        index(args.folder, db, encoder, args.batch_size)
    finally:
        db.close()
