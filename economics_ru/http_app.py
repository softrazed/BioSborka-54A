"""Local, stateless web demonstration and JSON API."""

import json
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIServer, make_server

from .io import EXAMPLE_IDS, PACKAGE_DIR, read_json
from .model import InputError, calculate
from .research import research


MAX_REQUEST_BYTES = 256_000
STATIC_ROUTES = {
    "/": ("web/index.html", "text/html"),
    "/model.css": ("web/model.css", "text/css"),
    "/model.js": ("web/model.js", "text/javascript"),
    "/api/v1/input.schema.json": ("contracts/input.schema.json", "application/schema+json"),
    "/api/v1/result.schema.json": ("contracts/result.schema.json", "application/schema+json"),
    "/api/v1/research/request.schema.json": ("contracts/research-request.schema.json", "application/schema+json"),
    "/api/v1/research/response.schema.json": ("contracts/research-response.schema.json", "application/schema+json"),
    "/api/v1/research/examples/rucaparib": ("examples/rucaparib-research.json", "application/json"),
    "/api/v1/research/examples/rucaparib-response": ("examples/rucaparib-research-response.json", "application/json"),
}
POST_ROUTES = {"/api/v1/calculate": calculate, "/api/v1/research": research}


class LocalServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


def response(start_response, status, data, content_type="application/json", *, head=False, allow=None):
    if not isinstance(data, bytes):
        data = json.dumps(data, ensure_ascii=False).encode("utf-8")
    headers = [
        ("Content-Type", f"{content_type}; charset=utf-8"),
        ("Content-Length", str(len(data))),
        ("Cache-Control", "no-store"),
        ("X-Content-Type-Options", "nosniff"),
        ("Content-Security-Policy", "default-src 'self'; object-src 'none'; base-uri 'none'"),
    ]
    if allow:
        headers.append(("Allow", allow))
    start_response(status, headers)
    return [b"" if head else data]


def handle_json_post(environ, start_response, action):
    content_type = environ.get("CONTENT_TYPE", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        return response(start_response, "415 Unsupported Media Type",
                        {"error": "Используйте Content-Type: application/json."})
    try:
        length = int(environ.get("CONTENT_LENGTH") or "0")
    except ValueError:
        length = -1
    if length > MAX_REQUEST_BYTES:
        return response(start_response, "413 Content Too Large", {"error": "Запрос слишком большой."})
    if length <= 0:
        return response(start_response, "400 Bad Request", {"error": "Пустой запрос или неверный размер."})
    try:
        payload = read_json(environ["wsgi.input"].read(length))
    except (ValueError, RecursionError):
        return response(start_response, "400 Bad Request", {"error": "Некорректный JSON."})
    try:
        result = action(payload)
    except InputError as error:
        return response(start_response, "422 Unprocessable Content",
                        {"error": str(error), "fields": error.fields})
    return response(start_response, "200 OK", result)


def application(environ, start_response):
    path = environ.get("PATH_INFO", "")
    method = environ.get("REQUEST_METHOD", "GET")
    if path in POST_ROUTES:
        if method == "POST":
            return handle_json_post(environ, start_response, POST_ROUTES[path])
        return response(start_response, "405 Method Not Allowed", {"error": "Используйте POST."},
                        head=method == "HEAD", allow="POST")

    static = STATIC_ROUTES.get(path)
    prefix = "/api/v1/examples/"
    if path.startswith(prefix) and path.removeprefix(prefix) in EXAMPLE_IDS:
        static = (f"examples/{path.removeprefix(prefix)}.json", "application/json")
    if static:
        if method not in ("GET", "HEAD"):
            return response(start_response, "405 Method Not Allowed", {"error": "Используйте GET."},
                            allow="GET, HEAD")
        filename, content_type = static
        data = (PACKAGE_DIR / filename).read_bytes()
        return response(start_response, "200 OK", data, content_type, head=method == "HEAD")
    return response(start_response, "404 Not Found", {"error": "Путь не найден."}, head=method == "HEAD")


def serve(port):
    with make_server("127.0.0.1", port, application, server_class=LocalServer) as server:
        print(f"Экономическая модель РФ · http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
