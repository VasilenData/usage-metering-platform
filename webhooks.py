"""Signed webhooks for statement changes.

* Signing follows the Standard Webhooks spec (https://www.standardwebhooks.com/): headers ``webhook-id``,
  ``webhook-timestamp`` and ``webhook-signature: v1,<base64 HMAC-SHA256>`` over ``id.timestamp.body``, with a
  ``whsec_`` secret. Receivers can use this module's ``verify`` or any Standard Webhooks library.
* Delivery is at least once. A message keeps its ``webhook-id`` across retries and redeliveries, so a
  receiver deduplicates on it.
* Destinations are customer-supplied URLs, so every send is guarded: https on port 443 only, no credentials in
  the URL, every resolved address must be public, the connection goes to the address that was checked (no second
  DNS lookup), redirects are not followed, and time and response size are capped.
"""

import base64
import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import random
import secrets
import socket
import ssl
import threading
import time
from datetime import UTC, datetime
from urllib.parse import urlsplit

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

logger = logging.getLogger("meter.webhooks")

TOLERANCE_SECONDS = 300
# Delay after failed attempt n (1-based), before jitter. Attempt 8 is the last: about 3.7 hours in all.
RETRY_SCHEDULE = (10, 30, 120, 600, 1800, 3600, 7200)
MAX_ATTEMPTS = 8
JITTER = 0.2
CONNECT_TIMEOUT = 3.0
TOTAL_TIMEOUT = 5.0
MAX_RESPONSE_BYTES = 4096
MAX_ENDPOINTS = 3
USER_AGENT = "Meterwork-Webhooks/1.0 (+https://github.com/VasilenData/usage-metering-platform)"
EVENT_TYPES = ("statement.published", "statement.revised", "webhook.test")
BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa", ".lan", ".corp")


class InvalidSignature(ValueError):
    """The message is not authentic, not fresh, or not a Standard Webhooks message."""


class UnsafeDestination(ValueError):
    """The URL or the address it resolves to is not an allowed public https destination."""


def new_secret():
    return "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode()


def new_endpoint_id():
    return "we_" + secrets.token_hex(16)


def new_message_id():
    return "msg_" + secrets.token_hex(16)


def encode_body(payload):
    """The exact bytes that are signed and sent: stable across retries, whatever order jsonb returns."""
    return json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode()


def _key(secret):
    if not isinstance(secret, str) or not secret.startswith("whsec_"):
        raise ValueError("Webhook secrets start with whsec_")
    return base64.b64decode(secret[6:], validate=True)


def sign(secret, msg_id, timestamp, body):
    mac = hmac.new(_key(secret), f"{msg_id}.{timestamp}.".encode() + body, hashlib.sha256).digest()
    return "v1," + base64.b64encode(mac).decode()


def headers_for(secret, msg_id, body, *, now=None):
    timestamp = str(int(time.time() if now is None else now))
    return {
        "webhook-id": msg_id,
        "webhook-timestamp": timestamp,
        "webhook-signature": sign(secret, msg_id, timestamp, body),
    }


def verify(secret, headers, body, *, now=None, tolerance=TOLERANCE_SECONDS):
    """Receiver side: return the parsed body, or raise InvalidSignature.

    ``headers`` is any mapping of header names to values (names are matched case-insensitively). Pass the raw
    request body bytes, not re-serialized JSON. Deduplicate on the returned ``webhook-id`` header yourself.
    """
    lowered = {str(k).lower(): v for k, v in dict(headers).items()}
    msg_id = lowered.get("webhook-id")
    stamp = lowered.get("webhook-timestamp")
    signatures = lowered.get("webhook-signature")
    if not msg_id or not stamp or not signatures:
        raise InvalidSignature("Missing webhook-id, webhook-timestamp or webhook-signature")
    if not stamp.isdigit():
        raise InvalidSignature("webhook-timestamp is not whole seconds")
    current = int(time.time() if now is None else now)
    if int(stamp) < current - tolerance:
        raise InvalidSignature("webhook-timestamp is too old; possible replay")
    if int(stamp) > current + tolerance:
        raise InvalidSignature("webhook-timestamp is too far in the future")
    if isinstance(body, str):
        body = body.encode()
    expected = sign(secret, msg_id, stamp, body).split(",", 1)[1]
    for candidate in signatures.split(" "):
        version, _, value = candidate.partition(",")
        if version == "v1" and hmac.compare_digest(value.encode(), expected.encode()):
            return json.loads(body)
    raise InvalidSignature("No signature matches this secret and body")


def _public(address):
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def check_url(url, *, allow_private=False):
    """Static checks, before any DNS lookup. Returns (host, port, path)."""
    if not isinstance(url, str) or not 12 <= len(url) <= 512:
        raise UnsafeDestination("Use an https URL of at most 512 characters")
    if any(ord(ch) < 33 or ord(ch) == 127 for ch in url):
        raise UnsafeDestination("The URL contains spaces or control characters")
    try:
        parts = urlsplit(url)
    except ValueError as error:  # e.g. an unbalanced "[" in the host, which urlsplit rejects itself
        raise UnsafeDestination("The URL is not valid") from error
    if parts.scheme != "https":
        raise UnsafeDestination("Webhook URLs must use https")
    if parts.username is not None or parts.password is not None:
        raise UnsafeDestination("Credentials in the URL are not allowed")
    try:
        port = parts.port or 443
    except ValueError as error:
        raise UnsafeDestination("The URL has an invalid port") from error
    host = (parts.hostname or "").rstrip(".")
    if not host:
        raise UnsafeDestination("The URL has no host")
    if not allow_private:
        if port != 443:
            raise UnsafeDestination("Webhook URLs must use the default https port 443")
        if host == "localhost" or host.endswith(BLOCKED_SUFFIXES) or "." not in host:
            raise UnsafeDestination("The host must be a public DNS name or address")
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            literal = None
        if literal is not None and not _public(host):
            raise UnsafeDestination("The address is not public")
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    return host, port, path


def resolve(host, port, *, resolver=socket.getaddrinfo, allow_private=False):
    """Resolve once and return the address to connect to. Every resolved address must be public."""
    try:
        infos = resolver(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as error:
        raise UnsafeDestination(f"Cannot resolve {host}") from error
    addresses = sorted({info[4][0] for info in infos}, key=lambda a: (":" in a, a))
    if not addresses:
        raise UnsafeDestination(f"Cannot resolve {host}")
    if not allow_private:
        for address in addresses:
            if not _public(address):
                raise UnsafeDestination(f"{host} resolves to a non-public address")
    return addresses[0]


def deliver(
    url,
    headers,
    body,
    *,
    resolver=socket.getaddrinfo,
    ssl_context=None,
    allow_private=False,
    connect_timeout=CONNECT_TIMEOUT,
    total_timeout=TOTAL_TIMEOUT,
):
    """POST once. Returns the HTTP status; raises UnsafeDestination or OSError (including timeouts)."""
    host, port, path = check_url(url, allow_private=allow_private)
    address = resolve(host, port, resolver=resolver, allow_private=allow_private)
    context = ssl_context or ssl.create_default_context()
    raw = socket.create_connection((address, port), timeout=connect_timeout)
    # One hard deadline for the whole exchange, so a slow-dripping receiver cannot hold the dispatcher. The
    # watchdog must close the socket in use: wrapping in TLS detaches the raw socket, so track the live one.
    live = [raw]
    fired = threading.Event()

    def expire():
        fired.set()
        _shutdown(live[0])

    watchdog = threading.Timer(total_timeout, expire)
    watchdog.daemon = True
    watchdog.start()
    try:
        tls = context.wrap_socket(raw, server_hostname=host, do_handshake_on_connect=False)
        live[0] = tls
        tls.settimeout(connect_timeout)
        tls.do_handshake()
        tls.settimeout(total_timeout)
        connection = http.client.HTTPSConnection(host, port, context=context, timeout=total_timeout)
        connection.sock = tls
        connection.request(
            "POST",
            path,
            body=body,
            headers={**headers, "content-type": "application/json", "user-agent": USER_AGENT},
        )
        response = connection.getresponse()
        response.read(MAX_RESPONSE_BYTES)  # status is what matters; never read an unbounded body
        return response.status
    except (OSError, http.client.HTTPException) as error:
        if fired.is_set():
            raise TimeoutError(f"exceeded the {total_timeout:g} s total limit") from error
        raise
    finally:
        watchdog.cancel()
        _shutdown(live[0])
        live[0].close()
        raw.close()


def _shutdown(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def describe_failure(error):
    if isinstance(error, UnsafeDestination):
        return f"blocked: {error}"
    if isinstance(error, ssl.SSLCertVerificationError):
        return "TLS certificate check failed"
    if isinstance(error, TimeoutError | socket.timeout):
        return f"timed out (limit {TOTAL_TIMEOUT:g} s)"
    if isinstance(error, ConnectionRefusedError):
        return "connection refused"
    return f"{type(error).__name__}: {error}"[:300]


def outcome_error(status):
    if 200 <= status <= 299:
        return None
    if 300 <= status <= 399:
        return f"HTTP {status}: redirects are not followed"
    return f"HTTP {status}"


# --- Enqueueing, inside the caller's transaction -------------------------------------------------------------


def enqueue(conn, tenant_id, event_type, data, *, endpoint_id=None):
    """Write one outbox row per endpoint in the caller's open transaction. Returns the message id or None."""
    if event_type not in EVENT_TYPES:
        raise ValueError("Unknown webhook event type")
    if endpoint_id is None:
        endpoints = [
            row["id"] for row in conn.execute("SELECT id FROM webhook_endpoints ORDER BY id").fetchall()
        ]
    else:
        endpoints = [endpoint_id]
    if not endpoints:
        return None
    msg_id = new_message_id()
    payload = {
        "type": event_type,
        "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "data": data,
    }
    for endpoint in endpoints:
        conn.execute(
            "INSERT INTO webhook_outbox(tenant_id,event_id,endpoint_id,event_type,payload) VALUES(%s,%s,%s,%s,%s)",
            (tenant_id, msg_id, endpoint, event_type, Jsonb(payload)),
        )
    return msg_id


def statement_event(conn, tenant_id, statement):
    """Called by Store.publish after it inserts a new statement revision, before commit."""
    previous = None
    if statement["revision"] > 1:
        previous = conn.execute(
            "SELECT revision,(document->>'amount_microusd')::bigint AS amount_microusd FROM statements "
            "WHERE month=%s AND revision=%s",
            (statement["month"], statement["revision"] - 1),
        ).fetchone()
    data = {
        "statement_id": statement["id"],
        "month": statement["month"],
        "revision": statement["revision"],
        "amount_microusd": statement["amount_microusd"],
        "total_units": statement["total_units"],
        "currency": statement["currency"],
        "content_sha256": statement["content_sha256"],
        "known_at": statement["known_at"],
        "previous_revision": previous["revision"] if previous else None,
        "change_microusd": statement["amount_microusd"] - previous["amount_microusd"] if previous else None,
    }
    event = "statement.revised" if previous else "statement.published"
    return enqueue(conn, tenant_id, event, data)


# --- Dispatcher ----------------------------------------------------------------------------------------------

DISPATCH_FUNCTIONS = {
    ("claim_deliveries", "23 23"),
    ("finish_delivery", "25 25 25 25 1184 23 23 25 701"),
}


def verify_dispatch_role(conn):
    """Refuse to run unless the dispatcher login can do exactly two things: claim and finish deliveries."""
    role = conn.execute(
        "SELECT current_user AS name,rolsuper,rolcreatedb,rolcreaterole,rolbypassrls,rolreplication "
        "FROM pg_roles WHERE rolname=current_user"
    ).fetchone()
    if role["name"] != "meter_dispatch" or any(
        role[k] for k in ("rolsuper", "rolcreatedb", "rolcreaterole", "rolbypassrls", "rolreplication")
    ):
        raise ValueError("The dispatcher requires the dedicated restricted meter_dispatch login")
    if conn.execute(
        "SELECT 1 FROM pg_auth_members WHERE member=(SELECT oid FROM pg_roles WHERE rolname=current_user)"
    ).fetchone():
        raise ValueError("The dispatcher login must not inherit or assume another role")
    tables = conn.execute(
        "SELECT count(*) AS n FROM pg_class c WHERE c.relnamespace IN ('public'::regnamespace,'meter_api'::regnamespace) "
        "AND c.relkind IN ('r','p','v','m') AND (has_table_privilege(current_user,c.oid,'SELECT') "
        "OR has_table_privilege(current_user,c.oid,'INSERT') OR has_table_privilege(current_user,c.oid,'UPDATE') "
        "OR has_table_privilege(current_user,c.oid,'DELETE'))"
    ).fetchone()["n"]
    if tables:
        raise ValueError("The dispatcher login must not have direct table access")
    functions = conn.execute(
        "SELECT p.proname,p.proargtypes::text AS arguments FROM pg_proc p WHERE p.pronamespace='meter_api'::regnamespace "
        "AND has_function_privilege(current_user,p.oid,'EXECUTE')"
    ).fetchall()
    if {(f["proname"], f["arguments"]) for f in functions} != DISPATCH_FUNCTIONS:
        raise ValueError("The dispatcher login must execute exactly the claim and finish functions")


class Dispatcher:
    """Claims due deliveries, sends them signed, and records each result. Safe to run in several processes."""

    def __init__(
        self,
        database_url,
        *,
        schedule=RETRY_SCHEDULE,
        jitter=JITTER,
        lease_seconds=30,
        batch=10,
        idle_seconds=10.0,
        send=deliver,
        rng=random.random,
        after_send=None,
        verify_role=True,
    ):
        self.database_url = database_url
        self.schedule = tuple(schedule)
        self.jitter = jitter
        self.lease_seconds = lease_seconds
        self.batch = batch
        self.idle_seconds = idle_seconds
        self.send = send
        self.rng = rng
        self.after_send = after_send  # test hook: runs after a send, before its result is recorded
        self.verify_role = verify_role
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = None
        self.stats = {"claimed": 0, "delivered": 0, "retry": 0, "dead": 0, "lost_lease": 0, "errors": 0}

    def connect(self):
        conn = psycopg.connect(
            self.database_url,
            row_factory=dict_row,
            connect_timeout=10,
            options="-c statement_timeout=5000 -c lock_timeout=2000",
        )
        if self.verify_role:
            verify_dispatch_role(conn)
            conn.commit()
            self.verify_role = False
        return conn

    def retry_delay(self, attempt):
        base = self.schedule[min(attempt, len(self.schedule)) - 1]
        return base * (1 - self.jitter + 2 * self.jitter * self.rng())

    def run_once(self):
        """One claim-send-record cycle. Returns how many deliveries were claimed."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM meter_api.claim_deliveries(%s,%s)", (self.batch, self.lease_seconds)
            ).fetchall()
            conn.commit()
            self.stats["claimed"] += len(rows)
            for row in rows:
                body = encode_body(row["payload"])
                started = datetime.now(UTC)
                clock = time.perf_counter()
                status, error = None, None
                try:
                    status = self.send(row["url"], headers_for(row["secret"], row["event_id"], body), body)
                    error = outcome_error(status)
                except (OSError, UnsafeDestination, http.client.HTTPException) as failure:
                    error = describe_failure(failure)
                duration = int((time.perf_counter() - clock) * 1000)
                if self.after_send:
                    self.after_send(row, status)
                result = conn.execute(
                    "SELECT meter_api.finish_delivery(%s,%s,%s,%s,%s,%s,%s,%s,%s) AS outcome",
                    (
                        row["tenant_id"],
                        row["event_id"],
                        row["endpoint_id"],
                        row["lease_token"],
                        started,
                        duration,
                        status,
                        error,
                        self.retry_delay(row["attempt"]),
                    ),
                ).fetchone()["outcome"]
                conn.commit()
                self.stats["lost_lease" if result is None else result] += 1
            return len(rows)

    def wake(self):
        self._wake.set()

    def _loop(self):
        while not self._stop.is_set():
            try:
                claimed = self.run_once()
            except Exception:  # keep the loop alive; the outbox keeps the work
                self.stats["errors"] += 1
                logger.exception("Webhook dispatch cycle failed")
                claimed = 0
            if claimed < self.batch:
                self._wake.wait(self.idle_seconds)
                self._wake.clear()

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="webhook-dispatcher", daemon=True)
            self._thread.start()
        return self

    def stop(self, timeout=10):
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None
