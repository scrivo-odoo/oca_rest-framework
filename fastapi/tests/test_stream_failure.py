# Copyright 2026 Scrivo
# License LGPL-3.0 or later (http://www.gnu.org/licenses/LGPL).
"""What an answer that is sent piece by piece holds is let go when the transaction of
the request fails before the server has the answer.

The route has made its answer when the transaction fails: the writes of the route are
flushed when the dispatcher leaves the environment of the request, and the hooks
before the commit run after `dispatch` has returned, when Odoo commits (`retrying`).
Whichever of them fails, the answer is never handed to the server, so nobody will close
it: the app of the pool that it holds must be back in the pool for the next request,
and the iterator of the pieces must be closed. A request that Odoo runs again after a
failure of concurrency leaves the answer of its first run behind in the same way.

The input is the route and the way it makes the transaction fail; what is read is the
answer the client gets, the apps that stand in the pool when the transaction is rolled
back and after the request (the demo route notes them), and the iterator of the pieces
of the route (the demo route counts the ones it started and the ones that were closed).
The app is let go at the rollback, and not when the answer is freed some time later:
the apps in the pool at that moment are what tells the two apart.
"""

import os
import time
import unittest

from odoo.tests.common import HttpCase, tagged

from ..pools import fastapi_app_pool
from ..routers.demo_router import STREAM_STATE

PATH = "/fastapi_demo/demo/stream"
SIZE = 3 * 64 * 1024 + 5
#: An iterator that was not closed after this long was not closed by the request.
WAIT = 5.0


@tagged("post_install", "-at_install")
@unittest.skipIf(os.getenv("SKIP_HTTP_CASE"), "EndpointHttpCase skipped")
class TestWhatAStreamedAnswerHoldsWhenTheRequestFails(HttpCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env["fastapi.endpoint"]._load_demo_data()
        cls.demo = cls.env.ref("fastapi.fastapi_endpoint_demo")
        cls.demo._handle_registry_sync()

    def get(self, **query):
        query = {"size": SIZE, "streamed": "true", **query}
        url = (
            self.base_url()
            + PATH
            + "?"
            + "&".join(f"{name}={value}" for name, value in query.items())
        )
        response = self.opener.request("GET", url, timeout=60, stream=True)
        read = sum(len(part) for part in response.iter_content(64 * 1024))
        return response, read

    def apps(self):
        """The apps that stand in the pool for the endpoint of the route, as the
        objects they are."""
        pools = fastapi_app_pool._queue_by_db_by_root_path[self.env.cr.dbname]
        return list(pools[self.demo.root_path].queue)

    def warm_up(self):
        """From an empty pool, one request that ends well: the pool holds the one app
        that was made for the endpoint, and a later request is compared with it."""
        fastapi_app_pool.invalidate(self.env)
        response, read = self.get()
        self.assertEqual((response.status_code, read), (200, SIZE))
        apps = self.apps()
        self.assertEqual(
            len(apps), 1, "an app that was made, used and let go stands in the pool"
        )
        return apps

    def assertIteratorsClosed(self, opened_before, closed_before):
        deadline = time.monotonic() + WAIT
        while time.monotonic() < deadline:
            if (
                STREAM_STATE["closed"] - closed_before
                == STREAM_STATE["opened"] - opened_before
            ):
                return
            time.sleep(0.05)
        started = STREAM_STATE["opened"] - opened_before
        closed = STREAM_STATE["closed"] - closed_before
        self.fail(
            f"{started} iterators of pieces were started, "
            f"{closed} were closed after {WAIT} s"
        )

    def test_a_failed_flush_gives_the_app_back_and_closes_the_pieces(self):
        apps = self.warm_up()
        STREAM_STATE["pool_at_rollback"] = {}
        opened, closed = STREAM_STATE["opened"], STREAM_STATE["closed"]
        response, _read = self.get(fail_at="flush")
        self.assertGreaterEqual(
            response.status_code, 400, "the request fails: the client is told so"
        )
        self.assertEqual(
            STREAM_STATE["pool_at_rollback"].get(self.demo.root_path),
            1,
            "the app is in the pool when the transaction is rolled back",
        )
        self.assertEqual(self.apps(), apps, "and it is the app that the request took")
        self.assertIteratorsClosed(opened, closed)

    def test_a_failed_commit_gives_the_app_back_and_closes_the_pieces(self):
        apps = self.warm_up()
        STREAM_STATE["pool_at_rollback"] = {}
        opened, closed = STREAM_STATE["opened"], STREAM_STATE["closed"]
        response, _read = self.get(fail_at="commit")
        self.assertGreaterEqual(
            response.status_code, 400, "the request fails: the client is told so"
        )
        self.assertEqual(
            STREAM_STATE["pool_at_rollback"].get(self.demo.root_path),
            1,
            "the app is in the pool when the transaction is rolled back",
        )
        self.assertEqual(self.apps(), apps, "and it is the app that the request took")
        self.assertIteratorsClosed(opened, closed)

    def test_a_request_that_odoo_runs_again_leaves_nothing_of_its_first_run(self):
        apps = self.warm_up()
        STREAM_STATE["pool_at_rollback"] = {}
        opened, closed = STREAM_STATE["opened"], STREAM_STATE["closed"]
        response, read = self.get(fail_at="retry")
        self.assertEqual(
            (response.status_code, read), (200, SIZE), "the second run answers whole"
        )
        self.assertEqual(
            STREAM_STATE["pool_at_rollback"].get(self.demo.root_path),
            1,
            "the app of the first run is in the pool when its transaction is "
            "rolled back",
        )
        self.assertEqual(
            self.apps(), apps, "the second run took it: no other app was made"
        )
        self.assertIteratorsClosed(opened, closed)

    def test_an_answer_of_a_request_that_does_not_fail_is_not_closed_early(self):
        apps = self.warm_up()
        STREAM_STATE["pool_at_rollback"] = {}
        opened, closed = STREAM_STATE["opened"], STREAM_STATE["closed"]
        response, read = self.get()
        self.assertEqual(
            (response.status_code, read),
            (200, SIZE),
            "every piece arrives, after the transaction has been committed",
        )
        self.assertEqual(self.apps(), apps)
        self.assertIteratorsClosed(opened, closed)
