import io
import unittest

import docx
import fitz
from fastapi import HTTPException

from multimodal.media import decode
from rag.ingest import pages


class Documents(unittest.TestCase):
    def test_pdf(self):
        with fitz.open() as pdf:
            for label in ["A100", "A200"]:
                pdf.new_page().insert_text((80, 80), label)
            rows = list(pages("guide.pdf", pdf.tobytes()))
        self.assertEqual([(n, t.strip()) for n, t, im in rows], [(1, "A100"), (2, "A200")])

    def test_docx(self):
        doc = docx.Document()
        doc.add_paragraph("售后手册")
        doc.add_table(rows=1, cols=1).cell(0, 0).text = "七天"
        stream = io.BytesIO()
        doc.save(stream)
        self.assertIn("七天", list(pages("guide.docx", stream.getvalue()))[0][1])

    def test_invalid_image(self):
        with self.assertRaises(HTTPException):
            decode(b"not an image")
