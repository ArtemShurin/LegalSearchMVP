import os
import unittest
from unittest.mock import patch

from ml import corpus


class CorpusClientTests(unittest.TestCase):
    @patch.dict(os.environ, {}, clear=True)
    @patch.object(corpus, "QdrantClient")
    def test_local(self, client):
        corpus.corpus_client("http://localhost:6333")
        self.assertIsNone(client.call_args.kwargs["api_key"])

    @patch.dict(os.environ, {"QDRANT_READ_API_KEY": "test", "QDRANT_URL": "https://example.org:443",
                             "QDRANT_CA_CERT": "server.crt"})
    @patch.object(corpus, "QDRANT_URL", "https://example.org:443")
    @patch.object(corpus, "QdrantClient")
    def test_read_key_bound_to_address(self, client):
        with self.assertRaises(ValueError):
            corpus.corpus_client("https://other.example.org")
        client.assert_not_called()
        corpus.corpus_client("https://example.org:443")
        self.assertEqual(client.call_args.kwargs["api_key"], "test")
        self.assertEqual(client.call_args.kwargs["verify"], "server.crt")

    @patch.dict(os.environ, {"QDRANT_READ_API_KEY": "test", "QDRANT_URL": "http://example.org"})
    @patch.object(corpus, "QDRANT_URL", "http://example.org")
    def test_no_cleartext_remote_key(self):
        with self.assertRaises(ValueError):
            corpus.corpus_client("http://example.org")
