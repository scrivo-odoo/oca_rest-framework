# Copyright 2022 ACSONE SA/NV
# License LGPL-3.0 or later (http://www.gnu.org/licenses/LGPL).

from contextlib import ExitStack, contextmanager
from io import BytesIO

from odoo.http import request
from odoo.http.dispatcher import Dispatcher

from .context import odoo_env_ctx
from .error_handlers import convert_exception_to_status_body
from .pools import fastapi_app_pool

#: A route whose answer is to be sent piece by piece, and not gathered first, puts this
#: header (any value) on its response. The dispatcher takes the header off before the
#: answer goes out.
STREAM_HEADER = "X-Fastapi-Stream"


def _close(iterator):
    """Close an iterator that has a `close` (a generator has)."""
    getattr(iterator, "close", lambda: None)()


class _StreamedAnswer:
    """The body of an answer that is sent piece by piece, after `dispatch` has returned.

    It holds what the pieces still need until the last one is sent or the server closes
    the answer (the client went away): the iterator of the app and the lease of the app
    from the pool.
    """

    def __init__(self, first, rest, lease):
        self._pieces = [first] if first is not None else []
        self._rest = rest
        self._lease = lease

    def __iter__(self):
        return self

    def __next__(self):
        if self._pieces:
            return self._pieces.pop()
        try:
            return next(self._rest)
        except BaseException:
            self.close()
            raise

    def close(self):
        rest, self._rest = self._rest, iter(())
        try:
            _close(rest)
        finally:
            self._lease.close()


class FastApiDispatcher(Dispatcher):
    routing_type = "fastapi"

    def __init__(self, request):
        super().__init__(request)
        # Store exception to later raise it in the dispatch method if needed
        self.inner_exception = None

    @classmethod
    def is_compatible_with(cls, request):
        return True

    def dispatch(self, endpoint, args):
        # don't parse the httprequest let starlette parse the stream
        self.request.params = {}  # dict(self.request.get_http_params(), **args)
        environ = self._get_environ()
        path = environ["PATH_INFO"]
        endpoint_model = request.env["fastapi.endpoint"].sudo()
        # Ensure that only one app exists by endpoint's root path
        root_path = endpoint_model._get_root_path(path) or path
        # TODO store the env into contextvar to be used by the odoo_env
        # depends method
        with ExitStack() as lease:
            app = lease.enter_context(
                fastapi_app_pool.get_app(env=request.env, root_path=root_path)
            )
            uid = endpoint_model.get_uid(root_path)
            with self._manage_odoo_env(uid):
                pieces = iter(app(environ, self._make_response))
                # what the iterator holds is let go before the app goes back to the
                # pool, on every way out of here that does not hand the answer to the
                # server
                lease.callback(_close, pieces)
                # the handler of the route has run once the first piece is here, and the
                # status and the headers are known
                first = next(pieces, None)
                if self.inner_exception is not None or not self._is_streamed():
                    data = BytesIO()
                    if first is not None:
                        data.write(first)
                    for r in pieces:
                        data.write(r)
                    if self.inner_exception:
                        raise self.inner_exception
                    return self.request.make_response(
                        data.getvalue(), headers=self.headers, status=self.status
                    )
            # the environment has flushed its writes: if that had failed, the lease
            # would have been let go with this block. Only now does the body take what
            # the lease holds.
            return self._stream_response(first, pieces, lease)

    def _is_streamed(self):
        return any(name.lower() == STREAM_HEADER.lower() for name, _ in self.headers)

    def _stream_response(self, first, pieces, lease):
        """Answer with the pieces as the app makes them. What the pieces need after
        this method has returned (the app of the pool, the iterator) goes with the
        body, and is let go when the last piece is sent or the server closes the
        answer. Odoo commits and closes the cursor of the request when `dispatch`
        returns: the pieces that are still to come cannot use the ORM.

        Until the server has the answer, the transaction of the request can still
        fail (the commit, a retry of the request): the rollback closes the answer
        then, because nobody else will. A commit that succeeds drops that hook."""
        headers = [
            (name, value)
            for name, value in self.headers
            if name.lower() != STREAM_HEADER.lower()
        ]
        held = ExitStack()
        answer = _StreamedAnswer(first, pieces, held)
        self.request.env.cr.postrollback.add(answer.close)
        response = self.request.make_response(
            answer, headers=headers, status=self.status
        )
        held.push(lease.pop_all())
        return response

    def handle_error(self, exc):
        headers = getattr(exc, "headers", None)
        status_code, body = convert_exception_to_status_body(exc)
        return self.request.make_json_response(
            body, status=status_code, headers=headers
        )

    def _make_response(self, status_mapping, headers_tuple, content):
        self.status = status_mapping[:3]
        self.headers = headers_tuple
        self.inner_exception = None
        # in case of exception, the method asgi_done_callback of the
        # ASGIResponder will trigger an "a2wsgi.error" event with the exception
        # instance stored in a tuple with the type of the exception and the traceback.
        # The event loop will then be notified and then call the `error_response`
        # method of the ASGIResponder. This method will then call the
        # `_make_response` method provided as callback to the app with the tuple
        # of the exception as content. In this case, we store the exception
        # instance in the `inner_exception` attribute to be able to raise it
        # in the `dispatch` method.
        if (
            isinstance(content, tuple)
            and len(content) == 3
            and isinstance(content[1], Exception)
        ):
            self.inner_exception = content[1]

    def _get_environ(self):
        try:
            # normal case after
            # https://github.com/odoo/odoo/commit/cb1d057dcab28cb0b0487244ba99231ee292502e
            httprequest = self.request.httprequest._HTTPRequest__wrapped
        except AttributeError:
            # fallback for older odoo versions
            # The try except is the most efficient way to handle this
            # as we expect that most of the time the attribute will be there
            # and this code will no more be executed if it runs on an up to
            # date odoo version. (EAFP: Easier to Ask for Forgiveness than Permission)
            httprequest = self.request.httprequest
        environ = httprequest.environ
        stream = httprequest._get_stream_for_parsing()
        # Check if the stream supports seeking
        if hasattr(stream, "seekable") and stream.seekable():
            # Reset the stream to the beginning to ensure it can be consumed
            # again by the application in case of a retry mechanism
            stream.seek(0)
        else:
            # If the stream does not support seeking, we need wrap it
            # in a BytesIO object. This way we can seek back to the beginning
            # of the stream to read the data again if needed.
            if not hasattr(httprequest, "_cached_stream"):
                httprequest._cached_stream = BytesIO(stream.read())
            stream = httprequest._cached_stream
            stream.seek(0)
        environ["wsgi.input"] = stream
        return environ

    @contextmanager
    def _manage_odoo_env(self, uid=None):
        env = request.env
        accept_language = request.httprequest.headers.get("Accept-language")
        context = env.context
        if accept_language:
            lang = (
                env["res.lang"].sudo()._get_lang_from_accept_language(accept_language)
            )
            if lang:
                env = env(context=dict(context, lang=lang))
        if uid:
            env = env(user=uid)
        token = odoo_env_ctx.set(env)
        try:
            yield
            # Flush here to ensure all pending computations are being executed with
            #  authenticated fastapi user before exiting this context manager, as it
            #  would otherwise be done using the public user on the commit of the DB
            #  cursor, what could potentially lead to inconsistencies or AccessError.
            env.flush_all()
        finally:
            odoo_env_ctx.reset(token)
