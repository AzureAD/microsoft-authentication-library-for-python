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
* Event-loop independence. In-flight state uses thread-safe futures, so one
  wrapper can be shared by event loops, asyncio or trio, in different threads.
* Context propagation. ``contextvars`` (for example, tracing context) are
  copied from the caller that starts an acquisition into its worker.
* Optional back-pressure. ``max_concurrency`` bounds how many calls occupy
  worker threads at once; further calls wait in a FIFO queue.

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
import collections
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
    import trio
    token = trio.lowlevel.current_trio_token()
    done = trio.Event()

    def wake(_):
        try:
            token.run_sync_soon(done.set)
        except trio.RunFinishedError:  # The caller's trio run already ended
            pass

    future.add_done_callback(wake)
    # Cancellation abandons only this wait. The shared concurrent future, and
    # therefore other callers and the running worker, are not affected.
    await done.wait()
    return future.result()


def _requests_fresh_token(kwargs):
    # Fresh-token requests must not join an acquisition that started earlier
    return bool(kwargs.get("claims_challenge") or kwargs.get("force_refresh"))


class _AsyncRunner(object):
    """Runs blocking callables on worker threads and coalesces identical calls.

    Work is dispatched to the executor through a FIFO queue. With
    ``max_concurrency``, at most that many calls occupy executor threads at
    once; others wait in the queue without holding a thread. The queue uses
    thread-safe futures, so it is shared by event loops in different threads.
    """

    def __init__(self, executor=None, max_concurrency=None):
        if max_concurrency is not None and (
                isinstance(max_concurrency, bool) or not isinstance(max_concurrency, int)
                or max_concurrency < 1):
            raise ValueError("max_concurrency must be None or a positive integer.")
        self._executor = executor
        self._owns_executor = executor is None
        self._limit = max_concurrency
        self._lock = threading.Lock()
        self._inflight = {}
        self._queue = collections.deque()
        self._active = 0
        self._closed = False

    def _enqueue_locked(self, func, args, kwargs):
        if self._closed:
            raise _closed_error()
        future = concurrent.futures.Future()
        call = functools.partial(
            contextvars.copy_context().run, functools.partial(func, *args, **kwargs))
        self._queue.append((future, call))
        return future

    def _pump(self):
        while True:
            with self._lock:
                if self._closed or not self._queue or (
                        self._limit is not None and self._active >= self._limit):
                    return
                future, call = self._queue.popleft()
                if not future.set_running_or_notify_cancel():
                    continue
                self._active += 1
                if self._executor is None:
                    self._executor = concurrent.futures.ThreadPoolExecutor(
                        max_workers=self._limit, thread_name_prefix="msal-aio")
                executor = self._executor
            try:
                worker = executor.submit(call)
            except BaseException as error:  # For example, a caller-supplied executor was shut down
                with self._lock:
                    self._active -= 1
                future.set_exception(error)
                continue
            worker.add_done_callback(functools.partial(self._settle, future))

    def _settle(self, future, worker):
        with self._lock:
            self._active -= 1
        if worker.cancelled():  # Cancelled by close() before it started
            future.set_exception(_closed_error())
        elif worker.exception() is not None:
            future.set_exception(worker.exception())
        else:
            future.set_result(worker.result())
        self._pump()

    async def run(self, func, *args, **kwargs):
        with self._lock:
            future = self._enqueue_locked(func, args, kwargs)
        self._pump()
        return await self._await(future)

    async def run_once(self, key, func, *args, **kwargs):
        """Join an identical in-flight call, or start one.

        ``key`` must be hashable; pass None to disable coalescing.
        """
        if key is None:
            return await self.run(func, *args, **kwargs)
        with self._lock:
            future = self._inflight.get(key)
            started = future is None
            if started:
                future = self._enqueue_locked(func, args, kwargs)
                self._inflight[key] = future
        if started:  # Registered outside the lock; close() may already have settled it
            future.add_done_callback(functools.partial(self._forget, key))
            self._pump()
        result = await self._await(future)
        # Each caller gets its own top-level dict, so one consumer mutating its
        # result cannot affect another caller sharing the same acquisition.
        # Nested objects, such as a binding_certificate, are shared.
        return dict(result) if isinstance(result, dict) else result

    def _forget(self, key, future):
        with self._lock:
            if self._inflight.get(key) is future:
                del self._inflight[key]

    @staticmethod
    async def _await(future):
        if _current_async_library() == "trio":
            return await _await_in_trio(future)
        wrapped = asyncio.wrap_future(future)
        # Retrieve the outcome even if every awaiting caller is cancelled,
        # to avoid "exception was never retrieved" warnings.
        wrapped.add_done_callback(
            lambda f: f.cancelled() or f.exception())
        # shield() keeps one caller's cancellation or timeout from
        # cancelling the shared future that other callers await.
        return await asyncio.shield(wrapped)

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            queued = [future for future, _ in self._queue]
            self._queue.clear()
            executor, self._executor = self._executor, None
        for future in queued:
            future.set_exception(_closed_error())
        if executor is not None and self._owns_executor:
            # Queued work is cancelled; running workers finish in the background
            executor.shutdown(wait=False, cancel_futures=True)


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
      executor threads at once. Further calls wait in a FIFO queue without
      holding a thread. By default, there is no client-side limit, so an owned
      pool uses the :class:`concurrent.futures.ThreadPoolExecutor` default
      size and a caller-supplied executor applies its own limit.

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
