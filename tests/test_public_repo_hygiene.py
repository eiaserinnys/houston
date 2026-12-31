import ipaddress
import re
import subprocess
from pathlib import Path


def test_files():
    for path in subprocess.check_output(["git", "ls-files", "-z"], text=True).split(
        "\0"
    )[:-1]:
        if not Path(path).exists():
            continue
        data = Path(path).read_text()
        assert not re.search(r"(?:rpa|hst)_|[-]{5}BEGIN .*PRIVATE KEY", data), path
        assert not re.search(
            r"(?:LINODE_TOKEN|LINODE_API_KEY)\s*[=:]\s*['\"]?[A-Za-z0-9_-]{20,}",
            data,
        ), path
        for email in re.findall(r"[\w.+-]+@([\w.-]+\.[a-zA-Z]+)", data):
            assert email in ("example.com", "users.noreply.github.com")
        for ip in re.findall(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", data):
            assert not ipaddress.ip_address(ip).is_global, path
