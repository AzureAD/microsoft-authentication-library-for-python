from contextlib import ExitStack
import socket
import sys
import threading
import unittest

try:  # Python 3
    from unittest.mock import patch, mock_open
except ImportError:  # Python 2
    from mock import patch, mock_open

import requests

from msal.oauth2cli.authcode import AuthCodeReceiver, _is_inside_docker


class TestAuthCodeReceiver(unittest.TestCase):
    def test_setup_at_a_given_port_and_teardown(self):
        port = 12345  # Assuming this port is available
        with AuthCodeReceiver(port=port) as receiver:
            self.assertEqual(port, receiver.get_port())

    def test_setup_at_a_ephemeral_port_and_teardown(self):
        port = 0
        with AuthCodeReceiver(port=port) as receiver:
            self.assertNotEqual(port, receiver.get_port())

    def test_no_two_concurrent_receivers_can_listen_on_same_port(self):
        with AuthCodeReceiver() as receiver:
            expected_error = OSError if sys.version_info[0] > 2 else socket.error
            with self.assertRaises(expected_error):
                with AuthCodeReceiver(port=receiver.get_port()):
                    pass

    def test_template_should_escape_input(self):
        """Test that HTML in error response is properly escaped"""
        with AuthCodeReceiver() as receiver:
            receiver._scheduled_actions = [(  # Injection happens here when the port is known
                1,  # Delay it until the receiver is activated by get_auth_response()
                lambda: self.assertEqual(
                    "<html>&lt;script&gt;alert(&#x27;xss&#x27;);&lt;/script&gt;</html>",
                    requests.post(
                        "http://localhost:{}".format(receiver.get_port()),
                        data={"error": "<script>alert('xss');</script>"},
                    ).text,
            ))]
            receiver.get_auth_response(  # Starts server and hang until timeout
                timeout=3,
                error_template="<html>$error</html>",
            )

    def test_get_request_with_auth_code_is_rejected(self):
        """Test that GET request with auth code is rejected for security"""
        with AuthCodeReceiver() as receiver:
            test_state = "test_state_67890"
            receiver._scheduled_actions = [(
                1,
                lambda: self.assertEqual(400, requests.get(
                    "http://localhost:{}".format(receiver.get_port()), params={
                        "code": "test_auth_code_12345",
                        "state": test_state
                    }
                ).status_code)
            )]
            result = receiver.get_auth_response(timeout=3, state=test_state)
            self.assertIsNone(result, "Should not receive auth response via GET")

    def test_post_request_with_auth_code(self):
        """Test that POST request with auth code is handled correctly (form_post response mode)"""
        with AuthCodeReceiver() as receiver:
            test_code = "test_auth_code_12345"
            test_state = "test_state_67890"
            receiver._scheduled_actions = [(
                1,
                lambda: requests.post(
                    "http://localhost:{}".format(receiver.get_port()),
                    data={"code": test_code, "state": test_state},
                )
            )]
            result = receiver.get_auth_response(timeout=3, state=test_state)
            self.assertIsNotNone(result, "Should receive auth response via POST")
            self.assertEqual(result.get("code"), test_code)
            self.assertEqual(result.get("state"), test_state)

    def test_auth_response_secrets_are_redacted_from_log(self):
        """Test that the auth code and client_info do not reach the DEBUG log"""
        test_code = "test_auth_code_12345"
        test_client_info = "eyJ1aWQiOiAidGVzdC1vaWQiLCAidXRpZCI6ICJ0ZXN0LXRpZCJ9"
        with AuthCodeReceiver() as receiver:
            receiver._scheduled_actions = [(
                1,
                lambda: requests.post(
                    "http://localhost:{}".format(receiver.get_port()),
                    data={
                        "code": test_code,
                        "state": "expected_state",
                        "client_info": test_client_info,
                        },
                )
            )]
            with self.assertLogs("msal.oauth2cli.authcode", level="DEBUG") as logs:
                result = receiver.get_auth_response(
                    timeout=3, state="expected_state")
        self.assertEqual(result.get("code"), test_code,
            "The caller still receives the unredacted auth response")
        logged = "\n".join(logs.output)
        self.assertNotIn(test_code, logged)
        self.assertNotIn(test_client_info, logged)

    def test_query_string_is_redacted_from_log(self):
        """Test that a response_mode=query redirect does not log its auth code"""
        test_code = "test_auth_code_67890"
        with AuthCodeReceiver() as receiver:
            receiver._scheduled_actions = [(
                1,
                lambda: requests.get(
                    "http://localhost:{}".format(receiver.get_port()), params={
                        "code": test_code,
                        "state": "expected_state",
                    }
                )
            )]
            with self.assertLogs("msal.oauth2cli.authcode", level="DEBUG") as logs:
                receiver.get_auth_response(timeout=3, state="expected_state")
        self.assertNotIn(test_code, "\n".join(logs.output))

    def test_idle_and_incomplete_connections_do_not_block_callback(self):
        with ExitStack() as sockets, AuthCodeReceiver() as receiver:
            def browser_connection(body=None, incomplete=False):
                browser, accepted = socket.socketpair()
                sockets.enter_context(browser)
                sockets.enter_context(accepted)
                if body is not None:
                    browser.sendall(
                        b"POST / HTTP/1.1\r\nHost: localhost\r\n"
                        b"Content-Length: %d\r\n\r\n%s"
                        % (len(body) + incomplete, body))
                    browser.shutdown(socket.SHUT_WR)
                return browser, accepted

            idle_browser, idle_socket = browser_connection()
            _, incomplete_socket = browser_connection(
                b"code=incomplete&state=expected", incomplete=True)
            _, callback_socket = browser_connection(b"code=complete&state=expected")
            pending = iter((idle_socket, incomplete_socket, callback_socket))
            server = receiver._server

            def handle_request():
                server.process_request(next(pending), ("127.0.0.1", 0))

            with patch.object(server, "handle_request", side_effect=handle_request):
                result = receiver.get_auth_response(timeout=15, state="expected")

            self.assertEqual(result, {"code": "complete", "state": "expected"})
            idle_browser.settimeout(1)
            self.assertEqual(idle_browser.recv(1), b"")

    def test_overall_timeout_stops_receiver_worker_without_a_callback(self):
        with AuthCodeReceiver() as receiver:
            server = receiver._server
            handle_request = server.handle_request
            workers = []

            def observe_worker():
                workers.append(threading.current_thread())
                handle_request()

            with patch.object(server, "handle_request", side_effect=observe_worker):
                self.assertIsNone(receiver.get_auth_response(timeout=1))
                self.assertTrue(workers)
                worker = workers[0]
                worker.join(timeout=3)
                self.assertFalse(worker.is_alive())

    def test_post_request_with_error(self):
        """Test that POST request with error is handled correctly"""
        with AuthCodeReceiver() as receiver:
            test_error = "access_denied"
            test_error_description = "User denied access"
            receiver._scheduled_actions = [(
                1,
                lambda: requests.post(
                    "http://localhost:{}".format(receiver.get_port()),
                    data={"error": test_error, "error_description": test_error_description},
                )
            )]
            result = receiver.get_auth_response(timeout=3)
            self.assertIsNotNone(result, "Should receive auth response via POST")
            self.assertEqual(result.get("error"), test_error)
            self.assertEqual(result.get("error_description"), test_error_description)

    def test_post_request_state_mismatch(self):
        """Test that POST request with mismatched state is rejected"""
        with AuthCodeReceiver() as receiver:
            receiver._scheduled_actions = [(
                1,
                lambda: requests.post(
                    "http://localhost:{}".format(receiver.get_port()),
                    data={"code": "test_code", "state": "wrong_state"},
                )
            )]
            result = receiver.get_auth_response(timeout=3, state="expected_state")
            self.assertIsNone(result, "Should not receive auth response due to state mismatch")


class TestIsInsideDocker(unittest.TestCase):
    """Guard the container-detection heuristic used to decide the bind address.

    A false positive makes the auth-code receiver bind to 0.0.0.0 (all
    interfaces) instead of loopback, which is a security concern per
    RFC 8252 Section 8.3. See issue #886.
    """

    def _run(self, cgroup_content, existing_files=()):
        existing = set(existing_files)
        if cgroup_content is None:
            open_mock = mock_open()
            open_mock.side_effect = IOError("no such file")  # e.g. Windows/Mac
        else:
            open_mock = mock_open(read_data=cgroup_content)
        with patch("msal.oauth2cli.authcode.open", open_mock, create=True), \
                patch(
                    "msal.oauth2cli.authcode.os.path.exists",
                    side_effect=lambda p: p in existing):
            return _is_inside_docker()

    def test_systemd_cgroups_v2_host_is_not_docker(self):
        # Modern systemd host on cgroups v2: PID 1 lives in /init.scope, not "/".
        self.assertFalse(self._run("0::/init.scope\n"))

    def test_cgroups_v1_host_is_not_docker(self):
        content = "12:pids:/\n11:hugetlb:/\n0::/\n"
        self.assertFalse(self._run(content))

    def test_dockerenv_marker_is_docker(self):
        self.assertTrue(self._run("0::/\n", existing_files=("/.dockerenv",)))

    def test_containerenv_marker_is_container(self):
        self.assertTrue(
            self._run("0::/\n", existing_files=("/run/.containerenv",)))

    def test_docker_cgroup_path_is_docker(self):
        content = "12:pids:/docker/abc123\n0::/docker/abc123\n"
        self.assertTrue(self._run(content))

    def test_kubepods_cgroup_path_is_container(self):
        content = "0::/kubepods/besteffort/pod123/abc\n"
        self.assertTrue(self._run(content))

    def test_non_linux_without_marker_is_not_docker(self):
        # No /proc/1/cgroup (open raises IOError) and no marker files.
        self.assertFalse(self._run(None))
