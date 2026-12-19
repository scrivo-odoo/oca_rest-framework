# Copyright 2026 Scrivo
# License LGPL-3.0 or later (http://www.gnu.org/licenses/LGPL).
"""The error of an ASGI app reaches the caller of the WSGI call, whatever the order of the events between the thread of the event loop and the thread of the request.

What a probe expects comes from the contract of WSGI and not from the code under test: a call that ends with an error of the app either has called `start_response` with that
error (nothing of the answer was sent yet) or raises that error out of the iteration (a part of the answer was sent already). A call that ends with neither has lost the error:
the dispatcher then finds no status and no headers and answers a 500 that says nothing about what the app refused.

The two halves of the race are put in order by a pause, not by luck: the app fails while the thread of the request has not yet looked at the queue (the message of the error
comes late), or the app fails and its message is on the queue before the thread of the request looks at it (the thread of the request comes late).
"""

import asyncio
import io
import threading
import time
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

from a2wsgi.asgi import AsyncEvent, SyncEvent

from odoo.tests.common import BaseCase, tagged

from ..middleware import ASGIMiddleware

#: How long a pause puts one thread behind the other. Far above the time a switch of threads takes, far below the time box.
PAUSE = 0.05
#: A call that is not over after this long is a call that hangs.
TIME_BOX = 10.0


class Refusal(Exception):
    """What the app raises: a class of its own, so that nothing else can pass for it."""


def environ(body=b"{}"):
    return {
        "REQUEST_METHOD": "POST",
        "PATH_INFO": "/",
        "SERVER_NAME": "test",
        "SERVER_PORT": "80",
        "SERVER_PROTOCOL": "HTTP/1.1",
        "wsgi.input": io.BytesIO(body),
        "CONTENT_LENGTH": str(len(body)),
        "CONTENT_TYPE": "application/json",
        "wsgi.url_scheme": "http",
        "QUERY_STRING": "",
    }


class Outcome:
    """What one WSGI call did: the statuses it gave `start_response`, the errors that came with them, the chunks it yielded, the exception it raised, and whether it ended in time."""

    def __init__(self):
        self.statuses = []
        self.errors = []
        self.chunks = []
        self.raised = None
        self.finished = False


def run(app):
    """Call the real `ASGIMiddleware` of the module with `app` once, in a thread of its own so that a call that hangs fails the probe and does not stop the run."""
    outcome = Outcome()

    def start_response(status, headers, exc_info=None):
        outcome.statuses.append(status)
        if exc_info:
            outcome.errors.append(exc_info[1])

    def call():
        try:
            for chunk in ASGIMiddleware(app)(environ(), start_response):
                outcome.chunks.append(chunk)
        except Exception as error:  # noqa: BLE001 - the exception of the call is the thing measured
            outcome.raised = error
        outcome.finished = True

    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    thread.join(TIME_BOX)
    return outcome


@contextmanager
def message_of_the_error_comes_late(pause=2 * PAUSE):
    """The thread of the event loop puts the message of the error on the queue `pause` after the app failed. Alone it opens nothing: the thread of the request looks at the queue before the app has failed
    and then waits for the message. It is a half of the order in which the thread of the request looks in between: `thread_of_the_request_comes_late` is the other half, and the pause of the message is the longer one."""
    original = SyncEvent.set

    def late(self, message):
        if isinstance(message, dict) and message.get("type") == "a2wsgi.error":
            time.sleep(pause)
        return original(self, message)

    with patch.object(SyncEvent, "set", late):
        yield


@contextmanager
def thread_of_the_request_comes_late(*, after_the_body=False):
    """The thread of the request is `PAUSE` late to look at the queue after it gave the app what the app asked for: the body, or (`after_the_body`) the word that a part of the answer was taken."""
    original = AsyncEvent.set

    def late(self, message):
        original(self, message)
        is_body = isinstance(message, dict) and message.get("type") == "http.request"
        if (message is None) if after_the_body else is_body:
            time.sleep(PAUSE)

    with patch.object(AsyncEvent, "set", late):
        yield


async def reads_the_body_and_fails(scope, receive, send):
    await receive()
    raise Refusal("the app refuses after it read the body")


async def fails_before_the_body(scope, receive, send):
    raise Refusal("the app refuses before it reads the body")


async def sends_a_part_of_the_answer_and_fails(scope, receive, send):
    await receive()
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"part", "more_body": True})
    raise Refusal("the app refuses after a part of the answer")


async def answers(scope, receive, send):
    await receive()
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok", "more_body": False})


def says_without_end(stopped):
    """An app that has more to say whenever it is allowed to say it, and sets
    `stopped` when it is told to stop."""

    async def app(scope, receive, send):
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        try:
            while True:
                await send(
                    {"type": "http.response.body", "body": b"x", "more_body": True}
                )
        except asyncio.CancelledError:
            stopped.set()
            raise

    return app


@tagged("post_install", "-at_install")
class TestTheAppStopsWhenTheCallerStopsReading(BaseCase):
    def test_an_app_with_more_to_say_is_stopped_when_the_caller_closes_the_answer(self):
        stopped = threading.Event()
        app = says_without_end(stopped)
        answer = ASGIMiddleware(app)(environ(), lambda *args: None)
        self.assertEqual(next(answer), b"x")
        answer.close()
        self.assertTrue(
            stopped.wait(TIME_BOX), "the app was left waiting for a caller that is gone"
        )


@tagged("post_install", "-at_install")
class TestTheErrorOfTheAppIsNotLost(BaseCase):
    def assertAnsweredWithTheErrorOfTheApp(self, outcome):
        """`start_response` was given the 500 and the error of the app, and the call ended in time."""
        self.assertTrue(outcome.finished, "the call hangs")
        self.assertIsNone(outcome.raised, f"the call raised {outcome.raised!r} where the error of the app was due to `start_response`")
        self.assertEqual(len(outcome.statuses), 1, "start_response was not called once: the error of the app was lost")
        self.assertTrue(outcome.statuses[0].startswith("500"), outcome.statuses)
        self.assertEqual(len(outcome.errors), 1)
        self.assertIsInstance(outcome.errors[0], Refusal)

    # ---- a failure that was lost before: red without the fix

    def test_an_app_that_fails_after_the_body_is_answered_with_its_error_when_the_thread_of_the_request_looks_in_between_the_failure_and_the_message(self):
        with message_of_the_error_comes_late(), thread_of_the_request_comes_late():
            self.assertAnsweredWithTheErrorOfTheApp(run(reads_the_body_and_fails))

    def test_an_app_that_fails_after_the_body_is_answered_with_its_error_when_the_message_waits_on_the_queue_before_the_thread_of_the_request_looks(self):
        with thread_of_the_request_comes_late():
            self.assertAnsweredWithTheErrorOfTheApp(run(reads_the_body_and_fails))

    def test_an_app_that_fails_after_a_part_of_the_answer_raises_its_error_when_the_thread_of_the_request_comes_late(self):
        with thread_of_the_request_comes_late(after_the_body=True):
            outcome = run(sends_a_part_of_the_answer_and_fails)
        self.assertTrue(outcome.finished, "the call hangs")
        self.assertIsInstance(outcome.raised, Refusal, "a part of the answer was sent and the error of the app vanished: the answer is cut and nobody is told")

    # ---- what was right before and stays right: green before and after, with the pauses and without

    def test_an_app_that_fails_before_it_reads_the_body_is_answered_with_its_error(self):
        self.assertAnsweredWithTheErrorOfTheApp(run(fails_before_the_body))

    def test_an_app_that_fails_before_it_reads_the_body_is_answered_with_its_error_under_both_pauses(self):
        with message_of_the_error_comes_late(), thread_of_the_request_comes_late():
            self.assertAnsweredWithTheErrorOfTheApp(run(fails_before_the_body))

    def test_an_app_that_answers_is_answered_with_what_it_sent_whatever_the_pauses(self):
        for name, pauses in {
            "no pause": [],
            "message of the error late": [message_of_the_error_comes_late],
            "thread of the request late, after the body": [thread_of_the_request_comes_late],
            "thread of the request late, after a part of the answer": [lambda: thread_of_the_request_comes_late(after_the_body=True)],
        }.items():
            with self.subTest(name), ExitStack() as stack:
                for pause in pauses:
                    stack.enter_context(pause())
                outcome = run(answers)
            self.assertTrue(outcome.finished, "the call hangs")
            self.assertEqual((outcome.statuses, outcome.errors, outcome.raised), (["200 OK"], [], None))
            self.assertIn(b"ok", outcome.chunks)

    # ---- the race as it runs without a pause: many calls, none loses the error (a complement of the ordered probes, not their replacement)

    def test_no_call_of_many_loses_the_error_of_an_app_that_fails_after_the_body(self):
        lost = 0
        for _ in range(2000):
            outcome = run(reads_the_body_and_fails)
            if not (outcome.finished and len(outcome.statuses) == 1 and len(outcome.errors) == 1 and isinstance(outcome.errors[0], Refusal)):
                lost += 1
        self.assertEqual(lost, 0, f"{lost} of 2000 calls ended without the error of the app")
