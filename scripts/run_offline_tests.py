"""Run the suite without external socket access or real credentials."""
import ipaddress
import os
from pathlib import Path
import socket
import sys

import pytest

os.environ["PYTHON_DOTENV_DISABLED"] = "1"
os.environ["DEEPSEEK_API_KEY"] = "offline-placeholder"
os.environ["STREAMLIT_BROWSER_GATHER_USAGE_STATS"] = "false"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

def local(host):
    if host in (None, "localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except (TypeError, ValueError):
        return False

def guard(function):
    def connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6) and not local(address[0]):
            raise AssertionError("External network disabled during tests")
        return function(sock, address)
    return connect

getaddrinfo = socket.getaddrinfo

def resolve(host, *args, **kwargs):
    if not local(host):
        raise AssertionError("External DNS disabled during tests")
    return getaddrinfo(host, *args, **kwargs)

socket.socket.connect = guard(socket.socket.connect)
socket.socket.connect_ex = guard(socket.socket.connect_ex)
socket.getaddrinfo = resolve

raise SystemExit(pytest.main(sys.argv[1:] or ["tests", "-q"]))
