import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request


def probe():
    try:
        request = urllib.request.Request("http://127.0.0.1:8899/health")
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=5) as response:
            body = json.load(response)
            return response.status == 200 and body.get("status") == "ok", body.get("telegram", "unknown")
    except urllib.error.HTTPError as error:
        try:
            return False, json.load(error).get("telegram", "unhealthy")
        except (ValueError, OSError):
            return False, "unhealthy"
    except (OSError, ValueError):
        return False, "web_unreachable"


def stop_child(child):
    if child.poll() is not None:
        return
    try:
        os.killpg(child.pid, signal.SIGTERM)
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        os.killpg(child.pid, signal.SIGKILL)
        child.wait()
    except ProcessLookupError:
        child.wait()


def supervise(command, interval=30, grace=90, max_failures=3):
    stopping = threading.Event()
    previous = {}
    for signum in (signal.SIGTERM, signal.SIGINT):
        previous[signum] = signal.signal(signum, lambda *_: stopping.set())
    child = None
    try:
        child = subprocess.Popen(command, start_new_session=True)
        started = time.monotonic()
        failures = 0
        while not stopping.wait(1):
            code = child.poll()
            if code is not None:
                return code if code >= 0 else 1
            if time.monotonic() - started < grace:
                continue
            healthy, reason = probe()
            failures = 0 if healthy else failures + 1
            if not healthy:
                print(f"Runtime health failed ({failures}/{max_failures}): {reason}", flush=True)
            if failures >= max_failures:
                print("Runtime unhealthy; stopping container for automatic restart", flush=True)
                return 1
            if stopping.wait(interval):
                break
        return 0
    finally:
        if child is not None:
            stop_child(child)
        for signum, handler in previous.items():
            signal.signal(signum, handler)


if __name__ == "__main__":
    if sys.argv[1:] == ["check"]:
        healthy, reason = probe()
        print(reason)
        sys.exit(0 if healthy else 1)
    sys.exit(supervise(sys.argv[1:]))
