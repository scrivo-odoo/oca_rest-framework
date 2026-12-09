# Copyright 2025 ACSONE SA/NV
# License LGPL-3.0 or later (http://www.gnu.org/licenses/LGPL).
"""
ASGI middleware for FastAPI.

This module provides an ASGI middleware for FastAPI applications. The middleware
is designed to ensure managed the lifecycle of the threads used to as event loop
for the ASGI application.

It also keeps the error of an application from being lost between the thread of
the event loop and the thread of the request (see `ASGIResponder`).

"""

import asyncio
import threading
from collections.abc import Iterable

import a2wsgi
import a2wsgi.asgi
from a2wsgi.asgi_typing import ASGIApp
from a2wsgi.wsgi_typing import Environ, StartResponse

from .pools import event_loop_pool


class _MessageQueue(a2wsgi.asgi.SyncEvent):
    """The place where the thread of the event loop leaves a message for the thread
    of the request, as `a2wsgi` has it, and that tells whether a message waits in it."""

    def __init__(self):
        super().__init__()
        self._waiting = False

    @property
    def waiting(self) -> bool:
        return self._waiting

    def set(self, message):
        self._waiting = True
        super().set(message)

    def wait(self):
        message = super().wait()
        self._waiting = False
        return message


class _AppDone(threading.Event):
    """The application is done and no message that it left is still waiting to be taken."""

    def __init__(self, queue: _MessageQueue):
        super().__init__()
        self._queue = queue

    def is_set(self) -> bool:
        return super().is_set() and not self._queue.waiting


class ASGIResponder(a2wsgi.asgi.ASGIResponder):
    """`a2wsgi`'s responder, with the error of the application kept from being lost.

    When the application fails, `a2wsgi` marks the application as done at once, while
    the message that carries the error reaches the queue a moment later, through a
    task that still waits for the lock of the loop. The thread of the request leaves
    its loop as soon as it sees the application done, and so it leaves without the
    message: `start_response` is never called, nothing is raised, and the dispatcher
    finds no status and no headers. The two halves of the fix:

    * the application is marked as done only after the message of its error is on the
      queue;
    * the thread of the request does not leave while a message waits on the queue.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.sync_event = _MessageQueue()
        self.asgi_done = _AppDone(self.sync_event)

    async def start_asgi_app(self, environ: Environ) -> asyncio.Task:
        self.asgi_task = await super().start_asgi_app(environ)
        return self.asgi_task

    def __call__(
        self, environ: Environ, start_response: StartResponse
    ) -> Iterable[bytes]:
        """`a2wsgi`'s call, with the app told to stop when the caller stops reading: a
        caller that closes the iterator before the app is done (the client went away in the
        middle of an answer) would leave the app waiting for the next turn of a loop that
        never comes."""
        self.asgi_task = None
        try:
            yield from super().__call__(environ, start_response)
        finally:
            if self.asgi_task is not None:
                self.loop.call_soon_threadsafe(self.asgi_task.cancel)

    def asgi_done_callback(self, future: asyncio.Future) -> None:
        try:
            exception = future.exception()
        except asyncio.CancelledError:
            exception = None
        if exception is None:
            self.asgi_done.set()
            return
        task = asyncio.create_task(self.sync_event_set_lock.acquire())

        def deliver(_):
            try:
                self.sync_event.set(
                    {
                        "type": "a2wsgi.error",
                        "exception": (
                            type(exception),
                            exception,
                            exception.__traceback__,
                        ),
                    }
                )
            finally:
                self.asgi_done.set()

        task.add_done_callback(deliver)


class ASGIMiddleware(a2wsgi.ASGIMiddleware):
    def __init__(
        self,
        app: ASGIApp,
        wait_time: float | None = None,
    ) -> None:
        # We don't want to use the default event loop policy
        # because we want to manage the event loop ourselves
        # using the event loop pool.
        # Since the the base class check if the given loop is
        # None, we can pass False to avoid the initialization
        # of the default event loop
        super().__init__(app, wait_time, False)

    def __call__(
        self, environ: Environ, start_response: StartResponse
    ) -> Iterable[bytes]:
        with event_loop_pool.get_event_loop() as loop:
            return ASGIResponder(self.app, loop)(environ, start_response)
