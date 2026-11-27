"""Servidor HTTP mínimo para ejecutar el worker de Celery como servicio web gratuito.

Render exige que un servicio web escuche en $PORT; este proceso responde 200 en cualquier
ruta (health check y "despertador") y no importa la aplicación, así que casi no usa memoria.
"""

import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"worker ok")

    do_HEAD = do_GET

    def log_message(self, *args) -> None:  # Silencia el log por petición.
        return


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "10000"))), Handler).serve_forever()
