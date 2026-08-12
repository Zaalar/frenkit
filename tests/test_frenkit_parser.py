from __future__ import annotations

import tempfile
import threading
import unittest
import json
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from selenium.common.exceptions import TimeoutException, WebDriverException

from frenkit_parser import (
    Application,
    CrawlStore,
    FrenkitClient,
    FrenkitFirefoxClient,
    Product,
    Proxy,
    ProxyHealthStore,
    ProxyPoolCoolingDownError,
    detect_protection_markers,
    extract_challenge_cookie,
    load_env_credentials,
    load_proxies,
    load_seed_json,
    parse_article_links,
    parse_product,
    proxy_subnet,
    select_safe_proxy_candidates,
)


SAMPLE_HTML = """
<!doctype html>
<html>
<head>
  <link rel="canonical"
        href="https://www.frenkit.es/es/catalogo/catalogo-online/eu/810001">
</head>
<body>
  <div class="c-product ">
    <div class="c-product__image">
      <img src="/img/new2.svg">
      <img src="/imgs/810001.jpg">
    </div>
    <div class="c-product__title">
      <div class="c-product__title__info">
        <div class="c-product__title__main">
          <h2 class="c-product__info__title__title">Guide Pin Kit</h2>
          <span class="c-product__info__title__id">810001</span>
        </div>
        D1: 10 H1=61,7 / H2=62
      </div>
      <div class="c-price"><span><n>11</n>,<d>65</d> €</span></div>
    </div>
  </div>
  <table>
    <tr aplicacion-id="1">
      <td label="Ømm">43</td>
      <td label="Vers">Lucas</td>
      <td label="Marca">NISSAN</td>
      <td label="Modelo">SERENA</td>
      <td label="Tipo">2.0</td>
      <td label="Fecha">1992->2001</td>
      <td label="Notas">ABS</td>
      <td><a href="/es/catalogo/catalogo-online/eu/243033">243033</a></td>
    </tr>
  </table>
</body>
</html>
"""


class ParserTests(unittest.TestCase):
    def test_firefox_rest_is_restored_before_browser_start(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            health = ProxyHealthStore(Path(directory) / "proxy_health.sqlite3")
            try:
                health.record(
                    Proxy("DIRECT", 0),
                    status="session_rest",
                    error="Лимит прямой Firefox-сессии",
                    cooldown_seconds=120,
                )
                client = FrenkitFirefoxClient(
                    profile_dir=Path(directory) / "profile",
                    firefox_binary=Path("firefox.exe"),
                    env_file=Path(".env"),
                    protection_dir=Path(directory) / "protection",
                    timeout=45,
                    request_interval=60,
                    request_jitter=30,
                    direct_request_limit=12,
                    direct_rest_seconds=3600,
                    health_store=health,
                    block_cooldown_seconds=86400,
                )

                with patch("frenkit_parser.time.sleep") as sleep:
                    client._wait_for_persisted_direct_cooldown()

                sleep.assert_called_once()
                self.assertGreaterEqual(sleep.call_args.args[0], 119)
            finally:
                health.close()

    def test_crawl_store_defer_does_not_consume_product_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = CrawlStore(Path(directory) / "state.sqlite3")
            try:
                store.add_articles(["122041"], discovered_from="test")
                self.assertEqual(
                    store.claim_next(max_attempts=3, limit=0),
                    (
                        "122041",
                        "https://www.frenkit.es/es/catalogo/catalogo-online/eu/122041",
                    ),
                )

                store.defer("122041", "temporary Firefox timeout")

                row = next(store.iter_articles())
                self.assertEqual(row["status"], "pending")
                self.assertEqual(row["attempts"], 0)
                self.assertEqual(row["error"], "temporary Firefox timeout")
            finally:
                store.close()

    def test_firefox_404_counts_toward_direct_rest_limit(self) -> None:
        target_url = (
            "https://www.frenkit.es/es/catalogo/catalogo-online/eu/missing"
        )
        client = FrenkitFirefoxClient(
            profile_dir=Path("profile"),
            firefox_binary=Path("firefox.exe"),
            env_file=Path(".env"),
            protection_dir=Path("protection"),
            timeout=45,
            request_interval=60,
            request_jitter=30,
            direct_request_limit=1,
            direct_rest_seconds=3600,
            health_store=None,
            block_cooldown_seconds=86400,
        )
        client._wait_before_request = lambda _url: None  # type: ignore[method-assign]
        client._load_page = lambda _url: (  # type: ignore[method-assign]
            "<html><body>Not found</body></html>",
            404,
            "Not found",
            target_url,
        )
        client._inspect_page = lambda *_args: None  # type: ignore[method-assign]

        with self.assertRaises(FileNotFoundError):
            client.fetch(target_url)

        self.assertEqual(client.successful_requests, 0)
        self.assertGreater(client.rest_until, 0)

    def test_firefox_dns_error_starts_safe_cooldown(self) -> None:
        target_url = (
            "https://www.frenkit.es/es/catalogo/catalogo-online/eu/119060"
        )

        class FakeDriver:
            def get(self, _url: str) -> None:
                raise WebDriverException(
                    "Reached error page: about:neterror?e=dnsNotFound"
                )

        client = FrenkitFirefoxClient(
            profile_dir=Path("profile"),
            firefox_binary=Path("firefox.exe"),
            env_file=Path(".env"),
            protection_dir=Path("protection"),
            timeout=45,
            request_interval=60,
            request_jitter=30,
            direct_request_limit=10,
            direct_rest_seconds=3600,
            health_store=None,
            block_cooldown_seconds=86400,
        )
        client.driver = FakeDriver()  # type: ignore[assignment]

        with self.assertRaises(ProxyPoolCoolingDownError) as context:
            client._load_page(target_url)

        self.assertEqual(context.exception.retry_after, 300)
        self.assertGreater(client.last_request_at, 0)

    def test_firefox_timeout_uses_already_loaded_dom(self) -> None:
        target_url = (
            "https://www.frenkit.es/es/catalogo/catalogo-online/eu/119047"
        )

        class FakeDriver:
            page_source = (
                "<html><body><div class='c-product'>119047</div>"
                + ("product " * 200)
                + "</body></html>"
            )
            current_url = target_url
            title = "Frenkit product"

            def get(self, _url: str) -> None:
                raise TimeoutException("page load timed out")

            def execute_script(self, script: str):
                if "responseStatus" in script:
                    return 200
                return None

        client = FrenkitFirefoxClient(
            profile_dir=Path("profile"),
            firefox_binary=Path("firefox.exe"),
            env_file=Path(".env"),
            protection_dir=Path("protection"),
            timeout=45,
            request_interval=60,
            request_jitter=30,
            direct_request_limit=10,
            direct_rest_seconds=3600,
            health_store=None,
            block_cooldown_seconds=86400,
        )
        client.driver = FakeDriver()  # type: ignore[assignment]

        html, status, title, current_url = client._load_page(target_url)

        self.assertIn("product", html)
        self.assertEqual(status, 200)
        self.assertEqual(title, "Frenkit product")
        self.assertEqual(current_url, target_url)
        self.assertGreater(client.last_request_at, 0)

    def test_firefox_timeout_with_incomplete_dom_starts_cooldown(self) -> None:
        target_url = (
            "https://www.frenkit.es/es/catalogo/catalogo-online/eu/115001"
        )

        class FakeDriver:
            page_source = "<html><body>" + ("loading " * 200) + "</body></html>"
            current_url = target_url
            title = "Loading"

            def get(self, _url: str) -> None:
                raise TimeoutException("page load timed out")

            def execute_script(self, _script: str):
                return None

        client = FrenkitFirefoxClient(
            profile_dir=Path("profile"),
            firefox_binary=Path("firefox.exe"),
            env_file=Path(".env"),
            protection_dir=Path("protection"),
            timeout=45,
            request_interval=60,
            request_jitter=30,
            direct_request_limit=10,
            direct_rest_seconds=3600,
            health_store=None,
            block_cooldown_seconds=86400,
        )
        client.driver = FakeDriver()  # type: ignore[assignment]

        with self.assertRaises(ProxyPoolCoolingDownError) as context:
            client._load_page(target_url)

        self.assertEqual(context.exception.retry_after, 300)
        self.assertGreater(client.last_request_at, 0)

    def test_load_env_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text(
                "email='user@example.com'\npassword=\"secret=value\"\n",
                encoding="utf-8",
            )
            self.assertEqual(
                load_env_credentials(path),
                ("user@example.com", "secret=value"),
            )

    def test_protection_detection_uses_visible_signals(self) -> None:
        normal_html = "<script>const cookieName = '__cf_bm';</script>"
        self.assertEqual(
            detect_protection_markers(
                "Catalogue Guide Pin Kit",
                normal_html,
                "Frenkit",
                200,
            ),
            [],
        )
        markers = detect_protection_markers(
            "Just a moment. Verify you are human.",
            "<div class='cf-turnstile'></div>",
            "Just a moment...",
            403,
        )
        self.assertIn("HTTP 403", markers)
        self.assertIn("Cloudflare challenge", markers)
        self.assertIn("Turnstile", markers)
        self.assertIn("CAPTCHA", markers)

    def test_extract_challenge_cookie(self) -> None:
        html = """
        <script>
          document.cookie = 'frenkit_challenge=token==with-padding; path=/';
        </script>
        """
        self.assertEqual(
            extract_challenge_cookie(html),
            ("frenkit_challenge", "token==with-padding"),
        )

    def test_parse_product(self) -> None:
        product = parse_product(
            SAMPLE_HTML,
            "https://www.frenkit.es/es/catalogo/catalogo-online/eu/810001",
        )
        self.assertIsNotNone(product)
        assert product is not None
        self.assertEqual(product.article, "810001")
        self.assertEqual(product.name, "Guide Pin Kit")
        self.assertEqual(product.characteristics["D1"], "10")
        self.assertEqual(product.characteristics["H1"], "61,7")
        self.assertEqual(product.characteristics["H2"], "62")
        self.assertEqual(
            product.image_urls,
            ["https://www.frenkit.es/imgs/810001.jpg"],
        )
        self.assertEqual(product.price, "11,65")
        self.assertEqual(product.currency, "EUR")
        self.assertEqual(product.related_articles, ["243033"])
        self.assertEqual(len(product.applications), 1)
        self.assertEqual(product.applications[0].brand, "NISSAN")

    def test_parse_article_links(self) -> None:
        html = """
        <a href="/es/catalogo/catalogo-online/eu/810001">one</a>
        <a href="https://www.frenkit.es/es/catalogo/catalogo-online/eu/P424801?x=1">two</a>
        <a href="/es/contacto">ignore</a>
        """
        self.assertEqual(parse_article_links(html), ["810001", "P424801"])

    def test_load_seed_json_from_product_catalog(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "catalog.json"
            path.write_text(
                json.dumps([{"article": "A1"}, {"article": "B2"}, "C3"]),
                encoding="utf-8",
            )
            self.assertEqual(load_seed_json(path), ["A1", "B2", "C3"])

    def test_sqlite_resume_queue(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite3"
            store = CrawlStore(path)
            store.add_articles(["A1"], "test", priority=100)
            claim = store.claim_next(max_attempts=2, limit=0)
            self.assertEqual(claim and claim[0], "A1")
            store.fail("A1", "temporary", max_attempts=2, retryable=True)
            claim = store.claim_next(max_attempts=2, limit=0)
            self.assertEqual(claim and claim[0], "A1")
            product = Product(
                article="A1",
                name="Test",
                characteristics={"D1": "10"},
                image_urls=["https://www.frenkit.es/imgs/A1.jpg"],
                applications=[Application(brand="TEST")],
                related_articles=["B2"],
                product_url="https://www.frenkit.es/es/catalogo/catalogo-online/eu/A1",
            )
            store.complete(product)
            self.assertEqual(store.status_counts().get("done"), 1)
            self.assertEqual(store.claimable_count(max_attempts=2), 1)
            self.assertEqual(
                list(store.iter_done_targets()),
                [
                    (
                        "A1",
                        "https://www.frenkit.es/es/catalogo/catalogo-online/eu/A1",
                    )
                ],
            )
            store.close()

            reopened = CrawlStore(path)
            products = list(reopened.iter_products())
            self.assertEqual([item.article for item in products], ["A1"])
            next_claim = reopened.claim_next(max_attempts=2, limit=0)
            self.assertEqual(next_claim and next_claim[0], "B2")
            reopened.close()

    def test_missing_product_is_not_claimed_again(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite3"
            store = CrawlStore(path)
            store.add_articles(["MISSING"], "test", priority=100)
            claim = store.claim_next(max_attempts=3, limit=0)
            self.assertEqual(claim and claim[0], "MISSING")
            store.fail(
                "MISSING",
                "HTTP 404",
                max_attempts=3,
                retryable=False,
                missing=True,
            )
            self.assertEqual(store.status_counts().get("missing"), 1)
            self.assertIsNone(store.claim_next(max_attempts=3, limit=0))
            store.close()

    def test_safe_proxy_selection_and_subnet_cooldown(self) -> None:
        proxies = [
            Proxy("132.255.134.10", 8000, "u", "p"),
            Proxy("132.255.134.11", 8000, "u", "p"),
            Proxy("181.177.100.10", 8000, "u", "p"),
        ]
        self.assertEqual(proxy_subnet(proxies[0]), "132.255.134.0/24")
        with tempfile.TemporaryDirectory() as directory:
            health = ProxyHealthStore(Path(directory) / "proxy-health.sqlite3")
            selected, skipped = select_safe_proxy_candidates(
                proxies,
                health,
                max_per_subnet=1,
            )
            self.assertEqual(
                [proxy.label for proxy in selected],
                ["132.255.134.10:8000", "181.177.100.10:8000"],
            )
            self.assertEqual(skipped, [])

            health.block_subnet(
                proxies[0],
                proxies,
                "HTTP 403 Frenkit",
                cooldown_seconds=3600,
            )
            selected, skipped = select_safe_proxy_candidates(
                proxies,
                health,
                max_per_subnet=1,
            )
            self.assertEqual(
                [proxy.label for proxy in selected],
                ["181.177.100.10:8000"],
            )
            self.assertEqual(len(skipped), 2)
            new_same_subnet = Proxy("132.255.134.99", 8000, "u2", "p2")
            selected, skipped = select_safe_proxy_candidates(
                [new_same_subnet],
                health,
                max_per_subnet=1,
            )
            self.assertEqual(selected, [])
            self.assertEqual(len(skipped), 1)
            self.assertGreater(
                health.next_available_seconds(
                    [new_same_subnet],
                    include_direct=False,
                ),
                0,
            )
            health.close()

    def test_authenticated_and_unauthenticated_proxy_formats(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "proxies.txt"
            path.write_text(
                "127.0.0.1:8000\n127.0.0.2:9000:user:password\n",
                encoding="utf-8",
            )
            proxies = load_proxies(path)
            self.assertEqual(len(proxies), 2)
            self.assertEqual(proxies[0].headers, {})
            self.assertIn("Proxy-Authorization", proxies[1].headers)


class ChallengeCookieTests(unittest.TestCase):
    def test_http_202_cookie_is_saved_and_request_is_repeated(self) -> None:
        request_cookies: list[dict[str, str]] = []

        class ChallengeHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                cookies = SimpleCookie()
                cookies.load(self.headers.get("Cookie", ""))
                received = {
                    name: morsel.value for name, morsel in cookies.items()
                }
                request_cookies.append(received)
                if received.get("frenkit_challenge") == "accepted":
                    status = 200
                    body = b"<html><body>final product content</body></html>"
                else:
                    status = 202
                    body = (
                        b"<html><script>"
                        b'document.cookie = "frenkit_challenge=accepted; path=/";'
                        b"</script></html>"
                    )
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), ChallengeHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        url = f"http://127.0.0.1:{port}/product"

        try:
            client = FrenkitClient(
                proxies=[],
                timeout=5,
                request_interval=0,
                request_jitter=0,
                global_request_interval=0,
                global_request_jitter=0,
                retries=1,
                quarantine_seconds=10,
                max_quarantine_seconds=10,
                direct_fallback=True,
                direct_request_interval=0,
                direct_request_jitter=0,
                direct_request_limit=10,
                direct_rest_seconds=60,
            )
            with client:
                html = client._single_request(client.states[0], url)
                self.assertIn("final product content", html)
                saved = client.states[0].session.cookies.get(
                    "frenkit_challenge"
                )
                self.assertEqual(saved, "accepted")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertEqual(
            request_cookies,
            [{}, {"frenkit_challenge": "accepted"}],
        )


if __name__ == "__main__":
    unittest.main()
