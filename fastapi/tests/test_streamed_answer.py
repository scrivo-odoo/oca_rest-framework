# Copyright 2026 Scrivo
# License LGPL-3.0 or later (http://www.gnu.org/licenses/LGPL).
"""What the body of a streamed answer holds is let go once, whichever way the answer ends: the last piece was sent, the server closed it, the app failed in the middle."""

from contextlib import ExitStack

from odoo.tests.common import BaseCase

from ..fastapi_dispatcher import _StreamedAnswer


class Pieces:
    """An iterator over what the app made, that raises `error` after them, if it is given one, and tells when it was closed."""

    def __init__(self, pieces, error=None):
        self._pieces = iter(pieces)
        self._error = error
        self.closed = 0

    def __iter__(self):
        return self

    def __next__(self):
        try:
            return next(self._pieces)
        except StopIteration:
            if self._error:
                raise self._error from None
            raise

    def close(self):
        self.closed += 1


class Lease(ExitStack):
    """What the answer holds while it is sent: counts how many times it was let go."""

    def __init__(self):
        super().__init__()
        self.released = 0
        self.callback(self._count)

    def _count(self):
        self.released += 1


class Refusal(Exception):
    """What the app raises in the middle of an answer."""


class TestWhatAStreamedAnswerHolds(BaseCase):
    def test_the_pieces_come_in_order_and_what_was_held_is_let_go_after_the_last(self):
        lease, rest = Lease(), Pieces([b"two", b"three"])
        answer = _StreamedAnswer(b"one", rest, lease)
        self.assertEqual(list(answer), [b"one", b"two", b"three"])
        self.assertEqual((lease.released, rest.closed), (1, 1))

    def test_an_answer_with_no_piece_is_empty_and_lets_go(self):
        lease, rest = Lease(), Pieces([])
        self.assertEqual(list(_StreamedAnswer(None, rest, lease)), [])
        self.assertEqual((lease.released, rest.closed), (1, 1))

    def test_an_answer_that_the_server_closes_in_the_middle_lets_go_once_and_closes_what_the_app_made(self):
        lease, rest = Lease(), Pieces([b"two", b"three"])
        answer = _StreamedAnswer(b"one", rest, lease)
        self.assertEqual(next(answer), b"one")
        answer.close()
        answer.close()
        self.assertEqual((lease.released, rest.closed), (1, 1))

    def test_an_answer_that_is_closed_before_the_first_piece_was_taken_lets_go_too(self):
        lease, rest = Lease(), Pieces([b"two"])
        _StreamedAnswer(b"one", rest, lease).close()
        self.assertEqual((lease.released, rest.closed), (1, 1))

    def test_the_error_of_the_app_in_the_middle_reaches_the_server_and_what_was_held_is_let_go(self):
        lease, rest = Lease(), Pieces([b"two"], error=Refusal("the app refuses in the middle"))
        answer = _StreamedAnswer(b"one", rest, lease)
        self.assertEqual([next(answer), next(answer)], [b"one", b"two"])
        with self.assertRaises(Refusal):
            next(answer)
        self.assertEqual((lease.released, rest.closed), (1, 1))
