# Copyright 2026 Scrivo
# License LGPL-3.0 or later (http://www.gnu.org/licenses/LGPL).
"""A route that asks for it has its answer sent piece by piece, and the worker does
not hold the answer whole; a route that does not ask is answered as it always was.

What a probe expects comes from what a person who downloads a file sees, and not from
the code under test: the bytes arrive, whole and in order, with the status and the type
the app gave, and the memory that the worker holds while it sends them is about a piece
and not about the file. The size of the file and the size of a piece are the input; the
measure is the peak of the memory that Python allocated while the client read the
answer (`tracemalloc`: the server of the test runs in the process of the test, and the
client keeps no piece it has read).
"""

import os
import tracemalloc
import unittest

from odoo.tests.common import HttpCase, tagged

from ..fastapi_dispatcher import STREAM_HEADER

#: The size of the answer; the answer held whole costs at least this much, and a copy
#: of it costs again as much.
SIZE = 64 * 1024 * 1024
#: The size of a piece the app sends.
PIECE = 64 * 1024
#: What the worker may hold while it sends: a small share of the file, far above a
#: piece and far below the file.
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

    def download(self, size, *, streamed, piece=PIECE, fail=False):
        """Read the answer piece by piece, keep nothing; give the answer, the number
        of bytes read and the peak of the memory Python allocated meanwhile."""
        read = 0
        tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            query = (
                f"size={size}&chunk={piece}"
                f"&streamed={str(streamed).lower()}&fail={str(fail).lower()}"
            )
            url = f"/fastapi_demo/demo/stream?{query}"
            response = self.opener.request(
                "GET", self.base_url() + url, timeout=120, stream=True
            )
            for part in response.iter_content(PIECE):
                read += len(part)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        return response, read, peak

    def test_a_large_answer_that_asks_for_it_is_not_held_whole(self):
        response, read, peak = self.download(SIZE, streamed=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(read, SIZE)
        self.assertLess(
            peak,
            BUDGET,
            f"the worker held {peak} bytes of an answer of {SIZE}: "
            "it gathers the answer before it sends it",
        )

    def test_the_header_that_asks_for_a_stream_is_not_sent_to_the_client(self):
        response, _read, _peak = self.download(3 * PIECE, streamed=True)
        self.assertNotIn(STREAM_HEADER, response.headers)

    def test_an_answer_that_does_not_ask_arrives_whole_with_its_status_and_type(self):
        for size in (0, 5, 3 * PIECE + 5):
            with self.subTest(size=size):
                response, read, _peak = self.download(size, streamed=False)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.headers["Content-Type"], "application/octet-stream"
                )
                self.assertEqual(read, size)

    def test_a_small_streamed_answer_arrives_whole_with_its_status_and_type(self):
        for size in (0, 5, 3 * PIECE + 5):
            with self.subTest(size=size):
                response, read, _peak = self.download(size, streamed=True)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.headers["Content-Type"], "application/octet-stream"
                )
                self.assertEqual(read, size)

    def test_a_size_above_the_ceiling_of_the_demo_is_refused_before_any_piece(self):
        for streamed in (False, True):
            with self.subTest(streamed=streamed):
                response, read, _peak = self.download(SIZE + 1, streamed=streamed)
                self.assertEqual(response.status_code, 422)
                self.assertLess(read, SIZE)

    def test_a_route_that_fails_before_its_first_piece_answers_with_its_error(self):
        for streamed in (False, True):
            with self.subTest(streamed=streamed):
                response, _read, _peak = self.download(
                    PIECE, streamed=streamed, fail=True
                )
                self.assertEqual(response.status_code, 500)
