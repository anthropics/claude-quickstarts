import os
import socket
from http.server import HTTPServer, SimpleHTTPRequestHandler


class HTTPServerV6(HTTPServer):
    address_family = socket.AF_INET6


def run_server():
    os.chdir(os.path.dirname(__file__) + "/static_content")
    address = os.environ.get("HTTP_SERVER_ADDRESS")
    if address:
        httpd = HTTPServer((address, 8080), SimpleHTTPRequestHandler)
    else:
        httpd = HTTPServerV6(("::", 8080), SimpleHTTPRequestHandler)
    print("Starting HTTP server on port 8080...")  # noqa: T201
    httpd.serve_forever()


if __name__ == "__main__":
    run_server()
