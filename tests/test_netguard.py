"""The SSRF guard: which addresses are refused, and that the check applies to the address connected to."""
import ipaddress
import socket
import threading
import unittest
from unittest import mock

from urllib3.connection import HTTPSConnection

import netguard
from netguard import BlockedAddress, create_connection, is_public_address
from parsers import FetchError, _check_url, _fetch, set_allowed_hosts, storefront_graphql


def public(ip):
    return is_public_address(ipaddress.ip_address(ip))


class AddressPolicyTest(unittest.TestCase):
    def test_refused(self):
        for ip in ("127.0.0.1", "127.255.255.255", "10.1.2.3", "172.16.0.1", "172.31.255.255", "192.168.1.1",
                   "169.254.169.254", "169.254.0.1", "100.64.0.1", "100.100.100.200",  # CGNAT, incl. Alibaba metadata
                   "0.0.0.0", "224.0.0.1", "239.255.255.255", "240.0.0.1", "255.255.255.255", "192.0.0.1",
                   "198.18.0.1", "192.0.2.1", "198.51.100.1", "203.0.113.1",
                   "::1", "::", "fe80::1", "fd00:ec2::254", "fc00::1", "ff02::1",
                   "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:169.254.169.254", "::ffff:192.168.0.1",
                   "64:ff9b::7f00:1", "2002:7f00:1::", "2001:0:4136:e378:8000:63bf:3fff:fdd2", "2001:db8::1"):
            self.assertFalse(public(ip), ip)

    def test_allowed(self):
        for ip in ("93.184.216.34", "8.8.8.8", "1.1.1.1", "2606:4700:4700::1111", "::ffff:8.8.8.8", "104.18.0.1"):
            self.assertTrue(public(ip), ip)


class _Guarded(unittest.TestCase):
    def setUp(self):
        netguard.set_guard(True)
        self.addCleanup(netguard.set_guard, False)

    @staticmethod
    def addrinfo(*ips):
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443)) for ip in ips]


class CreateConnectionTest(_Guarded):
    def test_loopback_is_refused_without_connecting(self):
        with mock.patch("socket.getaddrinfo", return_value=self.addrinfo("127.0.0.1")), \
                mock.patch("socket.socket") as sock, self.assertRaises(BlockedAddress):
            create_connection(("localhost", 80))
        sock.assert_not_called()  # not even a SYN to the refused address

    def test_every_forbidden_answer_is_refused(self):
        for ip in ("10.0.0.5", "169.254.169.254", "::1", "::ffff:10.0.0.5", "fd00:ec2::254"):
            with self.subTest(ip=ip), mock.patch("socket.getaddrinfo", return_value=self.addrinfo(ip)), \
                    mock.patch("socket.socket") as sock, self.assertRaises(BlockedAddress):
                create_connection(("evil.example", 80))
            sock.assert_not_called()

    def test_connects_to_the_validated_address_only(self):
        # A name that resolves to a private and a public address: only the public one is dialled.
        with mock.patch("socket.getaddrinfo", return_value=self.addrinfo("10.0.0.5", "93.184.216.34")), \
                mock.patch("socket.socket") as sock:
            create_connection(("rebind.example", 443))
        dialled = [c.args[0] for c in sock.return_value.connect.call_args_list]
        self.assertEqual(dialled, [("93.184.216.34", 443)])

    def test_resolution_happens_once_per_connection(self):
        # Check and connect use the same answer, so there is no second lookup to rebind.
        with mock.patch("socket.getaddrinfo", return_value=self.addrinfo("93.184.216.34")) as gai, \
                mock.patch("socket.socket"):
            create_connection(("a.example", 443))
        self.assertEqual(gai.call_count, 1)

    def test_guard_off_allows_loopback(self):
        netguard.set_guard(False)
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        self.addCleanup(server.close)
        sock = create_connection(("127.0.0.1", server.getsockname()[1]), 2)
        sock.close()

    def test_real_loopback_server_is_never_reached(self):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(5)
        self.addCleanup(server.close)
        accepted = []
        server.settimeout(0.5)

        def accept():
            try:
                accepted.append(server.accept())
            except TimeoutError:
                pass
        t = threading.Thread(target=accept)
        t.start()
        with self.assertRaises(BlockedAddress):
            create_connection(("127.0.0.1", server.getsockname()[1]), 2)
        t.join()
        self.assertEqual(accepted, [])


class RequestPathTest(_Guarded):
    """Through requests: the adapter really uses the guarded connection."""

    def test_http_get_to_loopback_is_refused(self):
        with mock.patch("socket.getaddrinfo", return_value=self.addrinfo("127.0.0.1")), \
                self.assertRaises(BlockedAddress):
            netguard.http_get("https://www.andymark.com/x", timeout=2)

    def test_http_post_to_metadata_address_is_refused(self):
        with mock.patch("socket.getaddrinfo", return_value=self.addrinfo("169.254.169.254")), \
                self.assertRaises(BlockedAddress):
            netguard.http_post("https://www.andymark.com/api", json={}, timeout=2)

    def test_proxy_environment_is_ignored(self):
        env = {"HTTPS_PROXY": "http://proxy.internal:3128", "HTTP_PROXY": "http://proxy.internal:3128",
               "ALL_PROXY": "http://proxy.internal:3128"}
        with mock.patch.dict("os.environ", env), \
                mock.patch("socket.getaddrinfo", return_value=self.addrinfo("127.0.0.1")) as gai, \
                self.assertRaises(BlockedAddress):
            netguard.http_get("https://www.andymark.com/x", timeout=2)
        self.assertEqual(gai.call_args.args[0], "www.andymark.com")  # resolved the store, not the proxy

    def test_session_does_not_trust_env(self):
        self.assertFalse(netguard._session().trust_env)

    def test_tls_still_verifies_and_sends_sni_for_the_hostname(self):
        # Only the socket is replaced: the TLS layer still gets the hostname (SNI, certificate check).
        conn = netguard._SecureConnection("www.andymark.com", 443)
        self.assertEqual(conn.host, "www.andymark.com")
        pool = netguard._SecurePool("www.andymark.com")
        self.assertIs(pool.ConnectionCls, netguard._SecureConnection)
        self.assertTrue(netguard._adapter.poolmanager.pool_classes_by_scheme["https"] is netguard._SecurePool)
        self.assertIs(netguard._SecureConnection.connect, HTTPSConnection.connect)  # TLS setup is urllib3's own


class HostAllowlistTest(unittest.TestCase):
    def tearDown(self):
        set_allowed_hosts(None)

    def test_exact_match_only(self):
        set_allowed_hosts({"www.andymark.com", "andymark.com"})
        _check_url("https://www.andymark.com/x")
        _check_url("https://andymark.com/x")
        for url in ("https://evil.andymark.com/", "https://a.b.andymark.com/", "https://andymark.com.evil.example/",
                    "https://notandymark.com/", "https://www.andymark.com@evil.example/",
                    "http://127.0.0.1/?h=www.andymark.com", "https://[::1]/", "ftp://www.andymark.com/",
                    "https://www.andymark.com:6379/", "http://www.andymark.com:8080/"):
            with self.assertRaises(FetchError, msg=url):
                _check_url(url)

    def test_default_ports_allowed(self):
        set_allowed_hosts({"www.andymark.com"})
        _check_url("https://www.andymark.com:443/x")
        _check_url("http://www.andymark.com:80/x")

    def test_redirect_to_subdomain_is_refused(self):
        set_allowed_hosts({"www.andymark.com"})
        with mock.patch("netguard.http_get") as get:
            get.return_value = mock.Mock(status_code=302, headers={"Location": "https://cdn.andymark.com/x"})
            with self.assertRaises(FetchError):
                _fetch("https://www.andymark.com/x")
        self.assertEqual(get.call_count, 1)

    def test_graphql_post_checks_the_host(self):
        set_allowed_hosts({"www.andymark.com"})
        with mock.patch("netguard.http_post") as post, self.assertRaises(FetchError):
            storefront_graphql("https://shop.internal", "query {}", {})
        post.assert_not_called()

    def test_generic_fallback_still_fetches_anywhere_without_a_policy(self):
        # pipe mode: no allowlist, no IP guard.
        set_allowed_hosts(None)
        self.assertFalse(netguard._guard_enabled)
        _check_url("http://anything.example/x")
        with mock.patch("netguard.http_get") as get:
            get.return_value = mock.Mock(status_code=200, headers={}, iter_content=lambda *_: iter([b"hi"]),
                                         raise_for_status=lambda: None)
            self.assertEqual(_fetch("http://anything.example/x")._content, b"hi")

    def test_allowlist_turns_the_ip_guard_on(self):
        set_allowed_hosts({"www.andymark.com"})
        self.assertTrue(netguard._guard_enabled)
        set_allowed_hosts(None)
        self.assertFalse(netguard._guard_enabled)


if __name__ == "__main__":
    unittest.main()
