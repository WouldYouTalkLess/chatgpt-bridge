import os
import shutil
import subprocess
from pathlib import Path

import pytest

from codex_chatgpt_bridge.config import BridgeConfig, BridgeGrant
from codex_chatgpt_bridge.reviewed_git import GitChange
from codex_chatgpt_bridge.task_policy import authorize, scope_for
from codex_chatgpt_bridge.task_store import TaskError

CODEX = os.getenv("BRIDGE_TEST_CODEX") or shutil.which("codex")


def git(wt, *argv):
    return subprocess.check_output(["git", "-C", str(wt), *argv], text=True).strip()


@pytest.fixture(params=["primary", "linked"])
def site(tmp_path, request):
    project = tmp_path / "primary"
    project.mkdir()
    git(project, "init", "-b", "main")
    git(project, "config", "user.name", "Fixture")
    git(project, "config", "user.email", "fixture@localhost")
    git(project, "commit", "--allow-empty", "-m", "seed")
    branch = "main"
    wt = project
    if request.param == "linked":
        wt = project / "trees" / "test"
        branch = "topic/demo"
        git(project, "worktree", "add", "-b", branch, str(wt))
    cfg = BridgeConfig(
        enable_codex_tasks=True,
        grants=[
            BridgeGrant(
                path=project,
                write=True,
                execute=True,
                review_git_changes=True,
                default_approval_mode="auto_review",
            )
        ],
    )
    scope = scope_for(None, cwd=str(wt), permission_level="repo_edit", approval_mode="auto_review")
    (wt / "note.txt").write_text("fixture\n")
    args = dict(
        worktree=str(wt),
        branch=branch,
        expected_head=git(wt, "rev-parse", "HEAD"),
        argv=["git", "add", "--", "note.txt"],
        justification="fixture",
    )
    return cfg, scope, args


def make(site, args):
    cfg, scope, _ = site
    policy = authorize(cfg, scope)

    def refresh(*, locked=False):
        return GitChange.authorize(cfg, scope, policy, args, locked=locked)

    return refresh(), policy, refresh


@pytest.mark.parametrize("verb", ["add", "commit"])
def test_affected_paths_accepts_matching_scoped_add_or_commit(site, verb):
    _, _, args = site
    request = args | {"affected_paths": ["note.txt"]}
    if verb == "commit":
        request |= {
            "argv": ["git", "commit", "-m", "reviewed fixture"],
            "staged_paths": ["note.txt"],
        }

    plan, _, _ = make(site, request)

    assert plan.operation == f"git_{verb}"
    assert plan.paths == ("note.txt",)

    for wrong in ([], ["other.txt"], ["note.txt", "other.txt"]):
        with pytest.raises(TaskError, match="affected_paths must match"):
            make(site, request | {"affected_paths": wrong})
    with pytest.raises(TaskError, match="distinct worktree-relative paths"):
        make(site, request | {"affected_paths": ["note.txt", "note.txt"]})


@pytest.mark.skipif(not CODEX, reason="native sandbox required")
async def test_stage_commit_and_unrelated_staging(site):
    _, _, args = site
    wt = Path(args["worktree"])
    (wt / ".agents").mkdir(exist_ok=True)
    # Git reports unreadable ignore files on stderr while returning an empty list
    # of ignored names on stdout. The protected directory must remain unreadable.
    private = wt / ".agents" / "local-ignore"
    private.write_text("other-ignored-file\n")
    git(wt, "config", "core.excludesFile", str(private))
    args = args | {"affected_paths": ["note.txt"]}
    plan, policy, refresh = make(site, args)
    assert policy[str(wt / ".git")] == "read"
    await plan.execute(policy, CODEX, lambda s: s, refresh)
    assert git(wt, "diff", "--cached", "--name-only") == "note.txt"
    commit = args | dict(
        argv=["git", "commit", "-m", "reviewed fixture"], staged_paths=["note.txt"]
    )
    (wt / "other.txt").write_text("unrelated")
    git(wt, "add", "other.txt")
    plan, policy, refresh = make(site, commit)
    with pytest.raises(TaskError, match="exactly match"):
        await plan.execute(policy, CODEX, lambda s: s, refresh)
    assert git(wt, "rev-parse", "HEAD") == args["expected_head"]
    git(wt, "reset", "--quiet", "HEAD", "--", "other.txt")
    plan, policy, refresh = make(site, commit)
    await plan.execute(policy, CODEX, lambda s: s, refresh)
    assert git(wt, "log", "-1", "--format=%s") == "reviewed fixture"
    assert git(wt, "show", "HEAD:note.txt") == "fixture"
    assert git(wt, "reflog", "-1", "--format=%H", "HEAD") == git(wt, "rev-parse", "HEAD")
    assert git(wt, "diff", "--cached", "--name-only") == ""
    if args["branch"] != "main":
        assert git(wt, "rev-parse", "main") == args["expected_head"]


def test_scope_and_state_preflight(site):
    cfg, scope, args = site
    wt = Path(args["worktree"])
    for path in (".git/HEAD", ".codex/notes", ".agents/rules", ".ssh/key", "../outside", "."):
        with pytest.raises(TaskError):
            make(site, args | dict(argv=["git", "add", "--", path]))
    (wt / "redirect").symlink_to(wt / "note.txt")
    with pytest.raises(TaskError, match="Symbolic"):
        make(site, args | dict(argv=["git", "add", "--", "redirect"]))
    for extra in [
        dict(branch="not-current"),
        dict(argv=["git", "push"]),
        dict(argv=["git", "commit", "--amend"]),
        dict(worktree=str(wt.parent)),
        dict(argv=["git", "add", "-A"]),
    ]:
        with pytest.raises(TaskError):
            make(site, args | extra)
    plan, _, refresh = make(site, args)
    (wt / "note.txt").write_text("changed during review")
    assert refresh() != plan
    scope["target_paths"] = [str(wt / "other.txt")]
    with pytest.raises(TaskError, match="deny writes"):
        make(site, args)
    scope["target_paths"] = []
    cfg.grants[0].review_git_changes = False
    with pytest.raises(TaskError):
        make(site, args)


@pytest.mark.parametrize("merge", [False, True])
async def test_official_git_review_denial_never_executes(site, merge):
    import asyncio
    from types import SimpleNamespace

    from codex_chatgpt_bridge import review_mcp
    from codex_chatgpt_bridge.task_review import ReviewedTurn

    cfg, scope, args = site
    if merge:
        args = args | {"argv": ["git", "merge", "--ff-only", args["expected_head"]]}
    events = []
    sink = SimpleNamespace(
        reviewed_git=lambda a: make(site, a)[0],
        redact=lambda text: text,
        output=lambda name, data: events.append((name, data)),
    )
    turn = ReviewedTurn(scope, sink, "/usr/bin/false")
    turn.notice(
        "item/started",
        {
            "item": {
                "id": "git-1",
                "type": "mcpToolCall",
                "server": review_mcp.SERVER,
                "tool": review_mcp.GIT,
                "arguments": args,
            }
        },
    )
    action = {
        "reviewId": "review-git-1",
        "targetItemId": "git-1",
        "action": {"type": "mcpToolCall", "server": review_mcp.SERVER, "toolName": review_mcp.GIT},
    }
    turn.notice("item/autoApprovalReview/started", action | {"review": {"status": "inProgress"}})
    with pytest.raises(TaskError, match="denied"):
        turn.notice(
            "item/autoApprovalReview/completed",
            action | {"review": {"status": "denied"}, "decisionSource": "agent"},
        )
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(turn.claim(review_mcp.GIT, args), 0.03)
    assert (
        events[-1][1]["operation"] == ("git_merge" if merge else "git_add")
        and events[-1][1]["failure_stage"] == "review"
    )
    assert git(Path(args["worktree"]), "diff", "--cached", "--name-only") == ""
    plan, _, refresh = make(site, args)
    assert plan == refresh()
    cfg.grants[0].review_git_changes = False
    with pytest.raises(TaskError):
        refresh()


def test_readonly_and_ordinary_metadata_policy(site):
    cfg, _, args = site
    wt = Path(args["worktree"])
    readonly = scope_for(None, cwd=str(wt), permission_level="read_only")
    policy = authorize(cfg, readonly)
    with pytest.raises(TaskError, match="reviewed repo_edit"):
        GitChange.authorize(cfg, readonly, policy, args)
    _, policy, _ = make(site, args)
    assert policy[str(wt / ".git")] == "read"
    assert all(policy[str(wt / p)] == "deny" for p in [".codex", ".agents", ".aws", ".ssh"])


def next_commit(wt):
    blob = subprocess.check_output(
        ["git", "-C", str(wt), "hash-object", "-w", "--stdin"], input=b"fast-forward\n"
    ).strip()
    tree = (
        subprocess.check_output(
            ["git", "-C", str(wt), "mktree"], input=b"100644 blob " + blob + b"\tincoming.txt\n"
        )
        .decode()
        .strip()
    )
    return git(wt, "commit-tree", tree, "-p", "HEAD", "-m", "incoming")


@pytest.mark.skipif(not CODEX, reason="native sandbox required")
async def test_scoped_fast_forward(site):
    _, scope, args = site
    wt = Path(args["worktree"])
    target = next_commit(wt)
    args = args | {"argv": ["git", "merge", "--ff-only", target]}
    narrow = wt / "allowed"
    narrow.mkdir()
    scope["target_paths"] = [str(narrow)]
    plan, policy, refresh = make(site, args)
    with pytest.raises(TaskError, match="deny writes"):
        await plan.execute(policy, CODEX, str, refresh)
    assert git(wt, "rev-parse", "HEAD") == args["expected_head"]
    scope["target_paths"] = []
    (wt / "incoming.txt").write_text("local\n")
    plan, policy, refresh = make(site, args)
    with pytest.raises(TaskError, match="already exists"):
        await plan.execute(policy, CODEX, str, refresh)
    assert (wt / "incoming.txt").read_text() == "local\n"
    (wt / "incoming.txt").unlink()
    from codex_chatgpt_bridge.task_mounts import MountTargets

    mounts = MountTargets()
    try:
        mounts.prepare(policy)
        await plan.execute(policy, CODEX, str, refresh)
    finally:
        mounts.close()
    assert git(wt, "rev-parse", "HEAD") == target
    assert git(wt, "diff", "--cached", "--name-only") == ""
    assert (wt / "incoming.txt").read_text() == "fast-forward\n"
    assert (wt / "note.txt").read_text() == "fixture\n"


def test_git_query_and_remote_routes(site):
    from codex_chatgpt_bridge.git_operation import direct_git

    cfg, scope, args = site
    policy = authorize(cfg, scope)
    _, readonly = direct_git(["git", "-C", args["worktree"], "status"], policy)
    assert "write" not in readonly.values()
    for verb in ("fetch", "push", "ls-remote", "reset", "merge", "commit"):
        with pytest.raises(TaskError, match="require bridge_project.reviewed_git"):
            direct_git(["git", verb], policy)
    remote = args | {
        "argv": ["git", "ls-remote", "https://example.org/fixture.git", "refs/heads/main"]
    }
    with pytest.raises(TaskError, match="network grant"):
        make(site, remote)
    cfg.task_network_access = True
    assert make(site, remote)[0].operation == "git_ls-remote"
    narrow = Path(args["worktree"]) / "allowed"
    narrow.mkdir()
    scope["target_paths"] = [str(narrow)]
    with pytest.raises(TaskError, match="cover the worktree"):
        make(site, remote)


@pytest.mark.skipif(not CODEX, reason="native sandbox required")
async def test_reviewed_cherry_pick_no_commit(site):
    from codex_chatgpt_bridge.task_mounts import MountTargets

    _, _, args = site
    wt = Path(args["worktree"])
    (wt / "note.txt").unlink()
    target = next_commit(wt)
    args = args | {"argv": ["git", "cherry-pick", "--no-commit", target]}
    plan, policy, refresh = make(site, args)
    mounts = MountTargets()
    try:
        mounts.prepare(policy)
        await plan.execute(policy, CODEX, str, refresh)
    finally:
        mounts.close()
    assert git(wt, "rev-parse", "HEAD") == args["expected_head"]
    assert git(wt, "diff", "--cached", "--name-only") == "incoming.txt"
    assert (wt / "incoming.txt").read_text() == "fast-forward\n"


@pytest.mark.skipif(not CODEX, reason="native sandbox required")
async def test_reviewed_switch_pins_branch_and_preserves_refs(site):
    from codex_chatgpt_bridge.task_mounts import MountTargets

    _, _, args = site
    wt = Path(args["worktree"])
    (wt / "note.txt").unlink()
    target = next_commit(wt)
    git(wt, "branch", "topic/available", target)
    request = args | {"argv": ["git", "switch", "topic/available"], "target_head": target}
    plan, policy, refresh = make(site, request)
    mounts = MountTargets()
    try:
        mounts.prepare(policy)
        await plan.execute(policy, CODEX, str, refresh)
    finally:
        mounts.close()
    assert git(wt, "branch", "--show-current") == "topic/available"
    assert git(wt, "rev-parse", args["branch"]) == args["expected_head"]
    assert git(wt, "reflog", "-1", "--format=%H", "HEAD") == target
    assert git(wt, "status", "--porcelain") == ""


@pytest.mark.skipif(
    not CODEX or not shutil.which("openssl"), reason="native sandbox and TLS fixture"
)
async def test_https_remote_operations(site, tmp_path, monkeypatch):
    import ssl
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlsplit

    cfg, _, args = site
    if args["branch"] != "main":
        pytest.skip("one loopback server covers the shared remote transport")
    cfg.task_network_access = cfg.task_private_network_access = True
    wt = Path(args["worktree"])
    remote = tmp_path / "server.git"
    git(wt, "clone", "--bare", "--quiet", str(wt), str(remote))
    git(remote, "config", "user.name", "Fixture")
    git(remote, "config", "user.email", "fixture@localhost")
    git(remote, "config", "http.receivepack", "true")
    target = next_commit(remote)
    git(remote, "update-ref", "refs/heads/incoming", target)
    ca, key = tmp_path / "test.crt", tmp_path / "test.key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-newkey",
            "rsa:2048",
            "-x509",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(ca),
        ],
        check=True,
        capture_output=True,
    )
    backend = Path(git(wt, "--exec-path")) / "git-http-backend"

    class Handler(BaseHTTPRequestHandler):
        def handle_git(self):
            url = urlsplit(self.path)
            env = {
                **os.environ,
                "GIT_PROJECT_ROOT": str(tmp_path),
                "GIT_HTTP_EXPORT_ALL": "1",
                "PATH_INFO": url.path,
                "QUERY_STRING": url.query,
                "REQUEST_METHOD": self.command,
                "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                "CONTENT_LENGTH": self.headers.get("Content-Length", "0"),
            }
            data = self.rfile.read(int(env["CONTENT_LENGTH"]))
            out = subprocess.run(
                [str(backend)], env=env, input=data, capture_output=True, check=True
            ).stdout
            headers, body = out.split(b"\r\n\r\n", 1)
            fields = dict(line.decode().split(": ", 1) for line in headers.split(b"\r\n"))
            self.send_response(int(fields.pop("Status", "200").split()[0]))
            fields["Content-Length"] = str(len(body))
            for name, value in fields.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = handle_git

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(ca, key)
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"https://127.0.0.1:{server.server_port}/server.git"
    runner = GitChange.runner

    def with_test_ca(self, *params):
        run = runner(self, *params)

        async def call(argv, phase, rules=None, **kw):
            if kw.get("network"):
                # Trust only the disposable test server's certificate in this invocation.
                assert str(self.common / "objects") not in rules and not rules.get(":root")
                argv = ["/usr/bin/env", "GIT_SSL_CAINFO=" + str(ca), *argv]
                rules = {**rules, str(ca): "read"}
            if rules is None:
                return await run(argv, phase, **kw)
            return await run(argv, phase, rules, **kw)

        return call

    monkeypatch.setattr(GitChange, "runner", with_test_ca)
    try:
        for verb, ref in (
            ("ls-remote", "refs/heads/incoming"),
            ("fetch", "refs/heads/incoming"),
            ("push", "HEAD:refs/heads/test-push"),
        ):
            plan, policy, refresh = make(site, args | {"argv": ["git", verb, url, ref]})
            output = await plan.execute(policy, CODEX, str, refresh)
            if verb != "push":
                assert target in output
        assert git(wt, "cat-file", "-t", target) == "commit"
        assert git(remote, "rev-parse", "refs/heads/test-push") == args["expected_head"]
        assert git(wt, "rev-parse", "HEAD") == args["expected_head"]
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
