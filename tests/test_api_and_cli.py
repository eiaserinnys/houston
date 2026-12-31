import json

from houston.cli import main
from houston.client import HoustonClient


def test_api(api, monkeypatch, capsys):
    h = {"Authorization": "Bearer " + api.tokens["admin"]}
    assert (
        api.get(
            "/v1/status", headers=h | {"X-Houston-Client-Version": "0.0.1"}
        ).status_code
        == 400
    )
    linode = api.get("/v1/linode/status", headers=h).json()
    assert linode["phase"] == 2 and linode["configured"] is False

    def send(self, req):
        assert req.get_header("X-houston-client-version")
        return api.request(
            req.get_method(),
            req.full_url.split("example.com")[1],
            content=req.data,
            headers=dict(req.header_items()),
        ).json()

    monkeypatch.setattr(HoustonClient, "send", send)
    monkeypatch.setenv("HOUSTON_URL", "https://example.com")
    monkeypatch.setenv("HOUSTON_TOKEN", api.tokens["admin"])
    for cmd in [
        "token gen",
        "status",
        "audit",
        "runpod acquire",
        "runpod list",
        "runpod balance",
        "linode status",
        "linode list",
        "linode plan",
        "linode drift --skip-ssh",
        "linode scale-eval --queued 0",
    ]:
        main(cmd.split())
        assert json.loads(capsys.readouterr().out) is not None
