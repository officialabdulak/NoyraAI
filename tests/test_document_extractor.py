import io
import unittest

from app.document_extractor import DocumentExtractionError, extract_document_text


class DocumentExtractionTests(unittest.TestCase):
    def test_txt_extracts_plain_text(self):
        result = extract_document_text("links.txt", b"https://x.com/example/status/123\n")
        self.assertIn("https://x.com/example/status/123", result)

    def test_csv_extracts_cells(self):
        result = extract_document_text("links.csv", b"url,notes\nhttps://x.com/a/status/1,post one\n")
        self.assertIn("https://x.com/a/status/1", result)
        self.assertIn("post one", result)

    def test_json_extracts_string_values(self):
        result = extract_document_text("links.json", b'{"url":"https://x.com/a/status/1"}')
        self.assertIn("https://x.com/a/status/1", result)

    def test_rejects_unsupported_extension(self):
        with self.assertRaises(DocumentExtractionError):
            extract_document_text("archive.zip", b"not a zip")

    def test_rejects_empty_document(self):
        with self.assertRaises(DocumentExtractionError):
            extract_document_text("empty.txt", b"")


if __name__ == "__main__":
    unittest.main()
