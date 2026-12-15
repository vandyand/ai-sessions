"""ses cuebook: bindings, provisioning (fake vault and API) and the stdio MCP proxy."""

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from ai_sessions.cuebook import binding, cli, client, mcp_proxy, provision, vault


def project(handle, *folders, pid=None):
    return {
        "id": pid or f"id-{handle}",
        "handle": handle,
        "folders": list(folders),
        "unfiled": False,
    }


def test_install_registers_opencode_cuebook_in_user_config():
    with patch("ai_sessions.harnesses.opencode.native_executable", return_value="native-opencode"):
        commands = cli.install_commands("sessions-launcher")
    assert commands[-1] == [
        "native-opencode",
        "mcp",
        "add",
        "--global",
        "cuebook",
        "--",
        "sessions-launcher",
        "cuebook",
        "mcp",
    ]


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.vault_file = root / "vault.json"
        self.vault_file.write_text(json.dumps({"CUEBOOK_SELF_TENANT_KEY": "cue_ttenant_x"}))
        self.env = patch.dict(
            os.environ,
            {
                "AI_SESSIONS_CUEBOOK_FAKE_VAULT": str(self.vault_file),
                "AI_SESSIONS_CUEBOOK_DIR": str(root / "cue"),
            },
        )
        self.env.start()
        self.work = root / "work" / "proj"
        self.work.mkdir(parents=True)
        self.projects = [project("proj", str(self.work)), project("deep", str(self.work / "sub"))]
        self.patch_projects = patch.object(binding, "projects", lambda: self.projects)
        self.patch_projects.start()
        self.patch_scratch = patch(
            "ai_sessions.handles_cli.is_scratch_project", lambda p: p.get("scratch", False)
        )
        self.patch_scratch.start()
        self.spaces = 0
        self.keys = []
        self.nodes = []

        def create_space(tenant, label, **kw):
            self.spaces += 1
            return {"space": "a" * 63 + str(self.spaces), "key": f"cue_kadmin{self.spaces}_s"}

        def issue_key(issuer, space, principal, permissions, prefixes=None, **kw):
            self.keys.append((principal["name"], tuple(permissions), prefixes))
            return {"key": f"cue_k{principal['name']}_{len(self.keys)}"}

        def write_node(key, space, node, strict=True, **kw):
            self.nodes.append(node)
            return {"head": {"id": node["id"]}}

        for name, fn in (
            ("create_space", create_space),
            ("issue_key", issue_key),
            ("write_node", write_node),
        ):
            p = patch.object(client, name, fn)
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.patch_scratch.stop()
        self.patch_projects.stop()
        self.env.stop()
        self.tmp.cleanup()

    def stored(self):
        return json.loads(self.vault_file.read_text())


class BindingTests(Case):
    def test_secret_names(self):
        self.assertEqual(vault.secret_name("sc2", "SPACE_ID"), "CUEBOOK_SELF_SC2_SPACE_ID")
        self.assertEqual(vault.secret_name("my-app", "SES_KEY"), "CUEBOOK_SELF_MY_APP_SES_KEY")

    def test_deepest_folder_wins(self):
        self.assertEqual(binding.project_for_folder(str(self.work / "x"))["handle"], "proj")
        self.assertEqual(binding.project_for_folder(str(self.work / "sub" / "y"))["handle"], "deep")
        self.assertIsNone(binding.project_for_folder(self.tmp.name))


class ProvisionTests(Case):
    def test_creates_space_keys_plan_and_binding_once(self):
        record = provision.ensure(self.projects[0])
        self.assertEqual(record["plan"], "proj/plan")
        self.assertEqual(self.spaces, 1)
        values = self.stored()
        for part in ("SPACE_ID", "SPACE_KEY", "WRITER_KEY", "SES_KEY"):
            self.assertIn(f"CUEBOOK_SELF_PROJ_{part}", values)
        self.assertEqual(
            self.keys,
            [
                ("ai-sessions-agents", ("read", "write"), None),
                ("ai-sessions", ("read", "write"), {"write": ["ses/"]}),
            ],
        )
        self.assertEqual(self.nodes[0]["schema"], "cue.plan@1")
        self.assertEqual(provision.ensure(self.projects[0]), record)
        self.assertEqual((self.spaces, len(self.keys)), (1, 2))
        # The binding names vault entries, never values.
        text = (Path(os.environ["AI_SESSIONS_CUEBOOK_DIR"]) / "bindings.json").read_text()
        self.assertNotIn("cue_k", text)

    def test_a_failure_part_way_never_makes_a_second_space(self):
        with patch.object(client, "issue_key", side_effect=client.CuebookError(503, "down")):
            with self.assertRaises(client.CuebookError):
                provision.ensure(self.projects[0])
        self.assertIsNone(binding.binding_for(self.projects[0]))
        provision.ensure(self.projects[0])
        self.assertEqual(self.spaces, 1)

    def test_scratch_folders_get_no_space(self):
        self.assertIsNone(provision.ensure(dict(self.projects[0], scratch=True)))
        self.assertEqual(self.spaces, 0)

    def test_bind_existing_space(self):
        data = self.stored()
        data.update(CUEBOOK_SELF_LEGO_SPACE_ID="b" * 64, CUEBOOK_SELF_LEGO_SPACE_KEY="cue_kx_y")
        self.vault_file.write_text(json.dumps(data))
        record = provision.bind_existing(self.projects[0], "LEGO")
        self.assertEqual(record["space_id"], "CUEBOOK_SELF_LEGO_SPACE_ID")
        self.assertEqual(self.spaces, 0)
        self.assertIn("CUEBOOK_SELF_LEGO_WRITER_KEY", self.stored())

    def test_vault_put_refuses_overwrite(self):
        with self.assertRaises(vault.VaultError):
            vault.put("CUEBOOK_SELF_TENANT_KEY", "other")


class FakeResponse:
    def __init__(self, body, kind="application/json", session=""):
        self.body = body.encode()
        self.headers = {"Content-Type": kind}
        if session:
            self.headers["Mcp-Session-Id"] = session

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "x"}}


class ProxyTests(Case):
    def test_offline_server_has_no_tools(self):
        out = io.StringIO()
        lines = [INIT, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
        mcp_proxy.serve(
            mcp_proxy.Offline("no space"),
            io.StringIO("\n".join(json.dumps(m) for m in lines) + "\n"),
            out,
        )
        replies = {m["id"]: m for m in map(json.loads, out.getvalue().splitlines())}
        self.assertEqual(replies[1]["result"]["instructions"], "no space")
        self.assertEqual(replies[2]["result"], {"tools": []})

    def test_forwards_sse_keeps_session_and_reinitializes_on_404(self):
        sent = []
        state = {"expired": False}

        def opener(request, timeout):
            message = json.loads(request.data)
            sent.append((message.get("method"), request.headers.get("Mcp-session-id")))
            self.assertEqual(request.headers["Authorization"], "Bearer tok")
            if message.get("method") == "initialize":
                body = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": {}})
                return FakeResponse(body, session=f"s{len(sent)}")
            if message.get("id") is None:
                return FakeResponse("")
            if not state["expired"]:
                state["expired"] = True
                raise HTTPError(request.full_url, 404, "gone", {}, io.BytesIO(b""))
            reply = {"jsonrpc": "2.0", "id": message["id"], "result": {"ok": 1}}
            return FakeResponse(
                f"event: message\ndata: {json.dumps(reply)}\n\n", "text/event-stream"
            )

        upstream = mcp_proxy.Upstream("https://x/mcp", "tok", opener=opener)
        out = io.StringIO()
        lines = [INIT, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
        mcp_proxy.serve(upstream, io.StringIO("\n".join(json.dumps(m) for m in lines) + "\n"), out)
        replies = {m["id"]: m for m in map(json.loads, out.getvalue().splitlines())}
        self.assertEqual(replies[2]["result"], {"ok": 1})
        methods = [m for m, _ in sent]
        self.assertEqual(
            methods,
            ["initialize", "tools/list", "initialize", "notifications/initialized", "tools/list"],
        )
        self.assertEqual(sent[1][1], "s1")

    def test_connect_uses_the_folder_binding_and_env_token(self):
        provision.ensure(self.projects[0])
        with patch.object(os, "getcwd", lambda: str(self.work)):
            upstream = mcp_proxy.connect()
        self.assertIsInstance(upstream, mcp_proxy.Upstream)
        self.assertTrue(upstream.token.startswith("cue_kai-sessions-agents_1."))
        with patch.dict(os.environ, {"CUEBOOK_TOKEN": "remote.tok"}):
            self.assertEqual(mcp_proxy.connect().token, "remote.tok")
        with patch.object(os, "getcwd", lambda: self.tmp.name):
            self.assertIsInstance(mcp_proxy.connect(), mcp_proxy.Offline)


if __name__ == "__main__":
    unittest.main()


def test_desk_folder_routes_to_record_project_and_fails_closed(tmp_path, monkeypatch):
    from ai_sessions.cuebook import binding
    from ai_sessions.desk import store

    root = tmp_path / "clean" / "desk"
    desk = root / "ninj-sup-1"
    desk.mkdir(parents=True)
    repo = tmp_path / "ninja"
    repo.mkdir()
    monkeypatch.setattr(
        binding,
        "projects",
        lambda: [
            {"id": "clean", "handle": "clean", "folders": [str(tmp_path / "clean")]},
            {"id": "ninj", "handle": "ninj", "folders": [str(repo)]},
        ],
    )

    class DeskStore:
        def __init__(self, *, readonly):
            self.root = root

        def get(self, name):
            return {"cwd": str(repo) if name == "ninj-sup-1" else ""}

    monkeypatch.setattr(store, "Store", DeskStore)
    assert binding.project_for_folder(str(desk))["handle"] == "ninj"
    assert binding.project_for_folder(str(root / "unknown")) is None
    assert binding.project_for_folder(str(repo))["handle"] == "ninj"
