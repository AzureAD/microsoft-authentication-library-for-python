#------------------------------------------------------------------------------
#
# Copyright (c) Microsoft Corporation.
# All rights reserved.
#
# This code is licensed under the MIT License.
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files(the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and / or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions :
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT.IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
# THE SOFTWARE.
#
#------------------------------------------------------------------------------

try:
    from xml.etree import cElementTree as ET
except ImportError:
    from xml.etree import ElementTree as ET
import os
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from msal.mex import Mex
from msal.oauth2cli.http import HttpClient
from msal.throttled_http_client import ThrottledHttpClient
from msal.wstrust_request import _build_rst, escape_xml, send_request
from msal.wstrust_response import *

from tests import unittest


class Test_WsTrustResponse(unittest.TestCase):

    def test_findall_content_with_comparison(self):
        content = """
            <saml:Assertion xmlns:saml="SAML:assertion">
                <ds:Signature xmlns:ds="http://www.w3.org/2000/09/xmldsig#">
                foo
                </ds:Signature>
            </saml:Assertion>"""
        sample = ('<ns0:Wrapper xmlns:ns0="namespace0">'
            + content
            + '</ns0:Wrapper>')

        # Demonstrating how XML-based parser won't give you the raw content as-is
        element = ET.fromstring(sample).findall('{SAML:assertion}Assertion')[0]
        assertion_via_xml_parser = ET.tostring(element)
        self.assertNotEqual(content, assertion_via_xml_parser)
        self.assertNotIn(b"<ds:Signature>", assertion_via_xml_parser)

        # The findall_content() helper, based on Regex, will return content as-is.
        self.assertEqual([content], findall_content(sample, "Wrapper"))

    def test_parse_error(self):
        error_response = '''
            <s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" xmlns:a="http://www.w3.org/2005/08/addressing" xmlns:u="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">
              <s:Header>
               <a:Action s:mustUnderstand="1">http://www.w3.org/2005/08/addressing/soap/fault</a:Action>
               <o:Security s:mustUnderstand="1" xmlns:o="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">
                 <u:Timestamp u:Id="_0">
                 <u:Created>2013-07-30T00:32:21.989Z</u:Created>
                 <u:Expires>2013-07-30T00:37:21.989Z</u:Expires>
                 </u:Timestamp>
               </o:Security>
               </s:Header>
             <s:Body>
               <s:Fault>
                 <s:Code>
                   <s:Value>s:Sender</s:Value>
                   <s:Subcode>
                   <s:Value xmlns:a="http://docs.oasis-open.org/ws-sx/ws-trust/200512">a:RequestFailed</s:Value>
                   </s:Subcode>
                 </s:Code>
                 <s:Reason>
                 <s:Text xml:lang="en-US">MSIS3127: The specified request failed.</s:Text>
                 </s:Reason>
               </s:Fault>
            </s:Body>
            </s:Envelope>'''
        self.assertEqual({
            "reason": "MSIS3127: The specified request failed.",
            "code": "a:RequestFailed",
            }, parse_error(error_response))

    def test_token_parsing_happy_path(self):
        with open(os.path.join(os.path.dirname(__file__), "rst_response.xml")) as f:
            rst_body = f.read()
        result = parse_token_by_re(rst_body)
        self.assertEqual(result.get("type"), SAML_TOKEN_TYPE_V1)
        self.assertIn(b"<saml:Assertion", result.get("token", ""))


class Test_WsTrustRequest(unittest.TestCase):

    _REDIRECT_ENDPOINT = "https://adfs.example.test/redirect"
    _FAULT_ENDPOINT = "https://adfs.example.test/fault"
    _SOAP_FAULT = """<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">
        <s:Body><s:Fault>
            <s:Code><s:Subcode><s:Value>RequestFailed</s:Value></s:Subcode></s:Code>
            <s:Reason><s:Text>Credentials rejected</s:Text></s:Reason>
        </s:Fault></s:Body>
        </s:Envelope>"""

    def test_escape_xml(self):
        self.assertEqual(escape_xml('<>&"\''), '&lt;&gt;&amp;&quot;&apos;')

    def test_username_xml_injection_is_prevented(self):
        malicious = 'admin</wsse:Username><x>INJECTED'
        rst = _build_rst(malicious, 'pw', 'urn:x', 'https://x',
            'http://docs.oasis-open.org/ws-sx/ws-trust/200512/RST/Issue')
        self.assertEqual(rst.count('<wsse:Username>'), 1)
        self.assertNotIn('<x>INJECTED', rst)

    def test_action_endpoint_and_audience_round_trip_as_xml_text(self):
        action = 'urn:action:<>&"\''
        endpoint = "https://adfs.example.test/adfs?first=1&second=2"
        audience = 'urn:audience:<>&"\''
        dom = ET.fromstring(_build_rst("user", "password", audience, endpoint, action))
        self.assertEqual(dom.findtext("s:Header/wsa:Action", namespaces=Mex.NS), action)
        self.assertEqual(dom.findtext("s:Header/wsa:To", namespaces=Mex.NS), endpoint)
        self.assertEqual(dom.findtext(
            ".//wsp:AppliesTo/wsa:EndpointReference/wsa:Address", namespaces=Mex.NS),
            audience)

    def test_invalid_endpoints_are_rejected_before_post(self):
        for endpoint in (
                None, 42, b"https://adfs.example.test",
                "/adfs", "//adfs.example.test/adfs", "https:///adfs",
                "ftp://adfs.example.test/adfs", "https://adfs.example.test:bad/adfs",
                "https://[not-an-ip]/adfs",
                "https://adfs|invalid.example.test/adfs", "https://-adfs.example.test/adfs",
                "https://adfs..example.test/adfs", "https://[::1]invalid/adfs",
                "https://adfs.example.test/\ufffe", "https://adfs.example.test/\uffff",
                "https://adfs.example.test/\ud800", "https://adfs.example.test/\udfff",
                "https://adfs.example.test/adfs/%ZZ", "https://adfs.example.test/adfs/%2",
                "https://adfs.example.test/adfs?key=%", "https://adfs.example.test/adfs?key=%20%2G",
                "https://user:password@adfs.example.test/adfs",
                "https://@adfs.example.test/adfs",
                "https://adfs.example.test/adfs#", "https://adfs.example.test/adfs#fragment",
                "https://adfs.example.test/adfs\\path", " https://adfs.example.test/adfs",
                "https://adfs.example.test/ad fs", "https://adfs.example.test/ad\u00a0fs",
                "https://adfs.example.test/ad\tfs", "https://adfs.example.test/ad\nfs",
                "https://adfs.example.test/ad\x00fs", "https://adfs.example.test/ad\x7ffs",
                "https://adfs.example.test/ad\x9ffs"):
            with self.subTest(endpoint=endpoint):
                http_client = Mock(spec=HttpClient)
                with self.assertRaisesRegex(ValueError, "WsTrust endpoint address"):
                    send_request("user", "password", "urn:audience", endpoint, Mex.ACTION_13, http_client)
                http_client.post.assert_not_called()

    def test_valid_endpoint_hosts(self):
        for host in ("adfs", "adfs-1.example.test.", "m\u00fcnchen.example.test",
                     "192.0.2.1:8443", "[2001:db8::1]"):
            with self.subTest(host=host):
                client = Mock(spec=HttpClient)
                client.post.return_value = SimpleNamespace(status_code=302)
                with self.assertRaisesRegex(RuntimeError, "redirect"):
                    send_request("user", "password", "urn:audience",
                        "https://%s/adfs" % host, Mex.ACTION_13, client)
                client.post.assert_called_once()

    def test_post_preserves_endpoint_and_action_and_disables_redirects(self):
        with open(os.path.join(os.path.dirname(__file__), "rst_response.xml")) as f:
            response_body = f.read()
        for path, action, expected_action in (
                ("adfs/services/trust/13/usernamemixed", None, Mex.ACTION_13),
                ("adfs/services/trust/2005/usernamemixed", None, Mex.ACTION_2005),
                ("adfs/endpoint%2f%3A%25", Mex.ACTION_13, Mex.ACTION_13)):
            with self.subTest(path=path, action=action):
                endpoint = "https://[2001:db8::1]:8443/" + path + "?first=one%20two&second=2"
                http_client = Mock(spec=HttpClient)
                http_client.post.return_value = SimpleNamespace(status_code=200, text=response_body)
                result = send_request("user", "password", "urn:audience", endpoint, action,
                    http_client, allow_redirects=True, timeout=10)
                self.assertEqual(result["type"], SAML_TOKEN_TYPE_V1)
                http_client.post.assert_called_once()
                args, kwargs = http_client.post.call_args
                self.assertEqual(args, (endpoint,))
                self.assertEqual(kwargs["headers"]["SOAPAction"], expected_action)
                self.assertIs(kwargs["allow_redirects"], False)
                self.assertEqual(kwargs["timeout"], 10)
                dom = ET.fromstring(kwargs["data"])
                self.assertEqual(dom.findtext("s:Header/wsa:Action", namespaces=Mex.NS),
                    expected_action)
                self.assertEqual(dom.findtext("s:Header/wsa:To", namespaces=Mex.NS), endpoint)

    @patch("msal.wstrust_request.parse_response")
    def test_redirects_are_rejected_without_parsing_the_response(self, parse):
        for status in (302, 307, 308):
            with self.subTest(status=status):
                http_client = Mock(spec=HttpClient)
                http_client.post.return_value = SimpleNamespace(status_code=status, text="")
                with self.assertRaisesRegex(RuntimeError, "redirect .*%d" % status):
                    send_request("user", "password", "urn:audience",
                        "https://adfs.example.test/adfs", Mex.ACTION_13, http_client)
                http_client.post.assert_called_once()
                self.assertIs(http_client.post.call_args.kwargs["allow_redirects"], False)
                parse.assert_not_called()

    def _transport_response(self, url):
        if url == self._REDIRECT_ENDPOINT:
            return 307, {"Location": self._FAULT_ENDPOINT}, ""
        return 500, {}, self._SOAP_FAULT

    def _assert_redirect_and_soap_fault(self, client, calls):
        client = ThrottledHttpClient(client)
        with self.assertRaisesRegex(RuntimeError, r"redirect \(HTTP 307\)"):
            send_request("user", "password", "urn:audience", self._REDIRECT_ENDPOINT,
                Mex.ACTION_13, client, allow_redirects=True, follow_redirects=True)
        self.assertEqual(calls, [("POST", self._REDIRECT_ENDPOINT)])

        with self.assertRaisesRegex(
                RuntimeError, "error in RSTR: .*Credentials rejected.*RequestFailed"):
            send_request("user", "password", "urn:audience", self._FAULT_ENDPOINT,
                Mex.ACTION_13, client)
        self.assertEqual(calls, [
            ("POST", self._REDIRECT_ENDPOINT), ("POST", self._FAULT_ENDPOINT)])

    def test_requests_redirect_and_soap_fault_through_wrapper(self):
        calls = []

        def send(request, **kwargs):
            calls.append((request.method, request.url))
            status, headers, body = self._transport_response(request.url)
            response = requests.Response()
            response.status_code = status
            response.headers.update(headers)
            response._content = body.encode()
            response.url = request.url
            response.request = request
            return response

        with requests.Session() as client:
            with patch.object(client.get_adapter(self._REDIRECT_ENDPOINT), "send", send):
                self._assert_redirect_and_soap_fault(client, calls)

    def test_httpx_redirect_and_soap_fault_through_wrapper(self):
        try:
            import httpx
        except ImportError:
            self.skipTest("HTTPX is not installed")
        calls = []

        def send(request):
            url = str(request.url)
            calls.append((request.method, url))
            status, headers, body = self._transport_response(url)
            return httpx.Response(status, headers=headers, text=body)

        with httpx.Client(follow_redirects=True, transport=httpx.MockTransport(send)) as client:
            self._assert_redirect_and_soap_fault(client, calls)

    def test_forwarding_adapter_declares_redirect_option(self):
        calls = []

        class Adapter:
            msal_redirect_option = "follow_redirects"

            def post(self, url, **kwargs):
                calls.append(kwargs)
                return SimpleNamespace(status_code=307, text="", headers={})

        with self.assertRaisesRegex(RuntimeError, "redirect"):
            send_request("user", "password", "urn:audience", self._REDIRECT_ENDPOINT,
                Mex.ACTION_13, ThrottledHttpClient(Adapter()), follow_redirects=True)
        self.assertEqual(len(calls), 1)
        self.assertIs(calls[0]["follow_redirects"], False)
        self.assertNotIn("allow_redirects", calls[0])

    def test_invalid_redirect_option_is_rejected_before_post(self):
        client = Mock(spec=HttpClient)
        client.msal_redirect_option = "unknown"
        with self.assertRaisesRegex(ValueError, "msal_redirect_option"):
            send_request("user", "password", "urn:audience", self._REDIRECT_ENDPOINT,
                Mex.ACTION_13, ThrottledHttpClient(client))
        client.post.assert_not_called()

    def test_httpx_style_post_error_is_not_retried_through_wrapper(self):
        attempts = []

        class Client:
            def post(self, url, *, data, headers, follow_redirects=True):
                attempts.append(follow_redirects)
                raise TypeError("transport failed")

        with self.assertRaisesRegex(TypeError, "transport failed"):
            send_request("user", "password", "urn:audience", self._REDIRECT_ENDPOINT,
                Mex.ACTION_13, ThrottledHttpClient(Client()))
        self.assertEqual(attempts, [False])

