"""Async wrappers for MSAL token acquisition, for asyncio and trio.

The synchronous MSAL clients remain the single implementation of the protocol,
token cache, refresh and mTLS logic. These wrappers run each blocking operation
on a worker thread, so the synchronous code keeps its existing thread-safety
guarantees (token-cache locks, managed identity binding locks, blocking native
transports) and never blocks the event loop.

The wrappers can be awaited from asyncio or trio. The running library is
detected with ``sniffio`` when it is installed, and otherwise by looking for a
running asyncio loop and then a running trio run. Neither trio nor sniffio is
a dependency of MSAL.

On top of that, these wrappers add:

* Single-flight acquisition. Concurrent identical ``acquire_token_for_client``,
  ``acquire_token_silent``, ``acquire_token_silent_with_error`` and
  ``acquire_token_on_behalf_of`` calls share one worker, so a cold cache or an
  expiring token causes one network acquisition (or one refresh-token
  redemption) rather than a burst. Calls are identical when every argument,
  including the whole ``account`` dict or ``user_assertion``, is equal. Calls
  that request a fresh token (``force_refresh`` or ``claims_challenge``), or
  have unhashable arguments, are never coalesced. Each caller receives its own
  copy of the result dict.
* Cancellation isolation. Cancelling or timing out one awaiting caller does not
  cancel the shared acquisition or affect other callers. Cancellation only
  abandons the caller's wait: a network call already running on a worker
  thread cannot be interrupted, so it runs to completion (bounded by the
  synchronous client's own timeouts) and still updates the token cache.
* Native async primitives. Coalescing and back-pressure use the running
  library's own tasks and semaphores (asyncio or trio), and blocking work is
  offloaded with ``loop.run_in_executor``. This state belongs to one event loop
  (or trio run). A client can still be used from another loop, for example by
  successive ``asyncio.run`` calls, but calls are only coalesced with other
  calls on the same loop. Token-cache consistency does not depend on this: it
  is provided by the synchronous clients' own locks.
* Context propagation. ``contextvars`` (for example, tracing context) are
  copied from the caller that starts an acquisition into its worker.
* Optional back-pressure. ``max_concurrency`` bounds how many calls occupy
  worker threads at once; further calls wait their turn on a semaphore.

Proactive refresh is owned by MSAL. When a cached token's ``refresh_on`` has
passed, the next acquisition refreshes it; concurrent identical callers share
that one refresh. If the refresh fails while the cached token is still valid,
callers receive the cached token instead of an error, and MSAL throttles
further refresh attempts. Callers therefore do not need their own refresh
timer: they can call ``acquire_token_for_client`` before each use, and use the
returned ``refresh_on`` only for diagnostics. The refresh runs in the
triggering call, not in the background, so that call pays its latency.

Usage::

    import msal.aio, requests
    async with msal.aio.ManagedIdentityClient(
            msal.SystemAssignedManagedIdentity(), http_client=requests.Session(),
            ) as client:
        result = await client.acquire_token_for_client(resource="https://vault.azure.net")
"""
import asyncio
import concurrent.futures
import contextvars
import functools
import inspect
import sys
import threading

from .application import ConfidentialClientApplication as _SyncConfidentialClient
from .managed_identity import ManagedIdentityClient as _SyncManagedIdentityClient


_NOT_HASHABLE = object()


def _freeze(value):
    """Return a hashable representation, or _NOT_HASHABLE to disable coalescing."""
    if isinstance(value, dict):
        items = []
        for key, item in value.items():
            frozen = _freeze(item)
            if frozen is _NOT_HASHABLE:
                return _NOT_HASHABLE
            items.append((key, frozen))
        try:
            return ("dict", tuple(sorted(items, key=repr)))
        except TypeError:
            return _NOT_HASHABLE
    if isinstance(value, (list, tuple)):
        items = tuple(_freeze(item) for item in value)
        return _NOT_HASHABLE if _NOT_HASHABLE in items else (type(value).__name__, items)
    if isinstance(value, (set, frozenset)):
        items = [_freeze(item) for item in value]
        if _NOT_HASHABLE in items:
            return _NOT_HASHABLE
        return ("set", frozenset(items))
    try:
        hash(value)
    except TypeError:
        return _NOT_HASHABLE
    return (type(value), value)


def _closed_error():
    return RuntimeError("This MSAL async client has been closed.")


def _call_key(name, func, args, kwargs):
    """Return a canonical coalescing key for a call, or None to disable coalescing.

    Arguments are bound to the synchronous signature with defaults applied, so
    an omitted flag and the same flag passed with its default share one key.
    Calls that do not bind are not coalesced; the synchronous method reports
    their error.
    """
    try:
        bound = inspect.signature(func).bind(*args, **kwargs)
    except (TypeError, ValueError):
        return None
    bound.apply_defaults()
    frozen = _freeze(bound.arguments)
    return None if frozen is _NOT_HASHABLE else (name, frozen)


def _current_async_library():
    """Return "asyncio" or "trio", without requiring either sniffio or trio."""
    try:
        import sniffio
    except ImportError:
        pass
    else:
        try:
            return sniffio.current_async_library()
        except sniffio.AsyncLibraryNotFoundError:
            pass
    try:
        asyncio.get_running_loop()
        return "asyncio"
    except RuntimeError:
        pass
    trio = sys.modules.get("trio")  # Only consulted if the caller already uses trio
    if trio is not None:
        try:
            trio.lowlevel.current_trio_token()
            return "trio"
        except RuntimeError:
            pass
    raise RuntimeError("msal.aio must be awaited from an asyncio or trio event loop.")


async def _await_in_trio(future):
    """Wait in trio for a concurrent future completed by a worker thread."""
    import trio
    token = trio.lowlevel.current_trio_token()
    done = trio.Event()

    def wake(_):
        try:
            token.run_sync_soon(done.set)
        except trio.RunFinishedError:  # The trio run already ended
            pass

    future.add_done_callback(wake)
    await done.wait()
    return future.result()


def _requests_fresh_token(kwargs):
    # Fresh-token requests must not join an acquisition that started earlier
    return bool(kwargs.get("claims_challenge") or kwargs.get("force_refresh"))


def _retrieve_outcome(task):
    # Avoids "exception was never retrieved" when every awaiting caller is cancelled
    if not task.cancelled():
        task.exception()


class _AsyncioScope(object):
    """In-flight calls and the concurrency limit of one asyncio event loop.

    It is only used from its own loop, so it needs no thread locks.
    """

    def __init__(self, runner):
        self.loop = asyncio.get_running_loop()
        self._runner = runner
        self._limiter = asyncio.Semaphore(runner.limit) if runner.limit else None
        self.inflight = {}
        self.waiting = set()

    def start(self, key, call):
        task = self.loop.create_task(self._run(call))
        task.add_done_callback(_retrieve_outcome)
        if key is not None:
            self.inflight[key] = task
            task.add_done_callback(functools.partial(self._forget, key))
        return task

    def _forget(self, key, task):
        if self.inflight.get(key) is task:
            del self.inflight[key]

    async def _run(self, call):
        try:
            if self._limiter is None:
                return await self._execute(call)
            task = asyncio.current_task()
            self.waiting.add(task)
            try:
                await self._limiter.acquire()
            finally:
                self.waiting.discard(task)
            try:
                return await self._execute(call)
            finally:
                self._limiter.release()
        except asyncio.CancelledError:
            if self._runner.closed:  # Cancelled by close() before it started
                raise _closed_error() from None
            raise

    async def _execute(self, call):
        self._runner.check_open()
        try:
            future = self.loop.run_in_executor(self._runner.executor, call)
        except RuntimeError:
            self._runner.check_open()  # The owned executor was shut down by close()
            raise
        return await future

    @staticmethod
    async def wait(task):
        # shield() keeps one caller's cancellation or timeout from cancelling
        # the shared task that other callers await
        return await asyncio.shield(task)

    def fail_waiting(self):
        def cancel():
            for task in list(self.waiting):
                task.cancel()
        try:
            self.loop.call_soon_threadsafe(cancel)
        except RuntimeError:  # The loop is closed
            pass


class _TrioFlight(object):
    def __init__(self, event):
        self.done = event
        self.result = None
        self.error = None


class _TrioScope(object):
    """In-flight calls and the concurrency limit of one trio run.

    Shared work runs in a trio system task, so cancelling the caller that
    started it does not cancel it for the other callers.
    """

    def __init__(self, runner):
        import trio
        self._trio = trio
        self.token = trio.lowlevel.current_trio_token()
        self._runner = runner
        self._limiter = trio.Semaphore(runner.limit) if runner.limit else None
        self.inflight = {}
        self.waiting = set()

    def start(self, key, call):
        flight = _TrioFlight(self._trio.Event())
        if key is not None:
            self.inflight[key] = flight
        self._trio.lowlevel.spawn_system_task(self._run, key, call, flight)
        return flight

    async def _run(self, key, call, flight):
        try:
            flight.result = await self._invoke(call)
        except Exception as error:
            flight.error = error
        except BaseException:  # The trio run is ending
            flight.error = RuntimeError("The trio run ended before the call finished.")
            raise
        finally:
            if key is not None and self.inflight.get(key) is flight:
                del self.inflight[key]
            flight.done.set()

    async def _invoke(self, call):
        if self._limiter is None:
            return await self._execute(call)
        with self._trio.CancelScope() as scope:
            self.waiting.add(scope)
            try:
                await self._limiter.acquire()
            finally:
                self.waiting.discard(scope)
        if scope.cancelled_caught:  # Cancelled by close() before it started
            raise _closed_error()
        try:
            return await self._execute(call)
        finally:
            self._limiter.release()

    async def _execute(self, call):
        self._runner.check_open()
        try:
            future = self._runner.executor.submit(call)
        except RuntimeError:
            self._runner.check_open()
            raise
        try:
            return await _await_in_trio(future)
        except concurrent.futures.CancelledError:
            raise _closed_error() from None  # Cancelled by close() before it started

    @staticmethod
    async def wait(flight):
        # Cancellation abandons only this wait, not the shared system task
        await flight.done.wait()
        if flight.error is not None:
            raise flight.error
        return flight.result

    def fail_waiting(self):
        def cancel():
            for scope in list(self.waiting):
                scope.cancel()
        try:
            self.token.run_sync_soon(cancel)
        except self._trio.RunFinishedError:
            pass


class _AsyncRunner(object):
    """Runs blocking callables on an executor and coalesces identical calls.

    In-flight calls and the ``max_concurrency`` semaphore belong to the event
    loop (or trio run) that uses them. When the client is used from another
    loop, it starts a new scope for that loop.
    """

    def __init__(self, executor=None, max_concurrency=None):
        if max_concurrency is not None and (
                isinstance(max_concurrency, bool) or not isinstance(max_concurrency, int)
                or max_concurrency < 1):
            raise ValueError("max_concurrency must be None or a positive integer.")
        self._owns_executor = executor is None
        self.executor = executor or concurrent.futures.ThreadPoolExecutor(
            max_workers=max_concurrency, thread_name_prefix="msal-aio")
        self.limit = max_concurrency
        self.closed = False
        self._scope = None

    def check_open(self):
        if self.closed:
            raise _closed_error()

    def _current_scope(self):
        scope = self._scope
        if _current_async_library() == "trio":
            import trio
            if not (isinstance(scope, _TrioScope)
                    and scope.token is trio.lowlevel.current_trio_token()):
                scope = self._scope = _TrioScope(self)
        elif not (isinstance(scope, _AsyncioScope)
                  and scope.loop is asyncio.get_running_loop()):
            scope = self._scope = _AsyncioScope(self)
        return scope

    async def run(self, func, *args, **kwargs):
        return await self.run_once(None, func, *args, **kwargs)

    async def run_once(self, key, func, *args, **kwargs):
        """Join an identical in-flight call on this event loop, or start one.

        ``key`` must be hashable; pass None to disable coalescing.
        """
        self.check_open()
        scope = self._current_scope()
        flight = scope.inflight.get(key) if key is not None else None
        if flight is None:
            flight = scope.start(key, functools.partial(
                contextvars.copy_context().run, functools.partial(func, *args, **kwargs)))
        result = await scope.wait(flight)
        # Each caller gets its own top-level dict, so one consumer mutating its
        # result cannot affect another caller sharing the same acquisition.
        # Nested objects, such as a binding_certificate, are shared.
        return dict(result) if isinstance(result, dict) else result

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self._scope is not None:
            self._scope.fail_waiting()
        if self._owns_executor:
            # Work queued in the executor is cancelled; running workers finish
            self.executor.shutdown(wait=False, cancel_futures=True)


class _AsyncClientBase(object):
    def __init__(self, executor, max_concurrency):
        self._runner = _AsyncRunner(executor, max_concurrency)

    async def close(self):
        """Stop accepting work and release the worker threads this client owns.

        Pending calls fail with :class:`RuntimeError`. Acquisitions that have
        already started cannot be interrupted, and they finish in the background.
        An ``executor`` supplied by the caller is not shut down.
        """
        self._runner.close()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        await self.close()


class ManagedIdentityClient(_AsyncClientBase):
    """Async counterpart of :class:`msal.ManagedIdentityClient`.

    It accepts the same arguments as :class:`msal.ManagedIdentityClient`, plus
    two optional keyword-only arguments:

    * ``executor``: a :class:`concurrent.futures.Executor` that runs blocking
      work. By default, the client owns a thread pool, which :meth:`close`
      shuts down. A caller-supplied executor is never shut down.
    * ``max_concurrency``: the maximum number of calls this client runs on
      executor threads at once. Further calls wait on an asyncio or trio
      semaphore without holding a thread. An owned pool is also sized to this
      limit. By default, there is no client-side limit, so an owned pool uses
      the :class:`concurrent.futures.ThreadPoolExecutor` default size and a
      caller-supplied executor applies its own limit.

    ``http_client`` and ``token_cache`` are synchronous objects shared with the
    worker threads, and they must be thread-safe. :class:`msal.TokenCache` is
    thread-safe. Pass the same ``token_cache`` to a synchronous client to share
    tokens between synchronous and asynchronous code.

    Explicit mTLS acquisitions (``mtls_proof_of_possession`` or
    ``request_over_mtls``) serialize per binding policy across every client
    in the process, synchronous or asynchronous, and hold that policy lock for
    the whole certificate and token exchange, which can take minutes when the
    host is slow. A waiting call occupies a worker thread. Identical concurrent
    calls share one worker, but distinct calls do not, so callers that issue
    many distinct or ``force_refresh`` calls should set ``max_concurrency`` or
    supply a dedicated ``executor`` to keep these waits from exhausting a pool
    that other work needs.
    """

    def __init__(self, *args, executor=None, max_concurrency=None, **kwargs):
        # The synchronous constructor performs no I/O.
        self._client = _SyncManagedIdentityClient(*args, **kwargs)
        super(ManagedIdentityClient, self).__init__(executor, max_concurrency)

    async def acquire_token_for_client(self, *, resource, **kwargs):
        """Async counterpart of :meth:`msal.ManagedIdentityClient.acquire_token_for_client`.

        It accepts the same parameters and returns the same result, including
        ``binding_certificate`` for mTLS proof-of-possession tokens.

        Concurrent calls with the same arguments share one acquisition, except
        calls with ``claims_challenge`` or ``force_refresh``, which always run
        their own acquisition.
        """
        func = self._client.acquire_token_for_client
        key = None if _requests_fresh_token(kwargs) else _call_key(
            "acquire_token_for_client", func, (), dict(kwargs, resource=resource))
        return await self._runner.run_once(key, func, resource=resource, **kwargs)

    async def get_managed_identity_capabilities(self, *, timeout=None):
        """Async counterpart of
        :meth:`msal.ManagedIdentityClient.get_managed_identity_capabilities`.

        Concurrent calls with the same ``timeout`` share one worker.
        Cancelling the awaiting caller does not cancel discovery.
        """
        func = self._client.get_managed_identity_capabilities
        return await self._runner.run_once(
            _call_key("get_managed_identity_capabilities", func, (), dict(timeout=timeout)),
            func, timeout=timeout)


class ConfidentialClientApplication(_AsyncClientBase):
    """Async counterpart of :class:`msal.ConfidentialClientApplication`.

    It accepts the same arguments as :class:`msal.ConfidentialClientApplication`,
    plus the optional keyword-only ``executor`` and ``max_concurrency``
    described in :class:`msal.aio.ManagedIdentityClient`.

    The synchronous constructor may perform authority discovery over the
    network, so this wrapper builds it on a worker thread at the first awaited
    call. Configuration errors that the synchronous constructor would raise
    are therefore raised by the first awaited method.
    """

    def __init__(self, *args, executor=None, max_concurrency=None, **kwargs):
        super(ConfidentialClientApplication, self).__init__(executor, max_concurrency)
        self._app_args, self._app_kwargs = args, kwargs
        self._app = None
        self._app_lock = threading.Lock()

    async def _get_app(self):
        return self._app or await self._runner.run_once(("__build__",), self._build_app)

    def _build_app(self):
        # Runs on a worker thread, and publishes the app before any waiter resumes
        with self._app_lock:
            if self._app is None:
                self._app = _SyncConfidentialClient(*self._app_args, **self._app_kwargs)
            return self._app

    async def _call(self, name, *args, **kwargs):
        app = await self._get_app()
        return await self._runner.run(getattr(app, name), *args, **kwargs)

    async def _call_once(self, name, *args, **kwargs):
        # Identical concurrent calls share one acquisition, and so one refresh.
        # The key covers every bound argument; a whole account dict is keyed,
        # because the silent flow reads more than its home_account_id.
        app = await self._get_app()
        func = getattr(app, name)
        key = None if _requests_fresh_token(kwargs) else _call_key(name, func, args, kwargs)
        return await self._runner.run_once(key, func, *args, **kwargs)

    async def acquire_token_for_client(self, scopes, claims_challenge=None, **kwargs):
        """Async counterpart of
        :meth:`msal.ConfidentialClientApplication.acquire_token_for_client`."""
        return await self._call_once(
            "acquire_token_for_client", scopes, claims_challenge=claims_challenge, **kwargs)

    async def acquire_token_on_behalf_of(self, user_assertion, scopes, **kwargs):
        """Async counterpart of
        :meth:`msal.ConfidentialClientApplication.acquire_token_on_behalf_of`.

        Identical concurrent calls share one acquisition."""
        return await self._call_once(
            "acquire_token_on_behalf_of", user_assertion, scopes, **kwargs)

    async def acquire_token_silent(self, scopes, account, **kwargs):
        """Async counterpart of :meth:`msal.ClientApplication.acquire_token_silent`.

        Identical concurrent calls share one acquisition, so callers that find
        an expired or aging token cause one refresh."""
        return await self._call_once("acquire_token_silent", scopes, account, **kwargs)

    async def acquire_token_silent_with_error(self, scopes, account, **kwargs):
        """Async counterpart of
        :meth:`msal.ClientApplication.acquire_token_silent_with_error`.

        Identical concurrent calls share one acquisition."""
        return await self._call_once(
            "acquire_token_silent_with_error", scopes, account, **kwargs)

    async def acquire_token_by_authorization_code(self, code, scopes, **kwargs):
        """Async counterpart of
        :meth:`msal.ClientApplication.acquire_token_by_authorization_code`."""
        return await self._call(
            "acquire_token_by_authorization_code", code, scopes, **kwargs)

    async def acquire_token_by_auth_code_flow(self, auth_code_flow, auth_response, **kwargs):
        """Async counterpart of
        :meth:`msal.ClientApplication.acquire_token_by_auth_code_flow`."""
        return await self._call(
            "acquire_token_by_auth_code_flow", auth_code_flow, auth_response, **kwargs)

    async def acquire_token_by_refresh_token(self, refresh_token, scopes, **kwargs):
        """Async counterpart of
        :meth:`msal.ClientApplication.acquire_token_by_refresh_token`."""
        return await self._call(
            "acquire_token_by_refresh_token", refresh_token, scopes, **kwargs)

    async def initiate_auth_code_flow(self, scopes, **kwargs):
        """Async counterpart of :meth:`msal.ClientApplication.initiate_auth_code_flow`."""
        return await self._call("initiate_auth_code_flow", scopes, **kwargs)

    async def get_accounts(self, username=None):
        """Async counterpart of :meth:`msal.ClientApplication.get_accounts`."""
        return await self._call("get_accounts", username=username)

    async def remove_account(self, account):
        """Async counterpart of :meth:`msal.ClientApplication.remove_account`."""
        return await self._call("remove_account", account)

    async def remove_tokens_for_client(self):
        """Async counterpart of
        :meth:`msal.ConfidentialClientApplication.remove_tokens_for_client`."""
        return await self._call("remove_tokens_for_client")
