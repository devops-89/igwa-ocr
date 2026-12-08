"""Bounded, reusable subprocesses for the official Vercel JavaScript SDK."""

import atexit
import json
import os
import subprocess
from pathlib import Path
from queue import Empty, LifoQueue, Queue
from threading import Thread


_SCRIPT = Path(__file__).with_name("sign.mjs")


def _spawn():
    # Exclude unrelated application secrets and SDK endpoint overrides.
    env = {name: value for name, value in os.environ.items()
           if name.upper() in ("PATH", "SYSTEMROOT", "WINDIR", "NODE_EXTRA_CA_CERTS")}
    return subprocess.Popen(
        ["node", str(_SCRIPT)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        encoding="utf-8", env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


class Signer:
    def __init__(self):
        self.process = None

    def close(self):
        process, self.process = self.process, None
        if process and process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
        if process:
            try:
                process.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                pass

    def exchange(self, payload):
        if self.process is None or self.process.poll() is not None:
            self.process = _spawn()
        process = self.process
        output = Queue(maxsize=1)

        def communicate():
            try:
                process.stdin.write(json.dumps(payload) + "\n")
                process.stdin.flush()
                output.put(json.loads(process.stdout.readline()))
            except (OSError, ValueError):
                output.put(None)

        try:
            Thread(target=communicate, daemon=True).start()
            signed = output.get(timeout=1.6)
        except (Empty, RuntimeError):
            signed = None
        if not isinstance(signed, dict):
            self.close()
            return {}
        return signed


_WORKERS = LifoQueue()
for _ in range(2):
    _worker = Signer()
    atexit.register(_worker.close)
    _WORKERS.put(_worker)


def sign_batch(payload):
    try:
        worker = _WORKERS.get_nowait()
    except Empty:
        return {}
    try:
        return worker.exchange(payload)
    except OSError:
        return {}
    finally:
        _WORKERS.put(worker)
