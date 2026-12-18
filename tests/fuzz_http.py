"""Coverage-guided fuzzing, with Atheris (Linux x86-64; CI runs it), of what the proxy does with raw
bytes from a client before anything can reach a back-end: check the request head for control
characters, parse it, decide whether to refuse it, and pick the model the body names. None of it may
raise, and the gate may only answer with its own status codes.

    pip install --require-hashes -r tests/requirements-atheris.txt
    python tests/fuzz_http.py tests/fuzz-corpus/http -max_total_time=60
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import atheris  # noqa: E402

with atheris.instrument_imports():
    import shuriken  # noqa: E402

MODELS = [
    {"id": "small", "backend": "oMLX", "bytes": 1, "state": "idle", "match": {"small", "small-model-mlx"}},
    {"id": "deepseek-test", "backend": "ds4", "bytes": 1, "state": "idle", "match": {"deepseek-test"}},
]


def gate(api_key, allowed):
    h = shuriken.Hub.__new__(shuriken.Hub)
    h.settings = shuriken.merged(shuriken.DEFAULTS, {
        "api_key": api_key, "allowed_origins": allowed, "route_contains": {"deepseek": "deepseek-test"}})
    h.models = lambda: MODELS
    return h


GATES = (gate("", []), gate("s3cret", ["moz-extension://allowed-id"]))


def TestOneInput(data):
    head, _, body = data.partition(b"\r\n\r\n")
    if shuriken.BAD_HEAD.search(head):
        return  # answered with a 400 before it's parsed
    method, path, hdrs = shuriken.parse_head(head + b"\r\n\r\n")
    try:
        req = json.loads(body or b"{}")
    except ValueError:
        req = None
    for h in GATES:
        refused = h.refuse(method, path, hdrs)
        assert refused is None or refused[0] in (401, 403, 404, 421), refused
        if isinstance(req, dict):
            found = h.find(req.get("model"))
            assert found is None or found in MODELS, found


if __name__ == "__main__":
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()
