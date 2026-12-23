"""Подключение к локальному или общему поисковому индексу."""

import os
from urllib.parse import urlsplit

from qdrant_client import QdrantClient

QDRANT_URL = os.getenv("QDRANT_URL", "http://localhost:6333")


def corpus_client(url: str = QDRANT_URL, timeout: int = 30) -> QdrantClient:
    key = os.getenv("QDRANT_READ_API_KEY")
    if key:
        # Не отправляем ключ на другой сервер при переопределении --qdrant.
        if not os.getenv("QDRANT_URL") or url.rstrip("/") != QDRANT_URL.rstrip("/"):
            raise ValueError("Для ключа чтения укажите соответствующий QDRANT_URL")
        target = urlsplit(url)
        if target.scheme != "https" and not (
            target.scheme == "http" and target.hostname in {"127.0.0.1", "localhost"}
        ):
            raise ValueError("Используйте HTTPS или локальный SSH-туннель")
    options = {}
    if key and os.getenv("QDRANT_CA_CERT"):
        options["verify"] = os.environ["QDRANT_CA_CERT"]
    return QdrantClient(url=url, timeout=timeout, api_key=key, **options)
