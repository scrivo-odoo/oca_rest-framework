# Copyright 2026 Scrivo
# License LGPL-3.0 or later (http://www.gnu.org/licenses/LGPL).
"""An answer made of many pieces reaches the client piece by piece, and the worker does not hold it whole.

What a probe expects comes from what a person who downloads a file sees, and not from the code under test: the bytes arrive, whole and in order, with the status and the type the app gave,
and the memory that the worker holds while it sends them is about a piece and not about the file. The size of the file and the size of a piece are the input; the measure is the peak of
the memory that Python allocated while the client read the answer (`tracemalloc`: the server of the test runs in the process of the test, and the client keeps no piece it has read).
"""

import os
import tracemalloc
import unittest

from odoo.tests.common import HttpCase, tagged

#: The size of the answer; the answer held whole costs at least this much, and a copy of it costs again as much.
SIZE = 64 * 1024 * 1024
#: The size of a piece the app sends.
PIECE = 64 * 1024
#: What the worker may hold while it sends: a small share of the file, far above a piece and far below the file.
BUDGET = SIZE // 8


@tagged("post_install", "-at_install")
@unittest.skipIf(os.getenv("SKIP_HTTP_CASE"), "EndpointHttpCase skipped")
class TestTheAnswerIsStreamed(HttpCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env["fastapi.endpoint"]._load_demo_data()
        cls.demo = cls.env.ref("fastapi.fastapi_endpoint_demo")
        cls.demo._handle_registry_sync()

    def download(self, size, piece=PIECE):
        """Read the answer piece by piece, keep nothing; give the answer, the number of bytes read and the peak of the memory Python allocated meanwhile."""
        read = 0
        tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            response = self.url_open(f"/fastapi_demo/demo/stream?size={size}&chunk={piece}", timeout=120, stream=True)
            for part in response.iter_content(PIECE):
                read += len(part)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        return response, read, peak

    def test_a_large_answer_does_not_sit_whole_in_the_memory_of_the_worker(self):
        response, read, peak = self.download(SIZE)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(read, SIZE)
        self.assertLess(peak, BUDGET, f"the worker held {peak} bytes of an answer of {SIZE}: it gathers the answer before it sends it")

    def test_a_small_answer_arrives_whole_with_the_status_and_the_type_the_app_gave(self):
        response, read, _peak = self.download(3 * PIECE + 5)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Content-Type"], "application/octet-stream")
        self.assertEqual(read, 3 * PIECE + 5)

    def test_an_empty_answer_arrives_empty(self):
        response, read, _peak = self.download(0)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(read, 0)
