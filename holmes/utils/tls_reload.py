import logging
import os
import ssl
from pathlib import Path
from typing import List, Optional, Tuple

import uvicorn
from uvicorn.config import create_ssl_context
from uvicorn.main import STARTUP_FAILURE


class TLSReloader:
    """Makes a uvicorn server use a new certificate and key once they are on disk.

    uvicorn reads them once, at startup, while cert-manager and similar tools
    replace them on their own schedule. The check runs at the start of each TLS
    handshake, so new connections get the new certificate and open ones are left
    alone.

    The client CA stays the one read at startup: a client resuming a TLS session
    is not checked again, so a new CA would apply to some clients only.
    """

    def __init__(self, config: uvicorn.Config):
        self._config = config
        # Taken before the files are read, so a change in between is seen as one.
        self._versions = self._file_versions()
        self._client_ca = (
            Path(config.ssl_ca_certs).read_text(encoding="ascii", errors="ignore")
            if config.ssl_ca_certs
            else None
        )
        config.load()
        assert config.ssl is not None
        # Not config.ssl, so that every connection uses the one client CA read above.
        self._context = self._load()
        config.ssl.sni_callback = self._on_handshake

    def _file_versions(self) -> List[Tuple[int, int, int]]:
        paths = (self._config.ssl_certfile, self._config.ssl_keyfile)
        stats = [os.stat(path) for path in paths if path]
        return [(s.st_ino, s.st_mtime_ns, s.st_size) for s in stats]

    def _on_handshake(
        self,
        connection: ssl.SSLObject,
        server_name: Optional[str],
        initial_context: ssl.SSLContext,
    ) -> None:
        try:
            versions = self._file_versions()
            if versions != self._versions:
                self._context = self._load()
                self._versions = versions
                logging.info("Loaded the new TLS certificate")
        except OSError as e:  # includes ssl.SSLError, such as a key not matching yet
            logging.error(
                f"Could not load the new TLS certificate, still using the previous one: {e}"
            )
        connection.context = self._context

    def _load(self) -> ssl.SSLContext:
        """A new context: a failed load into the current one would leave it unusable."""
        config = self._config
        assert config.ssl_certfile
        context = create_ssl_context(
            certfile=config.ssl_certfile,
            keyfile=config.ssl_keyfile,
            password=config.ssl_keyfile_password,
            ssl_version=config.ssl_version,
            cert_reqs=config.ssl_cert_reqs,
            ca_certs=None,
            ciphers=config.ssl_ciphers,
        )
        if self._client_ca:
            context.load_verify_locations(cadata=self._client_ca)
        return context


def run_server(config: uvicorn.Config) -> None:
    """uvicorn.run() for a config built by the caller, plus certificate reloading."""
    if config.is_ssl:
        TLSReloader(config)
    server = uvicorn.Server(config)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    if not server.started:
        raise SystemExit(STARTUP_FAILURE)
