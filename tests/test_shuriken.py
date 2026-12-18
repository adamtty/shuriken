"""Tests for shuriken.py. Run with: python3 -m unittest discover -s tests

Starts the real proxy on spare ports with HOME pointed at a temp dir, a throwaway ds4 checkout
whose ds4-server is tests/fake-ds4-server, and tests/fake-omlx-server as the oMLX back-end, so
nothing touches the real settings, token, log or models.
"""
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PROXY = os.path.join(HERE, "..", "shuriken.py")
BASE = 18030
OMLX_PORT = 18039
KEY = "omlx-test-key"


def ram():
    return int(subprocess.run(["/usr/sbin/sysctl", "-n", "hw.memsize"], capture_output=True, text=True).stdout)


def port_open(port):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
    except OSError:
        return False
    return True


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        home = os.path.join(self.tmp, "home")
        ds4 = os.path.join(self.tmp, "ds4")
        os.makedirs(os.path.join(ds4, "gguf"))
        os.makedirs(os.path.join(home, ".omlx"))
        shutil.copy(os.path.join(HERE, "fake-ds4-server"), os.path.join(ds4, "ds4-server"))
        with open(os.path.join(ds4, "gguf", "DeepSeek-V4-Flash-Test.gguf"), "wb") as f:
            f.write(b"\0" * 1024)
        with open(os.path.join(home, ".omlx", "settings.json"), "w") as f:
            json.dump({"auth": {"api_key": KEY}}, f)
        self.state = os.path.join(home, ".local/share/shuriken")
        os.makedirs(self.state)
        with open(os.path.join(self.state, "settings.json"), "w") as f:
            json.dump({"route_contains": {"deepseek": "deepseek-test"},
                       "allowed_origins": ["chrome-extension://allowedid"], "backends": [
                {"name": "oMLX", "type": "omlx", "url": "http://127.0.0.1:%d" % OMLX_PORT},
                {"name": "ds4", "type": "ds4", "aliases": {"DeepSeek-V4-Flash-Test.gguf": "deepseek-test"}},
            ]}, f)
        self.omlx_log = os.path.join(self.tmp, "omlx.log")
        # "big" doesn't fit in RAM next to anything else; "small" does
        self.omlx = subprocess.Popen([sys.executable, os.path.join(HERE, "fake-omlx-server"), str(OMLX_PORT), KEY,
                                      str(int(ram() * 0.85)), self.omlx_log])
        env = dict(os.environ, HOME=home, DS4_DIR=ds4, SHURIKEN_BASE_PORT=str(BASE))
        self.log = open(os.path.join(self.tmp, "proxy.log"), "w+")
        self.proc = subprocess.Popen([sys.executable, "-I", PROXY], env=env, stdout=self.log, stderr=subprocess.STDOUT)
        self.token_path = os.path.join(self.state, "token")
        for _ in range(75):
            if os.path.isfile(self.token_path) and port_open(BASE) and port_open(BASE + 1) and port_open(OMLX_PORT):
                break
            time.sleep(0.2)
        else:
            self.fail("proxy didn't start:\n" + self.output())

    def tearDown(self):
        self.proc.terminate()
        self.proc.wait(30)
        self.omlx.terminate()
        self.omlx.wait(10)
        self.log.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def output(self):
        self.log.seek(0)
        return self.log.read()

    def raw(self, method, path, headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", BASE, timeout=60)
        conn.request(method, path, body=body, headers=dict({"Host": "127.0.0.1:%d" % BASE}, **(headers or {})))
        r = conn.getresponse()
        data = r.read()
        conn.close()
        return r.status, json.loads(data or b"{}")

    def chat(self, model, headers=None):
        body = json.dumps({"model": model, "messages": [{"role": "user", "content": "ping"}]}).encode()
        code, reply = self.raw("POST", "/v1/chat/completions", dict({"Content-Type": "application/json"},
                                                                    **(headers or {})), body)
        content = reply["choices"][0]["message"]["content"] if code == 200 else reply
        return code, content

    def control(self, method, path, body=None):
        with open(self.token_path) as f:
            token = f.read().strip()
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (BASE + 1, path), method=method,
                                     headers={"X-Token": token},
                                     data=json.dumps(body or {}).encode() if method == "POST" else None)
        return json.load(urllib.request.urlopen(req, timeout=30))

    def states(self):
        return {m["id"]: m["state"] for m in self.control("GET", "/status")["models"]}


class Routing(Fixture):
    def test_models_from_every_backend(self):
        code, body = self.raw("GET", "/v1/models")
        self.assertEqual(code, 200)
        self.assertEqual({m["id"]: m["owned_by"] for m in body["data"]},
                         {"shuriken": "shuriken/current: big", "big": "shuriken/oMLX", "small": "shuriken/oMLX",
                          "deepseek-test": "shuriken/ds4"})

    def test_routes_by_model_and_adds_omlx_key(self):
        self.assertEqual(self.chat("small"), (200, "omlx Small-Model-MLX"))
        # the client sent no key (or a wrong one): shuriken uses oMLX's own
        self.assertEqual(self.chat("Small-Model-MLX", {"Authorization": "Bearer wrong"}), (200, "omlx Small-Model-MLX"))
        self.assertEqual(self.chat("deepseek-test"), (200, "pong"), self.output())
        with open(self.omlx_log) as f:
            chats = [ln for ln in f if ln.startswith("POST /v1/chat")]
        self.assertEqual(len(chats), 2)
        self.assertTrue(all("auth=Bearer %s" % KEY in ln for ln in chats))

    def test_current_alias_follows_the_menu(self):
        code, body = self.raw("GET", "/v1/models")
        self.assertEqual(body["data"][0]["id"], "shuriken")
        # nothing picked yet: the first model
        self.assertEqual(self.chat("shuriken"), (200, "omlx Big-Model-MLX"))
        self.control("POST", "/settings", {"current": "small"})
        self.assertEqual(self.chat("shuriken"), (200, "omlx Small-Model-MLX"))
        self.control("POST", "/settings", {"current": "deepseek-test"})
        self.assertEqual(self.chat("shuriken"), (200, "pong"))
        self.assertEqual(self.control("GET", "/status")["current"], "deepseek-test")

    def test_route_contains_catches_client_names(self):
        self.assertEqual(self.chat("deepseek-chat"), (200, "pong"))

    def test_unknown_model_is_404_and_loads_nothing(self):
        code, err = self.chat("gpt-4o")
        self.assertEqual(code, 404)
        self.assertIn("deepseek-test", err["error"]["message"])
        self.assertFalse(port_open(BASE + 2))

    def test_keepalive_requests_are_each_routed(self):
        # two requests on one client connection must not both go to the first back-end
        conn = http.client.HTTPConnection("127.0.0.1", BASE, timeout=60)
        for model, want in (("small", "omlx Small-Model-MLX"), ("deepseek-test", "pong")):
            try:
                conn.request("POST", "/v1/chat/completions", body=json.dumps({"model": model}),
                             headers={"Content-Type": "application/json"})
                r = conn.getresponse()
            except (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError):
                conn.close()
                conn = http.client.HTTPConnection("127.0.0.1", BASE, timeout=60)
                conn.request("POST", "/v1/chat/completions", body=json.dumps({"model": model}),
                             headers={"Content-Type": "application/json"})
                r = conn.getresponse()
            self.assertEqual(json.loads(r.read())["choices"][0]["message"]["content"], want)
        conn.close()

    def test_browser_requests_are_refused(self):
        self.assertEqual(self.chat("small", {"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.chat("small", {"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.chat("small", {"Host": "evil.example"})[0], 421)
        code, err = self.chat("small", {"Origin": "chrome-extension://someoneelse"})
        self.assertEqual(code, 403)
        self.assertIn("'chrome-extension://someoneelse' isn't in allowed_origins", err["error"]["message"])
        self.assertEqual(self.states()["small"], "idle")

    def test_an_allowed_origin_gets_through(self):
        self.assertEqual(self.chat("small", {"Origin": "chrome-extension://allowedid",
                                             "Sec-Fetch-Site": "cross-site"})[0], 200)

    def send_raw(self, data):
        s = socket.create_connection(("127.0.0.1", BASE), timeout=30)
        try:
            s.sendall(data)
            reply = b""
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                reply += chunk
        except OSError:
            pass
        finally:
            s.close()
        return reply

    def test_control_characters_in_the_head_are_refused(self):
        # a bare LF would let a client slip a header (or a whole request) past the gate
        for head in (b"POST /v1/chat/completions\nX-Smuggled: 1 HTTP/1.1\r\n",
                     b"POST /v1/chat/completions HTTP/1.1\r\nX-A: 1\nX-B: 2\r\n",
                     b"POST /v1/chat/completions HTTP/1.1\r\nX-A: 1\rX-B: 2\r\n",
                     b"POST /v1/chat/completions HTTP/1.1\r\nX-A: \x00\r\n"):
            body = json.dumps({"model": "small"}).encode()
            reply = self.send_raw(head + b"Host: 127.0.0.1\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
            self.assertTrue(reply.startswith(b"HTTP/1.1 400 "), (head, reply[:60]))
        self.assertEqual(self.states()["small"], "idle")

    def test_nothing_after_the_body_reaches_the_backend(self):
        body = json.dumps({"model": "small"}).encode()
        first = b"POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: %d\r\n\r\n" % len(body)
        second = b"POST /v1/models/Big-Model-MLX/load HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 0\r\n\r\n"
        reply = self.send_raw(first + body + second)
        self.assertIn(b"omlx Small-Model-MLX", reply)
        time.sleep(0.5)
        with open(self.omlx_log) as f:
            self.assertNotIn("/load", f.read())
        self.assertEqual(self.states()["big"], "idle")

    def test_odd_model_values_get_an_answer(self):
        for model in (5, None, ["small"], {"id": "small"}):
            body = json.dumps({"model": model}).encode()
            code, reply = self.raw("POST", "/v1/chat/completions", {"Content-Type": "application/json"}, body)
            self.assertEqual(code, 404, (model, reply))
        code, _ = self.raw("POST", "/v1/chat/completions", {"Content-Type": "application/json"}, b"[1, 2]")
        self.assertEqual(code, 400)

    def test_control_needs_token(self):
        req = urllib.request.Request("http://127.0.0.1:%d/status" % (BASE + 1), headers={"X-Token": "wrong"})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(e.exception.code, 403)


class AddedServers(Fixture):
    LAN_PORT = OMLX_PORT - 1

    def setUp(self):
        super().setUp()
        self.lan_log = os.path.join(self.tmp, "lan.log")
        self.lan = subprocess.Popen([sys.executable, os.path.join(HERE, "fake-omlx-server"), str(self.LAN_PORT),
                                     "lan-key", str(1 << 30), self.lan_log, "lan-"])
        for _ in range(50):
            if port_open(self.LAN_PORT):
                break
            time.sleep(0.1)

    def tearDown(self):
        self.lan.terminate()
        self.lan.wait(10)
        super().tearDown()

    def add(self, **cfg):
        try:
            return 200, self.control("POST", "/backends/add", cfg)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def test_add_route_and_remove(self):
        url = "http://127.0.0.1:%d/api/v1" % self.LAN_PORT
        # it must answer before it's added
        code, err = self.add(name="LAN box", url=url, api_key="wrong")
        self.assertEqual(code, 400)
        self.assertIn("401", err["error"])
        self.assertEqual(self.add(name="LAN box", url="ftp://x")[0], 400)
        self.assertEqual(self.add(name="ds4", url=url, api_key="lan-key")[0], 400)  # name taken

        code, st = self.add(name="LAN box", url=url, api_key="lan-key", only="lan-small")
        self.assertEqual(code, 200)
        self.assertEqual([m["id"] for m in st["models"] if m["backend"] == "LAN box"], ["lan-small"])
        self.assertEqual(self.chat("lan-small"), (200, "omlx Small-Model-MLX"))
        with open(self.lan_log) as f:
            self.assertIn("POST /v1/chat/completions auth=Bearer lan-key", f.read())  # /api prefix kept
        with open(os.path.join(self.state, "settings.json")) as f:
            self.assertIn("LAN box", f.read())

        with self.assertRaises(urllib.error.HTTPError):
            self.control("POST", "/backends/remove", {"name": "ds4"})  # built in
        st = self.control("POST", "/backends/remove", {"name": "LAN box"})
        self.assertNotIn("LAN box", [b["name"] for b in st["backends"]])
        self.assertEqual(self.chat("lan-small")[0], 404)


class Memory(Fixture):
    def test_big_models_on_different_backends_take_turns(self):
        self.assertEqual(self.chat("big"), (200, "omlx Big-Model-MLX"))
        self.assertEqual(self.states()["big"], "ready")
        # ds4 next to an 85%-of-RAM model won't fit: oMLX's model is unloaded first
        self.assertEqual(self.chat("deepseek-test"), (200, "pong"))
        self.assertEqual(self.states(), {"big": "idle", "small": "idle", "deepseek-test": "ready"})
        # and back: ds4 is stopped for the big one
        self.assertEqual(self.chat("big"), (200, "omlx Big-Model-MLX"))
        self.assertEqual(self.states(), {"big": "ready", "small": "idle", "deepseek-test": "idle"})
        self.assertFalse(port_open(BASE + 2), "ds4-server still running")

    def test_small_models_share(self):
        self.assertEqual(self.chat("deepseek-test")[0], 200)
        self.assertEqual(self.chat("small")[0], 200)
        self.assertEqual(self.states(), {"big": "idle", "small": "ready", "deepseek-test": "ready"})

    def test_streaming_reply_counts_as_busy(self):
        # while a reply streams (server talking, client silent) the model must not look idle,
        # or the idle timer could unload it mid-answer
        body = json.dumps({"model": "small", "stream": True}).encode()
        req = urllib.request.Request("http://127.0.0.1:%d/v1/chat/completions" % BASE, data=body,
                                     headers={"Content-Type": "application/json"})
        got = {}
        t = threading.Thread(target=lambda: got.update(text=urllib.request.urlopen(req, timeout=30).read()))
        t.start()
        time.sleep(1.5)
        small = next(m for m in self.control("GET", "/status")["models"] if m["id"] == "small")
        self.assertEqual((small["busy"], small["unload_in"]), (True, None))
        t.join(30)
        self.assertIn(b"[DONE]", got["text"])
        small = next(m for m in self.control("GET", "/status")["models"] if m["id"] == "small")
        self.assertFalse(small["busy"])
        self.assertIsNotNone(small["unload_in"])

    def test_replies_are_measured(self):
        self.assertEqual(self.chat("small")[0], 200)
        last = next(m for m in self.control("GET", "/status")["models"] if m["id"] == "small")["last"]
        self.assertEqual((last["prompt_tokens"], last["completion_tokens"], last["estimated"]), (3, 2, False))
        # streamed: shuriken asks for usage, so the counts are exact; ~3 s for 10 tokens
        body = json.dumps({"model": "shuriken", "stream": True}).encode()
        self.control("POST", "/settings", {"current": "small"})
        req = urllib.request.Request("http://127.0.0.1:%d/v1/chat/completions" % BASE, data=body,
                                     headers={"Content-Type": "application/json"})
        self.assertIn(b'"usage"', urllib.request.urlopen(req, timeout=30).read())
        st = self.control("GET", "/status")
        last = next(m for m in st["models"] if m["id"] == "small")["last"]
        self.assertEqual((last["completion_tokens"], last["estimated"]), (10, False))
        self.assertLess(last["ttft"], 1)
        self.assertGreater(last["gen_tps"], 2)
        self.assertLess(last["gen_tps"], 6)
        self.assertEqual([r["model"] for r in st["recent"]], ["small", "small"])
        # the first request loaded the model, so its wait isn't a prompt speed
        self.assertEqual([r["cold"] for r in st["recent"]], [False, True])
        self.assertIsNone(st["recent"][1]["prefill_tps"])

    def test_menu_load_unload_and_pin(self):
        self.assertEqual(self.control("POST", "/load", {"model": "small"})["models"][1]["state"], "ready")
        st = self.control("POST", "/settings", {"pin": {"model": "small", "on": True}})
        small = next(m for m in st["models"] if m["id"] == "small")
        self.assertEqual((small["pinned"], small["unload_in"]), (True, None))
        self.control("POST", "/unload", {"model": "small"})
        self.assertEqual(self.states()["small"], "idle")
        self.assertEqual(self.control("POST", "/load", {"model": "deepseek-test"})["models"][2]["state"], "ready")
        self.control("POST", "/unload", {"model": "deepseek-test"})
        self.assertFalse(port_open(BASE + 2))


if __name__ == "__main__":
    unittest.main()
