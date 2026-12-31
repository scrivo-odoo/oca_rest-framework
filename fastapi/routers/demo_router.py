# Copyright 2023 ACSONE SA/NV
# License LGPL-3.0 or later (http://www.gnu.org/licenses/LGPL).
"""
The demo router is a router that demonstrates how to use the fastapi
integration with odoo.
"""

from typing import Annotated, Literal

from psycopg2 import errorcodes
from psycopg2.errors import SerializationFailure

from odoo.api import Environment
from odoo.exceptions import AccessError, MissingError, UserError, ValidationError
from odoo.http.retrying import MAX_TRIES_ON_CONCURRENCY_FAILURE

from odoo.addons.base.models.res_partner import ResPartner

from fastapi import APIRouter, Depends, File, HTTPException, Query, status
from fastapi.responses import JSONResponse, StreamingResponse

from ..dependencies import authenticated_partner, fastapi_endpoint, odoo_env
from ..fastapi_dispatcher import STREAM_HEADER
from ..models import FastapiEndpoint
from ..pools import fastapi_app_pool
from ..schemas import DemoEndpointAppInfo, DemoExceptionType, DemoUserInfo

router = APIRouter(tags=["demo"])


@router.get("/demo")
async def hello_word():
    """Hello World!"""
    return {"Hello": "World"}


@router.get("/demo/exception")
async def exception(exception_type: DemoExceptionType, error_message: str):
    """Raise an exception

    This method is used in the test suite to check that any exception
    is correctly handled by the fastapi endpoint and that the transaction
    is roll backed.
    """
    exception_classes = {
        DemoExceptionType.user_error: UserError,
        DemoExceptionType.validation_error: ValidationError,
        DemoExceptionType.access_error: AccessError,
        DemoExceptionType.missing_error: MissingError,
        DemoExceptionType.http_exception: HTTPException,
        DemoExceptionType.bare_exception: NotImplementedError,
    }
    exception_cls = exception_classes[exception_type]
    if exception_cls is HTTPException:
        raise exception_cls(status_code=status.HTTP_409_CONFLICT, detail=error_message)
    raise exception_classes[exception_type](error_message)


@router.get("/demo/lang")
async def get_lang(env: Annotated[Environment, Depends(odoo_env)]):
    """Returns the language according to the available languages in Odoo and the
    Accept-Language header.

    This method is used in the test suite to check that the language is correctly
    set in the Odoo environment according to the Accept-Language header
    """
    return env.context.get("lang")


@router.get("/demo/who_ami")
async def who_ami(
    partner: Annotated[ResPartner, Depends(authenticated_partner)],
) -> DemoUserInfo:
    """Who am I?

    Returns the authenticated partner
    """
    # This method show you how you can rget the authenticated partner without
    # depending on a specific implementation.
    return DemoUserInfo(name=partner.name, display_name=partner.display_name)


@router.get(
    "/demo/endpoint_app_info",
    dependencies=[Depends(authenticated_partner)],
)
async def endpoint_app_info(
    endpoint: Annotated[FastapiEndpoint, Depends(fastapi_endpoint)],
) -> DemoEndpointAppInfo:
    """Returns the current endpoint configuration"""
    # This method show you how to get access to current endpoint configuration
    # It also show you how you can specify a dependency to force the security
    # even if the method doesn't require the authenticated partner as parameter
    return DemoEndpointAppInfo.model_validate(endpoint)


_CPT = 0


@router.get("/demo/retrying")
async def retrying(
    nbr_retries: Annotated[int, Query(gt=1, lt=MAX_TRIES_ON_CONCURRENCY_FAILURE)],
) -> int:
    """This method is used in the test suite to check that the retrying
    functionality in case of concurrency error on the database is working
    correctly for retryable exceptions.

    The output will be the number of retries that have been done.

    This method is mainly used to test the retrying functionality
    """
    global _CPT
    if _CPT < nbr_retries:
        _CPT += 1
        raise FakeConcurrentUpdateError("fake error")
    tryno = _CPT
    _CPT = 0
    return tryno


@router.post("/demo/retrying")
async def retrying_post(
    nbr_retries: Annotated[int, Query(gt=1, lt=MAX_TRIES_ON_CONCURRENCY_FAILURE)],
    file: Annotated[bytes, File()],
) -> JSONResponse:
    """This method is used in the test suite to check that the retrying
    functionality in case of concurrency error on the database is working
    correctly for retryable exceptions.

    The output will be the number of retries that have been done.

    This method is mainly used to test the retrying functionality
    """
    global _CPT
    if _CPT < nbr_retries:
        _CPT += 1
        raise FakeConcurrentUpdateError("fake error")
    tryno = _CPT
    _CPT = 0
    return JSONResponse(content={"retries": tryno, "file": file.decode("utf-8")})


class FakeConcurrentUpdateError(SerializationFailure):
    @property
    def pgcode(self):
        return errorcodes.SERIALIZATION_FAILURE


#: What the stream demo tells about what its answer holds: how many iterators of
#: pieces were started and how many were closed, and how many apps stood in the pool,
#: by root path, at the moment the transaction of the last request that failed was
#: rolled back.
STREAM_STATE = {"opened": 0, "closed": 0, "pool_at_rollback": {}}
_STREAM_RETRY = {"failed": False}
#: The most bytes the stream demo answers with. Without the header the dispatcher
#: gathers the answer whole, so a route with no ceiling lets a caller choose how much
#: the worker allocates.
STREAM_DEMO_MAX_SIZE = 64 * 1024 * 1024


@router.get("/demo/stream")
async def stream(
    env: Annotated[Environment, Depends(odoo_env)],
    size: Annotated[int, Query(ge=0, le=STREAM_DEMO_MAX_SIZE)],
    chunk: Annotated[int, Query(gt=0)] = 65536,
    streamed: bool = False,
    fail: bool = False,
    fail_at: Literal["", "flush", "commit", "retry"] = "",
) -> StreamingResponse:
    """Answer with `size` bytes, a piece of `chunk` bytes at a time.

    With `streamed` the answer asks the dispatcher to send it piece by piece instead of
    gathering it first. With `fail` the route raises before it has sent a piece.
    With `fail_at` the transaction of the request fails after the route has made its
    answer: `flush` when the writes of the route are flushed (a unique code of a
    country taken twice), `commit` when the hooks before the commit run (the same, at
    the commit), `retry` when the hooks before the commit raise a failure of
    concurrency once, so that Odoo runs the request again.

    This method is used in the test suite to check that an answer made of many
    pieces reaches the client piece by piece and is not gathered first, and that what
    the answer holds is let go when the request fails before the server has the answer.
    """

    def watch_the_pool():
        """Note the apps that stand in the pool when the transaction is rolled back,
        after the hooks that were added before this one."""

        def note():
            queues = fastapi_app_pool._queue_by_db_by_root_path[env.cr.dbname]
            STREAM_STATE["pool_at_rollback"] = {
                root_path: pool.qsize() for root_path, pool in queues.items()
            }

        env.cr.postrollback.add(note)

    def two_countries():
        first, second = env["res.country"].sudo().search([], limit=2)
        return first, second

    if fail_at == "flush":
        first, second = two_countries()
        first.write({"code": second.code})
        watch_the_pool()
    elif fail_at in ("commit", "retry"):
        first, second = two_countries()
        first_id, second_id = first.id, second.id

        def break_the_commit():
            # added at the commit: it runs after the hooks that the dispatcher added
            # when it made the answer
            watch_the_pool()
            if fail_at == "retry":
                if _STREAM_RETRY["failed"]:
                    _STREAM_RETRY["failed"] = False
                    return
                _STREAM_RETRY["failed"] = True
                raise FakeConcurrentUpdateError("fake error")
            env.cr.execute(
                "UPDATE res_country SET code = "
                "(SELECT code FROM res_country WHERE id = %s) WHERE id = %s",
                [second_id, first_id],
            )

        env.cr.precommit.add(break_the_commit)

    async def pieces():
        STREAM_STATE["opened"] += 1
        try:
            if fail:
                raise NotImplementedError("the route fails before its first piece")
            left = size
            while left:
                piece = min(chunk, left)
                yield b"x" * piece
                left -= piece
        finally:
            STREAM_STATE["closed"] += 1

    return StreamingResponse(
        pieces(),
        media_type="application/octet-stream",
        headers={STREAM_HEADER: "1"} if streamed else None,
    )
