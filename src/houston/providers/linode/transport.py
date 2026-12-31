import asyncio
from typing import Protocol


class TransportError(Exception):
    pass


class TransportProtocol(Protocol):
    async def run(self, node, script: str) -> str: ...


class SSHTransport:
    def __init__(self, cfg):
        self.cfg = cfg

    def _command(self, node):
        host = node.ssh_alias or node.host
        if not host:
            raise TransportError("missing_host")
        cfg = self.cfg
        args = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            f"StrictHostKeyChecking={cfg.strict_host_key_checking}",
            "-o",
            f"ConnectTimeout={cfg.connect_timeout}",
            "-p",
            str(cfg.port),
            "-l",
            cfg.user,
        ]
        if cfg.key_path:
            args += ["-i", cfg.key_path]
        if cfg.known_hosts_path:
            args += ["-o", f"UserKnownHostsFile={cfg.known_hosts_path}"]
        args += ["--", host, "bash", "-s"]
        return args

    async def run(self, node, script: str) -> str:
        args = self._command(node)
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as error:
            raise TransportError(str(error)) from error
        stdout, stderr = await proc.communicate(script.encode())
        if proc.returncode != 0:
            raise TransportError(
                f"ssh exited {proc.returncode}: {stderr.decode(errors='replace')[:200]}"
            )
        return stdout.decode()
