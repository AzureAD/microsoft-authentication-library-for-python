import asyncio
import contextvars
import inspect
import json
import os
import threading
import time
import unittest
from unittest.mock import patch

import msal
import msal.aio
from tests.http_client import MinimalResponse
from tests.test_token_cache import build_id_token, build_response


_TENANT_DISCOVERY = json.dumps({
    "authorization_endpoint": "https://login.example.com/tenant/oauth2/v2.0/authorize",
    "token_endpoint": "https://login.example.com/tenant/oauth2/v2.0/token",
    "issuer": "https://login.example.com/tenant/v2.0",
})


class _GatedHttpClient(object):
    """Fake IdP whose token responses wait until the test opens the gate."""

    def __init__(self, *, fail_first=False, fail_after_first=False, first_refresh_in=None,
                 expires_in=3600):
        self.gate = threading.Event()
        self.started = threading.Event()
        self.token_requests = 0
        self.threads = set()
        self._fail_first = fail_first
        self._fail_after_first = fail_after_first
        self._first_refresh_in = first_refresh_in
        self._expires_in = expires_in
        self._lock = threading.Lock()

    def _token(self):
        self.threads.add(threading.get_ident())
        with self._lock:
            self.token_requests += 1
            count = self.token_requests
        self.started.set()
        if not self.gate.wait(10):
            raise AssertionError("Test did not release the fake IdP")
        if self._fail_first and count == 1 or self._fail_after_first and count > 1:
            return MinimalResponse(status_code=400, text=json.dumps({
                "error": "invalid_request", "error_description": "fails"}))
        payload = {"access_token": "AT%d" % count, "expires_in": str(self._expires_in),
                   "resource": "R", "token_type": "Bearer"}
        if count == 1 and self._first_refresh_in is not None:
            payload["refresh_in"] = self._first_refresh_in
        return MinimalResponse(status_code=200, text=json.dumps(payload))

    def get(self, url, params=None, headers=None, **kwargs):
        self.threads.add(threading.get_ident())
        if "openid-configuration" in url:
            return MinimalResponse(status_code=200, text=_TENANT_DISCOVERY)
        return self._token()

    def post(self, url, params=None, data=None, headers=None, **kwargs):
        return self._token()


async def _until(event, timeout=10, calls=()):
    deadline = time.monotonic() + timeout
    while not event.is_set():
        done = [c for c in calls if c.done()]
        if done:  # A call finished without reaching the fake IdP
            await asyncio.gather(*done)
            raise AssertionError("A call completed before the fake IdP was reached")
        if time.monotonic() > deadline:
            raise AssertionError("Timed out waiting for the fake IdP to be reached")
        await asyncio.sleep(0.005)


@patch.dict(os.environ, {}, clear=True)  # Use the IMDS (VM) managed identity source
class ManagedIdentityAsyncTestCase(unittest.IsolatedAsyncioTestCase):

    def _client(self, http_client, **kwargs):
        return msal.aio.ManagedIdentityClient(
            msal.SystemAssignedManagedIdentity(), http_client=http_client, **kwargs)

    async def test_concurrent_cold_cache_calls_share_one_acquisition_off_loop(self):
        http = _GatedHttpClient()
        async with self._client(http) as client:
            calls = [asyncio.ensure_future(client.acquire_token_for_client(resource="R"))
                     for _ in range(20)]
            await _until(http.started)
            ticks = 0
            for _ in range(5):  # The loop keeps running while the IdP call blocks
                await asyncio.sleep(0)
                ticks += 1
            self.assertEqual(5, ticks)
            http.gate.set()
            results = await asyncio.gather(*calls)
            self.assertEqual(1, http.token_requests, "Should coalesce identical calls")
            self.assertEqual({"AT1"}, {r["access_token"] for r in results})
            self.assertNotIn(threading.get_ident(), http.threads, "Should not block the loop")
            results[0]["access_token"] = "mutated"
            self.assertEqual("AT1", results[1]["access_token"], "Results must not alias")
            result = await client.acquire_token_for_client(resource="R")
            self.assertEqual("cache", result["token_source"])
            self.assertEqual(1, http.token_requests)

    async def test_different_requests_and_claims_challenges_are_not_coalesced(self):
        http = _GatedHttpClient()
        http.gate.set()
        async with self._client(http) as client:
            await asyncio.gather(
                client.acquire_token_for_client(resource="R"),
                client.acquire_token_for_client(resource="R2"))
            self.assertEqual(2, http.token_requests)
            await asyncio.gather(*[
                client.acquire_token_for_client(resource="R", claims_challenge="c")
                for _ in range(3)])
            self.assertEqual(5, http.token_requests, "Fresh-token requests must not share a result")

    async def test_cancelled_waiter_does_not_cancel_shared_acquisition(self):
        http = _GatedHttpClient()
        async with self._client(http) as client:
            impatient = asyncio.ensure_future(client.acquire_token_for_client(resource="R"))
            patient = asyncio.ensure_future(client.acquire_token_for_client(resource="R"))
            await _until(http.started)
            impatient.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await impatient
            http.gate.set()
            self.assertEqual("AT1", (await patient)["access_token"])
            self.assertEqual(
                "cache", (await client.acquire_token_for_client(resource="R"))["token_source"])
            self.assertEqual(1, http.token_requests)

    async def test_errors_reach_all_waiters_and_are_not_reused(self):
        http = _GatedHttpClient(fail_first=True)
        async with self._client(http) as client:
            calls = [asyncio.ensure_future(client.acquire_token_for_client(resource="R"))
                     for _ in range(3)]
            await _until(http.started)
            http.gate.set()
            results = await asyncio.gather(*calls)
            self.assertEqual(["invalid_request"] * 3, [r.get("error") for r in results])
            self.assertEqual(1, http.token_requests)
            result = await client.acquire_token_for_client(resource="R")
            self.assertEqual("AT2", result["access_token"], "A failure must not be reused")

    def test_client_can_be_used_by_event_loops_in_different_threads(self):
        # Coalescing is per event loop; every loop still gets a valid token
        http = _GatedHttpClient()
        client = self._client(http)
        results = []

        def worker():
            results.append(asyncio.run(client.acquire_token_for_client(resource="R")))

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        self.assertTrue(http.started.wait(5))
        time.sleep(0.05)
        http.gate.set()
        for thread in threads:
            thread.join(10)
        self.assertEqual(4, len(results))
        self.assertTrue(all(r.get("access_token") for r in results))
        self.assertLessEqual(http.token_requests, 4)
        asyncio.run(client.close())

    def test_client_can_be_reused_by_successive_asyncio_runs(self):
        http = _GatedHttpClient()
        http.gate.set()
        client = self._client(http, max_concurrency=1)
        first = asyncio.run(client.acquire_token_for_client(resource="R"))
        second = asyncio.run(client.acquire_token_for_client(resource="R"))
        self.assertEqual("AT1", first["access_token"])
        self.assertEqual("cache", second["token_source"])
        asyncio.run(client.close())

    async def test_tokens_are_shared_with_a_sync_client_through_the_cache(self):
        http = _GatedHttpClient()
        http.gate.set()
        cache = msal.TokenCache()
        async with self._client(http, token_cache=cache) as client:
            await client.acquire_token_for_client(resource="R")
        sync_client = msal.ManagedIdentityClient(
            msal.SystemAssignedManagedIdentity(), http_client=http, token_cache=cache)
        self.assertEqual("cache", sync_client.acquire_token_for_client(
            resource="R")["token_source"])

    async def test_context_variables_reach_the_worker(self):
        variable = contextvars.ContextVar("trace")
        seen = []

        class Http(_GatedHttpClient):
            def get(self, *args, **kwargs):
                seen.append(variable.get(None))
                return super(Http, self).get(*args, **kwargs)

        http = Http()
        http.gate.set()
        variable.set("span-1")
        async with self._client(http) as client:
            await client.acquire_token_for_client(resource="R")
        self.assertEqual(["span-1"], seen)

    async def test_closed_client_rejects_new_and_queued_calls(self):
        http = _GatedHttpClient()
        client = self._client(http, max_concurrency=1)  # Force queueing
        running = asyncio.ensure_future(client.acquire_token_for_client(resource="R"))
        await _until(http.started)
        queued = asyncio.ensure_future(client.acquire_token_for_client(resource="R2"))
        await asyncio.sleep(0.01)
        await client.close()
        with self.assertRaises(RuntimeError):
            await queued
        with self.assertRaises(RuntimeError):
            await client.acquire_token_for_client(resource="R3")
        http.gate.set()
        self.assertEqual("AT1", (await running)["access_token"], "Started work completes")

    async def test_caller_supplied_executor_is_not_shut_down(self):
        from concurrent.futures import ThreadPoolExecutor
        http = _GatedHttpClient()
        http.gate.set()
        with ThreadPoolExecutor(max_workers=1) as executor:
            async with self._client(http, executor=executor) as client:
                await client.acquire_token_for_client(resource="R")
            self.assertEqual(1, executor.submit(lambda: 1).result())

    async def test_max_concurrency_queues_calls_without_holding_threads(self):
        http = _GatedHttpClient()
        async with self._client(http, max_concurrency=2) as client:
            calls = [asyncio.ensure_future(client.acquire_token_for_client(resource="R%d" % i))
                     for i in range(6)]
            await _until(http.started)
            await asyncio.sleep(0.05)
            self.assertEqual(2, http.token_requests, "Only two calls may run at once")
            self.assertEqual(4, len(client._runner._scope.waiting))
            http.gate.set()
            results = await asyncio.gather(*calls)
            self.assertEqual(6, http.token_requests)
            self.assertTrue(all("access_token" in r for r in results))
            self.assertLessEqual(len(http.threads), 2)

    def test_invalid_max_concurrency_is_rejected(self):
        for value in (0, -1, True, 1.5):
            with self.assertRaises(ValueError):
                self._client(_GatedHttpClient(), max_concurrency=value)

    def _aging_client(self, http):
        client = self._client(http)
        client._client._token_cache.add({
            "client_id": None, "scope": ["R"],  # As cached for system-assigned identity
            "token_endpoint": "https://localhost/managed_identity",
            "response": {"access_token": "old", "expires_in": 3600,
                         "token_type": "Bearer", "refresh_in": -1},
        })
        return client

    async def _concurrent_refresh(self, client, http):
        calls = [asyncio.ensure_future(client.acquire_token_for_client(resource="R"))
                 for _ in range(10)]
        await _until(http.started)
        await asyncio.sleep(0.02)
        http.gate.set()
        return await asyncio.gather(*calls)

    async def test_concurrent_callers_in_refresh_window_cause_one_refresh(self):
        http = _GatedHttpClient()
        async with self._aging_client(http) as client:
            results = await self._concurrent_refresh(client, http)
            self.assertEqual(1, http.token_requests)
            self.assertEqual({("AT1", "identity_provider")},
                             {(r["access_token"], r["token_source"]) for r in results})
            self.assertEqual("cache", (await client.acquire_token_for_client(
                resource="R"))["token_source"])

    async def test_failed_refresh_returns_cached_token_to_every_caller(self):
        http = _GatedHttpClient(fail_first=True)
        async with self._aging_client(http) as client:
            results = await self._concurrent_refresh(client, http)
            self.assertEqual(1, http.token_requests)
            self.assertEqual({("old", "cache")},
                             {(r["access_token"], r["token_source"]) for r in results})

    async def test_azure_identity_style_get_token_info_shares_one_acquisition(self):
        http = _GatedHttpClient(expires_in=7200)  # MSAL sets refresh_on at half-life
        async with _AzureIdentityStyleCredential(self._client(http)) as credential:
            before = int(time.time())
            calls = [asyncio.ensure_future(credential.get_token_info("R/.default"))
                     for _ in range(25)]
            await _until(http.started)
            await asyncio.sleep(0.02)
            http.gate.set()
            infos = await asyncio.gather(*calls)
            after = int(time.time())
            self.assertEqual(1, http.token_requests)
            self.assertEqual({("AT1", "Bearer")}, {(i.token, i.token_type) for i in infos})
            for info in infos:
                self.assertTrue(before + 7200 <= info.expires_on <= after + 7200)
                self.assertTrue(before + 3600 <= info.refresh_on <= after + 3600)
            cached = await credential.get_token_info("R/.default")
            self.assertEqual(1, http.token_requests, "A later call is served from cache")
            self.assertEqual("AT1", cached.token)
            # The cached refresh_on is stamped by a separate clock read
            self.assertLessEqual(abs(cached.refresh_on - infos[0].refresh_on), 1)


class _AccessTokenInfo(object):
    """Mimics azure.core.credentials.AccessTokenInfo, without depending on azure-core."""

    def __init__(self, token, expires_on, *, token_type="Bearer", refresh_on=None):
        self.token, self.expires_on = token, expires_on
        self.token_type, self.refresh_on = token_type, refresh_on


class _AzureIdentityStyleCredential(object):
    """A minimal AsyncTokenCredential-style adapter, as azure-identity would write it.

    It relies on MSAL for caching, single-flight and proactive refresh, so it
    keeps no refresh timer of its own."""

    def __init__(self, client):
        self._client = client

    async def get_token_info(self, *scopes, options=None):
        resource = scopes[0][:-len("/.default")] if scopes[0].endswith("/.default") else scopes[0]
        result = await self._client.acquire_token_for_client(resource=resource)
        if "access_token" not in result:
            raise RuntimeError(result.get("error_description") or result.get("error"))
        now = int(time.time())
        return _AccessTokenInfo(
            result["access_token"], now + int(result["expires_in"]),
            token_type=result.get("token_type", "Bearer"),
            refresh_on=int(result["refresh_on"]) if "refresh_on" in result else None)

    async def close(self):
        await self._client.close()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        await self.close()


@patch.dict(os.environ, {}, clear=True)
class ManagedIdentityV2AsyncTestCase(unittest.IsolatedAsyncioTestCase):
    """Coalescing and forwarding of the explicit mTLS keyword arguments."""

    async def asyncSetUp(self):
        self.client = msal.aio.ManagedIdentityClient(
            msal.SystemAssignedManagedIdentity(), http_client=_GatedHttpClient())
        self.gate, self.started = threading.Event(), threading.Event()
        self.calls = []
        self.binding = object()
        sync = self.client._client
        real = sync.acquire_token_for_client

        def acquire(**kwargs):
            inspect.signature(real).bind(**kwargs)  # Mimic the sync TypeError
            self.calls.append(kwargs)
            self.started.set()
            self.gate.wait(10)
            return {"access_token": "AT%d" % len(self.calls), "token_type": "mtls_pop",
                    "binding_certificate": self.binding}

        acquire.__signature__ = inspect.signature(real)
        sync.acquire_token_for_client = acquire

    async def asyncTearDown(self):
        self.gate.set()
        await self.client.close()

    async def _gather(self, *kwargs_list):
        calls = [asyncio.ensure_future(self.client.acquire_token_for_client(resource="R", **kw))
                 for kw in kwargs_list]
        await _until(self.started)
        await asyncio.sleep(0.02)
        self.gate.set()
        return await asyncio.gather(*calls)

    async def test_pop_calls_coalesce_including_explicit_defaults(self):
        results = await self._gather(
            dict(mtls_proof_of_possession=True),
            dict(mtls_proof_of_possession=True, force_refresh=False),
            dict(mtls_proof_of_possession=True, minimum_binding_strength=None,
                 with_attestation_support=False, request_over_mtls=False))
        self.assertEqual(1, len(self.calls))
        self.assertTrue(self.calls[0]["mtls_proof_of_possession"])
        self.assertTrue(all(r["binding_certificate"] is self.binding for r in results),
                        "Callers share the same binding certificate")
        self.assertIsNot(results[0], results[1])

    async def test_distinct_modes_and_floors_are_not_coalesced(self):
        await self._gather(
            dict(mtls_proof_of_possession=True),
            dict(request_over_mtls=True),
            dict(mtls_proof_of_possession=True, with_attestation_support=True),
            dict(mtls_proof_of_possession=True, minimum_binding_strength=3),
            dict(mtls_proof_of_possession=True, minimum_binding_strength=1),
            dict())
        self.assertEqual(6, len(self.calls))

    async def test_force_refresh_and_claims_challenge_are_never_coalesced(self):
        await self._gather(
            dict(mtls_proof_of_possession=True, force_refresh=True),
            dict(mtls_proof_of_possession=True, force_refresh=True),
            dict(mtls_proof_of_possession=True, claims_challenge="c"),
            dict(mtls_proof_of_possession=True, claims_challenge="c"))
        self.assertEqual(4, len(self.calls))
        self.assertEqual([True, True, False, False], [c.get("force_refresh", False) for c in self.calls])

    async def test_unknown_arguments_reach_the_sync_validation(self):
        self.gate.set()
        with self.assertRaises(TypeError):
            await self.client.acquire_token_for_client(resource="R", unknown=1)


@patch.dict(os.environ, {}, clear=True)
class ManagedIdentityCapabilitiesAsyncTestCase(unittest.IsolatedAsyncioTestCase):

    async def test_capability_discovery_runs_off_loop_and_is_shared(self):
        gate, started = threading.Event(), threading.Event()
        threads, calls = set(), []
        client = msal.aio.ManagedIdentityClient(
            msal.SystemAssignedManagedIdentity(), http_client=_GatedHttpClient())

        def capabilities(*, timeout=None):
            calls.append(timeout)
            threads.add(threading.get_ident())
            started.set()
            gate.wait(10)
            return {"source": "IMDS", "error_reason": None,
                    "max_supported_binding_strength": 3, "is_mtls_pop_supported_by_host": True}

        client._client.get_managed_identity_capabilities = capabilities
        async with client:
            same = [asyncio.ensure_future(client.get_managed_identity_capabilities(timeout=5))
                    for _ in range(3)]
            other = asyncio.ensure_future(client.get_managed_identity_capabilities())
            await _until(started)
            await asyncio.sleep(0.02)
            gate.set()
            results = await asyncio.gather(*same, other)
        self.assertEqual([5, None], sorted(calls, key=lambda t: t is None))
        self.assertNotIn(threading.get_ident(), threads)
        self.assertEqual(3, results[0]["max_supported_binding_strength"])
        results[0]["source"] = "mutated"
        self.assertEqual("IMDS", results[1]["source"])


class ConfidentialClientAsyncTestCase(unittest.IsolatedAsyncioTestCase):

    def _app(self, http, **kwargs):
        return msal.aio.ConfidentialClientApplication(
            "client_id", client_credential="secret",
            authority="https://login.example.com/tenant", oidc_authority=None,
            http_client=http, instance_discovery=False, **kwargs)

    async def test_construction_is_deferred_off_loop_and_client_tokens_are_coalesced(self):
        http = _GatedHttpClient()
        app = self._app(http)
        self.assertEqual(set(), http.threads, "Construction must not perform I/O on the loop")
        calls = [asyncio.ensure_future(app.acquire_token_for_client(["s"]))
                 for _ in range(10)]
        await _until(http.started)
        http.gate.set()
        results = await asyncio.gather(*calls)
        self.assertEqual(1, http.token_requests)
        self.assertEqual({"AT1"}, {r["access_token"] for r in results})
        self.assertNotIn(threading.get_ident(), http.threads)
        self.assertEqual("cache", (await app.acquire_token_for_client(["s"]))["token_source"])
        await app.close()

    async def test_construction_errors_surface_on_first_call_and_can_be_retried(self):
        class Failing(_GatedHttpClient):
            failures = 1

            def get(self, url, **kwargs):
                if self.failures:
                    self.failures -= 1
                    raise ValueError("discovery failed")
                return super(Failing, self).get(url, **kwargs)

        http = Failing()
        http.gate.set()
        async with self._app(http) as app:
            with self.assertRaises(ValueError):
                await app.acquire_token_for_client(["s"])
            result = await app.acquire_token_for_client(["s"])
            self.assertEqual("AT1", result["access_token"])

    async def _refresh_window(self, http):
        app = self._app(http)
        http.gate.set()
        self.assertLess((await app.acquire_token_for_client(["s"]))["refresh_on"], time.time())
        http.gate.clear()
        http.started.clear()
        calls = [asyncio.ensure_future(app.acquire_token_for_client(["s"])) for _ in range(10)]
        await _until(http.started)
        await asyncio.sleep(0.02)
        http.gate.set()
        results = await asyncio.gather(*calls)
        await app.close()
        return results

    async def test_concurrent_callers_in_refresh_window_cause_one_refresh(self):
        http = _GatedHttpClient(first_refresh_in=-1)
        results = await self._refresh_window(http)
        self.assertEqual(2, http.token_requests)
        self.assertEqual({("AT2", "identity_provider")},
                         {(r["access_token"], r["token_source"]) for r in results})

    async def test_failed_refresh_returns_cached_token_to_every_caller(self):
        http = _GatedHttpClient(first_refresh_in=-1, fail_after_first=True)
        results = await self._refresh_window(http)
        self.assertEqual(2, http.token_requests)
        self.assertEqual({("AT1", "cache")},
                         {(r["access_token"], r["token_source"]) for r in results})

    @staticmethod
    def _cache_with_expiring_user_tokens(*uids):
        cache = msal.TokenCache()
        for uid in uids:
            cache.add({
                "client_id": "client_id", "scope": ["s"],
                "token_endpoint": "https://login.example.com/tenant/oauth2/v2.0/token",
                "response": build_response(
                    uid=uid, utid="tenant", access_token="old-" + uid,
                    expires_in=60,  # Within MSAL's 5-minute margin, so silent refreshes
                    refresh_token="rt-" + uid, id_token=build_id_token(
                        aud="client_id", oid=uid, preferred_username=uid + "@example.com")),
            })
        return cache

    @staticmethod
    async def _released_together(http, *coroutines):
        calls = [asyncio.ensure_future(c) for c in coroutines]
        try:
            await _until(http.started, calls=calls)
            await asyncio.sleep(0.05)  # Let every distinct call reach the fake IdP
        finally:
            http.gate.set()
        return await asyncio.wait_for(asyncio.gather(*calls), 20)

    async def test_concurrent_silent_callers_with_expired_token_redeem_one_refresh_token(self):
        for method in ("acquire_token_silent", "acquire_token_silent_with_error"):
            http = _GatedHttpClient()
            async with self._app(http, token_cache=self._cache_with_expiring_user_tokens(
                    "u1")) as app:
                account, = await app.get_accounts()
                results = await self._released_together(
                    http, *[getattr(app, method)(["s"], account) for _ in range(10)])
            self.assertEqual(1, http.token_requests, method)
            self.assertEqual({"AT1"}, {r["access_token"] for r in results}, method)
            results[0]["access_token"] = "mutated"
            self.assertEqual("AT1", results[1]["access_token"], "Each caller owns its dict")

    async def test_silent_calls_for_distinct_accounts_or_scopes_are_not_shared(self):
        http = _GatedHttpClient()
        async with self._app(http, token_cache=self._cache_with_expiring_user_tokens(
                "u1", "u2")) as app:
            accounts = sorted(await app.get_accounts(), key=lambda a: a["username"])
            self.assertEqual(2, len(accounts))
            results = await self._released_together(http, *(
                [app.acquire_token_silent(["s"], accounts[0]) for _ in range(3)]
                + [app.acquire_token_silent(["s"], accounts[1]) for _ in range(3)]
                + [app.acquire_token_silent(["s2"], accounts[0]) for _ in range(3)]))
        self.assertEqual(3, http.token_requests, "One refresh per distinct account or scope")
        self.assertEqual(3, len({r["access_token"] for r in results}))

    async def test_forced_silent_refreshes_are_not_shared(self):
        http = _GatedHttpClient()
        async with self._app(http, token_cache=self._cache_with_expiring_user_tokens(
                "u1")) as app:
            account, = await app.get_accounts()
            await self._released_together(http, *[app.acquire_token_silent(
                ["s"], account, force_refresh=True) for _ in range(3)])
        self.assertEqual(3, http.token_requests)

    async def test_concurrent_identical_obo_calls_share_one_request(self):
        http = _GatedHttpClient()
        async with self._app(http) as app:
            results = await self._released_together(http, *(
                [app.acquire_token_on_behalf_of("assertion-1", ["s"]) for _ in range(10)]
                + [app.acquire_token_on_behalf_of("assertion-2", ["s"]) for _ in range(5)]))
        self.assertEqual(2, http.token_requests, "One request per distinct assertion")
        self.assertEqual(1, len({r["access_token"] for r in results[:10]}))
        self.assertEqual(1, len({r["access_token"] for r in results[10:]}))
        self.assertNotEqual(results[0]["access_token"], results[10]["access_token"])


try:
    import trio
except ImportError:  # trio is optional
    trio = None


async def _trio_until(event, timeout=10):
    with trio.fail_after(timeout):
        while not event.is_set():
            await trio.sleep(0.005)


@unittest.skipUnless(trio, "trio is not installed")
@patch.dict(os.environ, {}, clear=True)
class TrioTestCase(unittest.TestCase):

    def _client(self, http, **kwargs):
        return msal.aio.ManagedIdentityClient(
            msal.SystemAssignedManagedIdentity(), http_client=http, **kwargs)

    def test_concurrent_calls_share_one_acquisition_off_the_trio_thread(self):
        variable = contextvars.ContextVar("trace")
        seen, results = [], []

        class Http(_GatedHttpClient):
            def get(self, *args, **kwargs):
                seen.append(variable.get(None))
                return super(Http, self).get(*args, **kwargs)

        http = Http()

        async def main():
            variable.set("span-1")
            async with self._client(http) as client:
                async def call():
                    results.append(await client.acquire_token_for_client(resource="R"))
                async with trio.open_nursery() as nursery:
                    for _ in range(10):
                        nursery.start_soon(call)
                    await _trio_until(http.started)
                    await trio.sleep(0.02)
                    self.assertNotIn(threading.get_ident(), http.threads)
                    http.gate.set()
                cached = await client.acquire_token_for_client(resource="R")
                self.assertEqual("cache", cached["token_source"])

        trio.run(main)
        self.assertEqual(1, http.token_requests)
        self.assertEqual({"AT1"}, {r["access_token"] for r in results})
        self.assertEqual(["span-1"], seen)

    def test_cancelled_trio_caller_does_not_cancel_shared_acquisition(self):
        http = _GatedHttpClient()
        resumed, patient, scopes = [], [], []

        async def main():
            async with self._client(http) as client:
                async def wait_impatiently():
                    with trio.CancelScope() as scope:
                        scopes.append(scope)
                        await client.acquire_token_for_client(resource="R")
                        resumed.append(True)

                async def wait_patiently():
                    patient.append(await client.acquire_token_for_client(resource="R"))

                async with trio.open_nursery() as nursery:
                    nursery.start_soon(wait_impatiently)
                    nursery.start_soon(wait_patiently)
                    await _trio_until(http.started)
                    await trio.sleep(0.02)  # Both callers are now waiting
                    scopes[0].cancel()
                    await trio.sleep(0.02)
                    http.gate.set()

        trio.run(main)
        self.assertTrue(scopes[0].cancelled_caught)
        self.assertEqual([], resumed)
        self.assertEqual("AT1", patient[0]["access_token"])
        self.assertEqual(1, http.token_requests)

    def test_close_fails_queued_trio_calls(self):
        http = _GatedHttpClient()

        async def main():
            client = self._client(http, max_concurrency=1)
            outcomes = {}

            async def call(name, resource):
                try:
                    outcomes[name] = (await client.acquire_token_for_client(
                        resource=resource))["access_token"]
                except RuntimeError as error:
                    outcomes[name] = error

            async with trio.open_nursery() as nursery:
                nursery.start_soon(call, "running", "R")
                await _trio_until(http.started)
                nursery.start_soon(call, "queued", "R2")
                await trio.sleep(0.02)
                await client.close()
                http.gate.set()
            return outcomes

        outcomes = trio.run(main)
        self.assertEqual("AT1", outcomes["running"])
        self.assertIsInstance(outcomes["queued"], RuntimeError)

    def test_trio_and_asyncio_callers_can_share_one_client(self):
        # Coalescing is per event loop, so each library makes its own request
        http = _GatedHttpClient()
        client = self._client(http)
        results = []
        thread = threading.Thread(target=lambda: results.append(
            asyncio.run(client.acquire_token_for_client(resource="R"))))
        thread.start()
        self.assertTrue(http.started.wait(5))

        async def main():
            async with trio.open_nursery() as nursery:
                async def call():
                    results.append(await client.acquire_token_for_client(resource="R"))
                nursery.start_soon(call)
                nursery.start_soon(call)
                await trio.sleep(0.05)
                http.gate.set()

        trio.run(main)
        thread.join(10)
        self.assertEqual(3, len(results))
        self.assertTrue(all(r.get("access_token") for r in results))
        self.assertEqual(2, http.token_requests, "Trio callers share one request")
        trio.run(client.close)

    def test_trio_is_detected_without_sniffio(self):
        http = _GatedHttpClient()
        http.gate.set()

        async def main():
            async with self._client(http) as client:
                return await client.acquire_token_for_client(resource="R")

        with patch.dict("sys.modules", {"sniffio": None}):
            self.assertEqual("AT1", trio.run(main)["access_token"])

    def test_awaiting_outside_an_event_loop_is_reported(self):
        with patch.dict("sys.modules", {"sniffio": None}):
            with self.assertRaises(RuntimeError):
                msal.aio._current_async_library()


if __name__ == "__main__":
    unittest.main()
