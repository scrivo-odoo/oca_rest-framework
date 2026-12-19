Send a large answer piece by piece when the route asks for it.

A route that puts the header `X-Fastapi-Stream` on its response has its answer sent as the app makes it, instead of gathered in memory first (a file of 25 MB cost the worker 30 MB). A route that does not ask is answered as before. The responder of the `ASGIMiddleware` also stops the app when the caller closes the answer before it is done, which left the app waiting for ever when a client went away in the middle of an answer.
