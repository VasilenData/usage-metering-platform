"""Webhook signing, destination guards and delivery, without a database.

Signing is checked against the reference Standard Webhooks library, so a receiver using any compliant library
accepts these messages. Delivery runs against a real local TLS server with certificates from trustme.
"""

import http.server
import socket
import ssl
import threading
import time
from datetime import UTC, datetime
from functools import partial

import pytest
import trustme
from standardwebhooks.webhooks import Webhook, WebhookVerificationError

import webhooks

SECRET = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
BODY = webhooks.encode_body(
    {"type": "statement.published", "data": {"month": "2026-10", "amount_microusd": 4200}}
)


def test_signature_matches_the_reference_library_both_ways():
    stamp = 1767000000
    ours = webhooks.sign(SECRET, "msg_1", str(stamp), BODY)
    reference = Webhook(SECRET).sign("msg_1", datetime.fromtimestamp(stamp, UTC), BODY)
    assert ours == reference
    # Messages we send verify with the reference receiver...
    headers = webhooks.headers_for(SECRET, "msg_2", BODY)
    assert Webhook(SECRET).verify(BODY, headers)["data"]["month"] == "2026-10"
    # ...and our receiver accepts what the reference library signs.
    now = int(time.time())
    signed = Webhook(SECRET).sign("msg_3", datetime.fromtimestamp(now, UTC), BODY)
    theirs = {"Webhook-Id": "msg_3", "Webhook-Timestamp": str(now), "Webhook-Signature": signed}
    assert webhooks.verify(SECRET, theirs, BODY)["type"] == "statement.published"


def test_fixed_vector_matches_the_reference_node_library():
    # Same value from the standardwebhooks npm package 1.4.2 (see tests/test_webhook_signature.mjs).
    assert (
        webhooks.sign(SECRET, "msg_x", "1767000000", b'{"a":1}')
        == "v1,J0+ochz1qNF8eyhl/ow6SGR2AHHYnnpMVKA+bF93HN4="
    )


def test_tampering_wrong_secret_and_replays_are_rejected_by_both_implementations():
    now = 1767000000
    headers = webhooks.headers_for(SECRET, "msg_9", BODY, now=now)
    assert webhooks.verify(SECRET, headers, BODY, now=now)
    cases = {
        "body": (headers, BODY.replace(b"4200", b"4201"), now),
        "secret": (headers, BODY, now),
        "old": (headers, BODY, now + webhooks.TOLERANCE_SECONDS + 1),
        "future": (headers, BODY, now - webhooks.TOLERANCE_SECONDS - 1),
        "id": ({**headers, "webhook-id": "msg_other"}, BODY, now),
        "missing": ({k: v for k, v in headers.items() if k != "webhook-signature"}, BODY, now),
        "not-seconds": ({**headers, "webhook-timestamp": "1767000000.5"}, BODY, now),
    }
    other = webhooks.new_secret()
    for name, (sent, body, clock) in cases.items():
        with pytest.raises(webhooks.InvalidSignature):
            webhooks.verify(other if name == "secret" else SECRET, sent, body, now=clock)
    with pytest.raises(WebhookVerificationError):
        Webhook(SECRET).verify(BODY.replace(b"4200", b"4201"), webhooks.headers_for(SECRET, "msg_9", BODY))


def test_rotation_accepts_any_listed_v1_signature_and_ignores_other_versions():
    now = 1767000000
    headers = webhooks.headers_for(SECRET, "msg_r", BODY, now=now)
    old = webhooks.sign(webhooks.new_secret(), "msg_r", str(now), BODY)
    rotated = {**headers, "webhook-signature": f"{old} {headers['webhook-signature']}"}
    assert webhooks.verify(SECRET, rotated, BODY, now=now)
    value = headers["webhook-signature"].split(",", 1)[1]
    with pytest.raises(webhooks.InvalidSignature):
        webhooks.verify(SECRET, {**headers, "webhook-signature": f"v2,{value}"}, BODY, now=now)


def test_body_encoding_is_stable_whatever_the_key_order():
    assert webhooks.encode_body({"b": 1, "a": {"d": 2, "c": "é"}}) == webhooks.encode_body(
        {"a": {"c": "é", "d": 2}, "b": 1}
    )
    assert webhooks.encode_body({"a": 1}) == b'{"a":1}'


def test_generated_identifiers_match_the_database_formats():
    import re

    assert re.fullmatch(r"whsec_[A-Za-z0-9+/]{43}=", webhooks.new_secret())
    assert re.fullmatch(r"we_[0-9a-f]{32}", webhooks.new_endpoint_id())
    assert re.fullmatch(r"msg_[0-9a-f]{32}", webhooks.new_message_id())


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/hook",
        "https://user:pass@example.com/hook",
        "https://example.com:8443/hook",
        "https://localhost/hook",
        "https://printer.local/hook",
        "https://metadata.internal/hook",
        "https://intranet/hook",
        "https://127.0.0.1/hook",
        "https://10.1.2.3/hook",
        "https://192.168.0.10/hook",
        "https://169.254.169.254/latest/meta-data",
        "https://100.64.0.1/hook",
        "https://0.0.0.0/hook",
        "https://[::1]/hook",
        "https://[::ffff:127.0.0.1]/hook",
        "https://[fd00::1]/hook",
        "https://exa mple.com/hook",
        "https://example.com/\nhook",
        "ftp://example.com/hook",
        "https://example.com:99999/hook",
        "https://[abc/hook",  # found by Schemathesis: urlsplit raised its own ValueError
        "https://example.com]/hook",
    ],
)
def test_unsafe_urls_are_refused_before_any_lookup(url):
    with pytest.raises(webhooks.UnsafeDestination):
        webhooks.check_url(url)


def test_public_https_urls_are_accepted():
    assert webhooks.check_url("https://hooks.example.com/meterwork?team=1") == (
        "hooks.example.com",
        443,
        "/meterwork?team=1",
    )
    assert webhooks.check_url("https://93.184.215.14/hook")[0] == "93.184.215.14"


def stub(*addresses):
    def resolver(host, port, type=0):
        if not addresses:
            raise socket.gaierror("no such host")
        return [(socket.AF_INET6 if ":" in a else socket.AF_INET, type, 6, "", (a, port)) for a in addresses]

    return resolver


def test_every_resolved_address_must_be_public():
    assert webhooks.resolve("hooks.example.com", 443, resolver=stub("93.184.215.14")) == "93.184.215.14"
    # One private answer among public ones is enough to refuse (DNS rebinding and split answers).
    for private in ("127.0.0.1", "10.0.0.7", "169.254.169.254", "fe80::1%eth0", "::ffff:10.0.0.1"):
        with pytest.raises(webhooks.UnsafeDestination):
            webhooks.resolve("hooks.example.com", 443, resolver=stub("93.184.215.14", private))
    with pytest.raises(webhooks.UnsafeDestination):
        webhooks.resolve("missing.example.com", 443, resolver=stub())


def test_retry_schedule_and_jitter_bounds():
    low = webhooks.Dispatcher("postgresql://unused", rng=lambda: 0.0, verify_role=False)
    high = webhooks.Dispatcher("postgresql://unused", rng=lambda: 1.0, verify_role=False)
    for attempt, base in enumerate(webhooks.RETRY_SCHEDULE, start=1):
        assert low.retry_delay(attempt) == pytest.approx(base * 0.8)
        assert high.retry_delay(attempt) == pytest.approx(base * 1.2)
    assert high.retry_delay(50) == pytest.approx(7200 * 1.2)  # capped at the last step
    assert len(webhooks.RETRY_SCHEDULE) == webhooks.MAX_ATTEMPTS - 1
    assert sum(webhooks.RETRY_SCHEDULE) == 13360  # about 3.7 hours from first to last attempt


def test_failure_descriptions_are_short_and_specific():
    assert webhooks.outcome_error(204) is None
    assert webhooks.outcome_error(301) == "HTTP 301: redirects are not followed"
    assert webhooks.outcome_error(503) == "HTTP 503"
    assert webhooks.describe_failure(webhooks.UnsafeDestination("x")) == "blocked: x"
    assert webhooks.describe_failure(TimeoutError()).startswith("timed out")
    assert webhooks.describe_failure(ConnectionRefusedError()) == "connection refused"


# --- Real TLS receiver --------------------------------------------------------------------------------------


class Receiver(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("content-length", "0"))
        body = self.rfile.read(length)
        self.server.seen.append((self.path, dict(self.headers), body))
        mode = self.server.mode
        if mode == "redirect":
            self.send_response(302)
            self.send_header("location", "https://hooks.test/elsewhere")
            self.send_header("content-length", "0")
            self.end_headers()
        elif mode == "drip":
            self.wfile.write(b"HTTP/1.1 200 OK\r\n")
            for _ in range(40):
                self.wfile.write(b"x-wait: 1\r\n")
                self.wfile.flush()
                time.sleep(0.25)
        elif mode == "huge":
            self.send_response(200)
            self.send_header("content-length", str(2_000_000))
            self.end_headers()
            try:
                self.wfile.write(b"a" * 2_000_000)
            except OSError:
                pass
        else:
            self.send_response(204)
            self.end_headers()


@pytest.fixture
def receiver():
    ca = trustme.CA()
    server_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("hooks.test").configure_cert(server_context)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    server.daemon_threads = True
    server.socket = server_context.wrap_socket(server.socket, server_side=True)
    server.seen, server.mode = [], "ok"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client_context = ssl.create_default_context()
    ca.configure_trust(client_context)
    port = server.server_address[1]
    send = partial(
        webhooks.deliver, resolver=stub("127.0.0.1"), ssl_context=client_context, allow_private=True
    )
    try:
        yield server, f"https://hooks.test:{port}/meterwork", send, client_context
    finally:
        server.shutdown()
        server.server_close()


def test_signed_delivery_reaches_the_receiver_and_verifies(receiver):
    server, url, send, _ = receiver
    headers = webhooks.headers_for(SECRET, "msg_live", BODY)
    assert send(url, headers, BODY) == 204
    path, seen, body = server.seen[0]
    assert path == "/meterwork" and body == BODY
    assert seen["content-type"] == "application/json" and seen["user-agent"].startswith("Meterwork-Webhooks/")
    assert Webhook(SECRET).verify(body, seen)["data"]["amount_microusd"] == 4200


def test_redirects_are_reported_not_followed(receiver):
    server, url, send, _ = receiver
    server.mode = "redirect"
    assert send(url, webhooks.headers_for(SECRET, "msg_r", BODY), BODY) == 302
    assert len(server.seen) == 1


def test_slow_drip_receiver_hits_the_total_deadline(receiver):
    server, url, send, _ = receiver
    server.mode = "drip"
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        send(url, webhooks.headers_for(SECRET, "msg_d", BODY), BODY, total_timeout=1.0)
    # Each header line arrives well inside the per-read timeout; only the whole-exchange limit stops it.
    assert time.monotonic() - started < 3.0


def test_huge_response_body_is_not_read(receiver):
    server, url, send, _ = receiver
    server.mode = "huge"
    started = time.monotonic()
    assert send(url, webhooks.headers_for(SECRET, "msg_h", BODY), BODY) == 200
    assert time.monotonic() - started < 3.0


def test_certificate_must_match_the_host(receiver):
    server, url, _, context = receiver
    wrong = partial(webhooks.deliver, resolver=stub("127.0.0.1"), ssl_context=context, allow_private=True)
    with pytest.raises(ssl.SSLCertVerificationError) as caught:
        wrong(url.replace("hooks.test", "other.test"), {}, BODY)
    assert webhooks.describe_failure(caught.value) == "TLS certificate check failed"
    assert server.seen == []


def test_a_public_name_resolving_to_loopback_is_blocked_before_connecting(receiver):
    server, _, _, context = receiver
    with pytest.raises(webhooks.UnsafeDestination):
        webhooks.deliver(
            "https://hooks.example.com/meterwork", {}, BODY, resolver=stub("127.0.0.1"), ssl_context=context
        )
    assert server.seen == []
