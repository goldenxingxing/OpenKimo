import inspect
from collections.abc import Awaitable, Callable
from typing import cast

type Callback[**Params, Return] = Callable[Params, Awaitable[Return] | Return]


async def callback[**Params, Return](
    fn: Callback[Params, Return], *args: Params.args, **kwargs: Params.kwargs
) -> Return:
    """Invoke a callback.

    A synchronous ``fn`` runs directly in the calling context. This preserves
    context-local state (e.g. the current trace id) that ``asyncio.to_thread``
    would strand in a worker thread — the trace id callback is a plain
    ``ContextVar.set`` and must be visible to the caller immediately.
    Synchronous callbacks must therefore be non-blocking; blocking work here
    stalls the event loop.
    """
    if inspect.iscoroutinefunction(fn):
        return await cast(Awaitable[Return], fn(*args, **kwargs))
    ret = fn(*args, **kwargs)
    if inspect.isawaitable(ret):
        return await cast(Awaitable[Return], ret)
    return ret
