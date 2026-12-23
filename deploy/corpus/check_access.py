"""Check the read-only API without loading any ML models."""
import os
from contextlib import closing
from getpass import getpass
from pathlib import Path

from qdrant_client import models


def main():
    if not os.getenv("QDRANT_READ_API_KEY"):
        os.environ["QDRANT_READ_API_KEY"] = getpass("Ключ чтения: ")
    if not os.environ["QDRANT_READ_API_KEY"]:
        raise SystemExit("Нужен ключ чтения")
    os.environ.setdefault("QDRANT_CA_CERT", str(Path(__file__).with_name("server.crt")))
    os.environ["QDRANT_URL"] = Path(__file__).with_name("endpoint.txt").read_text().strip()
    from ml.corpus import corpus_client

    collection = "public_docs"
    with closing(corpus_client(timeout=90)) as db:
        print("Всего фрагментов", db.count(collection, exact=True).count)
        moscow = models.Filter(must=[
            models.FieldCondition(key="source", match=models.MatchValue(value="mos-gorsud.ru"))
        ])
        rows, _ = db.scroll(collection, scroll_filter=moscow, limit=1,
                            with_payload=True, with_vectors=True)
        if not rows or not rows[0].payload.get("act_url") or len(rows[0].vector) != 1024:
            raise RuntimeError("Проверьте данные московских судов")
        hits = db.search(collection, query_vector=rows[0].vector, query_filter=moscow, limit=3)
        if not hits:
            raise RuntimeError("Поиск не вернул результатов")
        print("Оценка сходства", hits[0].score)
        print("Ссылка на акт", rows[0].payload["act_url"])


if __name__ == "__main__":
    main()
