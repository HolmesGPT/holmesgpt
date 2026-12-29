"""A running server uses a new certificate once it is written, without a restart."""

import datetime
import socket
import ssl
from pathlib import Path
from threading import Thread
from typing import Optional, Tuple

import pytest
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from holmes.utils.tls_reload import run_server

CertAndKey = Tuple[x509.Certificate, ec.EllipticCurvePrivateKey]


def issue(name: str, ca: Optional[CertAndKey] = None) -> CertAndKey:
    """A certificate signed by `ca`, or a self-signed CA certificate without one."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(ca[0].subject if ca else subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=ca is None, path_length=None), critical=True)
        .sign(ca[1] if ca else key, hashes.SHA256())
    )
    return cert, key


def cert_pem(pair: CertAndKey) -> bytes:
    return pair[0].public_bytes(serialization.Encoding.PEM)


def key_pem(pair: CertAndKey) -> bytes:
    return pair[1].private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )


async def ok_app(scope, receive, send):
    if scope["type"] == "http":
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"2")]})
        await send({"type": "http.response.body", "body": b"ok"})


def served_certificate(address: Tuple[str, int], client: Path) -> str:
    """Make a request with this client certificate; the name on the server's certificate."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.load_cert_chain(client)
    with context.wrap_socket(socket.create_connection(address, timeout=10)) as connection:
        connection.sendall(b"GET / HTTP/1.1\r\nHost: holmes\r\nConnection: close\r\n\r\n")
        # Under TLS 1.3 a refused client certificate shows on the first read.
        if not connection.recv(1024):
            raise ConnectionError("closed by the server")
        der = connection.getpeercert(binary_form=True)
    assert der
    return x509.load_der_x509_certificate(der).subject.rfc4514_string()


def test_new_certificate_is_served_without_a_restart(tmp_path):
    client_ca, first, second = issue("client-ca"), issue("first"), issue("second")
    known_client, other_client = tmp_path / "known.pem", tmp_path / "other.pem"
    for path, ca in ((known_client, client_ca), (other_client, issue("other-ca"))):
        client = issue("client", ca)
        path.write_bytes(cert_pem(client) + key_pem(client))
    cert_file, key_file, ca_file = (tmp_path / n for n in ("tls.crt", "tls.key", "ca.crt"))
    cert_file.write_bytes(cert_pem(first))
    key_file.write_bytes(key_pem(first))
    ca_file.write_bytes(cert_pem(client_ca))

    with socket.create_server(("127.0.0.1", 0)) as listener:
        address = listener.getsockname()
        config = uvicorn.Config(
            ok_app,
            fd=listener.fileno(),
            ssl_certfile=str(cert_file),
            ssl_keyfile=str(key_file),
            ssl_ca_certs=str(ca_file),
            ssl_cert_reqs=ssl.CERT_REQUIRED,
            limit_max_requests=3,  # one per successful request below, so the server then exits
        )
        thread = Thread(target=run_server, args=(config,), daemon=True)
        thread.start()

        assert served_certificate(address, known_client) == "CN=first"

        # Half of a change: this certificate does not belong to the key next to it.
        cert_file.write_bytes(cert_pem(second))
        assert served_certificate(address, known_client) == "CN=first"

        key_file.write_bytes(key_pem(second))
        with pytest.raises((ssl.SSLError, ConnectionError)):
            served_certificate(address, other_client)
        assert served_certificate(address, known_client) == "CN=second"

        thread.join(timeout=10)
        assert not thread.is_alive()
