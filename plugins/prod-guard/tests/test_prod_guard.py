#!/usr/bin/env python3
"""Tests for scripts/bash-prod-guard.py.

Run with: python3 -m unittest discover tests
     or:  python3 tests/test_prod_guard.py

Three layers:
  * Unit tests import the module and exercise classification, tokenization,
    wrapper stripping, and flag parsing.
  * End-to-end tests invoke the script as a subprocess with a fixture $HOME
    (synthetic kubeconfig / gcloud / docker / azure configs) and assert the
    emitted PreToolUse decision: deny / ask / defer (no output).
  * Wiring tests assert the plugin config (hooks.json, plugin.json,
    marketplace.json) is valid and points the hook at the real script.

Fixture rule: never use real production names or real credentials paths in
fixtures. Synthetic names (`gke_acme_prod-us`, `kind-ci`, `bluefin`) exercise
identical code paths with zero risk.
"""
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from importlib import util
from pathlib import Path

try:
    import resource
except ImportError:
    resource = None   # Windows

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "bash-prod-guard.py"

# Filename has dashes, so import by path.
_spec = util.spec_from_file_location("prod_guard", SCRIPT)
guard = util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


KUBECONFIG_KIND = "apiVersion: v1\nkind: Config\ncurrent-context: kind-ci\n"
KUBECONFIG_PROD = "apiVersion: v1\nkind: Config\ncurrent-context: gke_acme_prod-us\n"

# Full block-style kubeconfig where context names give nothing away: `blue-2`
# maps to a cluster whose server URL is production, `green-1` to a kind server.
# Only server-URL classification catches `blue-2`.
KUBECONFIG_SERVER = """apiVersion: v1
kind: Config
clusters:
- cluster:
    certificate-authority-data: SYNTHETIC
    server: https://api.acme-prod-us.example.com:6443
  name: acme-prod-us-cluster
- cluster:
    server: https://127.0.0.1:6443
  name: kind-local
contexts:
- context:
    cluster: acme-prod-us-cluster
    namespace: default
    user: admin
  name: blue-2
- context:
    cluster: kind-local
    user: kind
  name: green-1
current-context: blue-2
"""


def make_home(kubeconfig=None, gcloud_project=None, docker_context=None,
              az_subscription=None, az_bom=False, argocd_context=None,
              aws_config=None):
    """Build a synthetic $HOME holding whichever ambient configs a test needs."""
    home = tempfile.mkdtemp(prefix="prod-guard-test-home-")
    if aws_config is not None:
        wdir = os.path.join(home, ".aws")
        os.makedirs(wdir)
        with open(os.path.join(wdir, "config"), "w", encoding="utf-8") as f:
            f.write(aws_config)
    if kubeconfig is not None:
        kube_dir = os.path.join(home, ".kube")
        os.makedirs(kube_dir)
        with open(os.path.join(kube_dir, "config"), "w", encoding="utf-8") as f:
            f.write(kubeconfig)
    if gcloud_project is not None:
        gdir = os.path.join(home, ".config", "gcloud", "configurations")
        os.makedirs(gdir)
        with open(os.path.join(home, ".config", "gcloud", "active_config"),
                  "w", encoding="utf-8") as f:
            f.write("default")
        with open(os.path.join(gdir, "config_default"), "w", encoding="utf-8") as f:
            f.write("[core]\nproject = %s\n" % gcloud_project)
    if docker_context is not None:
        ddir = os.path.join(home, ".docker")
        os.makedirs(ddir)
        with open(os.path.join(ddir, "config.json"), "w", encoding="utf-8") as f:
            json.dump({"currentContext": docker_context}, f)
    if az_subscription is not None:
        adir = os.path.join(home, ".azure")
        os.makedirs(adir)
        # The Azure CLI writes this file with a UTF-8 byte order mark (BOM);
        # az_bom reproduces that so the utf-8-sig read path is covered.
        enc = "utf-8-sig" if az_bom else "utf-8"
        with open(os.path.join(adir, "azureProfile.json"), "w", encoding=enc) as f:
            json.dump({"subscriptions": [
                {"name": az_subscription, "isDefault": True}]}, f)
    if argocd_context is not None:
        adir = os.path.join(home, ".config", "argocd")
        os.makedirs(adir)
        with open(os.path.join(adir, "config"), "w", encoding="utf-8") as f:
            f.write("current-context: %s\n" % argocd_context)
    return home


def pulumi_workspace_path(home, cwd, name, ext=".yaml", pulumi_home=None):
    """Write a `Pulumi<ext>` project file (project name `name`) in `cwd` and
    return the path where pulumi would keep this project's workspace settings —
    `<pulumi_home or home/.pulumi>/workspaces/<name>-<sha1(projpath)>-workspace.json`,
    keyed exactly as pulumi keys it (sha1 hex of the absolute project-file
    path). The caller writes the `{"stack": ...}` body (or nothing, to model an
    unselected/absent workspace) and passes `cwd` to run_hook."""
    proj_path = os.path.join(os.path.abspath(cwd), "Pulumi" + ext)
    with open(proj_path, "w", encoding="utf-8") as f:
        if ext == ".json":
            json.dump({"name": name, "runtime": "nodejs"}, f)
        else:
            f.write("name: %s\nruntime: nodejs\n" % name)
    ws_dir = os.path.join(pulumi_home or os.path.join(home, ".pulumi"),
                          "workspaces")
    os.makedirs(ws_dir, exist_ok=True)
    digest = hashlib.sha1(proj_path.encode("utf-8")).hexdigest()
    return os.path.join(ws_dir, "%s-%s-workspace.json" % (name, digest))


def run_capped(argv, payload, env, cwd, cpu=30):
    """Run `argv`, failing once it has used `cpu` seconds of processor time.
    A busy machine stretches the wall clock many times over and that about
    twice, so a hook that stalls fails and one that waits its turn does not
    (Q413). One that hangs without working meets the wall-clock limit: ten
    times as long, and at least a minute, since a very busy machine can take
    over ten seconds to give a process one (Q552)."""
    def cap():
        hard = resource.getrlimit(resource.RLIMIT_CPU)[1]
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, hard))
    r = subprocess.run(argv, input=payload, capture_output=True, text=True,
                       env=env, cwd=cwd, timeout=max(60, 10 * cpu),
                       preexec_fn=cap if resource else None)
    if resource and r.returncode == -signal.SIGXCPU:
        raise AssertionError("hook used more than %ds of CPU time" % cpu)
    return r


# The hook with its own wall-clock limit out of reach.
UNHURRIED = """
import importlib.util, sys
spec = importlib.util.spec_from_file_location("hook", sys.argv[1])
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)
hook._READ_SECONDS = 1e6
hook.main()
"""


def run_hook(command, home=None, env_extra=None, cwd=None,
             permission_mode=None, payload=None, cpu=30):
    """Invoke the hook as a subprocess; return the decision string or None
    (defer). Uses a minimal, controlled environment so the developer's real
    kubeconfig / cloud configs can never leak into a test verdict.

    The hook stops reading after a wall-clock limit, which a busy machine can
    reach on a command that takes little work. One that did is judged again
    without it, on as much CPU time as the limit allows (Q550). That cap does
    not see a hook that waits without working, or work on a Python without
    `resource`: only the timeout in `run_capped` stops those."""
    if home is None:
        home = make_home()
    env = {
        "HOME": home,
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PROD_GUARD_DEBUG": "1",
    }
    if env_extra:
        env.update(env_extra)
    if payload is None:
        payload = {"tool_name": "Bash", "tool_input": {"command": command}}
        if cwd:
            payload["cwd"] = cwd
        if permission_mode:
            payload["permission_mode"] = permission_mode
    payload = json.dumps(payload) if isinstance(payload, dict) else payload
    r = run_capped([sys.executable, str(SCRIPT)], payload, env, home, cpu)
    if "in this command in time" in r.stdout:
        r = run_capped([sys.executable, "-c", UNHURRIED, str(SCRIPT)],
                       payload, env, home, min(cpu, guard._READ_SECONDS))
    if r.returncode != 0:
        raise AssertionError("hook crashed: %s" % r.stderr)
    if not r.stdout.strip():
        return None, None
    out = json.loads(r.stdout)["hookSpecificOutput"]
    decision = out["permissionDecision"]
    # Invariant enforced on EVERY end-to-end call: the guard's only outputs
    # are deny, ask, or silence. An `allow` would ride past the user's
    # permission settings and the sibling guards — see docs/design.md.
    assert decision in ("ask", "deny"), "guard emitted forbidden decision %r" % decision
    return decision, out["permissionDecisionReason"]


@unittest.skipIf(resource is None, "no CPU limit on this platform")
class RunCappedTests(unittest.TestCase):
    def test_a_script_that_never_finishes_fails(self):
        with self.assertRaisesRegex(AssertionError, "more than 1s of CPU"):
            run_capped([sys.executable, "-c", "while True: pass"], "",
                       {}, None, cpu=1)

    def test_a_hook_that_ran_out_of_time_is_judged_on_its_work(self):
        command = "C=gke_acme_prod-us; kubectl delete ns x --context ${C:-a}"
        with tempfile.TemporaryDirectory() as root:
            shutil.copytree(REPO / "lib", os.path.join(root, "lib"))
            os.mkdir(os.path.join(root, "scripts"))
            late = os.path.join(root, "scripts", SCRIPT.name)
            text = SCRIPT.read_text(encoding="utf-8")
            limit = "\n_READ_SECONDS = %d\n" % guard._READ_SECONDS
            self.assertEqual(text.count(limit), 1)
            with open(late, "w", encoding="utf-8") as f:
                f.write(text.replace(limit, "\n_READ_SECONDS = -1\n"))
            runs = unittest.mock.Mock(wraps=run_capped)
            with unittest.mock.patch.dict(globals(), SCRIPT=late,
                                          run_capped=runs):
                self.assertEqual(run_hook(command)[0], "deny")
        self.assertEqual([c.args[-1] for c in runs.call_args_list],
                         [30, guard._READ_SECONDS])


class ClassifyTests(unittest.TestCase):
    def setUp(self):
        guard._PATTERNS = None  # patterns cache is per-process; reset per test

    def test_prod_names(self):
        for name in ("prod", "gke_acme_prod-us", "my-production-cluster",
                     "acme-prd-eu", "live-cluster", "PROD-US"):
            self.assertEqual(guard.classify(name), "prod", name)

    def test_nonprod_names(self):
        for name in ("kind-ci", "k3d-local", "minikube", "docker-desktop",
                     "dev-us", "staging-eu", "acme-qa", "127.0.0.1:5000/app",
                     "localhost:5000/app", "sandbox-2"):
            self.assertEqual(guard.classify(name), "nonprod", name)

    def test_unknown_names(self):
        for name in ("bluefin", "gke_acme_bluefin_us-central1"):
            self.assertEqual(guard.classify(name), "unknown", name)

    def test_a_sandbox_word_in_a_substitution_says_nothing(self):
        # What a command reads is not what it prints (Q512).
        for name in ("$(cat f 2>/dev/null)", "$(cat dev.txt)", "`cat dev`",
                     "${ cat dev; }", "$(cat $(ls test))", "$(cat a)$(cat dev)",
                     '$(cat "a)" dev)', "${C:-$(cat dev)}",
                     "$(curl localhost)", "gke-$(cat dev)",
                     "$(echo dev; cat f)", "$(echo dev$C)", "$(echo -n dev)",
                     "$(echo dev >f)", "$(echo dev f)",
                     "de$(cat n)v", "it's-$(cat dev)",
                     # What splitting an unquoted `$C` leaves of one.
                     "$(./get-dev-ctx", "`dev-ctx", "${ dev", "$(dev $(cat n)",
                     "$(cat n)-$(dev", "$(echo dev"):
            self.assertEqual(guard.classify(name), "unknown", name)
        for name in ("kind-$(cat n)", "$(cat n)-dev", "$(a)-dev-$(b)",
                     "localhost:5000/a:$(git rev-parse HEAD)", "${C:-dev}",
                     "$(echo kind-ci)", "`echo 'my-dev'`",
                     "$(cat f)$(echo dev)$(cat g)", "kind-$(cat",
                     "kind-$((1", "$(echo dev)-$(cat",
                     "it's-$(cat n)-dev", "$((1 + 2))-dev"):
            self.assertEqual(guard.classify(name), "nonprod", name)
        for name in ("$(cat prod.ctx 2>/dev/null)", "`cat prod`",
                     "kind-$(cat prod)", "$(cat dev)-prod"):
            self.assertEqual(guard.classify(name), "prod", name)

    def test_a_config_pattern_sees_into_a_substitution(self):
        with unittest.mock.patch.dict(
                os.environ,
                {"PROD_GUARD_NONPROD_PATTERNS": r"\$\(\./dev-context\.sh\)"}):
            guard._PATTERNS = None
            self.assertEqual(guard.classify("$(./dev-context.sh)"), "nonprod")
            self.assertEqual(guard.classify("$(./dev-other.sh)"), "unknown")

    def test_prod_beats_nonprod_on_ambiguity(self):
        self.assertEqual(guard.classify("prod-staging-mirror"), "prod")

    def test_config_nonprod_beats_builtin_prod(self):
        # A human-vetted config nonprod entry clears a built-in prod heuristic
        # (issue #17): a repo slug that merely contains `prod` as a segment.
        with unittest.mock.patch.dict(
                os.environ,
                {"PROD_GUARD_NONPROD_PATTERNS": "karlkfi/claude-prod-guard"}):
            guard._PATTERNS = None
            self.assertEqual(
                guard.classify("karlkfi/claude-prod-guard"), "nonprod")
            # The remote-URL form resolves the same way (search, not anchored).
            self.assertEqual(
                guard.classify("git@github.com:karlkfi/claude-prod-guard.git"),
                "nonprod")

    def test_config_prod_beats_config_nonprod(self):
        # Within the config tier, prod still wins on ambiguity (fail-closed).
        with unittest.mock.patch.dict(
                os.environ,
                {"PROD_GUARD_PROD_PATTERNS": "acme-payments",
                 "PROD_GUARD_NONPROD_PATTERNS": "acme-payments"}):
            guard._PATTERNS = None
            self.assertEqual(guard.classify("acme-payments"), "prod")

    def test_config_prod_beats_builtin_nonprod(self):
        # A config prod entry beats everything, including a built-in nonprod
        # match — so a config nonprod clearing a heuristic can never be abused
        # to also mask an explicitly-vetted prod pattern.
        with unittest.mock.patch.dict(
                os.environ,
                {"PROD_GUARD_PROD_PATTERNS": "staging-that-is-really-prod"}):
            guard._PATTERNS = None
            # Matches builtin nonprod (`staging`) AND config prod -> prod.
            self.assertEqual(
                guard.classify("staging-that-is-really-prod"), "prod")

    def test_word_boundaries(self):
        # `prod` must not fire inside unrelated words.
        self.assertNotEqual(guard.classify("reproduce-bug"), "prod")
        self.assertNotEqual(guard.classify("latest"), "nonprod")  # not `test`

    def test_empty_is_unknown(self):
        self.assertEqual(guard.classify(None), "unknown")
        self.assertEqual(guard.classify(""), "unknown")


class ParsingTests(unittest.TestCase):
    def test_split_on_operators(self):
        tokens = guard.tokenize("echo hi && kubectl get pods | head")
        groups = guard.split_simple_commands(tokens)
        self.assertEqual(groups, [["echo", "hi"], ["kubectl", "get", "pods"], ["head"]])

    def test_command_substitution_splits(self):
        tokens = guard.tokenize("echo $(kubectl delete ns x)")
        groups = guard.split_simple_commands(tokens)
        self.assertIn(["kubectl", "delete", "ns", "x"], groups)

    def test_backticks_split(self):
        tokens = guard.tokenize("echo `kubectl delete ns x`")
        groups = guard.split_simple_commands(tokens)
        self.assertIn(["kubectl", "delete", "ns", "x"], groups)

    def test_comment_in_a_substitution_body_ends_at_its_newline(self):
        # Q224: a substitution body is tokenized by recursion, so the body a
        # scanner hands back must keep its comment to one line as well.
        groups = guard.split_simple_commands(
            guard.tokenize("# )\nkubectl delete ns x"))
        self.assertEqual(groups, [["kubectl", "delete", "ns", "x"]])

    def test_unbalanced_quotes_return_none(self):
        self.assertIsNone(guard.tokenize("kubectl delete 'oops"))

    def test_a_quoted_operator_word_does_not_split(self):
        # Q202: a word made entirely of punctuation chars has the TEXT of an
        # operator and is not one. Splitting on it cost the covered tool the
        # argv the classification reads -- `kubectl` kept its own segment and
        # `--context=prod` headed the next one, matching no covered tool.
        for word, operand in (("';'", ";"), ('"|"', "|"),
                              (r"\;", ";"), ("'&&'", "&&")):
            with self.subTest(word=word):
                groups = guard.split_simple_commands(
                    guard.tokenize("kubectl %s --context=prod delete pod x" % word))
                self.assertEqual(
                    ["kubectl", operand, "--context=prod", "delete", "pod", "x"],
                    [str(t) for t in groups[0]])

    def test_a_real_operator_still_splits(self):
        # The control the fix must not break, including the `;` this guard
        # appends itself for a heredoc body -- a plain `str` with no quoting
        # record, which still separates.
        groups = guard.split_simple_commands(
            guard.tokenize("true; kubectl --context=prod delete pod x"))
        self.assertIn(["kubectl", "--context=prod", "delete", "pod", "x"],
                      [[str(t) for t in g] for g in groups])
        self.assertIn(["kubectl", "delete", "ns", "x"],
                      [[str(t) for t in g] for g in guard.split_simple_commands(
                          guard.tokenize("echo `kubectl delete ns x`"))])

    def test_token_records_its_quoting(self):
        # posix shlex strips quotes, so the `-c` body of these two commands is
        # the same string; only `.quotes` separates them (Q131).
        dq = guard.tokenize('bash -c "kubectl --context $C get pods"')
        sq = guard.tokenize("bash -c 'kubectl --context $C get pods'")
        self.assertEqual(str(dq[-1]), str(sq[-1]))
        self.assertEqual(dq[-1].quotes, frozenset({'"'}))
        self.assertEqual(sq[-1].quotes, frozenset({"'"}))

    def test_literal_quotes_inside_a_run_are_not_quoting(self):
        # A `'` inside a double-quoted run is a literal character, not a
        # quoted run -- the shape every measured Q131 prompt took.
        toks = guard.tokenize(
            'bash -c "kubectl get -o json | jq \'del(.x)\'"')
        self.assertEqual(toks[-1].quotes, frozenset({'"'}))

    def test_unquoted_token_records_no_quoting(self):
        self.assertEqual(guard.tokenize("kubectl get pods")[0].quotes, frozenset())

    def test_env_prefix_extraction(self):
        env, argv = guard.extract_env_prefix(
            ["TF_WORKSPACE=dev", "PROD_GUARD_OVERRIDE=x", "terraform", "apply"])
        self.assertEqual(env, {"TF_WORKSPACE": "dev", "PROD_GUARD_OVERRIDE": "x"})
        self.assertEqual(argv, ["terraform", "apply"])

    def test_strip_wrappers(self):
        self.assertEqual(
            guard.strip_wrappers(["sudo", "-u", "root", "kubectl", "get"], {}),
            ["kubectl", "get"])
        self.assertEqual(
            guard.strip_wrappers(["timeout", "-s", "KILL", "30", "kubectl", "get"], {}),
            ["kubectl", "get"])
        self.assertEqual(
            guard.strip_wrappers(["xargs", "-n1", "kubectl", "delete", "ns"], {}),
            ["kubectl", "delete", "ns"])
        env = {}
        self.assertEqual(
            guard.strip_wrappers(["env", "AWS_PROFILE=dev", "aws", "s3", "ls"], env),
            ["aws", "s3", "ls"])
        self.assertEqual(env, {"AWS_PROFILE": "dev"})
        alternates = []
        self.assertEqual(
            guard.strip_wrappers(["find", ".", "-exec", "echo", "{}", ";",
                                  "-ok", "kubectl", "delete", "{}", "+"], {},
                                 alternates),
            ["echo", "{}"])
        self.assertEqual([a for a, _ in alternates],
                         [["kubectl", "delete", "{}"]])

    def test_shell_bodies(self):
        # Each pair read from bash 5.3.15 (Q389).
        for argv, bodies in (
                (["bash", "-c", "B"], ["B"]),
                (["bash", "-lc", "B"], ["B"]),
                (["bash", "-c", "-x", "-o", "pipefail", "B"], ["B", "pipefail"]),
                (["bash", "-co", "pipefail", "B"], ["B", "pipefail"]),
                (["bash", "-c", "--", "--", "B"], ["--"]),
                (["bash", "--rcfile", "f", "-c", "B"], ["B"]),
                (["bash", "-c"], []), (["bash", "x.sh"], [])):
            with self.subTest(argv=argv):
                self.assertEqual(guard.shell_bodies(argv), bodies)

    def test_value_taking_wrapper_flag_skips_its_value(self):
        # A flag taking a SEPARATE value leaves that value behind when flags
        # come off one at a time, and the value reads as the tool (Q152).
        self.assertEqual(
            guard.strip_wrappers(["exec", "-a", "myname", "kubectl", "delete"], {}),
            ["kubectl", "delete"])
        self.assertEqual(
            guard.strip_wrappers(["/usr/bin/time", "-o", "out.txt", "kubectl", "delete"], {}),
            ["kubectl", "delete"])
        self.assertEqual(
            guard.strip_wrappers(["/usr/bin/time", "-f", "%e", "kubectl", "delete"], {}),
            ["kubectl", "delete"])
        self.assertEqual(
            guard.strip_wrappers(["command", "time", "-o", "out.txt", "kubectl", "delete"], {}),
            ["kubectl", "delete"])
        self.assertEqual(
            guard.strip_wrappers(["sudo", "-T", "30", "kubectl", "delete"], {}),
            ["kubectl", "delete"])
        self.assertEqual(
            guard.strip_wrappers(["sudo", "-C", "3", "-R", "/tmp", "kubectl", "delete"], {}),
            ["kubectl", "delete"])
        self.assertEqual(
            guard.strip_wrappers(["sudo", "--command-timeout", "30", "kubectl", "delete"], {}),
            ["kubectl", "delete"])
        # `-P utilpath` is BSD env's; GNU env has no such option.
        self.assertEqual(
            guard.strip_wrappers(["env", "-P", "/usr/bin", "kubectl", "delete"], {}),
            ["kubectl", "delete"])
        # Flags that take no value still come off one at a time.
        self.assertEqual(
            guard.strip_wrappers(["exec", "-c", "-l", "kubectl", "delete"], {}),
            ["kubectl", "delete"])

    def test_bundled_value_flag_skips_its_value(self):
        # A value-taking flag at the end of a bundle takes the next word, one
        # earlier in the bundle takes the rest of the word (Q200).
        for argv in (["sudo", "-nu", "root"], ["sudo", "-bg", "wheel"],
                     ["sudo", "-nuroot"], ["env", "-iu", "FOO"],
                     ["env", "-iC", "/tmp"], ["exec", "-ca", "gate"],
                     ["timeout", "-vk", "5", "10"], ["timeout", "-vsKILL", "10"],
                     ["/usr/bin/time", "-po", "out.txt"],
                     ["command", "-p", "time", "-po", "out.txt"]):
            with self.subTest(argv=argv):
                self.assertEqual(
                    guard.strip_wrappers(argv + ["kubectl", "delete"], {}),
                    ["kubectl", "delete"])

    def test_abbreviated_long_value_flag_skips_its_value(self):
        # getopt_long takes any unique prefix of a long option (Q228).
        for argv in (["timeout", "--kill", "5", "10"], ["timeout", "--k", "5", "10"],
                     ["timeout", "--sig", "KILL", "5"], ["sudo", "--us", "root"],
                     ["env", "--uns", "FOO"], ["env", "--ch", "/tmp"],
                     ["stdbuf", "--out", "L"], ["/usr/bin/time", "--f", "%e"]):
            with self.subTest(argv=argv):
                self.assertEqual(
                    guard.strip_wrappers(argv + ["kubectl", "delete"], {}),
                    ["kubectl", "delete"])

    def test_ambiguous_or_bare_long_prefix_stays_one_word(self):
        # `--c` prefixes four of sudo's value flags, which sudo rejects, and
        # `--` ends the options rather than abbreviating one.
        self.assertEqual(guard.wrapper_option(
            ["--c", "x"], guard.WRAPPER_VALUE_OPTS["sudo"])[0], 1)
        self.assertEqual(guard.wrapper_option(
            ["--", "x"], frozenset({"--only"}))[0], 1)
        self.assertEqual(
            guard.strip_wrappers(["timeout", "--", "5", "kubectl", "delete"], {}),
            ["kubectl", "delete"])

    def test_scheduling_wrappers_strip_to_the_command(self):
        # Q229: util-linux 2.41 and GNU nice 9.7 run the command after each.
        for argv in (["nice"], ["nice", "-n", "5"], ["nice", "-n5"], ["nice", "-5"],
                     ["nice", "-n", "-5"], ["nice", "--adj", "5"],
                     ["ionice", "-c", "3"], ["ionice", "-t", "-c3"],
                     ["setsid"], ["setsid", "-w"],
                     # chrt and taskset take an operand before the command.
                     ["chrt", "-o", "0"], ["chrt", "-T", "1", "-d", "0"],
                     ["taskset", "-c", "0"], ["taskset", "0x1"]):
            with self.subTest(argv=argv):
                self.assertEqual(
                    guard.strip_wrappers(argv + ["kubectl", "delete"], {}),
                    ["kubectl", "delete"])

    def test_wrappers_chain_through_each_other(self):
        for argv in (["sudo", "nice", "-n", "5", "timeout", "10"],
                     ["chrt", "-o", "0", "nice", "nice"],
                     ["taskset", "-c", "0", "sudo", "-u", "root"],
                     ["setsid", "-f", "ionice", "-c3", "env", "A=1"]):
            with self.subTest(argv=argv):
                self.assertEqual(
                    guard.strip_wrappers(argv + ["kubectl", "delete"], {}),
                    ["kubectl", "delete"])

    def test_stdbuf_and_unbuffer_strip_like_other_wrappers(self):
        # Both prefix a command the way `nohup` does (Q161). stdbuf's mode
        # flags take a value attached or separate; the long forms are GNU's.
        for argv in (["stdbuf", "-oL", "kubectl", "delete"],
                     ["stdbuf", "-o", "L", "kubectl", "delete"],
                     ["stdbuf", "--output=L", "kubectl", "delete"],
                     ["stdbuf", "--output", "L", "kubectl", "delete"],
                     ["stdbuf", "-i", "0", "-o", "L", "-e", "0",
                      "kubectl", "delete"],
                     ["unbuffer", "kubectl", "delete"],
                     ["unbuffer", "-p", "kubectl", "delete"]):
            with self.subTest(argv=argv):
                self.assertEqual(guard.strip_wrappers(argv, {}),
                                 ["kubectl", "delete"])

    def test_env_split_string_reads_every_spelling(self):
        # `env -S STRING` puts the command inside STRING (Q159).
        for argv in (["env", "-S", "kubectl delete"],
                     ["env", "-Skubectl delete"],
                     ["env", "--split-string=kubectl delete"],
                     ["env", "--split-string", "kubectl delete"],
                     # Any prefix from `--s` up is unambiguous to GNU env (Q228).
                     ["env", "--s", "kubectl delete"],
                     ["env", "--spl=kubectl delete"],
                     # Operands after STRING are appended to the command, not
                     # made positional parameters as `bash -c` would.
                     ["env", "-S", "kubectl", "delete"],
                     # STRING may carry env's own options, and another wrapper.
                     ["env", "-S", "-u FOO kubectl delete"],
                     ["env", "-S", "sudo kubectl delete"],
                     # A bundle ending in `S` takes the string too (Q287).
                     ["env", "-iS", "kubectl delete"],
                     ["env", "-vS", "kubectl delete"],
                     ["env", "-i0S", "kubectl delete"],
                     ["env", "-iSkubectl delete"],
                     ["env", "-uX", "-iS", "kubectl delete"]):
            with self.subTest(argv=argv):
                self.assertEqual(guard.strip_wrappers(argv, {}),
                                 ["kubectl", "delete"])

    def test_env_options_stop_at_the_first_assignment(self):
        # Real env runs a program called `-S` here and fails, so there is no
        # command behind it: the token must be left as the tool, not read as
        # a flag. Same for a value-taking flag.
        self.assertEqual(
            guard.strip_wrappers(["env", "A=1", "-S", "kubectl delete"], {}),
            ["-S", "kubectl delete"])
        self.assertEqual(
            guard.strip_wrappers(["env", "A=1", "-u", "F", "kubectl"], {}),
            ["-u", "F", "kubectl"])

    def test_env_split_string_that_will_not_tokenize_is_left_alone(self):
        # An unterminated quote makes env exit without running anything, so
        # the guard must not invent a command from it.
        self.assertIsNone(guard.env_split_string(["-S", 'kubectl "x']))
        self.assertIsNone(guard.env_split_string(["-S"]))
        self.assertIsNone(guard.env_split_string(["-u", "FOO"]))
        self.assertIsNone(guard.env_split_string(["-iS", 'kubectl "x']))
        # `-u` takes the `S` as its value, so no string is split.
        self.assertIsNone(guard.env_split_string(["-uS", "kubectl"]))

    def test_command_wrapper_strips_only_an_invocation(self):
        # `command kubectl delete` runs kubectl, so the wrapper comes off.
        self.assertEqual(
            guard.strip_wrappers(["command", "kubectl", "delete", "ns"], {}),
            ["kubectl", "delete", "ns"])
        self.assertEqual(
            guard.strip_wrappers(["command", "-p", "kubectl", "delete", "ns"], {}),
            ["kubectl", "delete", "ns"])
        # `command -v` runs nothing, so the operands are names rather than a
        # command: leaving `command` in place makes the segment uncovered (Q142).
        self.assertEqual(
            guard.strip_wrappers(["command", "-v", "kubectl", "kubeconform"], {}),
            ["command", "-v", "kubectl", "kubeconform"])

    def test_peel_sudo_run_nothing(self):
        # The five modes that run no command (Q157).
        for flags in (["-l"], ["-v"], ["-e"], ["-K"], ["-U", "bob", "-l"],
                      ["--list"], ["--validate"], ["--edit"],
                      ["--remove-timestamp"], ["--other-user=bob", "-l"],
                      ["-kl"], ["-lk"],
                      # And the version and help sudo shares with every
                      # wrapper, by unique prefix too (Q181).
                      ["-V"], ["-nV"], ["--version"], ["--help"], ["--vers"],
                      ["--he"], ["--li"]):
            with self.subTest(flags=flags):
                self.assertIsNone(guard.peel_sudo(flags + ["kubectl"]))
        # `-k` runs the command when given one -- the opposite answer to `-K`,
        # differing only in case. `-h` before a plain word names a host
        # (Q158), and `--h` is a prefix of both `--help` and `--host`.
        for flags in (["-k"], ["-u", "root"], ["-i"], ["-s"], ["-b"],
                      ["-h"], ["--h"], ["-uV"], ["--"], ["-p", "prompt"],
                      # A value that looks like a mode is a value, not a mode.
                      ["-p", "-l"], ["-u", "-e"]):
            with self.subTest(flags=flags):
                self.assertIsNotNone(guard.peel_sudo(flags + ["kubectl"]))
        # `-h` with nothing, or an option, after it is `--help` (Q158).
        for operands in (["-h"], ["-h", "-n", "kubectl"], ["-h", "--", "kubectl"],
                         ["-u", "bob", "-h"]):
            with self.subTest(operands=operands):
                self.assertIsNone(guard.peel_sudo(operands))

    def test_attached_flag_value_is_not_scanned_for_modes(self):
        # A short flag's value can be attached to it, and a username or a
        # prompt is free to contain a mode letter. Testing the whole token
        # read `sudo -uKarl` as `--remove-timestamp`, which defers a command
        # sudo really runs -- fail-open, so both directions are pinned.
        for flags in (["-uKarl"], ["-pplease"], ["-pEnter"], ["-gwheel"],
                      ["-Ttimeout"], ["-pl"], ["-Tl"]):
            with self.subTest(flags=flags):
                self.assertIsNotNone(guard.peel_sudo(flags + ["kubectl"]))
        # The walk stops at the value and not before it, so a mode letter
        # bundled ahead of a value-taking flag still counts.
        for flags in (["-lp"], ["-lu"], ["-vp"]):
            with self.subTest(flags=flags):
                self.assertIsNone(guard.peel_sudo(flags + ["kubectl"]))

    def test_sudo_wrapper_strips_only_an_invocation(self):
        # A real invocation still has sudo peeled off.
        self.assertEqual(
            guard.strip_wrappers(["sudo", "-k", "kubectl", "delete"], {}),
            ["kubectl", "delete"])
        self.assertEqual(
            guard.strip_wrappers(["sudo", "--", "kubectl", "delete"], {}),
            ["kubectl", "delete"])
        # A run-nothing mode leaves sudo in place, so the segment is uncovered.
        self.assertEqual(
            guard.strip_wrappers(["sudo", "-l", "kubectl", "delete"], {}),
            ["sudo", "-l", "kubectl", "delete"])

    def test_sudo_assignment_operands_peel_into_the_env(self):
        # sudo's `NAME=value` operands, by its own `is_envar`, interleaved
        # with its options; `--` ends both (Q240).
        for argv, rest, assigned in (
                (["FOO=1", "kubectl"], ["kubectl"], {"FOO": "1"}),
                (["-u", "root", "FOO=1", "kubectl"], ["kubectl"], {"FOO": "1"}),
                (["FOO=1", "-u", "root", "kubectl"], ["kubectl"], {"FOO": "1"}),
                (["A=1", "-n", "B=2", "kubectl"], ["kubectl"],
                 {"A": "1", "B": "2"}),
                (["a b=c", "kubectl"], ["kubectl"], {"a b": "c"}),
                (["A=1", "--", "kubectl"], ["kubectl"], {"A": "1"}),
                # After `--`, and for a word starting `/` or `=`, sudo runs
                # the word as the command.
                (["--", "A=1", "kubectl"], ["A=1", "kubectl"], {}),
                (["/x=1", "kubectl"], ["/x=1", "kubectl"], {}),
                (["=x", "kubectl"], ["=x", "kubectl"], {})):
            with self.subTest(argv=argv):
                self.assertEqual(guard.peel_sudo(argv), (rest, assigned))
        # A run-nothing mode after an assignment is still that mode.
        self.assertIsNone(guard.peel_sudo(["A=1", "-l", "kubectl"]))
        env = {}
        self.assertEqual(
            guard.strip_wrappers(["sudo", "KUBECONFIG=/k", "kubectl", "get"], env),
            ["kubectl", "get"])
        self.assertEqual(env, {"KUBECONFIG": "/k"})

    def test_is_command_lookup(self):
        self.assertTrue(guard.is_command_lookup(["-v", "kubectl"]))
        self.assertTrue(guard.is_command_lookup(["-V", "kubectl"]))
        self.assertTrue(guard.is_command_lookup(["-pv", "kubectl"]))
        self.assertFalse(guard.is_command_lookup(["kubectl", "delete"]))
        self.assertFalse(guard.is_command_lookup(["-p", "kubectl", "delete"]))
        # `--` ends the flags, so the `-v` after it is the guarded command's.
        self.assertFalse(guard.is_command_lookup(["--", "kubectl", "-v"]))

    def test_flag_values_both_forms(self):
        argv = ["kubectl", "--context=a", "delete", "--namespace", "b"]
        self.assertEqual(guard.first_flag_value(argv, ("--context",)), "a")
        self.assertEqual(guard.first_flag_value(argv, ("--namespace",)), "b")

    def test_words_skip_flag_values(self):
        argv = ["kubectl", "-n", "kube-system", "delete", "pod", "x"]
        self.assertEqual(guard.words_of(argv, guard.KUBE_VALUE_FLAGS),
                         ["delete", "pod", "x"])


class HeredocTests(unittest.TestCase):
    """A heredoc with a quoted delimiter is literal — the shell expands
    nothing and runs nothing from the body — so the body must not be scanned
    for commands (issue #28). Everything else keeps its current treatment."""

    def strip(self, raw):
        return guard.strip_quoted_heredocs(raw)

    def test_quoted_delimiter_drops_body(self):
        for opener in ("<<'EOF'", '<<"EOF"', "<<\\EOF"):
            with self.subTest(opener=opener):
                self.assertEqual(
                    self.strip("git commit -F - %s\nkubectl delete ns x\nEOF"
                               % opener),
                    "git commit -F - %s\nEOF" % opener)

    def test_unquoted_delimiter_keeps_body(self):
        # <<EOF genuinely expands, so the body stays under inspection.
        raw = "cat <<EOF\nkubectl delete ns x\nEOF"
        self.assertEqual(self.strip(raw), raw)

    def test_tab_stripped_form(self):
        self.assertEqual(
            self.strip("cat <<-'EOF'\n\tkubectl delete ns x\n\tEOF"),
            "cat <<-'EOF'\n\tEOF")

    def test_missing_terminator_keeps_everything(self):
        # Unterminated: we may have misparsed, so strip nothing.
        raw = "cat <<'EOF'\nkubectl delete ns x"
        self.assertEqual(self.strip(raw), raw)

    def test_here_string_is_not_a_heredoc(self):
        raw = "cat <<< 'text'\nkubectl delete ns x"
        self.assertEqual(self.strip(raw), raw)

    def test_operator_inside_quotes_is_text(self):
        # `<<` inside a quoted word is not a redirection.
        raw = "echo \"see <<'EOF' below\"\nkubectl delete ns x\nEOF"
        self.assertEqual(self.strip(raw), raw)

    def test_left_shift_is_not_a_heredoc(self):
        raw = "x=$((1<<2)); kubectl delete ns x"
        self.assertEqual(self.strip(raw), raw)

    def test_multiple_heredocs_on_one_line(self):
        # Bodies arrive in opener order; only the quoted one is dropped.
        self.assertEqual(
            self.strip("cmd <<'A' <<B\nkubectl delete ns a\nA\n"
                       "kubectl delete ns b\nB"),
            "cmd <<'A' <<B\nA\nkubectl delete ns b\nB")

    def test_commands_after_the_body_still_parse(self):
        tokens = guard.tokenize("cat <<'EOF'\nnoise\nEOF\nkubectl delete ns x")
        self.assertIn(["kubectl", "delete", "ns", "x"],
                      guard.split_simple_commands(tokens))


class QuotedOperatorDecisionTests(unittest.TestCase):
    """End-to-end: a quoted operator word must not hide a covered command.

    Measured 2026-09-10 before the fix: `kubectl --context=prod delete pod x`
    denied, and the same command with a `';'` after `kubectl` returned no
    decision at all -- the flags naming the target had been cut into a segment
    headed by `--context=prod`.
    """

    def test_a_quoted_operator_does_not_hide_the_target(self):
        for word in ("';'", '"|"', r"\;", "'&&'"):
            with self.subTest(word=word):
                decision, _ = run_hook(
                    "kubectl %s --context=prod delete pod x" % word)
                self.assertEqual(decision, "deny")

    def test_a_real_operator_still_splits(self):
        decision, _ = run_hook("true; kubectl --context=prod delete pod x")
        self.assertEqual(decision, "deny")

    def test_a_deny_names_the_write_it_discards(self):
        # Q204: the deny refuses the whole call, so the bundled write never
        # happens. The same deny with no write is the control.
        decision, reason = run_hook(
            "kubectl --context=prod delete pod x | tee out.log")
        self.assertEqual(decision, "deny")
        self.assertIn("did not happen either: `tee out.log`", reason)
        decision, reason = run_hook("kubectl --context=prod delete pod x")
        self.assertEqual(decision, "deny")
        self.assertNotIn("did not happen either", reason)

    def test_an_unquoted_backtick_still_splits(self):
        # The pre-lex `\`` -> `;` rewrite is what makes this a separate
        # segment, and it must survive a rule keyed on quoting.
        decision, _ = run_hook("echo `kubectl --context=prod delete pod x`")
        self.assertEqual(decision, "deny")


class HeredocDecisionTests(unittest.TestCase):
    """End-to-end: the repros from issue #28."""

    def test_backticked_command_in_commit_message_defers(self):
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        decision, _ = run_hook(
            "git commit --dry-run -F - <<'EOF'\ntest: probe\n\n"
            "body mentions `helm uninstall` in backticks\nEOF", home=home)
        self.assertIsNone(decision)

    def test_command_shaped_line_in_commit_message_defers(self):
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        decision, _ = run_hook(
            "git commit -F - <<'EOF'\ndocs: pin the chart version\n\n"
            "    kubectl apply -f https://example.invalid/crd.yaml\nEOF",
            home=home)
        self.assertIsNone(decision)

    def test_python_heredoc_body_defers(self):
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        decision, _ = run_hook(
            "python3 - <<'PY'\nprint('run kubectl delete ns payments')\nPY",
            home=home)
        self.assertIsNone(decision)

    def test_unquoted_heredoc_body_still_judged(self):
        # <<EOF expands, so a command in the body is still evaluated.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        decision, _ = run_hook(
            "cat <<EOF\n$(kubectl delete ns payments)\nEOF", home=home)
        self.assertEqual(decision, "deny")

    def test_command_after_a_heredoc_still_judged(self):
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        decision, _ = run_hook(
            "cat <<'EOF'\nnoise\nEOF\nkubectl delete ns payments", home=home)
        self.assertEqual(decision, "deny")

    def test_unquoted_body_is_read_with_its_escapes_removed(self):
        # Q284: bash removes the backslash from \` \$ \\ and a newline in an
        # unquoted body before the command reads it. Each shape was driven on
        # bash 5.3.15 with `echo RAN` in place of the kubectl command.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        k = "kubectl delete ns payments"
        for body, want in (
                ("echo \\`true\\` ; %s", "deny"),         # control
                ("echo \\`true # c\\` ; %s", "deny"),
                ("echo \\`true # c\\`\\\n; %s", "deny"),
                ("\\$(%s)", "deny"),
                ("x=\\\\$(echo a) ; %s", "deny"),
                # Inside double quotes the inner shell still runs these.
                ('echo "\\$(%s)"', "deny"),
                ('echo "\\`%s\\`"', "deny"),
                ("echo '\\$(%s)'", None),
                # `\\` leaves `\`, which then continues the line into echo's
                # arguments, so the inner shell runs no kubectl.
                ("echo a \\\\\n%s", None)):
            with self.subTest(body=body):
                decision, _ = run_hook(
                    "bash <<EOF\n%s\nEOF" % (body % k), home=home)
                self.assertEqual(decision, want)

    def test_quoted_body_keeps_its_escapes(self):
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        decision, _ = run_hook(
            "bash <<'EOF'\necho \\`true # c\\` ; kubectl delete ns payments\nEOF",
            home=home)
        self.assertIsNone(decision)

    def test_unterminated_heredoc_still_judged(self):
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        decision, _ = run_hook(
            "cat <<'EOF'\nkubectl delete ns payments", home=home)
        self.assertEqual(decision, "deny")


class CommandSubstitutionDecisionTests(unittest.TestCase):
    """End-to-end: a command substitution bash runs is judged wherever it sits
    (Q196). Measured before the fix: every double-quoted shape below, and every
    quoted one inside an unquoted heredoc body, returned no decision while bash
    ran the command."""

    K = "kubectl delete ns payments"

    def decide(self, command):
        return run_hook(command, home=make_home(kubeconfig=KUBECONFIG_PROD))[0]

    def test_double_quoted_substitution_is_judged(self):
        for shape in ('echo "`%s`"', 'X="`%s`"', 'echo "$(%s)"', 'X="$(%s)"',
                      'echo "a $(%s) b" | cat', 'echo "$(echo "$(%s)")"'):
            with self.subTest(shape=shape):
                self.assertEqual(self.decide(shape % self.K), "deny")

    def test_a_dollar_double_paren_closed_by_one_paren_is_judged(self):
        # bash runs `$((echo x) ; cmd)` as a substitution around a subshell,
        # not arithmetic; the nested double-quoted form deferred (Q338).
        for shape in ('echo $((echo x) ; %s)', 'x=$((echo x) ; %s)',
                      'echo "$(echo "$((echo x) ; %s)")"'):
            with self.subTest(shape=shape):
                self.assertEqual(self.decide(shape % self.K), "deny")

    def test_a_comment_in_quoted_arithmetic_is_judged(self):
        # In double quotes bash reads ` # ))` as a comment, so the `$((` does
        # not close there and runs as `$( (` (Q375).
        for shape in ('echo "$(( 1 # ))\n) ; %s)"',
                      'echo "$(( 1 # (\n) ; %s ))"'):
            with self.subTest(shape=shape):
                self.assertEqual(self.decide(shape % self.K), "deny")

    def test_a_substitution_in_arithmetic_is_judged(self):
        # bash runs it, and a quote in arithmetic is text (Q362).
        for shape in ('echo "$(( $(%s) ))"', "echo $(( '$(%s)' ))"):
            with self.subTest(shape=shape):
                self.assertEqual(self.decide(shape % self.K), "deny")

    def test_single_quoted_substitution_stays_literal(self):
        for shape in ("echo '`%s`'", "echo '$(%s)'", "echo '\"$(%s)\"'",
                      'echo "\\$(%s)"', 'echo hi # "$(%s)"'):
            with self.subTest(shape=shape):
                self.assertIsNone(self.decide(shape % self.K))

    def test_quotes_in_an_unquoted_heredoc_body_are_text(self):
        for line in ('x = "`%s`"', "x = '`%s`'", "x = '$(%s)'",
                     "don't\n$(%s)"):
            with self.subTest(line=line):
                self.assertEqual(
                    self.decide("cat <<EOF\n%s\nEOF" % (line % self.K)), "deny")

    def test_quoted_delimiter_heredoc_still_suppresses(self):
        self.assertIsNone(
            self.decide("cat <<'EOF'\n\"`%s`\"\nEOF" % self.K))

    def test_word_holding_a_substitution_keeps_its_text(self):
        # The body is judged on its own, and the flag it fills reads as an
        # unresolved target rather than being cut out of the argv -- which is
        # what the unquoted form's `(` did before, deferring the command.
        for flag in ('--context="$(cat ctx)"', '--context=$(cat ctx)'):
            with self.subTest(flag=flag):
                decision, reason = run_hook(
                    'kubectl %s delete ns x' % flag, home=make_home())
                self.assertEqual(decision, "ask")
                self.assertIn("'$(cat ctx)'", reason)

    def test_private_use_text_is_not_read_as_a_marker(self):
        # Nerd Font glyphs live in U+E000 onwards, so pasted text can carry the
        # characters a substitution is masked with.
        for command in ("echo \ue000x; %s", 'echo \ue000\ue001 "$(%s)"'):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command % self.K), "deny")
        # Every one of the first 256 is taken, so the sentinels must come from
        # further out.
        crowded = "".join(map(chr, range(0xe000, 0xe100)))
        self.assertEqual(self.decide('echo %s "$(%s)"' % (crowded, self.K)), "deny")
        tokens = guard.tokenize('echo "\ue000x$(true)\ue001"')
        self.assertEqual(guard.split_simple_commands(tokens),
                         [["true"], ["echo", "\ue000x$(true)\ue001"]])

    @staticmethod
    def nest(k, inner):
        for _ in range(k):
            inner = 'echo "$(%s)"' % inner
        return inner

    def test_nesting_past_the_cap_asks(self):
        # Unbounded, the recursion raised RecursionError near 500 levels and
        # the hook deferred (Q342). Past the cap a body is read afresh, so a
        # production target still denies there, down to the 545 levels the
        # budget reaches, and everything else past the cap asks (Q396).
        cap = guard.MAX_SUBST_DEPTH
        reach = (cap + 1) * (guard._DEEP_BODY_BUDGET + 1) - 1
        prod = "kubectl --context gke_acme_prod-us delete ns payments"
        dev = "kubectl --context kind-ci delete ns payments"
        for k, inner, want in ((1, prod, "deny"), (cap, prod, "deny"),
                               (cap + 1, prod, "deny"), (500, prod, "deny"),
                               (reach, prod, "deny"), (reach + 1, prod, "ask"),
                               (cap + 1, dev, "ask"), (500, dev, "ask"),
                               (cap, "true", None), (cap + 1, "true", "ask")):
            with self.subTest(k=k, inner=inner):
                decision, reason = run_hook(
                    self.nest(k, inner), home=make_home(kubeconfig=KUBECONFIG_PROD))
                self.assertEqual(decision, want)
                if want == "ask":
                    self.assertIn("nested more than %d levels" % cap, reason)

    def test_alternating_nest_past_the_old_limit_does_not_defer(self):
        # 1,000 levels alternating `${…}` and `$( )` crashed the unbounded
        # recursion. The production target 500 substitutions down is read.
        def alt(inner):
            for i in range(1000):
                inner = ('echo ${X:-%s}' if i % 2 else 'echo $(%s)') % inner
            return inner
        for inner, want in (
                ("kubectl --context gke_acme_prod-us delete ns payments", "deny"),
                ("kubectl --context kind-ci delete ns payments", "ask")):
            with self.subTest(want=want):
                self.assertEqual(run_hook(alt(inner))[0], want)

    def test_shallow_command_beside_a_deep_nest_is_still_judged(self):
        # The row's trap: the kubectl sits at depth 1, after 500 levels the
        # guard stops reading.
        trap = ('echo "$(' + self.nest(500, 'echo ")"')
                + ' ; kubectl --context gke_acme_prod-us delete ns payments)"')
        self.assertEqual(self.decide(trap), "deny")

    def test_substitution_is_hoisted_ahead_of_its_command(self):
        tokens = guard.tokenize('a; X=1 echo "x$(%s)y" z && b' % self.K)
        self.assertEqual(guard.split_simple_commands(tokens), [
            ["a"], ["kubectl", "delete", "ns", "payments"],
            ["X=1", "echo", "x$(%s)y" % self.K, "z"], ["b"]])


class WithinTests(unittest.TestCase):
    def test_it_matches_a_scan_of_every_run(self):
        for runs in ((), ((0, 0, '"'),), ((0, 0, '"'), (0, 3, "'"), (3, 3, '"'),
                                          (5, 9, '"'), (9, 11, "'"))):
            inside = guard._within(runs)
            for pos in range(13):
                with self.subTest(runs=runs, pos=pos):
                    self.assertEqual(
                        inside(pos), any(a <= pos < b for a, b, _ in runs))


class ExpandVarsTests(unittest.TestCase):
    """Unit tests for the conservative $VAR / ${VAR} expander (Q11)."""

    def test_simple_and_braced(self):
        env = {"CTX": "kind-ci"}
        self.assertEqual(guard.expand_vars("$CTX", env), "kind-ci")
        self.assertEqual(guard.expand_vars("${CTX}", env), "kind-ci")
        self.assertEqual(guard.expand_vars("gke_${CTX}_x", env), "gke_kind-ci_x")

    def test_undefined_stays_literal(self):
        # Never blanked — an unresolvable ref must stay UNKNOWN, not vanish.
        self.assertEqual(guard.expand_vars("$NOPE", {}), "$NOPE")
        self.assertEqual(guard.expand_vars("${NOPE}", {}), "${NOPE}")

    def test_partial_expansion_leaves_undefined(self):
        env = {"P": "acme_dev"}
        self.assertEqual(guard.expand_vars("gke_${P}_${Z}", env), "gke_acme_dev_${Z}")

    def test_operator_and_substitution_forms_declined(self):
        # These $ forms are NOT simple refs: left untouched so the value stays
        # literal and errs toward a prompt/deny rather than a wrong expansion.
        env = {"V": "kind-ci"}
        for form in ("${V:+alt}", "${V+alt}", "${V%x}", "${V/a/b}", "${V:0:2}",
                     "${#V}", "${!V}", "$(get-ctx)", "$((1+2))",
                     "$1", "$@", "$$", "$?"):
            self.assertEqual(guard.expand_vars(form, env), form, form)

    def test_an_operator_that_reads_the_name_whole(self):
        # (form, C=kind-ci, C empty, C unset by `env -u`), as bash reads them.
        # Where bash stops with an error the form is left as written.
        self.assertEqual(guard.expand_vars("${C:-x}", {"C": "a"}), "${C:-x}")
        operators = unittest.mock.patch.object(guard, "_operators", True)
        operators.start()
        self.addCleanup(operators.stop)
        for form, held, empty, unset in (
                ("${C:-x}", "kind-ci", "x", "x"), ("${C-x}", "kind-ci", "", "x"),
                ("${C:=x}", "kind-ci", "x", "x"), ("${C=x}", "kind-ci", "", "x"),
                ("${C:?x}", "kind-ci", "${C:?x}", "${C:?x}"),
                ("${C?x}", "kind-ci", "", "${C?x}"),
                ("a${C:-$D}b", "akind-cib", "adevb", "adevb"),
                ("${C:-${D:-x}}", "kind-ci", "dev", "dev"),
                ("${C:-${E:-x}}", "kind-ci", "${E:-x}", "${E:-x}"),
                ("${C:-$(f \"{}\" })}", "kind-ci", "$(f \"{}\" })", "$(f \"{}\" })"),
                ("${C:-x", "kind-ci", "x", "x")):
            for value, want in (("kind-ci", held), ("", empty),
                                (guard.Unset(), unset)):
                with self.subTest(form=form, value=value, kind=type(value)):
                    self.assertEqual(guard.expand_vars(
                        form, {"C": value, "D": "dev"}), want)
            self.assertEqual(guard.expand_vars("${C:-x}", {"D": "dev"}), "${C:-x}")

    def test_prefix_resolves_left_to_right(self):
        env, _ = guard.extract_env_prefix(
            ["P=acme_prod", "Z=us-east1", "CTX=gke_${P}_${Z}", "kubectl"], {})
        self.assertEqual(env["CTX"], "gke_acme_prod_us-east1")


class VariableExpansionDecisionTests(unittest.TestCase):
    """End-to-end: a target pinned through a shell variable classifies by its
    value, not the literal `$CTX` (Q11). This both silences the dominant
    friction source and closes a hole where a prod target behind a variable
    downgraded from deny to ask."""

    def test_assigned_nonprod_var_defers(self):
        decision, _ = run_hook("CTX=kind-ci; kubectl --context $CTX delete ns x")
        self.assertIsNone(decision)

    def test_inline_prod_var_denies(self):
        decision, reason = run_hook(
            "CTX=gke_acme_prod-us kubectl --context $CTX delete ns x")
        self.assertEqual(decision, "deny")
        self.assertIn("gke_acme_prod-us", reason)

    def test_chained_nested_braces_prod_denies(self):
        decision, reason = run_hook(
            "P=acme_prod; Z=us-east1-b; C=c; "
            "CTX=gke_${P}_${Z}_${C} kubectl --context $CTX delete ns x")
        self.assertEqual(decision, "deny")
        self.assertIn("gke_acme_prod_us-east1-b_c", reason)

    def test_chained_nested_braces_nonprod_defers(self):
        decision, _ = run_hook(
            "P=acme_dev; Z=z; C=c; "
            "CTX=gke_${P}_${Z}_${C}; kubectl --context $CTX delete ns x")
        self.assertIsNone(decision)

    def test_export_persists_across_segments(self):
        d1, _ = run_hook("export CTX=kind-ci; kubectl --context $CTX delete ns x")
        self.assertIsNone(d1)
        d2, r2 = run_hook("export CTX=gke_acme_prod; kubectl --context $CTX delete ns x")
        self.assertEqual(d2, "deny")
        self.assertIn("gke_acme_prod", r2)

    def test_undefined_var_still_prompts(self):
        # Unresolved → literal `$NOPE` → UNKNOWN explicit target → ask.
        decision, reason = run_hook("kubectl --context $NOPE apply -f m.yaml")
        self.assertEqual(decision, "ask")

    def test_bare_var_does_not_leak_into_child_shell(self):
        # A bare (unexported) shell var is NOT visible to a `bash -c` child, so
        # it must not expand there. The nested body then has no explicit target
        # and its unpinned mutation must not be silently deferred as nonprod.
        decision, _ = run_hook(
            "CTX=kind-ci; bash -c 'kubectl --context $CTX delete ns x'")
        self.assertNotEqual(decision, None,
                            "bare var leaked into child shell → false defer")

    def test_inline_var_is_exported_to_child_shell(self):
        # An inline `CTX=x bash -c ...` DOES export CTX to the child, so it
        # resolves there and a nonprod value defers.
        decision, _ = run_hook(
            "CTX=kind-ci bash -c 'kubectl --context $CTX delete ns x'")
        self.assertIsNone(decision)

    # --- Q131: who expands a `-c` body depends on how it was quoted ---------
    # A single-quoted body reaches the child verbatim, so only exported names
    # resolve. A double-quoted one is expanded by the PARENT while building the
    # argument, so a bare shell var resolves and its value reaches the tool.

    def test_double_quoted_child_body_resolves_bare_parent_var(self):
        # bash runs this against gke_acme_prod-us, so the guard must too.
        decision, reason = run_hook(
            'CTX=gke_acme_prod-us; bash -c "kubectl --context $CTX delete ns x"')
        self.assertEqual(decision, "deny")
        self.assertIn("gke_acme_prod-us", reason)

    def test_double_quoted_child_body_nonprod_defers(self):
        # The same expansion the row above relies on, resolving the other way:
        # a nonprod value must stop prompting, not merely deny more often.
        decision, _ = run_hook(
            'CTX=kind-ci; bash -c "kubectl --context $CTX delete ns x"')
        self.assertIsNone(decision)

    def test_single_quoted_child_body_keeps_exported_only(self):
        # The other side of the same branch: a bare var is NOT visible to a
        # single-quoted body, so `$CTX` stays literal and the target is UNKNOWN.
        # Expanding here would be the over-expansion the two-scope model
        # exists to prevent.
        decision, reason = run_hook(
            "CTX=gke_acme_prod-us; bash -c 'kubectl --context $CTX delete ns x'")
        self.assertEqual(decision, "ask")
        self.assertIn("$CTX", reason)

    def test_unquoted_child_body_resolves_bare_parent_var(self):
        decision, reason = run_hook(
            "CTX=gke_acme_prod-us; bash -c kubectl\\ --context\\ $CTX\\ delete\\ ns\\ x")
        self.assertEqual(decision, "deny")
        self.assertIn("gke_acme_prod-us", reason)

    def test_mixed_quoting_child_body_under_expands(self):
        # `'...'"$CTX"'...'` glues into one token whose quoting no longer says
        # which runs the parent expanded. Keeping the child's env under-expands
        # (ask, not deny), which is the safe direction -- bash does reach the
        # prod context here, so this is a deliberate floor rather than parity.
        decision, _ = run_hook(
            "CTX=gke_acme_prod-us; bash -c 'kubectl --context '\"$CTX\"' delete ns x'")
        self.assertEqual(decision, "ask")

    # --- Q348: a `$` the parent leaves as text expands in the child ---------
    # `"\$X"` and `"$"X` hand the child `$X`, as a live `"$X"` would not, and
    # the child never sees an unexported X. bash 5.3.15 with X=parent prints
    # `[]` for `bash -c "echo [\$X]"` and `bash -c "echo [$""X]"`.

    def test_escaped_dollar_in_child_body_reads_the_childs_value(self):
        decision, reason = run_hook(
            'X=kind-ci; bash -c "\\$X kubectl --context=gke_acme_prod-us '
            'delete pod x"')
        self.assertEqual(decision, "deny")
        self.assertIn("gke_acme_prod-us", reason)

    def test_dollar_ended_by_a_quote_in_child_body_reads_the_childs_value(self):
        decision, _ = run_hook(
            'X=kind-ci; bash -c "$""X kubectl --context=gke_acme_prod-us '
            'delete pod x"')
        self.assertEqual(decision, "deny")

    def test_escaped_context_in_child_body_is_unknown(self):
        # The child reads an empty `--context=`, which is the current context.
        decision, _ = run_hook(
            'C=kind-ci; bash -c "kubectl --context=\\$C delete pod x"')
        self.assertEqual(decision, "ask")

    def test_escaped_dollar_of_an_exported_name_still_defers(self):
        # The child has the exported value, so both readings agree.
        decision, _ = run_hook(
            'export C=kind-ci; bash -c "kubectl --context=\\$C delete pod x"')
        self.assertIsNone(decision)

    def test_live_dollar_in_child_body_keeps_the_parents_value(self):
        # Only a command holding a left-alone `$` takes the child's reading,
        # so a live `"$X"` still runs `kind-ci`.
        decision, _ = run_hook(
            'X=kind-ci; bash -c "$X kubectl --context=gke_acme_prod-us '
            'delete pod x"')
        self.assertIsNone(decision)

    # --- Q365: a `$NAME` written in single quotes is text -------------------
    # bash 5.3.15 with C=p hands the child `$C` for `B='$C'; bash -c "…$B…"`
    # and for `bash -c "…$(echo '$C')…"`, and the child expands an unexported
    # C to nothing.

    def test_single_quoted_name_reaches_the_child_unexpanded(self):
        k = 'bash -c "kubectl --context=%s delete pod x"'
        for cmd in ("C=kind-ci; B='$C'; " + k % '$B',
                    "C=kind-ci; export B='$C'; " + k % '$B',
                    "C=kind-ci; B='$C' bash -c 'kubectl --context=$B "
                    "delete pod x'",
                    "C=kind-ci; " + k % "$(echo '$C')",
                    "C=kind-ci; " + k % "`echo '$C'`",
                    # Mixed quoting: the guard cannot place the run, so it
                    # also takes the literal reading.
                    "C=kind-ci; B=x'$C'; " + k % '$B',
                    "C=kind-ci; B='$C'\"\"; " + k % '$B',
                    "C=kind-ci; B=\"$C\"'y'; " + k % '$B'):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd)[0], "ask")

    def test_single_quoted_name_keeps_the_value_a_child_may_expand(self):
        # The child reads C wherever it has it, which the guard cannot always
        # see, so a production value still denies (#357 review). bash 5.3.15
        # passes the production context in each of these.
        p = "C=gke_acme_prod-us; "
        k = 'bash -c "kubectl --context=%s delete pod x"'
        for cmd in (p + "B='$C'; " + k % '$B',
                    p + "export C; B='$C'; " + k % '$B',
                    "set -a; " + p + "B='$C'; " + k % '$B',
                    p + "B='$C'; eval \"kubectl --context=$B delete pod x\"",
                    "export " + p + k % "$(echo '$C')",
                    "export " + p + k % "`echo '$C'`",
                    "export " + p + "export B='$C'; bash -c 'eval "
                    "\"kubectl --context=$B delete pod x\"'"):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd)[0], "deny")

    def test_quoted_names_the_shell_expands_still_resolve(self):
        k = 'bash -c "kubectl --context=%s delete pod x"'
        for cmd in ('C=kind-ci; B="$C"; ' + k % '$B',
                    "export C=kind-ci; B='$C'; " + k % '$B',
                    "C=kind-ci; " + k % '$(echo $C)',
                    # Inside double quotes a `'` is text, so bash expands.
                    "C=kind-ci; " + k % "'$C'"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd)[0])
        self.assertEqual(run_hook(
            "C=gke_acme_prod-us; B=\"$C\"; " + k % '$B')[0], "deny")

    # --- Q387: bash exports a name, not a value ------------------------------
    # bash 5.3.15 under `env -i`, with `echo` for kubectl, prints `p` in the
    # child for `export C=k; C=p`, `C=p; export C`, `export C; C=p`,
    # `declare -x C; C=p`, `set -a; C=p`, `set -o allexport; C=p` and
    # `set -a; eval C=p`, and `[]` for `declare C=p`, `readonly C=p`,
    # `export -n C=p`, `export C=k; declare +x C=p`, `set -a; set +a; C=p`,
    # `( set -a ); C=p` and `set -- -a; C=p`.

    K387 = "bash -c 'kubectl --context=$C delete pod x'"

    def test_a_name_exported_earlier_reaches_the_child_with_its_new_value(self):
        p = "C=gke_acme_prod-us; "
        for cmd in ("export C=kind-ci; " + p + self.K387,
                    "export C=kind-ci; B='$C'; " + p +
                    'bash -c "kubectl --context=$B delete pod x"',
                    "export C=kind-ci; true && " + p + self.K387,
                    p + "export C; " + self.K387,
                    "export C; " + p + self.K387,
                    "declare -x C; " + p + self.K387,
                    "set -a; " + p + self.K387,
                    "set -o allexport; " + p + self.K387,
                    "set -eo allexport; " + p + self.K387,
                    "set -a; eval " + p + self.K387,
                    # The attribute may be set, so the value may reach it.
                    "true || set -a; " + p + self.K387,
                    "set $X; " + p + self.K387,
                    # `+x` comes off before the value goes in, and `set -a`
                    # puts it back on.
                    "set -a; declare +x " + p + self.K387,
                    "set -a; typeset +x " + p + self.K387,
                    "true || set -a; declare +x " + p + self.K387,
                    "set -a; export C=kind-ci; declare +x C; " + p + self.K387,
                    "export C=kind-ci; f(){ local " + p + self.K387 + "; }; f"):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd)[0], "deny")

    def test_an_exported_name_reassigned_to_nonprod_defers(self):
        for cmd in ("export C=gke_acme_prod-us; C=kind-ci; " + self.K387,
                    "export C; C=kind-ci; " + self.K387,
                    "declare -x C=kind-ci; " + self.K387,
                    "set -a; C=kind-ci; " + self.K387):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd)[0])

    def test_a_name_without_the_attribute_does_not_reach_the_child(self):
        # The child reads an empty `--context=`, which is the current context.
        k = "C=kind-ci; " + self.K387
        for cmd in ("declare " + k, "typeset " + k, "readonly " + k,
                    "f(){ local " + k + "; }; f",
                    "export -n " + k,
                    "set -a; export -n " + k,
                    "export C=kind-ci; export -n C; " + self.K387,
                    "export C=gke_acme_prod-us; declare +x " + k,
                    "export C=gke_acme_prod-us; unset C; " + k,
                    "set -a; set +a; " + k,
                    "set -a; set +o allexport; " + k,
                    "( set -a ); " + k,
                    "set -- -a; " + k,
                    "true || set -a; " + k,
                    "if x; then set -a; fi; " + k):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd)[0], "ask")

    # --- Q385: env expands an `env -S` string against its own environment ---
    # bash 5.3.15, `echo` for kubectl: `CTX=kind-dev; env -S '…${CTX}…'` prints
    # `[]` under BSD env and GNU env 9.11, and so do the `\${CTX}` spellings;
    # an exported, prefixed or double-quoted CTX prints `[kind-dev]`. Both
    # expand before `-i` applies, and GNU before `-u` too.

    K385 = "kubectl --context=${CTX} delete pod x"

    def test_env_split_string_reads_envs_own_environment(self):
        k = self.K385
        for cmd in ("CTX=kind-dev; env -S '%s'" % k,
                    "CTX=kind-dev; env -S'%s'" % k,
                    "CTX=kind-dev; env --split-string='%s'" % k,
                    "CTX=kind-dev; env -iS '%s'" % k,
                    "CTX=kind-dev; env -S 'CTX=kind-ci %s'" % k,
                    # The parent left the `$` alone, so env reads it too.
                    'CTX=kind-dev; env -S "kubectl --context=\\${CTX} '
                    'delete pod x"',
                    "CTX=kind-dev; env -S kubectl\\ --context=\\${CTX}\\ "
                    "delete\\ pod\\ x",
                    "CTX=kind-dev; env -S 'kubectl --context=${CTX}'\" "
                    "delete pod x\"",
                    # A name the parent expanded to nothing stays unknown.
                    'X=1 env -S "kubectl --context=${X} delete pod x"'):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd)[0], "ask")

    def test_env_split_string_reads_an_unset_name_as_empty(self):
        # `-u CTX` leaves env's environment without CTX, so the context is
        # empty and kubectl takes the current one (Q433).
        self.assertEqual(run_hook(
            "export CTX=kind-dev; env -u CTX -S '%s'" % self.K385,
            home=make_home(kubeconfig=KUBECONFIG_PROD))[0], "deny")

    def test_env_split_string_takes_what_env_is_given(self):
        k = self.K385
        for cmd in ("export CTX=kind-dev; env -S '%s'" % k,
                    "CTX=kind-dev env -S '%s'" % k,
                    "export CTX=gke_acme_prod-us; CTX=kind-dev env -S '%s'" % k,
                    "export CTX=kind-dev; env -iS '%s'" % k,
                    'CTX=kind-dev; env -S "%s"' % k):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd)[0])
        for cmd in ("export CTX=gke_acme_prod-us; env -S '%s'" % k,
                    "export CTX=gke_acme_prod-us; env -u CTX -S '%s'" % k):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd)[0], "deny")

    # --- Q321: a prefix is applied after its command's words expand ---------
    # bash 5.3.15: `CTX=p /bin/echo "[$CTX]"` prints `[]`, and `[q]` after
    # `CTX=q`. A double-quoted `bash -c`, `eval` or `env -S` string expands
    # in the parent the same way; quoted singly, or as `\$CTX`, it gets `p`.

    def test_prefix_does_not_resolve_its_own_commands_words(self):
        decision, _ = run_hook(
            'CTX=kind-dev kubectl --context=$CTX delete pod x')
        self.assertEqual(decision, "ask")

    def test_prefix_words_take_the_shells_value(self):
        decision, _ = run_hook(
            'CTX=gke_acme_prod-us; CTX=kind-dev kubectl --context=$CTX '
            'delete pod x')
        self.assertEqual(decision, "deny")

    def test_prefix_words_take_the_shells_value_past_an_escaped_backslash(self):
        # `"\\$CTX"` is a backslash and then a live `$CTX`, so the body is
        # built from the shell's value, which the child unescapes.
        decision, _ = run_hook(
            'CTX=gke_acme_prod-us; CTX=kind-ci bash -c '
            '"kubectl --context=\\\\$CTX delete pod x"')
        self.assertEqual(decision, "deny")

    def test_prefix_reading_still_prompts_beside_a_resolved_shell_value(self):
        decision, _ = run_hook(
            'CTX=kind-dev; CTX=$UNSET kubectl --context=$CTX delete pod x')
        self.assertEqual(decision, "ask")

    def test_prefix_does_not_resolve_a_double_quoted_child_body(self):
        decision, _ = run_hook(
            'CTX=kind-dev bash -c "kubectl --context=$CTX delete pod x"')
        self.assertEqual(decision, "ask")

    def test_prefix_does_not_name_a_double_quoted_child_command(self):
        # The parent's empty `$X` vanishes, so the child runs kubectl.
        decision, _ = run_hook(
            'X=kind-ci bash -c "$X kubectl --context=gke_acme_prod-us '
            'delete pod x"')
        self.assertEqual(decision, "deny")

    def test_prefix_does_not_resolve_a_double_quoted_eval_body(self):
        decision, _ = run_hook(
            'CTX=kind-dev eval "kubectl --context=$CTX delete pod x"')
        self.assertEqual(decision, "ask")

    def test_prefix_does_not_resolve_a_double_quoted_env_split_string(self):
        decision, _ = run_hook(
            'CTX=kind-dev env -S "kubectl --context=$CTX delete pod x"')
        self.assertEqual(decision, "ask")

    def test_prefix_still_reaches_what_its_command_expands(self):
        for command in (
                "CTX=kind-dev bash -c 'kubectl --context=$CTX delete pod x'",
                'CTX=kind-dev bash -c "kubectl --context=\\$CTX delete pod x"',
                "CTX=kind-dev eval 'kubectl --context=$CTX delete pod x'",
                "CTX=kind-dev env -S 'kubectl --context=${CTX} delete pod x'"):
            with self.subTest(command=command):
                decision, _ = run_hook(command)
                self.assertIsNone(decision)

    # --- Q151: an `eval` body runs in the CURRENT shell --------------------
    # `eval` starts no child, so quoting decides nothing: bash expands the body
    # against this shell's vars either way. Verified against bash 5.3.15 with
    # `C=RESOLVED; eval 'echo [$C]'` and its double-quoted twin, both `[RESOLVED]`.

    def test_double_quoted_eval_body_resolves_bare_shell_var(self):
        decision, reason = run_hook(
            'CTX=gke_acme_prod-us; eval "kubectl --context $CTX delete pod x"')
        self.assertEqual(decision, "deny")
        self.assertIn("gke_acme_prod-us", reason)

    def test_single_quoted_eval_body_resolves_bare_shell_var(self):
        # The row's case: single quotes stop the PARENT expanding the argument,
        # and `eval` expands the same text itself against the same environment.
        decision, reason = run_hook(
            "CTX=gke_acme_prod-us; eval 'kubectl --context $CTX delete pod x'")
        self.assertEqual(decision, "deny")
        self.assertIn("gke_acme_prod-us", reason)

    def test_eval_body_nonprod_defers(self):
        # The same expansion resolving the other way, so the fix is not just
        # denying more often.
        decision, _ = run_hook(
            "CTX=kind-ci; eval 'kubectl --context $CTX delete ns x'")
        self.assertIsNone(decision)

    def test_child_started_inside_eval_body_still_inherits_exported_only(self):
        # `eval` sees the bare var, but a `bash -c` it starts is a real child.
        # A single-quoted grandchild body survives eval's re-parse, so `$CTX`
        # reaches the child literally: bash prints `[]` here, not `[RESOLVED]`.
        decision, reason = run_hook(
            "CTX=gke_acme_prod-us; eval 'bash -c "
            "'\"'\"'kubectl --context $CTX delete ns x'\"'\"''")
        self.assertEqual(decision, "ask")
        self.assertIn("$CTX", reason)

    def test_double_quoted_grandchild_body_resolves_through_eval(self):
        # The other side: eval's re-parse expands the double-quoted body in
        # this shell, so the resolved value reaches the child.
        decision, reason = run_hook(
            'CTX=gke_acme_prod-us; eval \'bash -c "kubectl --context $CTX delete ns x"\'')
        self.assertEqual(decision, "deny")
        self.assertIn("gke_acme_prod-us", reason)

    # --- Q165: what an `eval` body assigns reaches the segments after it ------
    # Verified against bash 5.3.15: `eval 'C=x'; echo $C` prints `x`, and
    # `eval 'export C=x'` exports it. In a subshell, a pipeline stage or a
    # substitution the assignment dies, and a prefix on `eval` itself does not
    # persist even when the body reassigns that name.

    def test_eval_assignment_reaches_a_later_segment(self):
        for cmd, want in (
                ("eval 'C=gke_acme_prod-us'; kubectl --context $C delete ns x", "deny"),
                ("eval 'C=kind-ci'; kubectl --context $C delete ns x", None),
                ("eval 'C=kind-ci' && kubectl --context $C delete ns x", None),
                ("eval \"eval 'C=gke_acme_prod-us'\"; kubectl --context $C delete ns x",
                 "deny")):
            with self.subTest(cmd=cmd):
                decision, reason = run_hook(cmd)
                self.assertEqual(decision, want, reason)

    def test_eval_export_reaches_the_tool_env(self):
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        kind = os.path.join(home, "kc-kind")
        with open(kind, "w", encoding="utf-8") as f:
            f.write(KUBECONFIG_KIND)
        decision, reason = run_hook(
            "eval 'export KUBECONFIG=%s'; kubectl apply -f x.yaml" % kind, home=home)
        self.assertIsNone(decision, reason)

    def test_eval_outside_the_invoking_shell_assigns_nothing(self):
        # Each of these leaves `$C` unset in bash, so the unresolved target asks.
        for cmd in ("( eval 'C=kind-ci' ); kubectl --context $C delete ns x",
                    "eval 'C=kind-ci' | true; kubectl --context $C delete ns x",
                    "x=$(eval 'C=kind-ci'); kubectl --context $C delete ns x",
                    "x=`eval C=kind-ci`; kubectl --context $C delete ns x",
                    "eval 'x=$(C=kind-ci)'; kubectl --context $C delete ns x",
                    "eval 'C=kind-ci' & kubectl --context $C delete ns x"):
            with self.subTest(cmd=cmd):
                decision, _ = run_hook(cmd)
                self.assertEqual(decision, "ask")

    def test_eval_prefix_does_not_persist(self):
        decision, _ = run_hook(
            "C=x eval 'C=kind-ci'; kubectl --context $C delete ns x")
        self.assertEqual(decision, "ask")

    def test_unparseable_eval_body_leaves_the_shell_alone(self):
        # The body fails open, and what was already assigned stays assigned.
        decision, reason = run_hook(
            "C=kind-ci; eval \"'\"; kubectl --context $C delete ns x")
        self.assertIsNone(decision, reason)


class SubstitutedTargetTests(unittest.TestCase):
    """A target read from a command is unknown, whatever words the command
    holds (Q512)."""

    def test_a_silenced_read_asks(self):
        read = '"$(cat .ctx 2>/dev/null)"'
        for command, want in (
                ("kubectl --context %s delete ns x", "ask"),
                ("kubectl --context %s get pods", None),
                ("C=%s; kubectl --context $C delete ns x", "ask"),
                ("C=$(./dev-ctx %s); kubectl --context $C delete ns x", "ask"),
                ("C=`dev us`; aws --profile $C s3 rb s3://%s", "ask"),
                ('C=%s; kubectl --context "${C:-kind-ci}" delete ns x', "ask"),
                ("aws --profile %s s3 rb s3://x --force", "ask"),
                ("aws --profile %s s3 ls", None),
                ("helm --kube-context %s uninstall x", "ask"),
                ("gcloud --project %s projects delete x", "ask"),
                ("docker push reg.io/app:%s", "ask"),
                ("docker push localhost:5000/app:%s", None),
                ("kubectl --context kind-ci delete ns %s", None),
                ("kubectl --context %s-prod delete ns x", "deny")):
            with self.subTest(command=command):
                self.assertEqual(run_hook(command % read)[0], want)


class DefaultValueTests(unittest.TestCase):
    """`${C:-x}` and the operators like it give the value the name has (Q507),
    and a production default denies whatever that value is. Each verdict here
    was compared with what bash 5.3.15 passed kubectl."""

    P = "gke_acme_prod-us"

    def check(self, rows, **kwargs):
        for command, want in rows:
            command = re.sub(r"\bK ", "kubectl delete ns x --context ",
                             command.replace("PROD", self.P))
            with self.subTest(command=command[:200]):
                self.assertIn("kubectl", command)
                self.assertEqual(run_hook(command, **kwargs)[0], want)

    def test_a_known_value_is_read_and_not_the_default(self):
        self.check([(row % op, want) for op in (":-", "-", ":=", "=", ":?", "?")
                    for row, want in (
                        ("C=PROD; K ${C%skind-ci}", "deny"),
                        ('C=PROD; K "${C%skind-ci}"', "deny"),
                        ("C=kind-ci; K ${C%skind-dev}", None),
                        ("C=kind-ci; K ${C%sPROD}", "deny"),
                        ("K ${C%skind-ci}", None),
                        ("K ${C%sPROD}", "deny"))])

    def test_a_name_that_may_be_unset_or_empty_takes_both(self):
        self.check([
            ("C=; K ${C:-kind-ci}", None),
            ("C=; K ${C:-PROD}", "deny"),
            ("unset C; K ${C-PROD}", "deny"),
            ("test -f y && C=PROD; K ${C:-kind-ci}", "deny"),
            ("test -f y && C=kind-ci; K ${C:-PROD}", "deny"),
            ("C=kind-ci; test -f y && C=; K ${C:-PROD}", "deny"),
            ("C=kind-ci; test -f y && C=; K ${C:-kind-dev}", None),
            ("C=$(cat f); K ${C:-kind-ci}", "ask"),
            ("C=$D; K ${C:-PROD}", "deny"),
            ("C=$X; D=PROD; K ${C:-${D:-kind-ci}}", "deny"),
            ("C=$X; D=PROD; E=${C:-${D:-kind-ci}}; K $E", "deny"),
            ("C=${D:-kind-ci}; K ${C:-}", "ask"),
            ("unset C; K ${C:-${C=kind-ci}}", None),
            # `env -u` unsets the name, where `C=` leaves it empty.
            ("export C=x; env -u C bash -c 'K kind-ci${C--prod-us}'", "deny"),
            ("export C=x; env -u C bash -c "
             "'D=od; test -f y && D=x; K kind-ci-${C-pr}$D'", "deny"),
        ])

    def test_defaults_that_hold_more(self):
        self.check([
            ('C=PROD; K "${C:-$D}"', "deny"),
            ('D=PROD; K "${C:-$D}"', "deny"),
            ('C=kind-ci; D=PROD; K "${C:-$D}"', "deny"),
            ("C=PROD; K ${C:-${D:-kind-ci}}", "deny"),
            ("D=PROD; K ${C:-${D:-kind-ci}}", "deny"),
            ("C=PROD; K ${C:-$(echo kind-ci)}", "deny"),
            ("C=PROD; K ${C:-`echo kind-ci`}", "deny"),
            ('C=PROD; K ${C:-"kind ci"}', "deny"),
            ("C=PROD; K ${C:-kind-ci }", "deny"),
        ])

    def test_a_name_the_guard_lost_track_of_may_be_anything(self):
        lost = ["read -r C <<< PROD;", "source env.sh;", ". ./env.sh;",
                "printf -v C %s PROD;", "mapfile -t C < f;",
                "eval 'C=PROD'; true | cat;", "eval 'read -r C < f';",
                "eval 'source env.sh'; true | cat;", "trap 'C=PROD' DEBUG;",
                "source env.sh; deploy;", "f() { read -r C; }; f;",
                "test -f x && read -r C;", "export C; read -r C;",
                "C=kind-ci; test -f x && read -r C;",
                "read -r C; test -f x && C=kind-ci;",
                "for C in $(cat f); do true; done;", "for C; do true; done;",
                'for C in "$@"; do true; done;',
                "for C in a b c d e f g h i; do :; done;"]
        self.check([("%s K ${C%skind-ci}" % (pre, op), "ask")
                    for pre in lost for op in (":-", "-")]
                   + [("%s K ${C:-PROD}" % pre, "deny") for pre in lost[:3]]
                   + [("read C; D=PROD; K ${C:-${D:-kind-ci}}", "deny"),
                      ("read C; D=PROD; K ${C-${D-kind-ci}}", "deny"),
                      ("read C; D=${C:-kind-ci}; K $D", "ask"),
                      ("read C; test -f x && C=PROD; K ${C:-${C:-kind-ci}}",
                       "deny"),
                      ("export C; read C; bash -c 'K ${C:-kind-ci}'", "ask"),
                      ("BASH_ENV=x bash -c 'K ${C:-kind-ci}'", "ask"),
                      ('read C; echo "$C" "${C:-x}$C"; K ${C:-kind-ci}',
                       "ask")])

    def test_a_name_nothing_lost_still_reads_as_its_default(self):
        self.check([(pre + " K ${C:-kind-ci}", None) for pre in (
            "", "read D;", "D=(PROD);", "f() { K ${C:-kind-ci}; }; f;",
            "unset C;", "export C;", "local C;", "read C; C=kind-b;",
            "source env.sh; C=kind-b;", "( read C );", "read C | cat;",
            "for D in PROD; do true; done;", "C=();", "set -e;",
            "f() { local D=$1; }; f PROD;", "source env.sh | cat;")]
            + [("source env.sh; env -i bash -c 'K ${C:-kind-ci}'", None),
               ("read -r C; kubectl --context ${C:-kind-ci} get pods", None),
               ("read C; C=kind-b; D=$C; K ${D:-kind-ci}", None),
               # What each may have lost is not judged as a value of its own.
               ("test -f x && read A; test -f x && read B; test -f x && read D;"
                " test -f x && read E; C=kind-b; test -f x && C=kind-a; "
                "echo ${Q:-}; K $C", None)])

    def test_the_words_of_a_loop_and_an_array_are_its_values(self):
        self.check([
            ("for C in PROD; do K ${C:-kind-ci}; done", "deny"),
            ("for C in kind-b PROD; do K ${C:-kind-ci}; done", "deny"),
            ("for C in kind-a kind-b; do K ${C:-kind-ci}; done", None),
            ("D=PROD; for C in kind-b $D; do K ${C:-kind-ci}; done", "deny"),
            ("for C in kind-b; do D=$C; done; K ${D:-kind-ci}", "ask"),
            ("C=PROD; for C in $X; do true; done; K ${C:-kind-ci}", "deny"),
            ("for C in PROD; do C=kind-b; K ${C:-kind-ci}; done", None),
            ("export C; for C in kind-b; do bash -c 'K ${C:-kind-ci}'; done",
             "ask"),
            ("select C in PROD; do K ${C:-kind-ci}; done", "deny"),
            ("C=(PROD kind-b); K ${C:-kind-ci}", "deny"),
            ("C=(kind-b PROD); K ${C:-kind-ci}", None),
            ('C=("PROD"); K ${C:-kind-ci}', "deny"),
            ("D=PROD; C=($D); K ${C:-kind-ci}", "deny"),
            ("declare -a C=(PROD); K ${C:-kind-ci}", "deny"),
            ("C+=(PROD); K ${C:-kind-ci}", "deny"),
            ("C=($(cat f)); K ${C:-kind-ci}", "ask"),
            ("C=([1]=PROD); K ${C:-kind-ci}", "ask"),
            ("C=( ); K ${C:-kind-ci}", None),
            ("mapfile -t C < f; C+=(kind-b); K ${C:-kind-ci}", "ask"),
            ("C=(kind-b); C+=(PROD); K ${C:-kind-ci}", None),
        ])

    def test_the_arguments_of_a_call(self):
        f = "f() { K ${1:-kind-ci}; }; "
        self.check([(f + row, want) for row, want in (
            ("true", None), ("f", None), ("f kind-b", None),
            ("f PROD", "deny"), ('f "PROD"', "deny"), ("f kind-b PROD", None),
            ("f PROD 2>/dev/null", "deny"), ("f 2>/dev/null", None),
            ("f >log 2>&1", None), ('C=PROD; f "$C"', "deny"),
            ('f "$X"', "ask"), ("f $(cat f)", "ask"), ("f nowhere", "ask"),
            ('f "$@"', None), ('g() { f "$@"; }; g PROD', "deny"),
            ('g() { f "$@"; }; g kind-b', None),
            ('g() { f "$@"; }; g', None), ("g() { f $1; }; g PROD", "deny"),
            ("g() { f; }; g PROD", None), ("f PROD | cat", "deny"),
            ("X=$(f PROD)", "deny"), ("f kind-b; f PROD", "deny"),
        )] + [
            ("f() { K ${2:-kind-ci}; }; f PROD", None),
            ("f() { K ${2:-kind-ci}; }; f a PROD", "deny"),
            ('f() { K ${2:-kind-ci}; }; f "$X" kind-b', None),
            ("f() { K ${2:-kind-ci}; }; f $X kind-b", "ask"),
            ("f() { K ${2:-kind-ci}; }; f $X", "ask"),
            ('f() { K ${2:-kind-ci}; }; f "${A[@]}"', "ask"),
            ("f() { K ${10:-kind-ci}; }; f 1 2 3 4 5 6 7 8 9 PROD", "deny"),
            ("f() { K ${1-kind-ci}; }; f PROD", "deny"),
            ("f() { local c=${1:-kind-ci}; K $c; }; f PROD", "deny"),
            ('f() { local c="$1"; K ${c:-kind-ci}; }; f PROD', "deny"),
            ('f() { local c="$1"; K ${c:-kind-ci}; }; f kind-b', "ask"),
            ('f() { K "${1:-$1}"; }; f PROD', "deny"),
            ("f() { shift; K ${1:-kind-ci}; }; f kind-b PROD", "deny"),
            ("f() { K ${2:-kind-ci}; }; g() { f \"$@\"; }; g $X", "ask"),
            ("f() { set -- PROD; }; f; K ${1:-kind-ci}", None),
            ("f() { set -e; K ${1:-kind-ci}; }; f PROD", "deny"),
            ("f() { set --; K ${1:-kind-ci}; }; f PROD", None),
            ("f() { set -- PROD; K ${1:-kind-ci}; }; f", "deny"),
            ("f() { true; }; f PROD; K ${1:-kind-ci}", None),
            ("f() { D=PROD; K ${2:-${D:-kind-ci}}; }; f a kind-b", "deny"),
            ("K ${1:-kind-ci}", None), ("set -- PROD; K ${1:-kind-ci}", "deny"),
            ("source x; set -- PROD; K ${1:-kind-ci}", "deny"),
            ("set PROD; K ${1:-kind-ci}", "deny"),
            ("set -- a PROD; set -- a; K ${2:-kind-ci}", None),
            ("set -e PROD; K ${1:-kind-ci}", "deny"),
            ("set -euo pipefail PROD; K ${1:-kind-ci}", "deny"),
            ("set -euo pipefail; K ${1:-kind-ci}", None),
            ("bash -c 'K ${1:-kind-ci}' _ PROD", "deny"),
            ("bash -c 'K ${1:-kind-ci}' PROD", None),
            ("bash -c 'K ${1:-kind-ci}' _ \"$X\"", "ask"),
            ("bash -c 'K ${1:-kind-ci}' _ kind-b", None),
        ])

    def test_an_operator_keeps_what_the_guard_lost_track_of(self):
        self.check([(row, "ask") for row in (
            "read C; K ${C:=kind-ci}", "read C; K ${C=kind-ci}",
            'read C; : "${C:=kind-ci}"; K "${C:-kind-ci}"',
            "read C; test -f x && : ${C:=kind-ci}; K ${C:-kind-ci}",
            "read C; C+=; K ${C:-kind-ci}", "read C; C+=-dev; K ${C:-kind-ci}",
            "read C; export C+=; K ${C:-kind-ci}",
            "read C; : ${C:=a}; C+=-dev; K ${C:-kind-ci}",
            "source x; C+=-dev; K ${C:-kind-ci}",
        )] + [
            ("for C in kind; do C+=-b; K ${C:-kind-ci}; done", None),
            ("C+=kind-b; K ${C:-kind-ci}", None),
            ("C=kind; C+=-b; K ${C:-kind-ci}", None),
            ("read C; C=kind-b; K ${C:-kind-ci}", None),
        ])

    def test_a_word_bash_drops_or_splits_moves_the_arguments(self):
        f, g = ("f() { K ${%d:-kind-ci}; }; " % n for n in (1, 2))
        self.check([(row, "deny") for row in (
            f + "E=; f $E PROD", f + "E=; f $E${E} PROD",
            f + "E=; f ${E:-} PROD", "E=; set $E PROD; K ${1:-kind-ci}",
            "E=; bash -c 'K ${1:-kind-ci}' _ $E PROD",
            "E=; for C in $E PROD; do true; done; K ${C:-kind-ci}",
            "A=a; test -f x && A=PROD; for C in $A; do true; done; "
            "K ${C:-kind-ci}",
            f + "A=PROD; test -f x && A='kind-b a'; f $A",
            g + 'set -- a PROD; f "${@:1}" kind-b',
            g + 'set -- a PROD; f "x$@" kind-b',
            g + 'set -- a PROD; f ${1+"$@"} kind-b',
            "set -- a b PROD; shift; K ${2:-kind-ci}",
        )] + [(row, "ask") for row in (
            f + "A=; test -f x && A=kind-b; f $A PROD",
            f + "A=kind-b; test -f x && A=; f $A PROD",
            g + "A='a b'; test -f x && A=a; f $A kind-b",
            "E=; C=($E PROD); K ${C:-kind-ci}",
            f + "A=a; test -f x && A=; f $A kind-b",
            f + 'set -- "" PROD; f $@', g + 'set -- "a PROD"; f $@',
            g + "f {a,b} kind-b", g + 'f {a,"b"} kind-b', g + "f x{1..2} kind-b",
            g + "f *.yaml kind-b", g + 'f "x"* kind-b', g + "f [ab] kind-b",
            g + 'f "x"$(cat f) kind-b', g + 'f "x"$X kind-b',
            g + "A='*'; f $A kind-b",
            g + "A=a; test -f x && A='a b'; f $A kind-b",
            g + "IFS=-; A=a-b; f $A$(cat f) kind-b",
            'f() { K ${3:-kind-ci}; }; IFS=-; set -- a-b; f $@ kind-b',
            'set -- PROD; for C in "${@:-kind-b}"; do true; done; '
            "K ${C:-kind-ci}",
        )] + [(row, None) for row in (
            f + 'E=; f "$E" PROD', f + 'E=; f "$E"$E PROD',
            'E=; C=("$E" PROD); K ${C:-kind-ci}',
            g + "A=a; f $A kind-b", g + "A=a; f $A-x kind-b",
            g + 'f "a b" kind-b', g + "f '{\"a\":[1,2]}' kind-b",
            g + "f {} kind-b", g + 'f "$X" kind-b',
            g + "for A in a b; do f $A kind-b; done",
            f + "set -- kind-b; f $@", "E=; set -- $E; K ${1:-kind-ci}",
        )])

    def test_arguments_that_double_do_not_stall(self):
        double = 'set -- "$@" "$@"; ' * 40
        self.check([
            ("set -- PROD; " + double + "K ${1:-kind-ci}", "deny"),
            ("set -- kind-b; " + double + "K ${1:-kind-ci}", None),
            ("set -- kind-b; " + double + "K ${101:-kind-ci}", "ask"),
        ] + [("C=kind-b; set -- $C; " + step * 40 + "K ${%s:-kind-ci}" % name,
              "ask") for step, name in (
                  ('set -- "$1$1"; ', "1"), ('C=("$C$C"); ', "C"),
                  ('for C in "$C$C"; do true; done; ', "C"))], cpu=10)

    def test_a_long_run_of_braces_does_not_stall(self):
        self.check([("f() { true; }; f %s; echo ${X:-}; K $(cat f)"
                     % ("{" * 60000), "ask")], cpu=5)

    def test_knowing_a_word_only_adds_to_what_the_text_earned(self):
        # Each left as text reads as its default does.
        self.check([
            ("f() { C=${1:-PROD}; }; f kind-b; K ${C:-kind-ci}", "deny"),
            ("for D in kind-b; do C=${D:-PROD}; done; K ${C:-kind-ci}",
             "deny"),
            ("C=(kind-b); K ${C-kind-ci}", "deny"),
        ])

    def test_the_value_goes_wherever_the_name_does(self):
        self.check([
            ("C=PROD; C=${C:-kind-ci}; K $C", "deny"),
            ("C=PROD; if true; then C=${C:-kind-ci}; K $C; fi", "deny"),
            ("C=PROD; { C=${C:-kind-ci}; K $C; } | cat", "deny"),
            ("C=PROD; export D=${C:-kind-ci}; K $D", "deny"),
            ("f() { K ${C:-kind-ci}; }; C=PROD; f", "deny"),
            ('C=PROD; bash -c "K ${C:-kind-ci}"', "deny"),
            ("C=PROD; bash -c 'K ${C:-kind-ci}'", None),
            ("export C=PROD; bash -c 'K ${C:-kind-ci}'", "deny"),
            ("C=kind-ci; D='${C:-x}'; C=PROD; eval K $D", "deny"),
            ("C=PROD; C=kind-ci K ${C:-x}", "deny"),
            ("C=kind-ci K ${C:-PROD}", "deny"),
            ("X='kubectl --context PROD'; ${X:-echo} delete ns x", "deny"),
            ("X=; ${X:-} kubectl --context PROD delete ns x", "deny"),
        ])

    def test_the_text_keeps_the_verdict_it_earned(self):
        # In all but the last few bash can pass production, by a route the
        # guard does not follow.
        self.check([
            # A child may not get the name: sudo resets the environment.
            ("export C=kind-ci; sudo bash -c 'K ${C:-PROD}'", "deny"),
            ("export C=kind-ci; sudo env bash -c 'K ${C:-PROD}'", "deny"),
            ("export C=kind-ci; sudo bash <<< 'K ${C:-PROD}'", "deny"),
            ('export C=kind-ci; sudo sh -c "K \\${C:-PROD}"', "deny"),
            ("export C=kind-ci; exec -c bash -c 'K ${C:-PROD}'", "deny"),
            ("export C=kind-ci; sudo bash -c 'test -f y && C=kind-dev; "
             "K ${C:-PROD}'", "deny"),
            ("export C=kind-ci; sudo bash -c 'D=${C:-PROD}; K $D'", "deny"),
            # The end of the braces is a guess.
            ("C=kind-ci; K ${C:-my cluster}-prod", "ask"),
            ("C=kind-ci; K ${C:-'$('}-prod", "deny"),
            ("C=kind-ci; K ${C:-'${'}-prod}", "deny"),
            ("C=kind-ci; K \"${C:-$(echo '(')}-prod)}\"", "deny"),
            # It stands inside something the guard leaves as text.
            ("A=kind-ci; read -r C <<< x; K ${C:-${A:-PROD}}", "deny"),
            ("A=kind-ci; K $(read -r A <<< x; echo ${A:-PROD})", "deny"),
            ("A=kind-ci; K ${C%${A:-PROD}}", "deny"),
            # The value holds an expansion, or a command may have replaced it.
            ('C=$D; K "${C-PROD}"', "deny"),
            ("C=$(echo x y); K ${C:-z}-prod-us", "deny"),
            ('C=kind-ci; eval "$(cat f)"; K ${C:-PROD}', "deny"),
            ("C=kind-ci; $X; K ${C:-PROD}", "deny"),
            # The value was copied from one that may be wrong.
            ("export C=kind-ci; exec -c bash -c 'D=$C; K ${D:-PROD}'", "deny"),
            ("export C=kind-ci; sudo bash -c 'C=$C; K ${C:-PROD}'", "deny"),
            ('C=kind-ci; eval "$X"; export D=$C; K ${D:-PROD}', "deny"),
            # The operator is read where the text runs, not where it is built.
            ('C=kind-ci; T="K \\${C:-PROD}"; bash -c "$T"', "deny"),
            ('C=kind-ci; T="K \\${C:-PROD}"; unset C; eval "$T"', "deny"),
            ("C=kind-ci; K \"${C:-\\${}-prod\"", "deny"),
            ("readonly C=; export C=kind-ci; K ${C:-PROD}", "deny"),
            ('C=kind-ci; for v in C; do export "$v="; done; K ${C:-PROD}',
             "deny"),
            # A bare `local` unsets the name until the function returns.
            ("C=kind-ci; f() { local C; K ${C:-PROD}; }; f", "deny"),
            ("f() { local A C; K ${C:-$D}; }; C=kind-ci; D=PROD; f", "deny"),
            ("f() { declare -x C; K ${C-$D}; }; C=kind-ci; D=PROD; f", "deny"),
            ("C=kind-ci; f() { local C; }; f; K $C", None),
            # A function may run with other values than where it is written.
            ("C=kind-ci; f() { C=; K ${C:-PROD}; }; trap f EXIT", "deny"),
            # bash cannot use these defaults.
            ("A=kind-ci; C=; K ${C:-${A:-PROD}}", "deny"),
            ("C=; K kind-ci${C--prod-us}", "deny"),
        ])

    def test_an_assigning_operator_adds_the_default(self):
        # `kind-ci$C` keeps the empty reading a sandbox, so a deny here is the
        # assigned value.
        self.check([(row + "; K kind-ci$C", want) for row, want in (
            ("C=; true", None),
            ("C=; : ${C:=-prod-us}", "deny"),
            ("C=; : ${C=-prod-us}", None),
            ("unset C; : ${C=-prod-us}", "deny"),
            ("C=-dev; : ${C:=-prod-us}", None),
            ("C=; { : ${C:=-prod-us}; }", "deny"),
            ("C=; echo ${D:-${C:=-prod-us}}", "deny"),
            ("f() { : ${C:=-prod-us}; }; C=; f", "deny"),
            ("C=; bash -c \": ${C:=-prod-us}\"", "deny"),
            # In a shell of its own, or as text.
            ("C=; x=$(echo ${C:=-prod-us})", None),
            ("C=; echo `: ${C:=-prod-us}`", None),
            ("C=; echo ${C:=-prod-us} | cat", None),
            ("C=; ( : ${C:=-prod-us} )", None),
            ("C=; bash -c ': ${C:=-prod-us}'", None),
            ("C=; echo '${C:=-prod-us}'", None))])
        self.check([(": ${C:=PROD}; K $C", "deny"),
                    (": ${C:=kind-ci}; K $C", "ask")])

    def test_a_name_from_the_hooks_own_environment(self):
        # The shell may not have it, so the default still counts.
        self.check([("K ${C:-kind-ci}", "deny"),
                    ("D=${C:-kind-ci}; K $D", "deny")],
                   env_extra={"C": self.P})
        self.check([("K ${C:-PROD}", "deny"), ("K ${C:-kind-dev}", None),
                    ("D=${C:-PROD}; K $D", "deny")],
                   env_extra={"C": "kind-ci"})
        # The bare name beside it reads the value, as it always has.
        self.check([("kubectl delete pod x -n ${C:-x} --context $C", None)],
                   env_extra={"C": "kind-ci"})

    def test_few_parses_are_kept(self):
        # 400 of these over 40 KB held a gigabyte.
        guard.tokenize.cache_clear()
        command = "; ".join('eval "echo %d"' % n for n in range(40))
        guard.judge(command, {"cwd": "/", "command": command})
        self.assertGreater(guard.tokenize.cache_info().misses, 40)
        self.assertLessEqual(guard.tokenize.cache_info().currsize, 8)

    def test_both_readings_share_one_parse(self):
        # Parsing is most of a deep nest's cost, and a second parse put one
        # past the CPU cap on a slow machine.
        command = ('C=a; f() { export "D=$C"; }; f; bash -c "echo $(echo $D)"; '
                   "for i in 1 2; do C+=x; done; echo '$C'\"$C\" $(ls $C) & "
                   "kubectl --context kind-ci delete ns ${C:-b} 2>/dev/null")
        guard.tokenize.cache_clear()
        with unittest.mock.patch.object(
                guard, "_tokenize", wraps=guard._tokenize) as parse:
            guard.judge(command, {"cwd": "/", "command": command})
        self.assertEqual(
            [c.args for c in parse.call_args_list].count((command, 0)), 1)
        # So neither reading may change what the other is handed.
        shared = guard.tokenize(command)
        fresh = guard.tokenize.__wrapped__(command)
        self.assertEqual(
            [(t, type(t), getattr(t, "__dict__", None)) for t in shared],
            [(t, type(t), getattr(t, "__dict__", None)) for t in fresh])

    def test_a_command_too_long_to_read_asks(self):
        command = "C=kind-ci; kubectl delete ns x --context ${C:-kind-dev}"
        ctx = {"cwd": "/", "command": command}
        self.assertEqual(guard.judge(command, ctx)[0], [])
        with unittest.mock.patch.object(guard, "_READ_SECONDS", -1):
            findings = guard.judge(command, ctx)[0]
        self.assertEqual([f[0] for f in findings], [guard.ASK])
        self.assertIn("in time", findings[0][1])
        self.assertEqual((guard._operators, guard._deadline), (False, None))

    def test_a_crash_in_the_second_reading(self):
        """It is a failure to judge where the command names a covered tool,
        which `FailedJudgingTests` shows is a deny, and asks elsewhere. A deny
        the first reading earned needs no second."""
        evaluate = guard.evaluate_command_string

        def crash(*args, **kwargs):
            if guard._operators:
                raise TypeError("forced")
            return evaluate(*args, **kwargs)
        rows = (("K ${C:-kind-ci}", None),
                ("K ${C:-gke_acme}", None),
                ("ls ${C:-kind-ci}", [guard.ASK]),
                ("K ${C:-PROD}", [guard.DENY]))
        for command, want in rows:
            command = command.replace(
                "K ", "kubectl delete ns x --context ").replace("PROD", self.P)
            ctx = {"cwd": "/", "command": command}
            with self.subTest(command=command), unittest.mock.patch.object(
                    guard, "evaluate_command_string", crash):
                if want is None:
                    with self.assertRaisesRegex(TypeError, "forced"):
                        guard.judge(command, ctx)
                else:
                    findings = guard.judge(command, ctx)[0]
                    self.assertEqual([f[0] for f in findings], want)
                self.assertEqual(guard._operators, False)
        loop = "for i in 1 2 3; do export A=${A=${A=${A?$A}}}; done; "
        self.check([(loop + "K PROD", "deny"),
                    (loop + "C=PROD; K ${C:-kind-ci}", "deny")])

    def test_the_second_reading_does_not_crowd_out_the_first(self):
        # A and B hold as many pairs as the guard tries, and E adds a reading.
        self.check([(
            "A=a; y && A=gke-pr; y && A=b; B=c; y && B=od; y && B=d; "
            'C=v; E=${C:-w}; K "$A$B" -n $E', "deny")])

    def test_the_clock_is_read_before_a_scan_and_at_each_word(self):
        command = "C=a; kubectl --context kind-ci delete ns" + " ${C:-b}" * 50
        ctx = {"cwd": "/", "command": command}
        patch = unittest.mock.patch.object
        modes, var_refs = [], guard._var_refs

        def record(value):
            modes.append(guard._operators)
            return var_refs(value)
        with patch(guard, "_READ_SECONDS", -1), \
                patch(guard, "_var_refs", record):
            guard.judge(command, ctx)
        self.assertEqual(set(modes), {False})
        ticks = iter(range(10 ** 6))
        with patch(guard, "_READ_SECONDS", 20), \
                patch(guard.time, "monotonic", lambda: next(ticks)):
            findings = guard.judge(command, ctx)[0]
        self.assertTrue(any("in time" in f[1] for f in findings))

    def test_many_defaults_do_not_stall(self):
        nest = "K " + "".join("${N%d:=" % i for i in range(500)) + "PROD" + "}" * 500
        self.check([
            (nest, "deny"),
            ("C=$(x); " + "K ${C:-kind-ci}; " * 300, "ask"),
            ("C=$(x); K " + "${C:-a}" * 3000, "ask"),
            ("; ".join(": ${C:=v%d}" % i for i in range(500)) + "; K $C", "ask"),
            ("C='%s'; %s K ${C:-kind-ci}" % ("$D" * 2000, "echo ${C:-a};" * 1500),
             "ask"),
        ])
        # A quoted run ends a name, and each name looks for the next such end.
        self.check([('K "' + '${C:-$D"x"}' * 9000 + '"', "ask")])
        self.check([("C=x; K " + '"a"$C' * 25000, "ask"),
                    ("C=x; K " + '"a"${C:-b}' * 25000, "ask"),
                    (": " + "'a'${C:=b}" * 25000 + '; K "$C"', "ask")])
        # Each default is read again inside the one around it, up to a length.
        word = "${C:=" * 2000 + "x" + "}" * 2000
        with unittest.mock.patch.object(guard, "_operators", True):
            values = [v for _, v in guard._defaults_assigned([word], {})]
        self.assertEqual(len(values), 2000)
        self.assertLess(sum(map(len, values)), 10 * guard._VALUE_MAX)


class FunctionBodyTests(unittest.TestCase):
    """Which body a call runs, however the function is written (Q523). Each
    verdict here was compared with what bash 5.3.15 passed kubectl."""

    P = DefaultValueTests.P
    check = DefaultValueTests.check

    HEADS = ("f() ", "f () ", "function f ", "function f() ", "f()\n",
             "function f\n", "f()  # why\n\n")
    FIRST = ("X=$(cat y); ", "local X=$(cat y); ", 'X="$(cat y)"; ',
             "X=`cat y`; ", "X=$(cat $(echo y)) Z=$(cat y); ",
             "echo $(cat y); ", "{ X=$(cat y); }; ")

    def test_a_body_that_opens_with_a_substitution(self):
        call = "K ${1:-kind-ci}; }; f "
        self.check([(h + "{ " + self.FIRST[0] + call + "PROD", "deny")
                    for h in self.HEADS]
                   + [("f() { " + x + call + "PROD", "deny")
                      for x in self.FIRST]
                   + [("f() { X=$(cat y); " + call + "kind-b", None),
                      ("f() { X=$(cat y); C=PROD; }; C=kind-ci; f; K $C",
                       "deny"),
                      ("f() { X=$(cat y); C=PROD; }; C=kind-ci; K $C", None),
                      ("f() { X=$(K ${1:-kind-ci}); }; f PROD", "deny")])

    def test_a_body_that_is_a_subshell(self):
        self.check([(h + "( K ${1:-kind-ci} ); f PROD", "deny")
                    for h in self.HEADS]
                   + [("f() %s; f PROD" % b, "deny") for b in (
                       "(K ${1:-kind-ci})", "( X=$(cat y); K ${1:-kind-ci} )",
                       "( ( K ${1:-kind-ci} ) )", "( { K ${1:-kind-ci}; } )",
                       "( D=${1:-kind-ci}; K ${D-${D:-kind-ci}} )",
                       "( case a in a) K ${1:-kind-ci};; esac )",
                       "( K ${1:-kind-ci} ) >/dev/null")]
                   + [("f() ( K ${1:-kind-ci} ); f kind-b", None),
                      ("C=kind-ci; f() ( K $C ); C=PROD; f", "deny"),
                      ("C=kind-ci; f() ( K $C ); f", None),
                      # What it assigns ends with it.
                      ("C=PROD; f() ( C=kind-ci ); f; K $C", "deny"),
                      ("C=kind-ci; f() ( C=PROD ); f; K $C", None)])

    def test_what_only_looks_like_a_function(self):
        self.check([
            ("a=()\n{ C=PROD; }; K ${C:-kind-ci}", "deny"),
            ("a=(); ( K kind-ci ); a PROD", None),
            ("true; { C=PROD; }; K ${C:-kind-ci}", "deny"),
            ("echo function f; { C=PROD; }; K ${C:-kind-ci}", "deny"),
            ("C=kind-ci; C=(); K ${C:-PROD}", "deny"),
            ("case a in f) ( K kind-ci );; esac; f PROD", None),
        ])

    def test_functions_inside_functions(self):
        self.check([
            ("f() { g() ( K ${1:-kind-ci} ); g $1; }; f PROD", "deny"),
            ("f() ( g() { K ${1:-kind-ci}; }; g $1 ); f PROD", "deny"),
            ("f() ( g() ( K ${1:-kind-ci} ); g $1 ); f PROD", "deny"),
            ("g() ( K ${1:-kind-ci} ); f() { g kind-b; }; f", None),
            ("function g { function f { K ${1:-kind-ci}; }; }; g; f PROD",
             "deny"),
            ("g() { function f { K ${1:-kind-ci}; }; f $1; }; g PROD", "deny"),
            ("g() { { K ${1:-kind-ci}; }; }; g PROD", "deny"),
            ("C=PROD; f() ( { C=kind-ci; }; K $C ); f", None),
            ("C=kind-ci; f() ( { C=PROD; } ); f; K $C", None),
        ])

    def test_a_redefinition_bash_may_not_keep_leaves_both_bodies(self):
        prod, safe = "f() { K ${1:-kind-ci}; }; ", "f() { true; }"
        self.check([
            (prod + safe + "; f PROD", None),
            (prod + "f() ( true ); f PROD", None),
            (safe + "; f() ( K ${1:-kind-ci} ); f PROD", "deny"),
        ] + [(prod + x + " f PROD", "deny") for x in (
            "test -f y && " + safe + ";", "if test -f y; then " + safe + "; fi;",
            "(" + safe + ");", safe + " &", "f() ( true ) &",
            safe + " | cat;", "true | " + safe + ";",
            "true | function f { true; };", "g() { " + safe + "; };",
            "g() { function f { true; }; };", "X=$(" + safe + ");")
        ] + [("g() { " + prod + "}; " + safe + "; g; f PROD", "deny"),
             (prod + "g() { test -f y || return; " + safe + "; }; g; f PROD",
              "deny"),
             (prod + "g() { " + safe + "; }; g; f PROD", None),
             (prod + "g() { " + safe + "; }; test -f y && g; f PROD", "deny")])

    def test_a_newline_does_not_end_the_list_a_definition_is_in(self):
        prod = "f() { K ${1:-kind-ci}; }; "
        self.check([(prod + op + d + "; f PROD", "deny")
                    for op in ("test -f y && ", "true || ")
                    for d in ("f()\n{ true; }", "f()\n( true )",
                              "function f\n{ true; }", "f()  # why\n\n{ true; }")]
                   + [(prod + "test -f y &&\nf() { true; }; f PROD", "deny"),
                      ("C=PROD; test -f y &&\n  C=kind-ci; K $C", "deny"),
                      ("C=PROD; true ||\n\n  C=kind-ci; K $C", "deny"),
                      ("C=PROD; true |\n  C=kind-ci; K $C", "deny"),
                      ("C=PROD; test -f y && echo function; C=kind-ci; K $C",
                       None),
                      ("C=kind-ci; true &&\n  true\nK $C", None)])

    def test_a_first_definition_bash_may_skip_leaves_no_function(self):
        call = "; C=PROD; f; K ${C:-kind-ci}"
        body = "f() { X=$(cat y); C=kind-b; }"
        self.check([(d + call, "deny") for d in (
            "test -f y && " + body, "true || f()\n{ C=kind-b; }",
            "if test -f y; then " + body + "; fi", body + " | cat",
            "g() { " + body + "; }")]
            + [(body + call, None), ("g() { " + body + "; }; g" + call, None)])

    def test_each_body_a_call_may_run_leaves_what_it_assigns(self):
        self.check([("f() { true; }; test -f y || f() { %s; }; C=kind-ci; "
                     "f; K $C" % b, "deny") for b in (
                         "C=PROD", "eval C=PROD", "g() { C=PROD; }; g")])

    def test_more_bodies_than_the_guard_keeps_ask(self):
        self.check([("; ".join("test -f y && f() ( K kind-ci; echo %d )" % i
                               for i in range(n)) + "; f", want)
                    for n, want in ((8, None), (9, "ask"))])

    def test_the_name_being_defined_is_not_a_call(self):
        self.check([("C=PROD; f() { C=kind-ci; }; f() { true; }; K $C",
                     "deny")])

    def test_a_function_named_for_the_tool(self):
        self.check([
            ('kubectl() ( command kubectl --context PROD "$@" ); '
             "kubectl delete ns x", "deny"),
            ("kubectl --context PROD delete ns x; kubectl() ( true )", "deny"),
        ])

    def test_many_functions_and_many_bodies_do_not_stall(self):
        many = "; ".join("f%d() { X=$(cat y); K ${1:-kind-ci}; }" % i
                         for i in range(4000))
        self.check([(many + "; f1 PROD", "deny")], cpu=20)
        unsure = "; ".join("test -f y && f() ( K ${1:-kind-ci}; echo %d )" % i
                           for i in range(1000))
        self.check([(unsure + "; f kind-ci" * 300, "ask"),
                    (unsure + "; f PROD", "deny")], cpu=10)
        words = "f() { : %s; K ${1:-kind-ci}; }" % (" $A" * 10000)
        self.check([(words + "; f kind-ci" * 1000, "ask")])


class HeredocInSubstitutionTests(unittest.TestCase):
    """A command beside a quoted heredoc in one substitution (Q526). bash
    5.3.15 runs the delete in each text that denies here."""

    K = "kubectl --context gke_acme_prod-us delete ns x"
    MESSAGE = "git commit -m \"$(cat <<'F'\n%s\nF\n)\""

    def check(self, want, *commands):
        for command in commands:
            with self.subTest(command=command):
                self.assertEqual(
                    run_hook(command.replace("@", self.K))[0], want)

    def test_a_command_beside_a_message_is_judged(self):
        message = self.MESSAGE % "a"
        self.check(
            "deny", "A=$(@ && %s)" % message, "A=$(%s && @)" % message,
            "A=$(B=$(@ && %s))" % message,
            'A=$(@; echo "`cat <<F\na\nF\n`")',
            'echo "$(@; echo "${ cat <<F\na\nF\n}")"',
            "echo $({ cat <<F\na\nF\ntrue # ${\n}; @)",
            "echo $(echo ${A:-${ cat <<F\na\nF\ntrue # ${\n}}; @)")

    def test_the_text_of_the_heredoc_does_not_matter(self):
        self.check("deny", *(
            "A=$(@ && %s)" % (self.MESSAGE % text) for text in (
                "don't", "# don't", "a ) b", "(", '"', "`x", "${x", "$(x",
                "# $(x)")))

    def test_what_is_outside_the_substitution_does_not_matter(self):
        command = "\nA=$(@ && %s)" % (self.MESSAGE % "a")
        self.check("deny", *(before + command for before in (
            "# $(x)", "true # it's $(y)", "cat <<G\n$(z)\nG",
            "cat <<'G'\n$(z) don't\nG")))

    def test_heredocs_inside_each_other_do_not_stall(self):
        command = self.K
        for i in range(14):
            command = 'echo "$(cat <<F%d\na\nF%d\n%s)"' % (i, i, command)
        self.assertEqual(run_hook(command, cpu=10)[0], "deny")
        command = self.K
        for i in range(8):
            command = 'echo "$(cat <<F%d\n$(%s)\nF%d\n)"' % (i, command, i)
        self.assertEqual(run_hook(command, cpu=10)[0], "deny")

    def test_text_that_reads_two_ways_keeps_its_deny(self):
        # With heredoc text left in, each holds other substitutions.
        self.check("deny", "` )\nF\n<<'F'`<(\n$(c)@",
                   "`<<F``\n\\`@`<<F`")
        self.check(None, "A=`cat <<'F'\n$(# don`t\n# see `x`\nls)\nF\n"
                   "# see `x``")

    def test_a_body_that_only_one_reading_finds_is_judged(self):
        # bash ends the first heredoc at the backtick on its marker's line, and
        # the guard at the next `F`.
        first = "A=`cat <<F\na\nF`\n"
        self.check("deny", first + "cat <<F\nb\nF\n@\n# see `x`",
                   first + "@\ncat <<F\nb\nF\n# don`t",
                   "$(`true <<F\nF\n`@)",
                   "cat <<Z\n$(echo \"$(`true <<F\nF\n`@\n)\"\n)\nZ")

    def test_the_second_reading_ends_in_time(self):
        command = "kubectl get pods"
        for i in range(12):
            command = 'echo "$(cat <<F%d\na\nF%d\n%s)"' % (i, i, command)
        began = time.process_time()
        with unittest.mock.patch.object(guard, "_READ_SECONDS", 2), \
                self.assertRaises(guard.OutOfTime):
            guard.judge(command, {"command": command, "cwd": "/"})
        self.assertLess(time.process_time() - began, 10)

    def test_each_reading_has_to_carry_an_override(self):
        both = "PROD_GUARD_OVERRIDE=x @ && %s" % (self.MESSAGE % "a")
        self.check("ask", both, "A=$(%s)" % both)
        # Only the second finds this delete, and only the first the override.
        self.check("deny", "A=$(PROD_GUARD_OVERRIDE=x ls && %s)\n"
                   "B=`cat <<F\na\nF`\n@\ncat <<F\nb\nF\n# don`t"
                   % (self.MESSAGE % "a"))

    def test_what_only_the_first_reading_finds_stays(self):
        command = "A=$(kubectl --context bluefin delete ns x && %s)" % (
            self.MESSAGE % "a")
        self.check("ask", command)
        ctx = {"command": command, "cwd": "/"}
        self.assertEqual(guard.judge(command, ctx), guard.judge(command, ctx))
        self.assertFalse(guard._stripped)

    def test_lines_ahead_of_one_bash_cannot_parse_are_judged(self):
        # bash parses a backtick body a line at a time, as it runs it.
        self.check(
            "deny", "echo `cat <<F\n$(@)\nF\necho it's`",
            "A=`@ -f - <<'F'\nkind: Namespace\nF\necho \"done`",
            "echo `cat <<F`\n@",
            "echo $(cat <<F\na\nF\n) `cat <<F\n$(@)\nF\necho it's`",
            "echo `cat <<F\na\nF\n@\necho it's`",
            "echo `echo \"\\`c <<F\n\n\\`\"\ncat <<G\n$(@)\nG\nc\n<<Q`",
            "git commit -m \"`cat <<F\na\nF\necho \"\\`@ -f - <<G\n\nG\\`\""
            "\n<<Q`\"")

    def test_a_message_that_only_names_a_command_is_text(self):
        self.check(None, self.MESSAGE % "@", "A=$(%s)" % (self.MESSAGE % "@"),
                   "A=$(cat <<'F'\n$(@)\nF\n)")
        self.check("deny", "A=$(cat <<F\n$(@)\nF\n)")


class HelperArgumentTests(unittest.TestCase):
    """What a helper runs through `"$@"` (Q535). Each verdict here was compared
    with what bash 5.3.15 passed kubectl."""

    P = DefaultValueTests.P
    check = DefaultValueTests.check

    RUN = 'run() { "$@"; }; '

    def test_a_helper_that_runs_its_arguments(self):
        for body in (
                '"$@"', "$@", '"${@}"', "$*", '( "$@" )', 'command "$@"',
                'eval "$@"', 'eval "$*"', "eval $*", 'bash -c "$*"',
                'echo "+ $*"; "$@"', 'if "$@"; then :; fi',
                '[ -n "$DRY" ] && echo "$@" || "$@"', '"$@" >/dev/null',
                'for i in 1 2; do "$@" && break; done', 'out=$("$@")',
                'local c="$*"; eval "$c"', '$DRY "$@"', 'time "$@"',
                '"$1" "${@:2}"', 'a=$1; shift; $a "$@"',
                'c=("$@"); "${c[@]}"', 'c="$@"; $c'):
            with self.subTest(body=body):
                self.check([
                    ("run() { %s; }; run K PROD" % body, "deny"),
                    ("run() { %s; }; run K kind-b" % body, None)])

    def test_a_helper_that_runs_one_argument(self):
        self.check([
            ('run() { bash -c "$1"; }; run "K PROD"', "deny"),
            ('run() { eval "$1"; }; run "K PROD"', "deny"),
            ('run() { $1; }; run "K PROD"', "deny"),
            ("run() { sh -c \"$1\"; }; run 'K PROD'", "deny"),
            ('step() { bash -c "$2"; }; step a "K PROD"', "deny"),
            ('step() { bash -c "$2"; }; step "K PROD" "K kind-b"', None),
            ('run() { eval "$@"; }; run "true; K PROD"', "deny"),
            ('run() { bash -c "true; $*"; }; run "K PROD"', "deny")])

    def test_shift_drops_the_arguments_it_is_given(self):
        self.check([
            ('retry() { n=$1; shift; "$@"; }; retry 3 K PROD', "deny"),
            ('retry() { shift 2; "$@"; }; retry 3 5 K PROD', "deny"),
            ('retry() { shift 2; "$@"; }; retry 3 5 K kind-b', None),
            ('f() { shift; K ${1:-kind-ci}; }; f PROD kind-b', None),
            # A shift past the end fails and moves nothing.
            ('f() { shift 2; K ${1:-kind-ci}; }; f PROD', "deny"),
            ('f() { shift 3; K ${1:-kind-ci}; }; f kind-b $X', "ask"),
            ('f() { shift $N; K ${1:-kind-ci}; }; f kind-b PROD', "ask")])

    def test_a_helper_that_reads_options_first(self):
        """How far it shifted is one value, so the words stay in step: taken
        apart they make commands no call runs."""
        loop = ("run() { while [ $# -gt 0 ]; do case $1 in -n) D=1; shift;; "
                "-t) T=$2; shift 2;; *) break;; esac; done; %s; }; run ")
        once = 'run() { [ "$1" = x ] && shift; %s; }; run '
        get = "kubectl --context PROD get ns"
        rows = []
        for run in ('"$@"', 'c="$*"; eval "$c"', 'bash -c "$*"'):
            rows += [(loop % run + call, want) for call, want in (
                ("K PROD", "deny"), ("-n -t 5 K PROD", "deny"),
                (get, None), ("-n " + get, None), ("K kind-b", None))]
            rows += [(once % run + call, want) for call, want in (
                ("x K PROD", "deny"), ("K PROD", "deny"),
                ("x " + get, None), (get, None), ("x K kind-b", None))]
        self.check(rows + [
            (once % 'for a; do bash -c "$a"; done' + '"K PROD"', "deny"),
            ('run() { shift $((OPTIND-1)); "$@"; }; run -n K PROD', "deny"),
            ('run() { shift $((OPTIND-1)); "$@"; }; run -n ' + get, None),
            ("X=kubectl; case $X in kubectl) K kind-b;; esac", None),
            ("case a in a) K PROD;; esac", "deny")])

    def test_what_a_double_bracket_tests_is_no_command(self):
        get = '; "$@"; }; run kubectl --context kind-b get ns'
        self.check([("run() { %s%s" % (test, get), None) for test in (
            "[[ $1 == -n ]] && shift",
            "while [[ $# -gt 0 && $1 == -* ]]; do shift; done",
            "[[ ! $1 == a ]] || shift", "[[ ( $1 == a ) ]] && shift",
            "[[ -n $2 || $1 ]] || return", "[[ ! ! $1 == a ]] && shift",
            "[[ -n x && ! ! $1 == a ]] && shift",
            "[[\n$1 == a ]] && shift", "[[ -n x &&\n$1 == a ]] && shift",
            "[[ $1 =~ a|b && $1 == c ]] && shift")] + [
            ("f() { [[\n} == } ]]; K ${1:-kind-ci}; }; f PROD", "deny"),
            ("f() { [[\n} == } ]]; K ${1:-kind-ci}; }; f kind-b", None),
            ("X='K PROD'; case x in (x) $X == a;; esac", "deny"),
            ("X='K PROD'; case x in x|y) :;; esac; $X == a", "deny"),
            ("[[ a =~ (a) ]] && K PROD", "deny"),
            ("[[ a =~ ^(a|b)$ ]] && K PROD", "deny"),
            ("[[ -n x && a == a ]]\nK PROD", "deny"),
            ("[[ -z x || $(K PROD) == a ]]", "deny"),
            ("[[ $(K PROD) == a ]]", "deny"),
            ('function [[ { K PROD; }; "[["', "deny"),
            ('X="kubectl delete ns x --context PROD"; '
             '[[ a =~ (a) ]] && $X == a', "deny")] + [
            # A `[[` that begins no test. macOS's bash 3.2 runs the arrays.
            ('X="kubectl delete ns x --context PROD"; ' + stray, "deny")
            for stray in (
                "a=([[); $X == a", "a=(x\n[[\n); $X == a",
                "case [[ in [[) $X == a;; esac",
                "case x in\nx|[[) $X == a;; esac",
                'function [[ () { $X == a; }; "[["')])

    def test_a_close_the_guard_does_not_see(self):
        """A function keeps its body where a word bash takes as plain text
        hides the `}` that ends it."""
        body = "K ${1:-kind-ci}"
        self.check([(form % body, "deny") for form in (
            "f() { local s=(\nbuild\nuntil\ntest\n); %s; }; f PROD",
            "f() { a=(if x); %s; }; f PROD",
            "f() { a=({ x); %s; }; f PROD",
            "f() { case $1 in\n if) :;;\n *) %s;;\n esac\n}\nf PROD",
            "f() { [[ -n x && { == { ]] && %s; }; f PROD",
            "function f { function g { %s; } }; f; g PROD",
            "function f { function g { function h { %s; } } }; f; g; h PROD",
            "function f { function g { true; }; %s; }; f PROD")] + [
            ("function f { function g { %s; } }; f; g kind-b" % body, None)])

    def test_a_plain_word_that_would_close_a_block(self):
        body = "K ${1:-kind-ci}; }; f PROD"
        self.check([("f() { %s; %s" % (first, body), "deny") for first in (
            "a=(})", "a=(fi)", "a=(x\ndone\ny)", "a+=(esac)",
            "local a=(done done)", "[[ } == } ]]", "[[ -n x && } == } ]]",
            "case $1 in if) :;; esac; a=({ x)",
            "case $1 in\n x) :;;\n done) :;;\n esac",
            "case $1 in x|done) :;; esac", "case $1 in (fi) :;; esac",
            "case $1 in x) if true; then :; fi;; done) :;; esac",
            "case $1 in x) case $2 in done) :;; esac;; fi) :;; esac",
            "case $1 in x) :;& done) :;; esac",
            "case done in done) :;; esac")] + [
            # Taken for an opener, each left the function without an end.
            ("f() { %s; K ${1:-kind-ci}; }; f kind-b" % first, None)
            for first in ("a=(if x)", "a=(for x)", "[[ -n x && { == { ]]",
                          "case $1 in\n if) :;;\n for) :;;\n esac")] + [
            ("function f { [[ -n x && { == { ]]; K ${1:-kind-ci}; }; f kind-b",
             None),
            ("case x in done) ;; x) { K PROD; };; esac", "deny"),
            ("case x in x) if true; then K PROD; fi;; esac", "deny"),
            ("case x in $(K PROD)) ;; esac", "deny"),
            ("a=($(if true; then K PROD; fi))", "deny"),
            ("a=(x\n$(for i in 1; do K PROD; done))", "deny"),
            ("a=(<(if true; then K PROD; fi))", "deny"),
            ("a=(fi); if true; then K PROD; fi", "deny"),
            ("a=(\n); { K PROD; }", "deny")])

    def test_a_keyword_as_a_plain_word(self):
        """Each keyword, in each place bash takes it as text, leaves the
        function whole, for a delete and for a read."""
        words = ("if then else elif fi for while until do done case esac in "
                 "function select time { } ! coproc").split()
        places = ("case $1 in x|%s) :;; esac",
                  "case $1 in x) :;; (%s) :;; esac", "case %s in x) :;; esac",
                  "a=(%s)", "a=(\n%s\nx\n)", "[[ %s == x ]]",
                  "[[ -n x && %s == x ]]", "[[ $1 =~ ^(on|%s)$ ]]",
                  "[[ a && ( %s ) ]]", "[[ a && ! %s && b ]]",
                  "[[ $1 =~ x|%s|y ]]", "a=(@(a|%s))", "a=(x+(%s)y)",
                  "echo a > %s", "> %s echo a", "echo %s")
        calls = (("K ${1:-kind-ci}; }; f PROD", "deny"),
                 ('"$@"; }; f kubectl --context kind-b get ns', None))
        self.check([("f() { %s; %s" % (place % word, call), want)
                    for place in places for word in words
                    for call, want in calls])

    def test_what_is_a_command_beside_a_plain_word(self):
        self.check([
            ("[[ a && ( $(K PROD) ) ]]", "deny"), (">done K PROD", "deny"),
            ("echo a > done; K PROD", "deny"),
            ("a=(<(if true; then K PROD; fi) done)", "deny"),
            ("a=(x <(C=PROD; K $C))", "deny"),
            ("a=1; (f() { K ${1:-kind-ci}; }; f PROD)", "deny")])

    def test_a_case_with_no_arm(self):
        self.check([
            ("f() { case x in esac; K ${1:-kind-ci}; }; f PROD", "deny"),
            ("f() { case esac\nin x) :;; esac; K ${1:-kind-ci}; }; f PROD",
             "deny"),
            ("f() { return; C=kind-b; case x in esac; }; f kind-b; K kind-b",
             None)])

    def test_a_keyword_that_hid_a_later_delete(self):
        last = "kubectl delete ns x --context ${C:-kind-ci}"
        self.check([
            ("f() { case $1 in\n if) :;;\n esac; }\nC=PROD\nf kubectl\n"
             + last, "deny"),
            ("g() { s=(\nbuild\nuntil\ntest\n); }; "
             "f() { [[ $1 == -n ]] && shift; }; C=PROD; f kubectl; " + last,
             "deny"),
            ("g() { s=(until); }; C=PROD; " + last, "deny"),
            ("h1() { a=(if x); }; h2() { if :; then :; fi; a=({ x); "
             "K ${1:-kind-ci}; }; h2 PROD", "deny"),
            ("h1() { case $1 in if) :;; esac; :; }; h2() { if :; then :; fi; "
             "case $1 in a|{) :;; esac; K ${1:-kind-ci}; }; h2 PROD", "deny"),
            ('h() { while [ "$1" = -n ]; do shift; done; '
             'case $1 in a|{) :;; esac; "$@"; }; '
             "for z in 1 2; do h K PROD; done", "deny")])

    def test_shifts_add_up(self):
        self.check([
            ('run() { shift; shift; "$@"; }; run a b K PROD', "deny"),
            ('run() { shift; shift 2; eval "$*"; }; run a b c K PROD', "deny"),
            ('run() { shift; shift; "$@"; }; run K PROD get ns', None)])

    def test_more_option_tests_than_the_guard_counts(self):
        tests = '[ "$1" = a ] && shift; ' * 100
        self.check([
            ('f() { %s"$@"; }; f a kubectl --context kind-b get ns' % tests,
             None),
            ('f() { %s"$@"; }; f a K PROD' % tests, "deny"),
            ('f() { %s"$@"; }; f a b c; g() { K ${1:-kind-ci}; }; g PROD'
             % tests, "deny")])

    def test_names_the_guard_uses_for_itself(self):
        self.check([
            ("f() { shift; K ${01:-kind-ci}; }; f a PROD", "deny"),
            ("f() { shift; K ${01:-kind-ci}; }; f PROD kind-b", None),
            ("f() { shift; eval 'K ${01:-kind-ci}'; }; f a PROD", "deny"),
            ('run() { eval "$*"; }; run $X kubectl --context kind-b get ns',
             None),
            ('run() { eval "$@"; }; run $X kubectl --context kind-b get ns',
             None),
            ('run() { eval "$*"; }; run $X K PROD', "deny"),
            ('shift() { :; }; run() { shift; "$@"; }; run K PROD', "deny"),
            ('set -- PROD; C=("$@"); K ${C:-kind-ci}', "deny"),
            ('set -- kind-b; C=("$@"); K ${C:-kind-ci}', None),
            ('set --; C=("$@" PROD); K ${C:-kind-ci}', "ask")])

    def test_arguments_set_outside_a_function(self):
        self.check([
            ('set -- K PROD; "$@"', "deny"),
            ('set -- a K PROD; shift; "$@"', "deny"),
            ('set -- "K PROD"; bash -c "$1"', "deny"),
            ("bash -c '\"$@\"' _ K PROD", "deny"),
            ('set -- K kind-b; "$@"', None)])

    def test_the_words_are_the_calls_own(self):
        run = self.RUN
        self.check([
            (run + "run run K PROD", "deny"),
            (run + 'run bash -c "K PROD"', "deny"),
            (run + "C=PROD; run K $C", "deny"),
            (run + "run $DRY K PROD", "deny"),
            (run + "E=; run $E K PROD", "deny"),
            ('run() { for a; do bash -c "$a"; done; }; run ls "K PROD"',
             "deny"),
            (run + 'C=PROD; run K "$C"', "deny"),
            (run + "run K $C", "ask"),
            (run + "run kubectl --context PROD get ns", None),
            (run + 'run() { echo "$@"; }; run K PROD', None),
            ('k() { kubectl --context ${C:-PROD} "$@"; }; k delete ns x',
             "deny"),
            ('k() { kubectl --context kind-b "$@"; }; k delete ns x', None),
            ("k() { kubectl --context kind-b '$@'; }; k --context PROD", None),
            ('f() { K ${2:-kind-ci}; }; g() { f "x$@y"; }; g a PROD b',
             "deny"),
            ('f() { K ${2:-kind-ci}; }; g() { f "x$*"; }; g a PROD', None),
            ('run() { "${@:2}"; }; run a K PROD', "deny"),
            ('f() { K ${2:-kind-ci}; }; g() { f "${X:-$@}"; }; g a PROD',
             "ask"),
            # An unquoted word may be several, and so may an array.
            ('f() { K ${2:-kind-ci}; }; g() { f "$@"; }; g $X kind-b', "ask"),
            ('f() { K ${3:-kind-ci}; }; g() { f "$@"; }; g a "${A[@]}"',
             "ask"),
            ('f() { K ${2:-kind-ci}; }; g() { f "$@"; }; g a$X kind-b',
             "ask"),
            ('f() { K ${3:-kind-ci}; }; g() { f "$@"; }; g a b$X', "ask"),
            ('g() { bash -c "$1"; }; f() { g "true; $*"; }; '
             'f true "x; K PROD"', "deny"),
            (run + 'run "$X" K PROD', None),
            ('f() { K ${2:-kind-ci}; }; g() { f "$@"; }; g $X PROD', "deny"),
            ('run() { "$@" K PROD; }; run', "deny")])

    def test_ordinary_helpers_do_not_ask(self):
        """A word the guard cannot read is no reason to: these are common."""
        run = self.RUN
        self.check([(c + "; K kind-b", None) for c in (
            run + ":", run + "run ls", run + "run", run + 'run "$TOOL" x',
            run + "X=$(cat y); run ls $X", run + 'run ls "${FILES[@]}"',
            run + "for f in *; do run cat $f; done",
            run + "run kubectl --context $C get ns",
            'say() { echo "$@"; }; say K PROD',
            "say() { printf '%s\\n' \"$*\"; }; say K PROD")])

    def test_a_function_called_by_a_name_the_guard_cannot_read(self):
        """It may have set what a function sets, and the value from before may
        still stand."""
        f = "C=kind-ci; f() { X=$(cat y); C=PROD; }; " + self.RUN
        self.check([
            (f + "run f; K $C", "deny"),
            (f + "for g in f; do $g; done; K $C", "deny"),
            (f + "for g in h f; do $g; done; K $C", "ask"),
            (f + "$(echo f); K $C", "ask"),
            (f + "`echo f`; K $C", "ask"),
            ("function f { C=PROD; }; C=kind-ci; $(echo f); K $C", "ask"),
            (f + '$TOOL x; K $C', "ask"),
            (f + "$(echo f); K ${C:-kind-ci}", "ask"),
            (f + "$(echo f); C=kind-b; K $C", None),
            (f + "( $(echo f) ); K $C", None),
            (f + "w() { $(echo f); }; K $C", None),
            (f + "w() { $(echo f); }; w; K $C", "ask"),
            (f + "run ls; K $C", None),
            (f + "for g in ls; do $g; done; K $C", None),
            ("f() { set -- x; }; set -- kind-b; for g in h f; do $g; done; "
             "K ${1:-kind-ci}", None),
            (f + "G=ls; $G; K $C", None),
            (f + '"$HOME/bin/x"; K $C', None),
            (f + "B=$(pwd)/x; $B; K $C", None)])

    def test_a_call_bash_may_not_make_leaves_both_bodies(self):
        g = "f() { K ${1:-kind-ci}; }; g() { f() { true; }; }; "
        self.check([(g + call + "; f PROD", "deny") for call in (
            "command g", "env g", "nohup g", "timeout 5 g", "builtin g",
            "[ -t 0 ] && F=g; $F", "F=true; [ -t 0 ] && F=g; $F",
            "unset -f g; g")] + [(g + "g; f PROD", None)])

    def test_a_function_nothing_closes_has_no_body(self):
        """A copy of the rest for each made 520 KB take 55 CPU seconds."""
        def bodies(command):
            return [c[1][2] for entry in guard.segment_layout(
                guard.tokenize(command)) for c in entry[3]
                if c[0] == "push" and c[1][0] == "fn"]
        self.assertEqual(bodies("function f { " * 3), [[], [], []])
        self.assertEqual(bodies("function f { a; }"), [["a", ";"]])

    def test_long_helpers_do_not_outlast_the_hook(self):
        delete = "K PROD\n"
        self.check([
            (delete + "function f { " * 20000, "deny"),
            (self.RUN + "run ls a b c; " * 2000 + "K kind-b", None),
            (self.RUN + "run " * 500 + "K kind-b", "ask")], cpu=60)



class RedirectPositionTests(unittest.TestCase):
    """A redirect may stand anywhere in a command (Q529). bash 5.3.15 reaches
    production in each row that denies, with a stand-in for the tool."""

    P = "gke_acme_prod-us"

    def check(self, want, *commands):
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        for command in commands:
            command = re.sub(r"\bK ([^\s;)\"]+)",
                             r"kubectl --context \1 delete ns x",
                             command).replace("PROD", self.P)
            with self.subTest(command=command):
                self.assertEqual(run_hook(command, home=home)[0], want)

    def test_a_redirect_hides_no_word_behind_it(self):
        for redirect in (
                ">log", "> log", ">>log", ">|log", "&>log", ">&2", "2>&1",
                "2>/dev/null", "{fd}>log", "<in", "<>log", "<<<'a b'", ">&-",
                "> >(cat)", "> $(echo log)", "2>/dev/null >log"):
            self.check("deny",
                       "kubectl %s --context PROD delete ns x" % redirect,
                       "%s kubectl --context PROD delete ns x" % redirect)
        self.check("deny", "kubectl <<F --context PROD delete ns x\na\nF",
                   "kubectl <<- F --context PROD delete ns x\na\nF",
                   "kubectl --context PROD >log delete ns x",
                   "helm >log uninstall x --kube-context PROD",
                   'bash >log -c "K PROD"', 'eval >log "K PROD"',
                   "a;>log K PROD", "a\n>log K PROD", "{ >log K PROD; }",
                   "if >log K PROD; then a; fi", "echo $(>log K PROD)",
                   "cat <(>log K PROD)", ">log C=PROD K $C",
                   # Here the guard splits only the lines bash reads.
                   ">log K PROD\necho \"${x:-it's}\" \"$(echo \"it's\")\" "
                   "$(cat <<'E'\nok\nE\n)}\"")

    def test_the_number_of_a_redirect_is_no_word(self):
        get = "--context kind-ci get pods"
        self.check(None, "kubectl 2>/dev/null " + get, "kubectl 2>&1 " + get,
                   "C=PROD; C=kind-ci 2>/dev/null; K $C")
        self.check("deny", "C=kind-ci; C=PROD 2>/dev/null; K $C",
                   "C=kind-ci; 2>&1 C=PROD; K $C",
                   "f() { K ${1:-kind-ci}; }; f 2>/dev/null PROD",
                   "f() { K ${2:-kind-ci}; }; f 2 >log PROD",
                   "f() { K ${2:-kind-ci}; }; f 2 >2>log PROD",
                   "f() { K ${2:-kind-ci}; }; f a>log PROD",
                   "f() { K ${1:-kind-ci}; }; f <<- F PROD\na\nF",
                   "f() { K ${2:-kind-ci}; }; f >log <(echo) PROD")

    def test_a_process_substitution_is_an_argument(self):
        two = "f() { K ${2:-kind-ci}; }; "
        self.check("deny", two + "f <(echo) PROD", two + "f a PROD <(echo)",
                   two + "f a<(echo) PROD",
                   "f() { K ${3:-kind-ci}; }; f a<(echo) <(echo) PROD",
                   two + "f <(f <(a) b; (c)) PROD",
                   two + "f <(case x in (x) a;; y) b;; esac) PROD",
                   "cat <(case x in x) K PROD;; esac) y",
                   "cat <(a) <(K PROD)", "cat <(a; K PROD")
        self.check(None, two + "f PROD <(echo)")
        self.assertEqual(
            [str(t) for t in guard.tokenize("f <(a) b > >(c) d")],
            "f /dev/fd/63 b d <( a ) > >( c )".split())

    def test_a_comparison_is_no_redirect(self):
        def words(command):
            return [str(t) for t in guard.tokenize(command)]
        for command in ("[[ a < b ]]", "[[ a < b && ( c > d ) ]]",
                        "[[ ! a < b ]]",
                        "if ! [[ a < b ]] ; then c ; fi"):
            self.assertEqual(words(command), command.split())
        self.assertEqual(words("echo [[ >log b"), ["echo", "[[", "b", ">", "log"])
        self.check("deny", "[[ a < b ]] && >log K PROD",
                   "[[ a < b\n>log K PROD")

    def test_a_file_named_like_a_tool_is_no_command(self):
        self.check(None, "echo x >kubectl --context PROD delete ns x",
                   "K kind-ci >PROD")


class KubectlDecisionTests(unittest.TestCase):
    def test_prod_mutating_denied(self):
        decision, reason = run_hook("kubectl --context gke_acme_prod-us delete ns x")
        self.assertEqual(decision, "deny")
        self.assertIn("gke_acme_prod-us", reason)
        self.assertIn("PROD_GUARD_OVERRIDE", reason)

    def test_prod_readonly_defers(self):
        decision, _ = run_hook("kubectl --context gke_acme_prod-us get pods")
        self.assertIsNone(decision)

    def test_nonprod_explicit_defers(self):
        decision, _ = run_hook("kubectl --context kind-ci delete pod x")
        self.assertIsNone(decision)

    def test_unknown_explicit_asks(self):
        decision, reason = run_hook("kubectl --context bluefin apply -f m.yaml")
        self.assertEqual(decision, "ask")
        self.assertIn("bluefin", reason)

    def test_ambient_mutating_denied_with_pin_hint(self):
        # No --context: even a nonprod ambient context denies now (issue #10) —
        # the target is clobber-prone, so the guard makes the agent pin it. The
        # deny names the resolved context and the flag to add (self-heal).
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        decision, reason = run_hook("kubectl delete pod x", home=home)
        self.assertEqual(decision, "deny")
        self.assertIn("kind-ci", reason)
        self.assertIn("--context", reason)
        self.assertIn("must pin", reason)

    def test_ambient_namespace_echoed_in_reason(self):
        # Point 2: the parsed namespace is machine-generated into the reason so
        # the prompt shows where the mutation lands.
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        decision, reason = run_hook("kubectl delete pod x -n payments", home=home)
        self.assertEqual(decision, "deny")
        self.assertIn("payments", reason)

    def test_ambient_prod_denied(self):
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        decision, reason = run_hook("kubectl scale deploy x --replicas=0", home=home)
        self.assertEqual(decision, "deny")
        self.assertIn("gke_acme_prod-us", reason)

    def test_no_kubeconfig_mutating_denies(self):
        # No kubeconfig to resolve + no --context: unpinned mutation denies.
        decision, _ = run_hook("kubectl apply -f m.yaml")
        self.assertEqual(decision, "deny")

    def test_rollout_status_defers_restart_guarded(self):
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        decision, _ = run_hook("kubectl rollout status deploy/x", home=home)
        self.assertIsNone(decision)
        decision, _ = run_hook("kubectl rollout restart deploy/x", home=home)
        self.assertEqual(decision, "deny")  # unpinned mutation

    def test_exec_is_mutating(self):
        decision, _ = run_hook("kubectl --context gke_acme_prod-us exec -it pod -- sh")
        self.assertEqual(decision, "deny")

    def test_unknown_verb_treated_as_mutating(self):
        decision, _ = run_hook("kubectl --context bluefin frobnicate x")
        self.assertEqual(decision, "ask")

    def test_use_context_prod_denied(self):
        decision, _ = run_hook("kubectl config use-context gke_acme_prod-us")
        self.assertEqual(decision, "deny")

    def test_use_context_nonprod_denied(self):
        # Repointing the shared current-context is denied even for a non-prod
        # target: the switch clobbers every parallel session.
        decision, reason = run_hook("kubectl config use-context kind-ci")
        self.assertEqual(decision, "deny")
        self.assertIn("kubectl --context <ctx>", reason)

    def test_config_set_current_context_denied(self):
        # `config set current-context` is `use-context` by another name.
        decision, reason = run_hook("kubectl config set current-context kind-ci")
        self.assertEqual(decision, "deny")
        self.assertIn("kubectl --context <ctx>", reason)
        decision, _ = run_hook(
            "kubectl config set current-context gke_acme_prod-us")
        self.assertEqual(decision, "deny")

    def test_config_set_other_property_asks(self):
        # Non-repointing kubeconfig edits still confirm rather than block.
        decision, _ = run_hook(
            "kubectl config set clusters.kind-ci.server https://127.0.0.1:6443")
        self.assertEqual(decision, "ask")

    def test_use_context_override_downgrades_to_ask(self):
        decision, reason = run_hook(
            "PROD_GUARD_OVERRIDE=demo-setup kubectl config use-context kind-ci")
        self.assertEqual(decision, "ask")
        self.assertIn("override acknowledged", reason)

    def test_config_view_defers(self):
        decision, _ = run_hook("kubectl config view")
        self.assertIsNone(decision)
        decision, _ = run_hook("kubectl config current-context")
        self.assertIsNone(decision)


class KubeServerClassificationTests(unittest.TestCase):
    """A prod cluster reached through an innocuously named context (`blue-2`)
    is caught by classifying the cluster's server URL, not just the name."""

    def setUp(self):
        guard._PATTERNS = None

    def test_parse_kubeconfig_maps(self):
        import tempfile
        d = tempfile.mkdtemp()
        p = os.path.join(d, "config")
        with open(p, "w", encoding="utf-8") as f:
            f.write(KUBECONFIG_SERVER)
        c2c, c2s = guard._parse_kubeconfig(p)
        self.assertEqual(c2c["blue-2"], "acme-prod-us-cluster")
        self.assertEqual(c2c["green-1"], "kind-local")
        self.assertEqual(c2s["acme-prod-us-cluster"],
                         "https://api.acme-prod-us.example.com:6443")

    def test_classify_kube_server_prod(self):
        import tempfile
        d = tempfile.mkdtemp()
        p = os.path.join(d, "config")
        with open(p, "w", encoding="utf-8") as f:
            f.write(KUBECONFIG_SERVER)
        seg = {"KUBECONFIG": p}
        self.assertEqual(guard.classify_kube("blue-2", seg), "prod")
        self.assertEqual(guard.classify_kube("green-1", seg), "nonprod")
        self.assertEqual(guard.classify_kube("not-in-config", seg), "unknown")

    def test_explicit_context_prod_server_denied(self):
        home = make_home(kubeconfig=KUBECONFIG_SERVER)
        decision, reason = run_hook(
            "kubectl --context blue-2 delete ns x", home=home)
        self.assertEqual(decision, "deny")
        self.assertIn("blue-2", reason)

    def test_explicit_context_prod_server_readonly_defers(self):
        home = make_home(kubeconfig=KUBECONFIG_SERVER)
        decision, _ = run_hook(
            "kubectl --context blue-2 get pods", home=home)
        self.assertIsNone(decision)

    def test_ambient_prod_server_denied(self):
        # current-context is blue-2 (prod server); no explicit pin.
        home = make_home(kubeconfig=KUBECONFIG_SERVER)
        decision, reason = run_hook("kubectl delete pod x", home=home)
        self.assertEqual(decision, "deny")

    def test_nonprod_server_context_defers(self):
        # green-1's server is a kind loopback: unknown NAME, nonprod SERVER,
        # so an explicit pin resolves to nonprod and defers.
        home = make_home(kubeconfig=KUBECONFIG_SERVER)
        decision, _ = run_hook(
            "kubectl --context green-1 delete pod x", home=home)
        self.assertIsNone(decision)

    def test_kubectx_prod_server_denied(self):
        home = make_home(kubeconfig=KUBECONFIG_SERVER)
        decision, _ = run_hook("kubectx blue-2", home=home)
        self.assertEqual(decision, "deny")

    def test_use_context_prod_server_denied(self):
        home = make_home(kubeconfig=KUBECONFIG_SERVER)
        decision, _ = run_hook("kubectl config use-context blue-2", home=home)
        self.assertEqual(decision, "deny")

    def test_helm_prod_server_denied(self):
        home = make_home(kubeconfig=KUBECONFIG_SERVER)
        decision, _ = run_hook(
            "helm --kube-context blue-2 upgrade r ./chart", home=home)
        self.assertEqual(decision, "deny")

    def test_unresolved_server_falls_back_to_name(self):
        # An unknown context not present in the kubeconfig keeps name-only
        # behavior: unknown name + mutating => ask (regression guard).
        home = make_home(kubeconfig=KUBECONFIG_SERVER)
        decision, _ = run_hook(
            "kubectl --context bluefin apply -f m.yaml", home=home)
        self.assertEqual(decision, "ask")

    def test_multi_path_kubeconfig_resolves_server(self):
        # Context in the first file, cluster/server in the second.
        home = make_home()
        d = tempfile.mkdtemp()
        a = os.path.join(d, "a")
        b = os.path.join(d, "b")
        with open(a, "w", encoding="utf-8") as f:
            f.write("contexts:\n- context:\n    cluster: pc\n  name: ctx-a\n"
                    "current-context: ctx-a\n")
        with open(b, "w", encoding="utf-8") as f:
            f.write("clusters:\n- cluster:\n    server: https://prod.example.com\n"
                    "  name: pc\n")
        decision, _ = run_hook(
            "kubectl --context ctx-a delete ns x", home=home,
            env_extra={"KUBECONFIG": a + ":" + b})
        self.assertEqual(decision, "deny")


class NamedKubeconfigTests(unittest.TestCase):
    """A kubeconfig the command names -- `--kubeconfig <path>`, or a
    `KUBECONFIG` it exports or prefixes -- is the file kubectl reads, and it
    pins the target the way `--context` does (Q168). The ambient
    ~/.kube/config is prod in every case, so a verdict read from the wrong
    file shows up as a deny naming gke_acme_prod-us."""

    def setUp(self):
        self.home = make_home(kubeconfig=KUBECONFIG_PROD)
        self.kind = self._write("kc-kind", KUBECONFIG_KIND)
        self.prod = self._write("kc-prod", KUBECONFIG_PROD)
        self.server = self._write("kc-server", KUBECONFIG_SERVER)
        self.unknown = self._write(
            "kc-unknown", "apiVersion: v1\ncurrent-context: bluefin\n")

    def _write(self, name, body):
        path = os.path.join(self.home, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(body)
        return path

    def run_cmd(self, command, **kw):
        return run_hook(command, home=self.home, **kw)

    def test_exported_kubeconfig_nonprod_defers(self):
        decision, reason = self.run_cmd(
            "export KUBECONFIG=%s; kubectl config current-context; "
            "kubectl apply -f x.yaml" % self.kind)
        self.assertIsNone(decision, reason)

    def test_prefix_kubeconfig_nonprod_defers(self):
        decision, reason = self.run_cmd(
            "KUBECONFIG=%s kubectl apply -f x.yaml" % self.kind)
        self.assertIsNone(decision, reason)

    def test_kubeconfig_flag_nonprod_defers(self):
        for cmd in ("kubectl --kubeconfig %s apply -f x.yaml",
                    "kubectl --kubeconfig=%s apply -f x.yaml",
                    "kubectl apply -f x.yaml --kubeconfig %s"):
            decision, reason = self.run_cmd(cmd % self.kind)
            self.assertIsNone(decision, (cmd, reason))

    def test_kubeconfig_flag_with_context_defers(self):
        decision, reason = self.run_cmd(
            "kubectl --kubeconfig %s --context kind-ci apply -f x.yaml" % self.kind)
        self.assertIsNone(decision, reason)

    def test_unexported_kubeconfig_reads_ambient(self):
        # A shell variable never exported does not reach kubectl, so the
        # target is still the ambient file.
        decision, reason = self.run_cmd(
            "KUBECONFIG=%s; kubectl apply -f x.yaml" % self.kind)
        self.assertEqual(decision, "deny")
        self.assertIn("gke_acme_prod-us", reason)

    def test_unpinned_control_still_denies(self):
        decision, reason = self.run_cmd("kubectl apply -f x.yaml")
        self.assertEqual(decision, "deny")
        self.assertIn("gke_acme_prod-us", reason)

    def test_named_prod_kubeconfig_denies_naming_the_file(self):
        for cmd in ("export KUBECONFIG=%s; kubectl apply -f x.yaml",
                    "KUBECONFIG=%s kubectl apply -f x.yaml",
                    "kubectl --kubeconfig %s apply -f x.yaml"):
            decision, reason = self.run_cmd(cmd % self.prod)
            self.assertEqual(decision, "deny", cmd)
            self.assertIn("gke_acme_prod-us", reason)
            self.assertIn(self.prod, reason)

    def test_named_kubeconfig_prod_server_denies(self):
        # blue-2's name says nothing; its server URL in the named file is prod.
        decision, _ = self.run_cmd(
            "kubectl --kubeconfig %s apply -f x.yaml" % self.server)
        self.assertEqual(decision, "deny")

    def test_context_server_resolves_against_named_file(self):
        # The ambient file has no `blue-2`; only the exported one maps it to
        # a production server.
        decision, _ = self.run_cmd(
            "export KUBECONFIG=%s; kubectl --context blue-2 delete ns x"
            % self.server)
        self.assertEqual(decision, "deny")

    def test_named_kubeconfig_unknown_context_asks(self):
        decision, reason = self.run_cmd(
            "kubectl --kubeconfig %s apply -f x.yaml" % self.unknown)
        self.assertEqual(decision, "ask")
        self.assertIn("bluefin", reason)

    def test_flag_overrides_exported_kubeconfig(self):
        # kubectl reads --kubeconfig ahead of $KUBECONFIG, in both directions.
        decision, _ = self.run_cmd(
            "export KUBECONFIG=%s; kubectl --kubeconfig %s apply -f x.yaml"
            % (self.kind, self.prod))
        self.assertEqual(decision, "deny")
        decision, reason = self.run_cmd(
            "export KUBECONFIG=%s; kubectl --kubeconfig %s apply -f x.yaml"
            % (self.prod, self.kind))
        self.assertIsNone(decision, reason)

    def test_missing_named_file_denies(self):
        decision, _ = self.run_cmd(
            "export KUBECONFIG=/nonexistent/kc; kubectl apply -f x.yaml")
        self.assertEqual(decision, "deny")
        decision, _ = self.run_cmd(
            "kubectl --kubeconfig /nonexistent/kc apply -f x.yaml")
        self.assertEqual(decision, "deny")

    def test_relative_named_file_is_not_a_pin(self):
        # Relative to a directory the command may have changed: the guard
        # cannot be sure which file runs, so the unpinned deny stands.
        decision, _ = self.run_cmd("kubectl --kubeconfig kc-kind apply -f x.yaml")
        self.assertEqual(decision, "deny")
        decision, _ = self.run_cmd("KUBECONFIG=kc-kind kubectl apply -f x.yaml")
        self.assertEqual(decision, "deny")

    def test_unresolved_variable_path_is_not_a_pin(self):
        decision, _ = self.run_cmd(
            "kubectl --kubeconfig $UNSET_DIR/kc apply -f x.yaml")
        self.assertEqual(decision, "deny")
        # A file whose literal name matches the unexpanded text is not the
        # one bash hands kubectl.
        os.makedirs(os.path.join(self.home, "$UNSET_DIR"))
        self._write(os.path.join("$UNSET_DIR", "kc"), KUBECONFIG_KIND)
        decision, _ = self.run_cmd(
            "kubectl --kubeconfig '%s'/$UNSET_DIR/kc apply -f x.yaml" % self.home)
        self.assertEqual(decision, "deny")

    def test_kubeconfig_flag_with_colon_is_not_a_pin(self):
        # kubectl reads the flag as one path; split, it would name kc-kind.
        decision, _ = self.run_cmd(
            "kubectl --kubeconfig %s:%s apply -f x.yaml" % (self.kind, self.prod))
        self.assertEqual(decision, "deny")

    def test_shared_kubeconfig_named_is_not_a_pin(self):
        # Naming the shared ~/.kube/config by path is still the clobber-prone
        # file every session repoints.
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        shared = os.path.join(home, ".kube", "config")
        for cmd in ("kubectl --kubeconfig %s apply -f x.yaml",
                    "export KUBECONFIG=%s; kubectl apply -f x.yaml"):
            decision, reason = run_hook(cmd % shared, home=home)
            self.assertEqual(decision, "deny", cmd)
            self.assertIn("must pin", reason)

    def test_hook_environment_kubeconfig_is_ambient(self):
        # The session's own $KUBECONFIG is ambient state, not a pin the
        # command made.
        decision, reason = self.run_cmd(
            "kubectl apply -f x.yaml", env_extra={"KUBECONFIG": self.kind})
        self.assertEqual(decision, "deny")
        self.assertIn("must pin", reason)

    def test_exported_kubeconfig_reaches_sh_c_child(self):
        decision, reason = self.run_cmd(
            "export KUBECONFIG=%s; sh -c 'kubectl apply -f x.yaml'" % self.kind)
        self.assertIsNone(decision, reason)
        decision, _ = self.run_cmd(
            "KUBECONFIG=%s; sh -c 'kubectl apply -f x.yaml'" % self.kind)
        self.assertEqual(decision, "deny")

    def test_helm_and_flux_read_the_named_file(self):
        for cmd in ("helm --kubeconfig %s upgrade r ./chart",
                    "export KUBECONFIG=%s; helm upgrade r ./chart",
                    "flux --kubeconfig %s reconcile ks app"):
            decision, reason = self.run_cmd(cmd % self.kind)
            self.assertIsNone(decision, (cmd, reason))
            decision, _ = self.run_cmd(cmd % self.prod)
            self.assertEqual(decision, "deny", cmd)


class EmptyContextFlagTests(unittest.TestCase):
    """kubectl, helm and flux read an empty context flag as no flag and run
    against the current context, so the guard judges it as absent (Q433)."""

    EMPTY = ("kubectl --context= delete pod x",
             "kubectl --context '' delete pod x",
             'kubectl --context="" delete pod x',
             "Z=; kubectl --context=$Z delete pod x",
             "export Z=; bash -c 'kubectl --context=$Z delete pod x'",
             "env Z= bash -c 'kubectl --context=$Z delete pod x'",
             "export Z=kind-ci; env -u Z bash -c 'kubectl --context=$Z delete pod x'",
             "helm --kube-context= upgrade r ./chart",
             "flux --context= reconcile ks app")

    def test_prod_current_context_denies_on_its_name(self):
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        for cmd in self.EMPTY:
            decision, reason = run_hook(cmd, home=home)
            self.assertEqual(decision, "deny", (cmd, reason))
            self.assertIn("gke_acme_prod-us", reason, cmd)

    def test_nonprod_current_context_denies_as_ambient(self):
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        for cmd in self.EMPTY:
            decision, reason = run_hook(cmd, home=home)
            self.assertEqual(decision, "deny", (cmd, reason))
            self.assertIn("ambient kube-context", reason, cmd)

    def test_unresolved_value_still_asks(self):
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        decision, reason = run_hook(
            "kubectl --context=$Z delete pod x", home=home)
        self.assertEqual(decision, "ask", reason)


class IfsSplitTests(unittest.TestCase):
    """An unquoted expansion splits on the shell's IFS (Q423). Each split
    below is what bash 5.3 printed for `set -- <word>` under that IFS, and
    each command shape was run with `/bin/echo` in kubectl's place."""

    D = "kubectl,--context,gke_acme_prod-us,delete,ns,x"

    def test_a_substitution_in_a_value_stays_whole(self):
        # bash splits what it prints. `$C` is judged as `$(…)` in its place is
        # (Q522, Q524).
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        for value, want in (
                ("$(kubectl get cm x -o name)", "ask"),
                ("`kubectl get cm x -o name`", "ask"),
                ("${ kubectl get cm x -o name; }", "ask"),
                ("$((./dev.sh x) | head)", "ask"),
                ("\"'$(kubectl get cm x -o name)'\"", "ask"),
                ('"gke_acme_prod-us $(a get)"', "deny"),
                ('"$(a get) --context gke_acme_prod-us"', "deny")):
            with self.subTest(value=value):
                self.assertEqual(run_hook(
                    "C=%s; kubectl --context $C delete ns x" % value,
                    home=home)[0], want)

    def test_what_the_words_of_a_substitution_earn_stays(self):
        # It may print the words it holds, as bash 5.3.15 does in each.
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        flag = "$(echo --context gke_acme_prod-us)"
        use = "; kubectl --context kind-b %s delete ns x"
        for command, want in (
                ("C=%s%s" % (flag, use % "$C"), "deny"),
                ("C=%s%s" % (flag, use % "${C:-a}"), "deny"),
                ('C="a %s"; kubectl --context $C delete ns x' % flag, "deny"),
                ("C=$(echo --context $(cat f))" + use % "$C", "ask"),
                ("C=$(echo gke_acme_prod-us delete ns x); "
                 "kubectl --context $C", "ask"),
                ("C=${ echo --context $N; }; kubectl $C delete ns x", "deny"),
                ("C=$(a b); kubectl --context kind-b get pods", None),
                ("C=%s; PROD_GUARD_OVERRIDE=x%s" % (flag, use[1:] % "$C"),
                 "ask")):
            with self.subTest(command=command):
                self.assertEqual(run_hook(command, home=home)[0], want)

    def test_the_reading_with_a_substitution_split_ends_in_time(self):
        command = "C=$(a b); kubectl --context $C get pods"
        ctx = {"command": command, "cwd": "/"}
        with unittest.mock.patch.object(guard, "_READ_SECONDS", -1), \
                self.assertRaises(guard.OutOfTime):
            guard.judge(command, ctx)
        self.assertEqual((guard._cut_inside, guard._deadline), (False, None))

    def test_split_fields_matches_bash(self):
        for pieces, ifs, want in (
                ([("a,b", True)], ",", ["a", "b"]),
                ([("a,,b", True)], ",", ["a", "", "b"]),
                ([(",a,b,", True)], ",", ["", "a", "b"]),
                ([("a b,c", True)], ",", ["a b", "c"]),
                ([(" a , b,,c ", True)], ", ", ["a", "b", "", "c"]),
                ([("a b", True)], "", None),
                ([("a\tb  c", True)], None, ["a", "b", "c"]),
                ([(",", True)], ",", [""]),
                ([(" \t", True)], None, []),
                ([("x,", False), ("a:b", True), (",y:z", False)], ":",
                 ["x,a", "b,y:z"]),
                ([("p", False), ("a,b", True)], ",", ["pa", "b"]),
                ([("xaybz", True)], "ab", ["x", "y", "z"])):
            with self.subTest(pieces=pieces, ifs=ifs):
                self.assertEqual(guard.split_fields(pieces, ifs), want)

    def run_cmd(self, command):
        return run_hook(command, home=make_home(kubeconfig=KUBECONFIG_KIND))

    def test_a_command_split_on_ifs_denies(self):
        d = self.D
        for cmd in ('IFS=,; X="%s"; $X' % d,
                    'IFS=,; A="--context,gke_acme_prod-us,delete,ns,x"; kubectl $A',
                    'export IFS=,; X="%s"; $X' % d,
                    'IFS=:,; X="kubectl:--context,gke_acme_prod-us:delete:ns:x"; $X',
                    'true && IFS=,; X="%s"; $X' % d,
                    'IFS=,; X="%s"; eval $X' % d,
                    "X=\"%s\"; IFS=, eval '$X'" % d,
                    # Assigned where bash may not run it, or by a call (Q444).
                    'if true; then IFS=,; fi; X="%s"; $X' % d,
                    'f() { IFS=,; }; f; X="%s"; $X' % d,
                    'f() { local IFS=,; X="%s"; $X; }; f' % d,
                    # The prefix applies after the words have been split.
                    'IFS=,; X="%s"; IFS=" " $X' % d,
                    # An empty field is an argument: the context is empty.
                    'IFS=,; A="--context,,delete,ns,x"; kubectl $A'):
            with self.subTest(cmd=cmd):
                decision, reason = self.run_cmd(cmd)
                self.assertEqual(decision, "deny", reason)

    def test_an_unknown_ifs_is_judged_as_the_default_too(self):
        held = 'X="kubectl --context gke_acme_prod-us delete ns x"; $X'
        for cmd in ("IFS=$(cat sep); " + held,
                    "read IFS < sep; " + held,
                    "source ./env.sh; " + held):
            with self.subTest(cmd=cmd):
                decision, reason = self.run_cmd(cmd)
                self.assertEqual(decision, "deny", reason)

    def test_a_literal_ifs_character_stays_whole(self):
        decision, reason = self.run_cmd(
            "IFS=-; C=x; kubectl --context=gke_acme_prod-us$C delete ns x")
        self.assertEqual(decision, "deny", reason)
        self.assertIn("gke_acme_prod-us", reason)

    def test_a_word_ifs_does_not_split_stays_one_word(self):
        # bash looks the whole word up as a command and runs nothing.
        for cmd in ('IFS=,; X="kubectl --context gke_acme_prod-us delete ns x"; $X',
                    'IFS=; X="kubectl --context gke_acme_prod-us delete ns x"; $X',
                    # A new shell resets IFS.
                    'IFS=,; X="%s"; bash -c "$X"' % self.D,
                    "export IFS=,; export X=\"%s\"; bash -c '$X'" % self.D):
            with self.subTest(cmd=cmd):
                decision, reason = self.run_cmd(cmd)
                self.assertIsNone(decision, reason)


class MixedQuotingTests(unittest.TestCase):
    """A word that mixes quoted and unquoted runs splits where an unquoted
    expansion does (Q424). Each shape was run under bash 5.3 with `/bin/echo`
    in kubectl's place."""

    B = 'B="gke_acme_prod-us delete ns x"; '
    X = 'X="kubectl --context gke_acme_prod-us delete ns x"; '
    E = 'X="echo hi; kubectl --context gke_acme_prod-us delete pod x"; '

    def run_cmd(self, command):
        return run_hook(command, home=make_home(kubeconfig=KUBECONFIG_KIND))

    def test_the_unquoted_expansion_splits(self):
        for cmd in ('A=--context; ' + self.B + 'kubectl "$A"=$B',
                    self.B + 'kubectl "--context="$B',
                    self.B + "kubectl '--context='$B",
                    self.X + '""$X',
                    self.X + "''$X",
                    self.X + '$X""',
                    'IFS=,; X="kubectl,--context,gke_acme_prod-us,delete,ns,x"; '
                    "$X''",
                    # The parent expands `"$X"` before `eval` reads it, so
                    # its `;` separates two commands.
                    self.E + "eval \"$X\"''"):
            with self.subTest(cmd=cmd):
                decision, reason = self.run_cmd(cmd)
                self.assertEqual(decision, "deny", reason)

    def test_a_quote_after_a_name_ends_it(self):
        # The lexer strips `$X"x"` to `$Xx`; bash reads the name as `X`.
        x = 'X="kubectl --context gke_acme_prod-us delete ns"; '
        c = 'C=gke_acme_pr; '
        for cmd in (x + '$X"x"', x + "$X'x'", x + '$X\\x',
                    'IFS=,; X="kubectl,--context,gke_acme_prod-us,delete,ns"; '
                    '$X"x"',
                    # The production name exists only once the name ends.
                    c + 'kubectl --context "$C"od-us delete ns x',
                    c + 'kubectl --context $C"od-us" delete ns x',
                    c + 'D=$C"od-us"; kubectl --context $D delete ns x'):
            with self.subTest(cmd=cmd):
                decision, reason = self.run_cmd(cmd)
                self.assertEqual(decision, "deny", reason)

    def test_a_quoted_expansion_stays_one_word(self):
        # bash hands kubectl one --context value holding the whole string,
        # and `eval` reads a `;` that came from its own expansion as text.
        for cmd in (self.B + 'kubectl --context="$B"',
                    self.B + 'kubectl "--context=$B"',
                    self.E + "eval '$X'",
                    self.E + "eval '$X'\"\""):
            with self.subTest(cmd=cmd):
                decision, reason = self.run_cmd(cmd)
                self.assertIsNone(decision, reason)


class ExportedEnvironmentTests(unittest.TestCase):
    """Every evaluator reads the environment the command's child inherits, so
    an `export` earlier in the command counts like an inline prefix (Q168)."""

    def test_exported_prod_aws_profile_denies(self):
        decision, reason = run_hook(
            "export AWS_PROFILE=acme-prod; aws s3 rm s3://b/k")
        self.assertEqual(decision, "deny")
        self.assertIn("acme-prod", reason)

    def test_exported_aws_profile_matches_prefix(self):
        for cmd in ("export AWS_PROFILE=dev; aws s3 rm s3://b/k",
                    "AWS_PROFILE=dev aws s3 rm s3://b/k"):
            decision, reason = run_hook(cmd)
            self.assertIsNone(decision, (cmd, reason))

    def test_env_operand_outranks_an_export(self):
        # `env NAME=v` sets the child's value over an earlier export; reading
        # the export instead would defer on the kind file.
        home = make_home()
        kind = os.path.join(home, "kc-kind")
        prod = os.path.join(home, "kc-prod")
        for path, body in ((kind, KUBECONFIG_KIND), (prod, KUBECONFIG_PROD)):
            with open(path, "w", encoding="utf-8") as f:
                f.write(body)
        decision, reason = run_hook(
            "export KUBECONFIG=%s; env KUBECONFIG=%s kubectl apply -f x.yaml"
            % (kind, prod), home=home)
        self.assertEqual(decision, "deny")
        self.assertIn("gke_acme_prod-us", reason)
        decision, reason = run_hook(
            "export AWS_PROFILE=dev; env AWS_PROFILE=acme-prod aws s3 rm s3://b/k")
        self.assertEqual(decision, "deny")
        self.assertIn("acme-prod", reason)

    def test_exported_override_still_does_not_arm(self):
        decision, _ = run_hook(
            "export PROD_GUARD_OVERRIDE=why; "
            "kubectl --context gke_acme_prod-us delete ns x")
        self.assertEqual(decision, "deny")


class CompoundBypassTests(unittest.TestCase):
    def test_chained_after_echo_caught(self):
        decision, _ = run_hook(
            "echo hi && kubectl --context gke_acme_prod-us delete ns x")
        self.assertEqual(decision, "deny")

    def test_pipe_segment_caught(self):
        decision, _ = run_hook(
            "kustomize build overlays/prod | kubectl --context acme-production apply -f -")
        self.assertEqual(decision, "deny")

    def test_command_substitution_caught(self):
        decision, _ = run_hook(
            "echo $(kubectl --context acme-production delete ns x)")
        self.assertEqual(decision, "deny")

    def test_backtick_caught(self):
        decision, _ = run_hook(
            "echo `kubectl --context acme-production delete ns x`")
        self.assertEqual(decision, "deny")

    def test_bash_dash_c_caught(self):
        decision, _ = run_hook(
            "bash -c 'kubectl --context acme-production delete ns x'")
        self.assertEqual(decision, "deny")

    def test_eval_caught(self):
        decision, _ = run_hook(
            "eval kubectl --context acme-production delete ns x")
        self.assertEqual(decision, "deny")

    def test_semicolon_and_newline_caught(self):
        decision, _ = run_hook(
            "true; kubectl --context acme-production delete ns x")
        self.assertEqual(decision, "deny")
        decision, _ = run_hook(
            "true\nkubectl --context acme-production delete ns x")
        self.assertEqual(decision, "deny")

    def test_comment_ends_at_its_own_newline(self):
        # Q224: newlines become `;` before lexing, so shlex's comment, which
        # reads to the next newline, swallowed every line after it.
        cmd = "kubectl --context acme-production delete ns x"
        for prefix, suffix in (("# note\n", ""), ("echo hi # c\n", ""),
                               ("bash <<EOF\n# c\n", "\nEOF"),
                               ('echo "$(# c\n', ')"'), ("echo $(# c\n", ")"),
                               # A comment inside backticks ends at the closing
                               # backtick, and one outside hides no substitution.
                               ("echo `true # c` ; ", ""),
                               # Nor does one in `${...}`, which is text (Q254).
                               ("echo ${x:- #} ; ", ""),
                               ('echo "${x:-" #"}" ; ', ""),
                               ("bash <<EOF\necho `true # c` ; ", "\nEOF"),
                               ("# don't\necho \"$(", ')"')):
            with self.subTest(prefix=prefix):
                decision, _ = run_hook(prefix + cmd + suffix)
                self.assertEqual(decision, "deny")

    def test_substitution_opener_in_a_comment_hides_nothing(self):
        # Q258: a `$(` or backtick in a comment opened a substitution running
        # to the next close, so the line between read as its text.
        cmd = "kubectl --context acme-production delete ns x"
        for prefix, suffix in (("echo hi # $(\n", "\necho )"),
                               ("echo hi # `\n", "\n# `"),
                               ("true # `\n", "\necho `")):
            with self.subTest(prefix=prefix):
                decision, _ = run_hook(prefix + cmd + suffix)
                self.assertEqual(decision, "deny")

    def test_hash_that_starts_no_comment_hides_nothing(self):
        # shlex started a comment mid-word, as bash does not.
        for head in ("echo file#1", "echo ${#x} $#", 'echo "a # b"', "echo '#'",
                     "echo `true`#c"):
            with self.subTest(head=head):
                decision, _ = run_hook(
                    head + " && kubectl --context acme-production delete ns x")
                self.assertEqual(decision, "deny")

    def test_commented_out_command_defers(self):
        decision, _ = run_hook(
            "echo hi # kubectl --context acme-production delete ns x")
        self.assertIsNone(decision)

    def test_deny_beats_ask_in_chain(self):
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        decision, _ = run_hook(
            "kubectl delete pod x && kubectl --context acme-production delete ns y",
            home=home)
        self.assertEqual(decision, "deny")

    def test_kustomize_alone_defers(self):
        decision, _ = run_hook("kustomize build overlays/prod")
        self.assertIsNone(decision)


class ShellBodyAndFindExecTests(unittest.TestCase):
    """A `-c` body behind a flag cluster or `--`, and a command `find` runs
    (Q389). Each deferred before the fix; bash 5.3.15 and BSD find, with
    `/bin/echo` in place of kubectl, ran every one of them."""

    D = "kubectl --context gke_acme_prod-us delete pod x"

    def test_body_behind_a_cluster_or_end_of_options_is_judged(self):
        for shape in ("bash -lc '%s'", "bash -ec '%s'", "sh -xc '%s'",
                      "bash +c '%s'", "bash -c -- '%s'", "bash -c - '%s'",
                      "bash -c -x '%s'", "bash -c -o pipefail '%s'",
                      "bash -co pipefail '%s'", "bash -oc pipefail '%s'",
                      "zsh -c +x '%s'", "ksh -oc '%s' pipefail",
                      "bash -c '%s' -c echo"):
            with self.subTest(shape=shape):
                self.assertEqual(run_hook(shape % self.D)[0], "deny")

    def test_word_bash_runs_instead_of_the_delete_defers(self):
        # A second `--` is the body, and `$0` gets the delete.
        self.assertIsNone(run_hook("bash -c -- -- '%s'" % self.D)[0])
        self.assertIsNone(run_hook("bash -c")[0])

    def test_command_find_runs_is_judged(self):
        for shape in (r"find . -exec %s \;", "find . -exec %s {} +",
                      r"find . -execdir %s \;", r"find . -ok %s \;",
                      r"find . -okdir %s \;", r"find . -exec sudo %s \;",
                      r"find . -exec bash -c '%s {}' \;",
                      r"find . -exec bash -lc '%s' \;",
                      r"find . -name a -exec echo {} \; -exec %s \;",
                      r"find . -path -exec -o -exec %s \;",
                      r"find . -name -ok -o -exec %s \;",
                      "find . -exec %s"):
            with self.subTest(shape=shape):
                self.assertEqual(run_hook(shape % self.D)[0], "deny")

    def test_shell_segment_leaves_later_functions_and_eval_judged(self):
        for shape in ("bash -c true; eval '%s'", "bash -c true; f() { %s; }; f",
                      "f() { %s; }; bash -c true; f"):
            with self.subTest(shape=shape):
                self.assertEqual(run_hook(shape % self.D)[0], "deny")

    def test_override_in_a_later_find_command_asks(self):
        decision, reason = run_hook(
            r"find . -exec echo \; -exec env PROD_GUARD_OVERRIDE=why %s \;"
            % self.D)
        self.assertEqual(decision, "ask")
        self.assertIn("for one of the commands this segment may run", reason)

    def test_plus_ends_the_command_only_after_braces(self):
        # `echo + kubectl …` is one echo: find prints the words.
        self.assertIsNone(run_hook(r"find . -exec echo + %s \;" % self.D)[0])
        self.assertIsNone(run_hook(r"find . -name x -print")[0])


class VariableHeldCommandTests(unittest.TestCase):
    """A command held in a variable and run through `eval` or a bare `$X`
    (Q382). Each deferred before the fix; bash 5.3.15, with `/bin/echo` in
    place of kubectl, ran every one."""

    D = "kubectl --context gke_acme_prod-us delete ns x"

    def test_eval_and_bare_expansion_are_judged(self):
        for shape in ('X="%s"; eval "$X"', 'X="%s"; eval $X',
                      'export X="%s"; eval "$X"', 'X="%s"; $X',
                      'X="sudo %s"; $X', 'X="echo hi; %s"; eval "$X"',
                      'A="%s"; $A'):
            with self.subTest(shape=shape):
                self.assertEqual(run_hook(shape % self.D)[0], "deny")

    def test_unquoted_expansion_splits_in_argument_position(self):
        for cmd in ('A="--context gke_acme_prod-us delete ns x"; kubectl $A',
                    'X="kubectl --context gke_acme_prod-us"; $X delete ns x'):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd)[0], "deny")

    def test_a_split_word_can_be_the_shell_or_eval_that_runs_the_body(self):
        for shape in ("X='bash -c'; $X 'kubectl %s'",
                      "X='bash -lc'; $X 'kubectl %s'",
                      'X="sh -c"; $X "kubectl %s"',
                      "X='env bash -c'; $X 'kubectl %s'",
                      "X='nohup bash -c'; $X 'kubectl %s'",
                      'K="sudo bash -c"; $K "kubectl %s"',
                      "X='bash -c'; sudo $X 'kubectl %s'",
                      "OPTS='-l -c'; bash $OPTS 'kubectl %s'",
                      "OPTS=-c; bash $OPTS 'kubectl %s'",
                      "OPTS=-c; bash \"$OPTS\" 'kubectl %s'",
                      "C=-lc; sudo bash $C 'kubectl %s'",
                      'X="eval kubectl"; $X %s', 'X="kubectl "; $X %s',
                      'X=" "; $X kubectl %s'):
            with self.subTest(shape=shape):
                self.assertEqual(run_hook(
                    shape % "--context gke_acme_prod-us delete ns x")[0], "deny")

    def test_a_shell_body_is_also_read_unsplit(self):
        # bash runs only the first field as the body, but under `IFS=` or
        # `IFS=,` the field is the whole value, and IFS is not tracked.
        for prefix in ('', 'IFS=; ', 'IFS=,; '):
            with self.subTest(prefix=prefix):
                self.assertEqual(run_hook(
                    prefix + 'B="%s"; bash -c $B' % self.D)[0], "deny")

    def test_eval_rereads_a_name_the_value_holds(self):
        self.assertEqual(run_hook(
            "X='kubectl --context $C delete ns x'; C=gke_acme_prod-us; "
            'eval "$X"')[0], "deny")

    def test_what_bash_does_not_split_or_reparse_stays_one_word(self):
        # `"$X"` is one command name, and a bare `$X` runs no `;` it holds.
        self.assertIsNone(run_hook('X="%s"; "$X"' % self.D)[0])
        self.assertIsNone(run_hook('X="echo hi; %s"; $X' % self.D)[0])
        self.assertIsNone(run_hook(
            'X="kubectl --context gke_acme_prod-us get pods"; $X')[0])

    def test_eval_body_assignment_still_reaches_its_command(self):
        self.assertEqual(run_hook(
            "C=kind-ci; eval 'C=gke_acme_prod-us; kubectl --context $C "
            "delete ns x'")[0], "deny")


class OverrideTests(unittest.TestCase):
    def test_override_downgrades_deny_to_ask(self):
        decision, reason = run_hook(
            "PROD_GUARD_OVERRIDE=incident-42 "
            "kubectl --context gke_acme_prod-us delete ns x")
        self.assertEqual(decision, "ask")
        self.assertIn("override acknowledged", reason)

    def test_override_must_be_an_inline_prefix(self):
        """Exported into the environment it does nothing. The reason has to be
        restated per command, so a stray export cannot pre-arm every later one."""
        decision, reason = run_hook(
            "kubectl --context gke_acme_prod-us delete ns x",
            env_extra={"PROD_GUARD_OVERRIDE": "exported-not-inline"})
        self.assertEqual(decision, "deny")
        self.assertNotIn("override acknowledged", reason)

    def test_a_quoted_override_prefix_arms_nothing(self):
        # Q170: bash strips a word's quotes AFTER deciding what the word is, so
        # `'NAME=v'` is a program it looks for and fails to find. Written as
        # its own statement, so the kubectl after it keeps its command head --
        # inline, the quoted word takes that head and no covered tool is left.
        for prefix in ("'PROD_GUARD_OVERRIDE=drill'; ",
                       '"PROD_GUARD_OVERRIDE=drill"; ',
                       'PROD_GUARD_OVERRIDE"="drill; '):
            with self.subTest(prefix=prefix):
                decision, reason = run_hook(
                    prefix + "kubectl --context gke_acme_prod-us delete ns x")
                self.assertEqual(decision, "deny")
                self.assertNotIn("override acknowledged", reason)

    def test_an_unquoted_override_statement_still_arms(self):
        # The control for the rows above: same shape, written plain.
        decision, reason = run_hook(
            "PROD_GUARD_OVERRIDE=drill; "
            "kubectl --context gke_acme_prod-us delete ns x")
        self.assertEqual(decision, "ask")
        self.assertIn("override acknowledged", reason)

    def test_append_spelled_override_downgrades_deny_to_ask(self):
        # bash assigns for `NAME+=v` in command position, so the prefix arms
        # exactly as `NAME=v` does (Q174).
        decision, reason = run_hook(
            "PROD_GUARD_OVERRIDE+=incident-42 "
            "kubectl --context gke_acme_prod-us delete ns x")
        self.assertEqual(decision, "ask")
        self.assertIn("override acknowledged", reason)

    def test_env_operand_override_downgrades_deny_to_ask(self):
        # `env NAME=v cmd` hands cmd the same variable the bare prefix does,
        # so it arms the same way -- through every wrapper the walk peels
        # (Q176).
        for prefix in ("env PROD_GUARD_OVERRIDE=incident-42 ",
                       "env -i PROD_GUARD_OVERRIDE=incident-42 ",
                       "env 'PROD_GUARD_OVERRIDE=incident 42' ",
                       "env -S 'PROD_GUARD_OVERRIDE=incident-42' ",
                       "timeout 5 env PROD_GUARD_OVERRIDE=incident-42 ",
                       "sudo env PROD_GUARD_OVERRIDE=incident-42 ",
                       "env A=1 sudo env PROD_GUARD_OVERRIDE=incident-42 "):
            with self.subTest(prefix=prefix):
                decision, reason = run_hook(
                    prefix + "kubectl --context gke_acme_prod-us delete ns x")
                self.assertEqual(decision, "ask")
                self.assertIn("override acknowledged", reason)

    def test_env_operands_that_set_another_name_do_not_arm(self):
        # env(1) takes `NAME+` verbatim, and `-u` unsets rather than sets.
        for prefix in ("env PROD_GUARD_OVERRIDE+=incident-42 ",
                       "env -u PROD_GUARD_OVERRIDE "):
            with self.subTest(prefix=prefix):
                decision, reason = run_hook(
                    prefix + "kubectl --context gke_acme_prod-us delete ns x")
                self.assertEqual(decision, "deny")
                self.assertNotIn("override acknowledged", reason)

    def test_exported_override_does_not_arm_an_env_wrapped_command(self):
        # The `env` form arms from its own operand, never from what env
        # inherits, so Q176 must not let an export through behind it.
        decision, reason = run_hook(
            "env A=1 kubectl --context gke_acme_prod-us delete ns x",
            env_extra={"PROD_GUARD_OVERRIDE": "exported-not-inline"})
        self.assertEqual(decision, "deny")
        self.assertNotIn("override acknowledged", reason)

    def test_a_quoted_env_operand_still_pins_the_target(self):
        """Q170's other half, and the pair that shows why it is position-sensitive.

        `env` is a program, so its operands reach it AFTER quote removal and
        `env 'TF_WORKSPACE=dev'` really does pin the workspace. The same word
        in command position does not: bash looks for a program called
        `TF_WORKSPACE=dev` and fails, so nothing is set and the word is argv[0].

        At the reader rather than end to end, because the verdict is not the
        discriminator: converting the `env` branch leaves that word as argv[0],
        which is no covered tool, so the hook is quiet either way.
        """
        def read(raw):
            groups = guard.split_simple_commands(guard.tokenize(raw))
            env, argv = guard.extract_env_prefix(list(groups[0]))
            return env, guard.strip_wrappers(list(argv), env)

        for raw in ("env 'TF_WORKSPACE=dev' terraform apply",
                    'env "TF_WORKSPACE=dev" terraform apply'):
            with self.subTest(raw=raw):
                env, argv = read(raw)
                self.assertEqual(env.get("TF_WORKSPACE"), "dev")
                self.assertEqual(argv[0], "terraform")

        env, argv = read("'TF_WORKSPACE=dev' terraform apply")
        self.assertEqual(env, {})
        self.assertEqual(argv[0], "TF_WORKSPACE=dev")

    def test_a_quoted_reason_still_arms(self):
        # Quoting AFTER the `=` is ordinary, and it is how a reason with a
        # space in it is written -- Q170 must not cost the documented form.
        decision, reason = run_hook(
            "PROD_GUARD_OVERRIDE='incident 42' "
            "kubectl --context gke_acme_prod-us delete ns x")
        self.assertEqual(decision, "ask")
        self.assertIn("override acknowledged", reason)

    def test_extract_env_prefix_reads_an_append(self):
        # The command-prefix reader recovers the bare name: bash assigns
        # `PROD_GUARD_OVERRIDE`, not `PROD_GUARD_OVERRIDE+` (Q174).
        env, argv = guard.extract_env_prefix(
            ['PROD_GUARD_OVERRIDE+=why', 'kubectl', 'get', 'po'])
        self.assertEqual(env, {'PROD_GUARD_OVERRIDE': 'why'})
        self.assertEqual(argv, ['kubectl', 'get', 'po'])

    def test_append_keeps_the_inherited_prefix(self):
        # The direction that would otherwise loosen a verdict: an append onto a
        # set value must not narrow the target to the suffix alone (Q174).
        env, _ = guard.extract_env_prefix(
            ['AWS_PROFILE+=-readonly', 'aws', 's3', 'ls'],
            {'AWS_PROFILE': 'prod'})
        self.assertEqual(env, {'AWS_PROFILE': 'prod-readonly'})

    def test_a_subscripted_prefix_reaches_the_command(self):
        # bash peels `FOO[0]=x` and runs what follows it, array or not (Q214).
        decision, _ = run_hook(
            "FOO[0]=x kubectl --context gke_acme_prod-us delete ns x")
        self.assertEqual(decision, "deny")

    def test_a_subscripted_override_does_not_arm(self):
        # bash 5.3.15 rejects `NAME[0]` as not a valid identifier and leaves
        # NAME unset, so the hatch is not set (Q214).
        decision, _ = run_hook(
            "PROD_GUARD_OVERRIDE[0]=r "
            "kubectl --context gke_acme_prod-us delete ns x")
        self.assertEqual(decision, "deny")

    def test_an_env_operand_bash_would_not_assign_reaches_the_command(self):
        # env applies its own rule, not bash's: any operand holding `=`
        # assigns, and `env =x` runs the command on GNU env 9.11 (Q218).
        for raw in ("env FOO[0]=x", "env 'a b=c'", "env 1=x", "env =x"):
            with self.subTest(raw=raw):
                decision, _ = run_hook(
                    raw + " kubectl --context gke_acme_prod-us delete ns x")
                self.assertEqual(decision, "deny")

    def test_a_subscripted_env_override_does_not_arm(self):
        # env exports a variable literally called `PROD_GUARD_OVERRIDE[0]`.
        decision, reason = run_hook(
            "env PROD_GUARD_OVERRIDE[0]=r "
            "kubectl --context gke_acme_prod-us delete ns x")
        self.assertEqual(decision, "deny")
        self.assertNotIn("override acknowledged", reason)

    def test_a_subscripted_prefix_pins_nothing(self):
        # `AWS_PROFILE=dev AWS_PROFILE[0]=prod cmd` hands cmd `dev`.
        env, argv = guard.extract_env_prefix(
            ['AWS_PROFILE=dev', 'KUBECONFIG[0]=/x', 'AWS_PROFILE[0]=prod',
             'aws', 's3', 'ls'], {})
        self.assertEqual(env, {'AWS_PROFILE': 'dev'})
        self.assertEqual(argv, ['aws', 's3', 'ls'])

    def test_append_chains_within_one_run(self):
        env, _ = guard.extract_env_prefix(
            ['AWS_PROFILE=prod', 'AWS_PROFILE+=-ro', 'aws', 's3', 'ls'], {})
        self.assertEqual(env, {'AWS_PROFILE': 'prod-ro'})

    def test_append_expands_the_prior_before_joining(self):
        # bash expands `$P` and then appends, so a suffix that starts with a
        # name character cannot extend the name to `$Px` (Q180).
        for base in ({'P': 'prod'}, {'P': 'prod', 'Px': 'dev'}):
            env, _ = guard.extract_env_prefix(
                ['AWS_PROFILE=$P', 'AWS_PROFILE+=x', 'aws', 's3', 'ls'], base)
            self.assertEqual(env, {'AWS_PROFILE': 'prodx'}, base)

    def test_a_resolved_value_is_not_expanded_again(self):
        # A `$` already in a value is text: bash prints `$Qy` here, whatever
        # `Qy` holds (Q180).
        env, _ = guard.extract_env_prefix(
            ['A+=y', 'aws'], {'A': '$Q', 'Qy': 'dev'})
        self.assertEqual(env, {'A': '$Qy'})
        env, _ = guard.extract_env_prefix(
            ['A=$L', 'A+=y', 'aws'], {'L': '$Q', 'Ly': 'dev'})
        self.assertEqual(env, {'A': '$Qy'})

    def test_append_onto_a_variable_cannot_read_another_name(self):
        # `$P_prod_eu` is a different, set, nonprod variable; bash runs
        # `acme_prod_eu`.
        decision, reason = run_hook(
            "P=acme; P_prod_eu=dev; "
            "AWS_PROFILE=$P AWS_PROFILE+=_prod_eu aws s3 rm s3://b/k")
        self.assertEqual(decision, "deny")
        self.assertIn("acme_prod_eu", reason)

    def test_env_wrapper_keeps_the_plus_in_the_name(self):
        # env(1) is not the shell -- it splits on the first `=` and takes the
        # rest as a name verbatim, so `env KUBECONFIG+=/x` exports `KUBECONFIG+`
        # and leaves `KUBECONFIG` alone. The operand is still consumed, so the
        # kubectl underneath is what gets classified (Q174).
        env = {}
        argv = guard.strip_wrappers(
            ['env', 'KUBECONFIG+=/x', 'kubectl', 'get', 'po'], env)
        self.assertEqual(env, {'KUBECONFIG+': '/x'})
        self.assertEqual(argv, ['kubectl', 'get', 'po'])

    def test_env_wrapper_plain_assignment_sets_the_name(self):
        # The control: only the append spelling gets the `+`.
        env = {}
        argv = guard.strip_wrappers(
            ['env', 'KUBECONFIG=/x', 'kubectl', 'get', 'po'], env)
        self.assertEqual(env, {'KUBECONFIG': '/x'})
        self.assertEqual(argv, ['kubectl', 'get', 'po'])

    def test_override_does_not_touch_plain_ask(self):
        decision, reason = run_hook(
            "PROD_GUARD_OVERRIDE=x kubectl --context bluefin apply -f m.yaml")
        self.assertEqual(decision, "ask")
        self.assertNotIn("override acknowledged", reason)

    def test_disable_env_defers_everything(self):
        decision, _ = run_hook(
            "kubectl --context gke_acme_prod-us delete ns x",
            env_extra={"PROD_GUARD_DISABLE": "1"})
        self.assertIsNone(decision)


class HelmFluxArgocdTests(unittest.TestCase):
    def test_helm_prod_upgrade_denied(self):
        decision, _ = run_hook(
            "helm --kube-context acme-production upgrade api ./chart")
        self.assertEqual(decision, "deny")

    def test_helm_template_defers(self):
        decision, _ = run_hook("helm template api ./chart")
        self.assertIsNone(decision)

    def test_helm_list_defers(self):
        decision, _ = run_hook("helm list -A")
        self.assertIsNone(decision)

    def test_helm_ambient_install_denies(self):
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        decision, reason = run_hook("helm install api ./chart", home=home)
        self.assertEqual(decision, "deny")  # unpinned mutation
        self.assertIn("--kube-context", reason)

    def test_helm_dry_run_defers(self):
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        for cmd in (
                "bin/helm install kube-headroom charts/kube-headroom "
                "-n kube-headroom-system --dry-run=client "
                "--set prometheusRule.enable=true",
                "helm install api ./chart --dry-run",
                "helm install api ./chart --dry-run=server",
                "helm upgrade --install api ./chart --dry-run=client",
                "helm --kube-context acme-production upgrade api ./chart "
                "--dry-run=client",
                "helm uninstall api --dry-run",
                "helm rollback api 3 --dry-run",
                "helm install api ./chart --dry-run=none --dry-run=client",
                "helm install api ./chart --atomic --dry-run=client"):
            with self.subTest(cmd=cmd):
                decision, _ = run_hook(cmd, home=home)
                self.assertIsNone(decision)

    def test_helm_real_run_behind_a_dry_run_is_judged(self):
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        for cmd in (
                "helm install api ./chart --dry-run=none",
                "helm install api ./chart --dry-run=false",
                "helm install api ./chart --dry-run=client --dry-run=none",
                # pflag takes the next word as --set's value, so this installs.
                "helm install api ./chart --set --dry-run=client",
                "helm install api ./chart -f --dry-run",
                "helm install api ./chart -- --dry-run=client",
                "helm push chart.tgz oci://registry.prod.acme.io/c --dry-run",
                "helm myplugin api --dry-run=client"):
            with self.subTest(cmd=cmd):
                decision, _ = run_hook(cmd, home=home)
                self.assertEqual(decision, "deny")

    def test_flux_reconcile_prod_denied(self):
        decision, _ = run_hook(
            "flux reconcile kustomization app --context acme-production")
        self.assertEqual(decision, "deny")

    def test_flux_get_defers(self):
        decision, _ = run_hook("flux get kustomizations")
        self.assertIsNone(decision)

    def test_argocd_sync_prod_server_denied(self):
        decision, _ = run_hook(
            "argocd app sync api --server argocd.prod.acme.io")
        self.assertEqual(decision, "deny")

    def test_argocd_list_defers(self):
        decision, _ = run_hook("argocd app list")
        self.assertIsNone(decision)


class GcloudTests(unittest.TestCase):
    def test_delete_prod_project_denied(self):
        decision, _ = run_hook(
            "gcloud compute instances delete vm1 --project=acme-prod")
        self.assertEqual(decision, "deny")

    def test_list_prod_project_defers(self):
        decision, _ = run_hook(
            "gcloud compute instances list --project=acme-prod")
        self.assertIsNone(decision)

    def test_delete_dev_project_defers(self):
        decision, _ = run_hook(
            "gcloud compute instances delete vm1 --project=acme-dev")
        self.assertIsNone(decision)

    def test_ambient_prod_project_denied(self):
        home = make_home(gcloud_project="acme-prod")
        decision, reason = run_hook("gcloud compute instances delete vm1", home=home)
        self.assertEqual(decision, "deny")
        self.assertIn("acme-prod", reason)

    def test_ambient_dev_project_denies(self):
        # Nonprod ambient project still denies — pin --project (issue #10).
        home = make_home(gcloud_project="acme-dev")
        decision, reason = run_hook("gcloud compute instances delete vm1", home=home)
        self.assertEqual(decision, "deny")
        self.assertIn("--project", reason)

    def test_get_credentials_asks(self):
        decision, reason = run_hook(
            "gcloud container clusters get-credentials c --project acme-dev")
        self.assertEqual(decision, "ask")
        self.assertIn("kubeconfig", reason)

    def test_config_set_prod_project_denied(self):
        decision, _ = run_hook("gcloud config set project acme-prod")
        self.assertEqual(decision, "deny")

    def test_config_set_dev_project_denied(self):
        # Repointing the shared active configuration is denied even for a
        # non-prod value: the switch clobbers every parallel session.
        decision, reason = run_hook("gcloud config set project acme-dev")
        self.assertEqual(decision, "deny")
        self.assertIn("--project", reason)

    def test_auth_login_asks(self):
        # Credential writers have no per-command pin alternative: still ask.
        decision, _ = run_hook("gcloud auth login")
        self.assertEqual(decision, "ask")


class AwsDefaultProfileTests(unittest.TestCase):
    """Unit tests for the ~/.aws/config [default] profile resolver."""

    def _resolve(self, text):
        d = tempfile.mkdtemp(prefix="prod-guard-aws-")
        path = os.path.join(d, "config")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return guard.aws_default_profile({"AWS_CONFIG_FILE": path})

    def test_named_ordered_and_extra_split(self):
        named, extra = self._resolve(
            "[default]\nregion = us-east-1\n"
            "sso_start_url = https://acme-prod.awsapps.com/start\n"
            "output = json\n")
        # sso_start_url outranks region in display order despite file order.
        self.assertEqual(named[0], "https://acme-prod.awsapps.com/start")
        self.assertIn("us-east-1", named)
        self.assertEqual(extra, ["json"])  # non-echoable key -> classify-only

    def test_follows_sso_session(self):
        named, _ = self._resolve(
            "[default]\nsso_session = corp\n"
            "[sso-session corp]\nsso_start_url = https://x-prod.awsapps.com/start\n")
        self.assertIn("https://x-prod.awsapps.com/start", named)

    def test_missing_default_section(self):
        self.assertIsNone(self._resolve("[profile other]\nregion = us-east-1\n"))

    def test_missing_file(self):
        self.assertIsNone(
            guard.aws_default_profile({"AWS_CONFIG_FILE": "/no/such/aws/config"}))

    def test_named_profile_section(self):
        # A named profile lives under [profile NAME], not [NAME].
        d = tempfile.mkdtemp(prefix="prod-guard-aws-")
        path = os.path.join(d, "config")
        with open(path, "w", encoding="utf-8") as f:
            f.write("[profile admin]\n"
                    "sso_start_url = https://acme-prod.awsapps.com/start\n")
        named, _ = guard.aws_profile_fields("admin", {"AWS_CONFIG_FILE": path})
        self.assertEqual(named[0], "https://acme-prod.awsapps.com/start")
        # The bare [admin] form (credentials-file style) is not read from config.
        self.assertIsNone(
            guard.aws_profile_fields("missing", {"AWS_CONFIG_FILE": path}))

    def test_named_profile_follows_sso_session(self):
        d = tempfile.mkdtemp(prefix="prod-guard-aws-")
        path = os.path.join(d, "config")
        with open(path, "w", encoding="utf-8") as f:
            f.write("[profile ops]\nsso_session = corp\n"
                    "[sso-session corp]\n"
                    "sso_start_url = https://x-prod.awsapps.com/start\n")
        named, _ = guard.aws_profile_fields("ops", {"AWS_CONFIG_FILE": path})
        self.assertIn("https://x-prod.awsapps.com/start", named)


class AwsAzTests(unittest.TestCase):
    def test_terminate_prod_profile_denied(self):
        decision, _ = run_hook(
            "aws ec2 terminate-instances --instance-ids i-1 --profile prod")
        self.assertEqual(decision, "deny")

    def test_env_profile_dev_defers(self):
        decision, _ = run_hook(
            "AWS_PROFILE=dev aws ec2 terminate-instances --instance-ids i-1")
        self.assertIsNone(decision)

    def test_describe_defers(self):
        decision, _ = run_hook("aws ec2 describe-instances")
        self.assertIsNone(decision)

    def test_s3_rm_no_profile_denies(self):
        # No ~/.aws/config -> nothing to resolve -> unpinned mutation denies.
        decision, reason = run_hook("aws s3 rm s3://bucket/key")
        self.assertEqual(decision, "deny")
        self.assertIn("--profile", reason)

    def test_default_profile_sso_prod_denied(self):
        home = make_home(aws_config=(
            "[default]\n"
            "sso_start_url = https://acme-prod.awsapps.com/start\n"
            "sso_account_id = 111122223333\n"
            "region = us-east-1\n"))
        decision, reason = run_hook(
            "aws ec2 terminate-instances --instance-ids i-1", home=home)
        self.assertEqual(decision, "deny")
        self.assertIn("acme-prod", reason)

    def test_default_profile_role_arn_prod_denied(self):
        home = make_home(aws_config=(
            "[default]\nrole_arn = arn:aws:iam::123456789012:role/prod-admin\n"
            "source_profile = base\n"))
        decision, _ = run_hook("aws s3 rm s3://bucket/key", home=home)
        self.assertEqual(decision, "deny")

    def test_default_profile_sso_session_name_prod_denied(self):
        home = make_home(aws_config="[default]\nsso_session = acme-prod\n")
        decision, _ = run_hook("aws s3 rm s3://bucket/key", home=home)
        self.assertEqual(decision, "deny")

    def test_default_profile_follows_sso_session_ref(self):
        # The prod signal lives in the referenced [sso-session] block, not the
        # profile itself.
        home = make_home(aws_config=(
            "[default]\nsso_session = corp\nsso_account_id = 444455556666\n"
            "\n[sso-session corp]\n"
            "sso_start_url = https://acme-production.awsapps.com/start\n"
            "sso_region = us-east-1\n"))
        decision, _ = run_hook("aws s3 rm s3://bucket/key", home=home)
        self.assertEqual(decision, "deny")

    def test_default_profile_credential_process_prod_denied_no_echo(self):
        # A prod string in a non-echoable key denies but is never echoed.
        home = make_home(aws_config=(
            "[default]\ncredential_process = /opt/prod-creds/get.sh\n"))
        decision, reason = run_hook("aws s3 rm s3://bucket/key", home=home)
        self.assertEqual(decision, "deny")
        self.assertNotIn("prod-creds", reason)

    def test_default_profile_dev_still_denies_with_name(self):
        # A nonprod default profile now denies (unpinned), still naming what
        # resolved so the prompt shows where it would land.
        home = make_home(aws_config=(
            "[default]\nsso_start_url = https://acme-dev.awsapps.com/start\n"))
        decision, reason = run_hook("aws s3 rm s3://bucket/key", home=home)
        self.assertEqual(decision, "deny")
        self.assertIn("acme-dev", reason)

    def test_default_profile_unknown_still_denies_with_name(self):
        home = make_home(aws_config=(
            "[default]\nsso_start_url = https://bluefin.awsapps.com/start\n"))
        decision, reason = run_hook("aws s3 rm s3://bucket/key", home=home)
        self.assertEqual(decision, "deny")
        self.assertIn("bluefin", reason)

    def test_aws_config_file_env_override(self):
        home = make_home()
        cfg = os.path.join(home, "custom-aws-config")
        with open(cfg, "w", encoding="utf-8") as f:
            f.write("[default]\nsso_start_url = https://acme-prod.awsapps.com/start\n")
        decision, _ = run_hook("aws s3 rm s3://bucket/key", home=home,
                               env_extra={"AWS_CONFIG_FILE": cfg})
        self.assertEqual(decision, "deny")

    def test_explicit_profile_wins_over_default_config(self):
        # An explicit nonprod --profile defers even when the [default] is prod.
        home = make_home(aws_config=(
            "[default]\nsso_start_url = https://acme-prod.awsapps.com/start\n"))
        decision, _ = run_hook(
            "aws s3 rm s3://bucket/key --profile dev", home=home)
        self.assertIsNone(decision)

    def test_named_profile_sso_prod_denied(self):
        # Q9: an unknown-named --profile whose [profile NAME] account is prod
        # escalates from ask to deny, echoing the resolved identifier.
        home = make_home(aws_config=(
            "[profile admin]\n"
            "sso_start_url = https://acme-prod.awsapps.com/start\n"))
        decision, reason = run_hook(
            "aws ec2 terminate-instances --instance-ids i-1 --profile admin",
            home=home)
        self.assertEqual(decision, "deny")
        self.assertIn("acme-prod", reason)
        self.assertIn("admin", reason)

    def test_named_profile_role_arn_prod_denied(self):
        home = make_home(aws_config=(
            "[profile ops]\nrole_arn = arn:aws:iam::123456789012:role/prod-admin\n"))
        decision, _ = run_hook("aws s3 rm s3://bucket/key --profile ops", home=home)
        self.assertEqual(decision, "deny")

    def test_named_profile_via_env_prod_denied(self):
        # AWS_PROFILE names the profile just like --profile does.
        home = make_home(aws_config=(
            "[profile admin]\n"
            "sso_start_url = https://acme-prod.awsapps.com/start\n"))
        decision, _ = run_hook(
            "AWS_PROFILE=admin aws s3 rm s3://bucket/key", home=home)
        self.assertEqual(decision, "deny")

    def test_named_profile_credential_process_prod_denied_no_echo(self):
        home = make_home(aws_config=(
            "[profile admin]\ncredential_process = /opt/prod-creds/get.sh\n"))
        decision, reason = run_hook(
            "aws s3 rm s3://bucket/key --profile admin", home=home)
        self.assertEqual(decision, "deny")
        self.assertNotIn("prod-creds", reason)

    def test_named_profile_follows_sso_session_ref(self):
        home = make_home(aws_config=(
            "[profile admin]\nsso_session = corp\n"
            "\n[sso-session corp]\n"
            "sso_start_url = https://acme-production.awsapps.com/start\n"))
        decision, _ = run_hook(
            "aws s3 rm s3://bucket/key --profile admin", home=home)
        self.assertEqual(decision, "deny")

    def test_nonprod_named_profile_defers_despite_prod_field(self):
        # The explicit nonprod NAME wins: content resolution is scoped to the
        # unknown-name case, so a shared prod sso_start_url can't flip a
        # user-named dev profile to deny.
        home = make_home(aws_config=(
            "[profile dev]\n"
            "sso_start_url = https://acme-prod.awsapps.com/start\n"))
        decision, _ = run_hook(
            "aws s3 rm s3://bucket/key --profile dev", home=home)
        self.assertIsNone(decision)

    def test_unknown_named_profile_no_section_asks(self):
        # No [profile admin] section -> resolves nothing -> unchanged by-name ask.
        home = make_home(aws_config=(
            "[default]\nsso_start_url = https://acme-dev.awsapps.com/start\n"))
        decision, reason = run_hook(
            "aws s3 rm s3://bucket/key --profile admin", home=home)
        self.assertEqual(decision, "ask")
        self.assertIn("admin", reason)

    def test_default_profile_malformed_config_denies(self):
        # Garbage config resolves nothing -> generic unpinned ambient deny
        # (fail-open on parsing still yields the pin-required deny).
        home = make_home(aws_config="}}}not ini at all{{{\n")
        decision, reason = run_hook("aws s3 rm s3://bucket/key", home=home)
        self.assertEqual(decision, "deny")
        self.assertIn("--profile", reason)

    def test_aws_configure_asks(self):
        decision, _ = run_hook("aws configure")
        self.assertEqual(decision, "ask")

    def test_update_kubeconfig_asks(self):
        decision, _ = run_hook(
            "aws eks update-kubeconfig --name c --profile dev")
        self.assertEqual(decision, "ask")

    def test_az_delete_prod_subscription_denied(self):
        decision, _ = run_hook(
            "az group delete -n rg --subscription acme-prod-sub")
        self.assertEqual(decision, "deny")

    def test_az_list_defers(self):
        decision, _ = run_hook("az vm list")
        self.assertIsNone(decision)

    def test_az_ambient_prod_denied(self):
        home = make_home(az_subscription="Acme Production")
        decision, _ = run_hook("az vm delete -n vm1 -g rg --yes", home=home)
        self.assertEqual(decision, "deny")

    def test_az_account_set_denied(self):
        decision, reason = run_hook("az account set --subscription acme-dev-sub")
        self.assertEqual(decision, "deny")
        self.assertIn("az --subscription <id>", reason)


class TerraformTests(unittest.TestCase):
    def test_plan_defers(self):
        decision, _ = run_hook("terraform plan")
        self.assertIsNone(decision)

    def test_apply_no_workspace_denies(self):
        decision, reason = run_hook("terraform apply")
        self.assertEqual(decision, "deny")  # unpinned mutation
        self.assertIn("TF_WORKSPACE", reason)

    def test_apply_prod_workspace_denied(self):
        decision, _ = run_hook("TF_WORKSPACE=prod terraform apply")
        self.assertEqual(decision, "deny")

    def test_apply_dev_workspace_defers(self):
        decision, _ = run_hook("TF_WORKSPACE=dev terraform apply")
        self.assertIsNone(decision)

    def test_selected_prod_workspace_denied(self):
        home = make_home()
        tfdir = os.path.join(home, ".terraform")
        os.makedirs(tfdir)
        with open(os.path.join(tfdir, "environment"), "w", encoding="utf-8") as f:
            f.write("prod")
        decision, _ = run_hook("terraform destroy", home=home, cwd=home)
        self.assertEqual(decision, "deny")

    def test_workspace_select_prod_denied(self):
        decision, _ = run_hook("terraform workspace select prod")
        self.assertEqual(decision, "deny")

    def test_workspace_list_defers(self):
        decision, _ = run_hook("terraform workspace list")
        self.assertIsNone(decision)

    def test_state_rm_denies(self):
        # state rm rewrites backend state; unpinned -> deny.
        decision, _ = run_hook("terraform state rm aws_instance.x")
        self.assertEqual(decision, "deny")

    def test_state_list_defers(self):
        decision, _ = run_hook("terraform state list")
        self.assertIsNone(decision)

    @staticmethod
    def _backend_home(config, btype="s3"):
        """A fixture $HOME whose cwd holds a .terraform/terraform.tfstate
        naming the given backend type and config."""
        home = make_home()
        tfdir = os.path.join(home, ".terraform")
        os.makedirs(tfdir)
        with open(os.path.join(tfdir, "terraform.tfstate"),
                  "w", encoding="utf-8") as f:
            json.dump({"version": 3,
                       "backend": {"type": btype, "config": config}}, f)
        return home

    def test_prod_backend_denies_despite_dev_workspace(self):
        # The weak-proxy catch: workspace says dev, the S3 bucket says prod.
        home = self._backend_home({"bucket": "acme-prod-tfstate",
                                    "key": "svc/terraform.tfstate"})
        decision, reason = run_hook("TF_WORKSPACE=dev terraform apply",
                                    home=home, cwd=home)
        self.assertEqual(decision, "deny")
        self.assertIn("acme-prod-tfstate", reason)

    def test_prod_backend_denies_ambient(self):
        home = self._backend_home({"bucket": "acme-prod-tfstate"})
        decision, _ = run_hook("terraform apply", home=home, cwd=home)
        self.assertEqual(decision, "deny")

    def test_prod_backend_key_path_denies(self):
        # Nonprod bucket, but the state key path is clearly prod.
        home = self._backend_home({"bucket": "shared-tfstate",
                                   "key": "env/prod/main.tfstate"})
        decision, _ = run_hook("terraform destroy", home=home, cwd=home)
        self.assertEqual(decision, "deny")

    def test_prod_gcs_backend_denies(self):
        home = self._backend_home({"bucket": "acme-prod-tfstate",
                                   "prefix": "svc"}, btype="gcs")
        decision, _ = run_hook("terraform apply", home=home, cwd=home)
        self.assertEqual(decision, "deny")

    def test_prod_tfc_workspace_denies(self):
        home = self._backend_home(
            {"organization": "acme",
             "workspaces": {"name": "networking-prod"}}, btype="remote")
        decision, _ = run_hook("terraform apply", home=home, cwd=home)
        self.assertEqual(decision, "deny")

    def test_unknown_backend_type_denies_without_echoing_value(self):
        home = self._backend_home({"conn_str": "host=prod-db.acme"},
                                  btype="pg")
        decision, reason = run_hook("terraform apply", home=home, cwd=home)
        self.assertEqual(decision, "deny")
        # Unknown types report the type only — never the raw (possibly
        # credential-bearing) value.
        self.assertNotIn("prod-db.acme", reason)
        self.assertIn("pg", reason)

    def test_nonprod_backend_still_defers_with_dev_workspace(self):
        home = self._backend_home({"bucket": "acme-dev-tfstate"})
        decision, _ = run_hook("TF_WORKSPACE=dev terraform apply",
                               home=home, cwd=home)
        self.assertIsNone(decision)

    def test_local_backend_unchanged(self):
        # A local backend has no remote target; behavior falls back to the
        # workspace-only path (no workspace pinned -> unpinned deny).
        home = self._backend_home({"path": "prod.tfstate"}, btype="local")
        decision, _ = run_hook("terraform apply", home=home, cwd=home)
        self.assertEqual(decision, "deny")

    def test_prod_workspace_wins_over_nonprod_backend(self):
        home = self._backend_home({"bucket": "acme-dev-tfstate"})
        decision, _ = run_hook("TF_WORKSPACE=prod terraform apply",
                               home=home, cwd=home)
        self.assertEqual(decision, "deny")

    def test_malformed_backend_state_fails_open(self):
        # Unparseable .terraform/terraform.tfstate -> resolve nothing ->
        # unchanged workspace-only behavior: no workspace pinned -> unpinned
        # deny (fail OPEN on the infra read still lands on the pin-required deny).
        home = make_home()
        tfdir = os.path.join(home, ".terraform")
        os.makedirs(tfdir)
        with open(os.path.join(tfdir, "terraform.tfstate"),
                  "w", encoding="utf-8") as f:
            f.write("{ not json")
        decision, _ = run_hook("terraform apply", home=home, cwd=home)
        self.assertEqual(decision, "deny")


class DockerTests(unittest.TestCase):
    def test_local_daemon_mutation_defers(self):
        decision, _ = run_hook("docker rm -f app")
        self.assertIsNone(decision)

    def test_explicit_prod_context_denied(self):
        decision, _ = run_hook("docker --context prod-swarm rm -f app")
        self.assertEqual(decision, "deny")

    def test_ambient_prod_context_denied(self):
        home = make_home(docker_context="prod-swarm")
        decision, _ = run_hook("docker rm -f app", home=home)
        self.assertEqual(decision, "deny")

    def test_ambient_desktop_context_defers(self):
        home = make_home(docker_context="desktop-linux")
        decision, _ = run_hook("docker system prune -f", home=home)
        self.assertIsNone(decision)

    def test_push_prod_registry_denied(self):
        decision, _ = run_hook("docker push registry.prod.acme.io/app:1")
        self.assertEqual(decision, "deny")

    def test_push_local_registry_defers(self):
        decision, _ = run_hook("docker push 127.0.0.1:5000/app:e2e-1")
        self.assertIsNone(decision)

    def test_push_unknown_registry_asks(self):
        decision, _ = run_hook("docker push ghcr.io/acme/app:1")
        self.assertEqual(decision, "ask")

    def test_ps_defers(self):
        decision, _ = run_hook("docker ps -a")
        self.assertIsNone(decision)

    def test_context_use_prod_denied(self):
        decision, _ = run_hook("docker context use prod-swarm")
        self.assertEqual(decision, "deny")

    def test_context_use_nonprod_denied(self):
        # Even a switch to a local-daemon context repoints shared state.
        decision, reason = run_hook("docker context use colima")
        self.assertEqual(decision, "deny")
        self.assertIn("docker --context <ctx>", reason)

    def test_local_build_defers(self):
        decision, _ = run_hook("docker build -t app:dev .")
        self.assertIsNone(decision)


def _prod_repo(home=None):
    """A git repo whose origin remote resolves to a prod-matching slug — gh's
    implied target when no `-R` is passed. Returns (home, repo_path)."""
    if home is None:
        home = make_home()
    repo = os.path.join(home, "repo")
    os.makedirs(repo)
    subprocess.run(["git", "init", "-q", repo], check=True)
    subprocess.run(["git", "-C", repo, "remote", "add", "origin",
                    "git@github.com:acme/prod-infra.git"], check=True)
    return home, repo


class GhTests(unittest.TestCase):
    def test_pr_create_defers_without_prod_remote(self):
        decision, _ = run_hook("gh pr create -t x -b y")
        self.assertIsNone(decision)

    def test_repo_delete_prod_name_denied(self):
        decision, _ = run_hook("gh repo delete acme/prod-infra --yes")
        self.assertEqual(decision, "deny")

    def test_pr_list_defers(self):
        decision, _ = run_hook("gh pr list")
        self.assertIsNone(decision)

    def test_prod_remote_merge_denied(self):
        home, repo = _prod_repo()
        decision, _ = run_hook("gh pr merge 1 --squash", home=home, cwd=repo)
        self.assertEqual(decision, "deny")

    def test_gh_api_get_defers(self):
        decision, _ = run_hook("gh api repos/acme/prod-infra")
        self.assertIsNone(decision)

    def test_gh_api_delete_prod_repo_flag_denied(self):
        decision, _ = run_hook(
            "gh api -X DELETE repos/x/y -R acme/prod-infra")
        self.assertEqual(decision, "deny")

    # --- Collaboration tier (issue #18): defers even against a prod repo. ---

    def test_issue_create_prod_repo_defers(self):
        decision, _ = run_hook(
            "gh issue create -t bug -b oops -R acme/prod-infra")
        self.assertIsNone(decision)

    def test_issue_create_prod_remote_defers(self):
        home, repo = _prod_repo()
        decision, _ = run_hook("gh issue create -t bug -b oops",
                               home=home, cwd=repo)
        self.assertIsNone(decision)

    def test_pr_create_prod_repo_defers(self):
        decision, _ = run_hook("gh pr create -t x -b y -R acme/prod-infra")
        self.assertIsNone(decision)

    def test_pr_comment_prod_repo_defers(self):
        decision, _ = run_hook("gh pr comment 5 -b lgtm -R acme/prod-infra")
        self.assertIsNone(decision)

    def test_pr_review_prod_repo_defers(self):
        decision, _ = run_hook(
            "gh pr review 5 --approve -R acme/prod-infra")
        self.assertIsNone(decision)

    def test_issue_edit_prod_repo_defers(self):
        decision, _ = run_hook(
            "gh issue edit 5 --add-label bug -R acme/prod-infra")
        self.assertIsNone(decision)

    def test_issue_close_prod_repo_defers(self):
        decision, _ = run_hook("gh issue close 5 -R acme/prod-infra")
        self.assertIsNone(decision)

    def test_label_create_prod_repo_defers(self):
        decision, _ = run_hook(
            "gh label create bug -c FF0000 -R acme/prod-infra")
        self.assertIsNone(decision)

    def test_gist_create_defers(self):
        home, repo = _prod_repo()
        decision, _ = run_hook("gh gist create notes.txt",
                               home=home, cwd=repo)
        self.assertIsNone(decision)

    # --- Strict tier: still denies on a prod repo. ---

    def test_issue_delete_prod_repo_denied(self):
        decision, _ = run_hook("gh issue delete 5 -R acme/prod-infra --yes")
        self.assertEqual(decision, "deny")

    def test_issue_transfer_prod_repo_denied(self):
        decision, _ = run_hook(
            "gh issue transfer 5 acme/other -R acme/prod-infra")
        self.assertEqual(decision, "deny")

    def test_pr_merge_prod_repo_denied(self):
        decision, _ = run_hook("gh pr merge 5 --squash -R acme/prod-infra")
        self.assertEqual(decision, "deny")

    def test_release_create_prod_repo_denied(self):
        decision, _ = run_hook("gh release create v1 -R acme/prod-infra")
        self.assertEqual(decision, "deny")

    def test_secret_set_prod_repo_denied(self):
        decision, _ = run_hook("gh secret set TOKEN -R acme/prod-infra")
        self.assertEqual(decision, "deny")

    def test_workflow_run_prod_repo_denied(self):
        decision, _ = run_hook("gh workflow run deploy -R acme/prod-infra")
        self.assertEqual(decision, "deny")

    def test_repo_edit_prod_repo_denied(self):
        decision, _ = run_hook(
            "gh repo edit --visibility public -R acme/prod-infra")
        self.assertEqual(decision, "deny")

    # --- gh_strict opt-in re-denies the collaboration tier. ---

    def test_gh_strict_config_denies_issue_create(self):
        home = make_home()
        cdir = os.path.join(home, ".claude")
        os.makedirs(cdir)
        with open(os.path.join(cdir, "prod-guard.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"gh_strict": True}, f)
        decision, _ = run_hook(
            "gh issue create -t bug -b oops -R acme/prod-infra", home=home)
        self.assertEqual(decision, "deny")

    def test_gh_strict_env_denies_pr_comment(self):
        decision, _ = run_hook(
            "gh pr comment 5 -b hi -R acme/prod-infra",
            env_extra={"PROD_GUARD_GH_STRICT": "1"})
        self.assertEqual(decision, "deny")

    def test_gh_strict_off_by_default_defers_collab(self):
        decision, _ = run_hook(
            "gh issue create -t bug -b oops -R acme/prod-infra",
            env_extra={"PROD_GUARD_GH_STRICT": "0"})
        self.assertIsNone(decision)


class SshTests(unittest.TestCase):
    def test_prod_host_denied(self):
        decision, reason = run_hook("ssh prod-web-1")
        self.assertEqual(decision, "deny")
        self.assertIn("prod-web-1", reason)

    def test_prod_host_with_user_denied(self):
        decision, _ = run_hook("ssh deploy@prod-web-1 uptime")
        self.assertEqual(decision, "deny")

    def test_prod_host_with_flags_denied(self):
        decision, _ = run_hook("ssh -p 2222 -i ~/.ssh/id deploy@prd-db")
        self.assertEqual(decision, "deny")

    def test_prod_jump_host_denied(self):
        # The destination is innocuous but the -J bastion classifies prod.
        decision, _ = run_hook("ssh -J jump@prod-bastion app-1")
        self.assertEqual(decision, "deny")

    def test_ssh_url_scheme_prod_denied(self):
        decision, _ = run_hook("ssh ssh://root@prod-host:22/")
        self.assertEqual(decision, "deny")

    def test_nonprod_host_defers(self):
        decision, _ = run_hook("ssh dev-box uptime")
        self.assertIsNone(decision)

    def test_unknown_host_defers(self):
        # Denylist-only: an unrecognized host is not prompted (would be noise).
        decision, _ = run_hook("ssh bastion.example.com")
        self.assertIsNone(decision)

    def test_git_over_ssh_defers(self):
        decision, _ = run_hook("ssh -T git@github.com")
        self.assertIsNone(decision)

    def test_flag_value_not_mistaken_for_host(self):
        # -o's value must not be read as the destination.
        decision, _ = run_hook("ssh -o StrictHostKeyChecking=no dev-box")
        self.assertIsNone(decision)

    def test_version_flag_defers(self):
        decision, _ = run_hook("ssh -V")
        self.assertIsNone(decision)

    def test_prod_host_in_pipe_denied(self):
        decision, _ = run_hook("tar cf - . | ssh prod-web-1 'tar xf -'")
        self.assertEqual(decision, "deny")

    def test_override_downgrades_ssh_deny(self):
        decision, _ = run_hook("PROD_GUARD_OVERRIDE=incident-9 ssh prod-web-1")
        self.assertEqual(decision, "ask")


class ContextSwitcherTests(unittest.TestCase):
    def test_kubectx_prod_denied(self):
        decision, _ = run_hook("kubectx gke_acme_prod-us")
        self.assertEqual(decision, "deny")

    def test_kubectx_nonprod_denied(self):
        decision, reason = run_hook("kubectx kind-ci")
        self.assertEqual(decision, "deny")
        self.assertIn("kubectl --context <ctx>", reason)

    def test_kubectx_bare_defers(self):
        decision, _ = run_hook("kubectx")
        self.assertIsNone(decision)

    def test_kubens_with_arg_asks(self):
        decision, _ = run_hook("kubens kube-system")
        self.assertEqual(decision, "ask")

    def test_kubens_bare_defers(self):
        decision, _ = run_hook("kubens")
        self.assertIsNone(decision)


class EksctlDoctlTests(unittest.TestCase):
    def test_eksctl_delete_prod_cluster_denied(self):
        decision, _ = run_hook("eksctl delete cluster --cluster prod-main")
        self.assertEqual(decision, "deny")

    def test_eksctl_get_defers(self):
        decision, _ = run_hook("eksctl get cluster")
        self.assertIsNone(decision)

    def test_eksctl_ambient_default_profile_prod_denied(self):
        # Q10: unpinned mutating eksctl resolves the ~/.aws/config [default]
        # profile like eval_aws -> a prod default profile denies.
        home = make_home(aws_config=(
            "[default]\n"
            "sso_start_url = https://acme-prod.awsapps.com/start\n"))
        decision, reason = run_hook("eksctl delete cluster", home=home)
        self.assertEqual(decision, "deny")
        self.assertIn("acme-prod", reason)

    def test_eksctl_ambient_default_profile_dev_still_denies(self):
        home = make_home(aws_config=(
            "[default]\nsso_start_url = https://acme-dev.awsapps.com/start\n"))
        decision, reason = run_hook("eksctl delete cluster", home=home)
        self.assertEqual(decision, "deny")  # unpinned -> pin --profile
        self.assertIn("acme-dev", reason)

    def test_eksctl_ambient_no_config_denies(self):
        # No ~/.aws/config -> nothing to resolve -> generic unpinned deny.
        decision, reason = run_hook("eksctl delete cluster")
        self.assertEqual(decision, "deny")
        self.assertIn("--profile", reason)

    def test_eksctl_default_profile_env_prod_denied(self):
        # AWS_DEFAULT_PROFILE is treated as an explicit pin (parity with aws).
        decision, _ = run_hook(
            "AWS_DEFAULT_PROFILE=prod-admin eksctl delete cluster")
        self.assertEqual(decision, "deny")

    def test_doctl_delete_no_context_denies(self):
        # doctl's auth context isn't read from disk; unpinned -> deny (pin
        # --context) rather than prompt.
        decision, reason = run_hook("doctl kubernetes cluster delete c1")
        self.assertEqual(decision, "deny")
        self.assertIn("--context", reason)

    def test_doctl_list_defers(self):
        decision, _ = run_hook("doctl kubernetes cluster list")
        self.assertIsNone(decision)


class PulumiTests(unittest.TestCase):
    """Q4: pulumi targets the stack. Explicit --stack/-s is classified; no
    stack pinned resolves the per-project selected stack from disk (Q8) — a
    prod selection denies, anything else denies as an unpinned mutation (#10)."""

    def test_up_prod_stack_denied(self):
        decision, reason = run_hook("pulumi up --stack acme/prod --yes")
        self.assertEqual(decision, "deny")
        self.assertIn("prod", reason)

    def test_up_dev_stack_defers(self):
        decision, _ = run_hook("pulumi up -s dev --yes")
        self.assertIsNone(decision)

    def test_up_no_stack_denies(self):
        # No --stack and no resolvable selection -> unpinned deny (pin --stack).
        decision, reason = run_hook("pulumi up --yes")
        self.assertEqual(decision, "deny")
        self.assertIn("--stack", reason)

    def test_preview_prod_defers(self):
        decision, _ = run_hook("pulumi preview --stack acme/prod")
        self.assertIsNone(decision)

    def test_destroy_prod_denied(self):
        decision, _ = run_hook("pulumi destroy -s prod --yes")
        self.assertEqual(decision, "deny")

    def test_unknown_stack_asks(self):
        decision, reason = run_hook("pulumi up --stack bluefin --yes")
        self.assertEqual(decision, "ask")
        self.assertIn("bluefin", reason)

    def test_stack_select_prod_denied(self):
        decision, _ = run_hook("pulumi stack select acme/prod")
        self.assertEqual(decision, "deny")

    def test_stack_select_nonprod_asks(self):
        decision, reason = run_hook("pulumi stack select dev")
        self.assertEqual(decision, "ask")
        self.assertIn("selected pulumi stack", reason)

    def test_stack_rm_prod_denied(self):
        decision, _ = run_hook("pulumi stack rm prod --yes")
        self.assertEqual(decision, "deny")

    def test_stack_ls_defers(self):
        decision, _ = run_hook("pulumi stack ls")
        self.assertIsNone(decision)

    def test_config_set_prod_stack_denied(self):
        decision, _ = run_hook("pulumi config set foo bar --stack acme/prod")
        self.assertEqual(decision, "deny")

    def test_config_get_prod_stack_defers(self):
        decision, _ = run_hook("pulumi config get foo --stack acme/prod")
        self.assertIsNone(decision)

    def test_whoami_and_version_defer(self):
        for cmd in ("pulumi whoami", "pulumi version", "pulumi about"):
            with self.subTest(cmd=cmd):
                decision, _ = run_hook(cmd)
                self.assertIsNone(decision)

    def test_login_asks(self):
        decision, _ = run_hook("pulumi login")
        self.assertEqual(decision, "ask")

    def test_refresh_prod_denied(self):
        decision, _ = run_hook("pulumi refresh -s prod --yes")
        self.assertEqual(decision, "deny")

    # --- Q8: ambient selected-stack resolution from ~/.pulumi/workspaces ---

    def test_ambient_prod_selection_denied(self):
        home = make_home()
        cwd = tempfile.mkdtemp(prefix="prod-guard-pulumi-")
        wfile = pulumi_workspace_path(home, cwd, "myproj")
        with open(wfile, "w", encoding="utf-8") as f:
            json.dump({"stack": "acme/prod"}, f)
        decision, reason = run_hook("pulumi up --yes", home=home, cwd=cwd)
        self.assertEqual(decision, "deny")
        self.assertIn("selected pulumi stack", reason)
        self.assertIn("acme/prod", reason)

    def test_ambient_nonprod_selection_still_denies(self):
        # A nonprod selection does NOT defer — the per-project selection is
        # clobber-prone shared state, so the unpinned mutation denies (pin
        # --stack). The reason still names the resolved selection.
        home = make_home()
        cwd = tempfile.mkdtemp(prefix="prod-guard-pulumi-")
        wfile = pulumi_workspace_path(home, cwd, "myproj")
        with open(wfile, "w", encoding="utf-8") as f:
            json.dump({"stack": "dev"}, f)
        decision, reason = run_hook("pulumi up --yes", home=home, cwd=cwd)
        self.assertEqual(decision, "deny")
        self.assertIn("dev", reason)

    def test_ambient_pulumi_home_override_honored(self):
        home = make_home()
        cwd = tempfile.mkdtemp(prefix="prod-guard-pulumi-")
        phome = tempfile.mkdtemp(prefix="prod-guard-pulumi-home-")
        wfile = pulumi_workspace_path(home, cwd, "myproj", pulumi_home=phome)
        with open(wfile, "w", encoding="utf-8") as f:
            json.dump({"stack": "acme/prod"}, f)
        decision, _ = run_hook("pulumi destroy --yes", home=home, cwd=cwd,
                               env_extra={"PULUMI_HOME": phome})
        self.assertEqual(decision, "deny")

    def test_ambient_json_project_prod_selection_denied(self):
        # The project name is read from a Pulumi.json project file too.
        home = make_home()
        cwd = tempfile.mkdtemp(prefix="prod-guard-pulumi-")
        wfile = pulumi_workspace_path(home, cwd, "jsproj", ext=".json")
        with open(wfile, "w", encoding="utf-8") as f:
            json.dump({"stack": "prod-eu"}, f)
        decision, _ = run_hook("pulumi up --yes", home=home, cwd=cwd)
        self.assertEqual(decision, "deny")

    def test_explicit_stack_beats_prod_selection(self):
        # An explicit --stack wins; the on-disk prod selection is never read.
        home = make_home()
        cwd = tempfile.mkdtemp(prefix="prod-guard-pulumi-")
        wfile = pulumi_workspace_path(home, cwd, "myproj")
        with open(wfile, "w", encoding="utf-8") as f:
            json.dump({"stack": "acme/prod"}, f)
        decision, _ = run_hook("pulumi up --stack dev --yes", home=home, cwd=cwd)
        self.assertIsNone(decision)

    def test_no_stack_key_denies(self):
        # A workspace file with no selection recorded -> unresolved -> unpinned
        # deny (pin --stack).
        home = make_home()
        cwd = tempfile.mkdtemp(prefix="prod-guard-pulumi-")
        wfile = pulumi_workspace_path(home, cwd, "myproj")
        with open(wfile, "w", encoding="utf-8") as f:
            json.dump({}, f)
        decision, reason = run_hook("pulumi up --yes", home=home, cwd=cwd)
        self.assertEqual(decision, "deny")
        self.assertIn("--stack", reason)

    def test_malformed_workspace_json_fails_open_to_deny(self):
        # Fail OPEN on the read (resolve nothing) still lands on the unpinned
        # deny, since no stack is pinned.
        home = make_home()
        cwd = tempfile.mkdtemp(prefix="prod-guard-pulumi-")
        wfile = pulumi_workspace_path(home, cwd, "myproj")
        with open(wfile, "w", encoding="utf-8") as f:
            f.write("{not json")
        decision, _ = run_hook("pulumi up --yes", home=home, cwd=cwd)
        self.assertEqual(decision, "deny")

    def test_ambient_walk_up_to_parent_project(self):
        # pulumi finds the nearest Pulumi.yaml walking UP from cwd; the
        # workspace key hashes that parent project path.
        home = make_home()
        parent = tempfile.mkdtemp(prefix="prod-guard-pulumi-")
        sub = os.path.join(parent, "infra", "sub")
        os.makedirs(sub)
        wfile = pulumi_workspace_path(home, parent, "myproj")
        with open(wfile, "w", encoding="utf-8") as f:
            json.dump({"stack": "acme/prod"}, f)
        decision, _ = run_hook("pulumi up --yes", home=home, cwd=sub)
        self.assertEqual(decision, "deny")

    def test_ambient_prod_selection_readonly_verb_defers(self):
        # A prod selection is irrelevant to a read-only verb.
        home = make_home()
        cwd = tempfile.mkdtemp(prefix="prod-guard-pulumi-")
        wfile = pulumi_workspace_path(home, cwd, "myproj")
        with open(wfile, "w", encoding="utf-8") as f:
            json.dump({"stack": "acme/prod"}, f)
        decision, _ = run_hook("pulumi preview", home=home, cwd=cwd)
        self.assertIsNone(decision)


class AnsibleTests(unittest.TestCase):
    """Q4: ansible / ansible-playbook target the inventory. The inventory is
    authoritative; the host pattern and --limit can only escalate to deny."""

    def test_playbook_prod_inventory_denied(self):
        decision, reason = run_hook(
            "ansible-playbook -i inventories/prod/hosts site.yml")
        self.assertEqual(decision, "deny")
        self.assertIn("inventories/prod/hosts", reason)

    def test_playbook_dev_inventory_defers(self):
        decision, _ = run_hook(
            "ansible-playbook -i inventories/dev/hosts site.yml")
        self.assertIsNone(decision)

    def test_playbook_unknown_inventory_asks(self):
        decision, reason = run_hook("ansible-playbook -i hosts.ini site.yml")
        self.assertEqual(decision, "ask")
        self.assertIn("hosts.ini", reason)

    def test_limit_prod_escalates_to_deny(self):
        decision, _ = run_hook(
            "ansible-playbook -i hosts.ini --limit prod-web site.yml")
        self.assertEqual(decision, "deny")

    def test_unknown_pattern_with_nonprod_inventory_defers(self):
        # `webservers` is unknown, but the -i inventory resolves nonprod, so
        # the pattern must not force a prompt.
        decision, _ = run_hook(
            "ansible webservers -i inventories/dev/hosts -m service "
            "-a 'name=x state=restarted'")
        self.assertIsNone(decision)

    def test_adhoc_prod_pattern_shell_denied(self):
        decision, _ = run_hook("ansible prod-db -m shell -a reboot")
        self.assertEqual(decision, "deny")

    def test_adhoc_ping_prod_defers(self):
        # ping is read-only even against a prod-named pattern.
        decision, _ = run_hook("ansible prod-db -m ping")
        self.assertIsNone(decision)

    def test_no_inventory_no_config_denies(self):
        # No -i and no resolvable ambient inventory -> unpinned deny (add -i).
        decision, reason = run_hook("ansible-playbook site.yml")
        self.assertEqual(decision, "deny")
        self.assertIn("-i", reason)

    def test_env_inventory_prod_denied(self):
        decision, _ = run_hook(
            "ANSIBLE_INVENTORY=inventories/prod ansible-playbook site.yml")
        self.assertEqual(decision, "deny")

    def test_ambient_cfg_prod_denied(self):
        home = make_home()
        with open(os.path.join(home, "ansible.cfg"), "w", encoding="utf-8") as f:
            f.write("[defaults]\ninventory = ./inventories/prod\n")
        decision, _ = run_hook("ansible-playbook site.yml", home=home, cwd=home)
        self.assertEqual(decision, "deny")

    def test_ambient_cfg_dev_defers(self):
        home = make_home()
        with open(os.path.join(home, "ansible.cfg"), "w", encoding="utf-8") as f:
            f.write("[defaults]\ninventory = ./inventories/dev\n")
        decision, _ = run_hook("ansible-playbook site.yml", home=home, cwd=home)
        self.assertIsNone(decision)

    def test_syntax_check_defers(self):
        decision, _ = run_hook(
            "ansible-playbook -i inventories/prod/hosts --syntax-check site.yml")
        self.assertIsNone(decision)

    def test_list_hosts_defers(self):
        decision, _ = run_hook(
            "ansible-playbook -i inventories/prod/hosts --list-hosts site.yml")
        self.assertIsNone(decision)


class InfrastructureTests(unittest.TestCase):
    def test_uncovered_tool_defers(self):
        decision, _ = run_hook("ls -la")
        self.assertIsNone(decision)

    def test_non_bash_tool_defers(self):
        decision, _ = run_hook(None, payload={
            "tool_name": "Write",
            "tool_input": {"file_path": "/x", "content": "y"}})
        self.assertIsNone(decision)

    def test_empty_command_defers(self):
        decision, _ = run_hook("")
        self.assertIsNone(decision)

    def test_garbage_stdin_defers(self):
        decision, _ = run_hook(None, payload="this is not json")
        self.assertIsNone(decision)

    def test_unbalanced_quotes_defer(self):
        decision, _ = run_hook("kubectl delete 'oops")
        self.assertIsNone(decision)

    def test_bare_tool_name_defers(self):
        decision, _ = run_hook("kubectl")
        self.assertIsNone(decision)

    def test_bypass_permissions_upgrades_ask_to_deny(self):
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        decision, _ = run_hook("kubectl delete pod x", home=home,
                               permission_mode="bypassPermissions")
        self.assertEqual(decision, "deny")

    def test_custom_config_patterns(self):
        home = make_home()
        cdir = os.path.join(home, ".claude")
        os.makedirs(cdir)
        with open(os.path.join(cdir, "prod-guard.json"), "w", encoding="utf-8") as f:
            json.dump({"prod": ["^bluefin$"], "nonprod": ["^greenfin$"]}, f)
        decision, _ = run_hook("kubectl --context bluefin delete ns x", home=home)
        self.assertEqual(decision, "deny")
        decision, _ = run_hook("kubectl --context greenfin delete ns x", home=home)
        self.assertIsNone(decision)

    def test_gh_repo_config_nonprod_clears_builtin_prod(self):
        # issue #17: a repo slug matching the built-in prod heuristic (the
        # guard's own repo, `-prod-` segment) is denied for mutating gh
        # commands with no config, but a vetted config nonprod entry clears it.
        # Uses a strict-tier verb (`release create`): the collaboration tier
        # (issue #18) defers `issue create` regardless of repo, so it can no
        # longer exercise the prod-vs-nonprod precedence this test guards.
        decision, _ = run_hook(
            "gh -R karlkfi/claude-prod-guard release create v9 -t rel -b oops")
        self.assertEqual(decision, "deny")
        decision, _ = run_hook(
            "gh -R karlkfi/claude-prod-guard release create v9 -t rel -b oops",
            env_extra={"PROD_GUARD_NONPROD_PATTERNS": "karlkfi/claude-prod-guard"})
        self.assertIsNone(decision)

    def test_config_nonprod_clears_builtin_prod_kubectl(self):
        # The precedence fix is general, not gh-specific: a config nonprod
        # entry clears a built-in prod match for any covered tool.
        home = make_home()
        cdir = os.path.join(home, ".claude")
        os.makedirs(cdir)
        with open(os.path.join(cdir, "prod-guard.json"), "w", encoding="utf-8") as f:
            json.dump({"nonprod": ["gke_acme_prod-legacy-sandbox"]}, f)
        decision, _ = run_hook(
            "kubectl --context gke_acme_prod-legacy-sandbox delete ns x", home=home)
        self.assertIsNone(decision)

    def test_config_prod_still_beats_config_nonprod_e2e(self):
        # A config prod entry wins even when a config nonprod entry also
        # matches — fail-closed within the config tier.
        home = make_home()
        cdir = os.path.join(home, ".claude")
        os.makedirs(cdir)
        with open(os.path.join(cdir, "prod-guard.json"), "w", encoding="utf-8") as f:
            json.dump({"prod": ["acme-payments"],
                       "nonprod": ["acme-payments"]}, f)
        decision, _ = run_hook(
            "kubectl --context acme-payments delete ns x", home=home)
        self.assertEqual(decision, "deny")

    def test_broken_config_falls_back_to_builtins(self):
        home = make_home()
        cdir = os.path.join(home, ".claude")
        os.makedirs(cdir)
        with open(os.path.join(cdir, "prod-guard.json"), "w", encoding="utf-8") as f:
            f.write("{not json")
        decision, _ = run_hook(
            "kubectl --context gke_acme_prod-us delete ns x", home=home)
        self.assertEqual(decision, "deny")


class DamagedConfigTests(unittest.TestCase):
    """A file the guard reads for a target may hold anything. What is wrong in
    it is lost, and the command is still judged: `run_hook` fails on a crash."""

    PROD = "kubectl --context gke_acme_prod-us delete ns x"

    def home(self, path, content):
        home = make_home()
        path = os.path.join(home, path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(content)
        return home

    def test_a_bad_key_loses_only_itself(self):
        clears = "kubectl --context acme-prod-sandbox delete ns x"
        adds = "kubectl --context bluefin delete ns x"
        for bad in (b"null", b"3", b"true", b"{}", b"[null, 3]",
                    b'["a{99999999999}"]', b'["("]',
                    b'["' + b"(" * 5000 + b")" * 5000 + b'"]'):
            with self.subTest(bad=bad[:20]):
                home = self.home(".claude/prod-guard.json",
                                 b'{"prod": %s, "nonprod": ["sandbox"]}' % bad)
                self.assertEqual(run_hook(self.PROD, home=home)[0], "deny")
                self.assertIsNone(run_hook(clears, home=home)[0])
                home = self.home(".claude/prod-guard.json",
                                 b'{"nonprod": %s, "prod": ["bluefin"]}' % bad)
                self.assertEqual(run_hook(self.PROD, home=home)[0], "deny")
                self.assertEqual(run_hook(clears, home=home)[0], "deny")
                self.assertEqual(run_hook(adds, home=home)[0], "deny")

    def test_every_source_of_config_survives_a_bad_key(self):
        path = "x/.claude/prod-guard.json"
        for bad in (b'{"prod": null}', b'{"prod": 3}', b"[1]", b"null",
                    b'{"prod": ["\xe9"]}', b"[" * 100000):
            for env in ({}, {"CLAUDE_PROJECT_DIR": "x"},
                        {"PROD_GUARD_CONFIG": path}):
                with self.subTest(bad=bad[:20], env=env):
                    home = self.home(path if env else path[2:], bad)
                    env = {k: os.path.join(home, v) for k, v in env.items()}
                    self.assertEqual(run_hook(
                        self.PROD, home=home, env_extra=env)[0], "deny")

    def test_a_byte_order_mark_does_not_lose_the_file(self):
        home = self.home(".claude/prod-guard.json",
                         b'\xef\xbb\xbf{"prod": ["bluefin"]}')
        self.assertEqual(run_hook("kubectl --context bluefin delete ns x",
                                  home=home)[0], "deny")

    def test_one_string_is_one_pattern(self):
        # Read a letter at a time, `"nonprod": "kind"` cleared every name with
        # a `k`, `i`, `n` or `d` in it.
        home = self.home(".claude/prod-guard.json",
                         b'{"prod": "bluefin", "nonprod": "kind"}')
        self.assertEqual(run_hook(self.PROD, home=home)[0], "deny")
        for context, want in (("bluefin", "deny"), ("kind-prod", None),
                              ("mule", "ask")):
            with self.subTest(context=context):
                self.assertEqual(run_hook(
                    "kubectl --context %s delete ns x" % context,
                    home=home)[0], want)

    def test_a_blank_pattern_clears_nothing(self):
        mule = "kubectl --context mule delete ns x"
        for config, want in ((b'{"nonprod": ""}', "ask"),
                             (b'{"nonprod": " "}', "ask"),
                             (b'{"nonprod": [""]}', "ask"),
                             (b'{"nonprod": ["", "mule"]}', None),
                             (b'{"prod": ""}', "ask"),
                             (b'{"prod": [""]}', "deny")):
            with self.subTest(config=config):
                home = self.home(".claude/prod-guard.json", config)
                self.assertEqual(run_hook(self.PROD, home=home)[0], "deny")
                self.assertEqual(run_hook(mule, home=home)[0], want)

    def test_a_byte_that_is_not_text_loses_only_itself(self):
        junk = b"# caf\xe9\n"
        for path, content, command in (
                (".kube/config", b"current-context: gke_acme_prod-us\n",
                 "kubectl delete ns x"),
                (".config/gcloud/configurations/config_default",
                 b"[core]\nproject = acme-prod\n",
                 "gcloud compute instances delete a"),
                (".config/argocd/config", b"current-context: argocd.prod.x\n",
                 "argocd app delete a"),
                (".aws/config", b"[default]\nrole_arn = acme-prod\n",
                 "aws s3 rm s3://a/b"),
                ("ansible.cfg", b"[defaults]\ninventory = acme-prod\n",
                 "ansible-playbook a.yml")):
            with self.subTest(path=path):
                home = self.home(path, junk + content)
                decision, reason = run_hook(command, home=home, cwd=home)
                self.assertEqual(decision, "deny")
                self.assertIn(content.split()[-1].decode(), reason)

    def test_a_kubeconfig_server_is_read_past_a_bad_byte(self):
        home = self.home(".kube/config", b"# caf\xe9\nclusters:\n"
                         b"- cluster:\n    server: https://acme-prod.x\n"
                         b"  name: c\ncontexts:\n- context:\n    cluster: c\n"
                         b"  name: blue\n")
        self.assertEqual(run_hook("kubectl --context blue delete ns x",
                                  home=home)[0], "deny")

    def test_a_target_file_that_holds_nothing_usable(self):
        """Judged as though the file were not there."""
        for path, bad, command in (
                (".docker/config.json", b"null", "docker rm a"),
                (".docker/config.json", b'{"currentContext": [1]}',
                 "docker rm a"),
                (".azure/azureProfile.json", b'{"subscriptions": 3}',
                 "az vm delete -n a"),
                (".azure/azureProfile.json",
                 b'{"subscriptions": [null, {"isDefault": true, "id": 3}]}',
                 "az vm delete -n a"),
                (".config/gcloud/active_config", b"\0\xff",
                 "gcloud compute instances delete a"),
                (".terraform/environment", b"\xff\xfe", "terraform apply"),
                (".terraform/terraform.tfstate", b'{"backend": {"type": 3}}',
                 "terraform apply"),
                ("Pulumi.json", b"[1]", "pulumi up"),
                ("Pulumi.yaml", b"\xff\xfe", "pulumi up")):
            with self.subTest(path=path, bad=bad):
                none = make_home()
                home = self.home(path, bad)
                self.assertEqual(run_hook(command, home=home, cwd=home)[0],
                                 run_hook(command, home=none, cwd=none)[0])

    def test_a_pulumi_workspace_file_that_holds_no_object(self):
        home = make_home()
        path = pulumi_workspace_path(home, home, "acme")
        self.assertEqual(run_hook("pulumi up", home=home, cwd=home)[0], "deny")
        for bad in (b"null", b"[1]", b"\xff", b"[" * 100000):
            with self.subTest(bad=bad[:9]):
                with open(path, "wb") as f:
                    f.write(bad)
                self.assertEqual(run_hook("pulumi up", home=home,
                                          cwd=home)[0], "deny")

    def test_a_remote_url_that_is_not_text(self):
        home = self.home(".git/config", b'[remote "origin"]\n'
                         b"\turl = https://github.com/acme/prod-\xe9.git\n")
        for d in ("objects", "refs"):
            os.makedirs(os.path.join(home, ".git", d))
        with open(os.path.join(home, ".git", "HEAD"), "w",
                  encoding="utf-8") as f:
            f.write("ref: refs/heads/a\n")
        self.assertEqual(run_hook("gh repo delete", home=home, cwd=home)[0],
                         "deny")


class FailedJudgingTests(unittest.TestCase):
    """A hook that says nothing lets the command run, so a guard that fails
    while judging one denies. Each test plants an error in a copy of the hook."""

    PROD = "kubectl --context gke_acme_prod-us delete ns x"

    def run_faulty(self, command, fault, **kwargs):
        plugin = Path(tempfile.mkdtemp()) / "prod-guard"
        self.addCleanup(shutil.rmtree, plugin.parent)
        for part in ("scripts", "lib"):
            shutil.copytree(REPO / part, plugin / part)
        script = plugin / "scripts" / SCRIPT.name
        main = "\nif __name__ == '__main__':"
        text = script.read_text(encoding="utf-8")
        self.assertEqual(text.count(main), 1)
        script.write_text(text.replace(main, "\n" + fault + main),
                          encoding="utf-8")
        kwargs.setdefault("env_extra", {"PROD_GUARD_DEBUG": "0"})
        with unittest.mock.patch.dict(globals(), SCRIPT=script):
            return run_hook(command, **kwargs)

    @staticmethod
    def broken(name, error="IndexError"):
        return "def %s(*args, **kwargs):\n    raise %s\n" % (name, error)

    def test_it_denies_wherever_it_fails(self):
        for name in ("_tokenize", "segment_layout", "evaluate_command_string",
                     "classify", "judge", "decide", "note_discarded_writes"):
            for error in ("IndexError", "RecursionError", "MemoryError",
                          "OutOfTime"):
                with self.subTest(name=name, error=error):
                    decision, reason = self.run_faulty(
                        self.PROD, self.broken(name, error))
                    self.assertEqual(decision, "deny")
                    self.assertRegex(
                        reason, r"^prod-guard: could not read this command, "
                        r"which names `kubectl`.*\(%s at .*PROD_GUARD_OVERRIDE="
                        % error)

    def test_the_override_gives_a_prompt(self):
        fault = self.broken("_tokenize")
        for head, want in (
                ("PROD_GUARD_OVERRIDE=why ", "ask"),
                ("PROD_GUARD_OVERRIDE=why; ", "ask"),
                ("PROD_GUARD_SESSION_OVERRIDE=why ", "ask"),
                ("PROD_GUARD_OVERRIDE= ", "deny"),
                ("# PROD_GUARD_OVERRIDE=why\n", "deny"),
                ("echo PROD_GUARD_OVERRIDE=why; ", "deny"),
                ("cd x && PROD_GUARD_OVERRIDE=why ", "deny")):
            with self.subTest(head=head):
                self.assertEqual(
                    self.run_faulty(head + self.PROD, fault)[0], want)
        decision, reason = self.run_faulty(
            "PROD_GUARD_OVERRIDE=why " + self.PROD, fault,
            permission_mode="bypassPermissions")
        self.assertEqual(decision, "deny")
        self.assertNotIn("PROD_GUARD_OVERRIDE", reason)

    def test_a_deny_says_which_writes_did_not_happen(self):
        self.assertIn("`> out.txt`", self.run_faulty(
            self.PROD + " > out.txt", self.broken("segment_layout"))[1])

    def test_a_failed_grant_lookup_does_not_lift_a_deny(self):
        self.assertEqual(self.run_faulty(
            "PROD_GUARD_SESSION_OVERRIDE=why " + self.PROD,
            self.broken("load_session_grants"))[0], "ask")

    def test_a_tool_named_right_behind_an_escape(self):
        fault = self.broken("_tokenize")
        for command in (
                r"bash -c $'cd x\n@'", r"printf 'cd x\n@\n' | bash",
                r"bash -c $'cd x\x0a@'", r"bash -c $'cd x\012@'",
                r"echo -e 'cd x\0012@' | bash", r"bash -c $'cd x\u000a@'",
                r"bash -c $'cd x\cJ@'", r'printf "cd x\\n@" | bash',
                r'''bash -c "printf 'cd x\\n@' | bash"''', "env -S'@'",
                "env -S" + self.PROD.replace(" ", "\\ ")):
            command = command.replace("@", self.PROD)
            with self.subTest(command=command):
                self.assertEqual(run_hook(command)[0], "deny")
                self.assertEqual(self.run_faulty(command, fault)[0], "deny")

    def test_only_a_command_that_names_a_covered_tool(self):
        fault = self.broken("_tokenize")
        for command, want in (
                ("ls -la", None), ("npm test", None),
                ("cat docs/kubectl-notes.md", None), ("mykubectl x", None),
                ("k\\ubectl delete ns x", "deny"),
                ("kube\\\nctl delete ns x", "deny"),
                ("/usr/bin/'kubectl' delete ns x", "deny"),
                ('bash -c "helm uninstall x"', "deny"),
                ("kubectl get pods", "deny")):
            with self.subTest(command=command):
                self.assertEqual(self.run_faulty(command, fault)[0], want)

    def test_an_error_in_the_second_reading(self):
        fault = ("first = evaluate_command_string\n"
                 "def evaluate_command_string(*args):\n"
                 "    if _operators:\n        raise IndexError\n"
                 "    return first(*args)\n")
        self.assertEqual(self.run_faulty(
            "kubectl --context ${C:-kind-ci} get pods", fault)[0], "deny")
        self.assertEqual(self.run_faulty("ls ${C:-x}", fault)[0], "ask")

    def test_what_stays_silent(self):
        payload = {"tool_name": "Bash", "hook_event_name": "PostToolUse",
                   "tool_input": {"command":
                                  "PROD_GUARD_SESSION_OVERRIDE=a " + self.PROD}}
        fault = self.broken("_tokenize")
        self.assertIsNone(self.run_faulty(None, fault, payload=payload)[0])
        self.assertIsNone(self.run_faulty(None, fault, payload="not json")[0])
        self.assertIsNone(self.run_faulty(
            self.PROD, fault, env_extra={"PROD_GUARD_DEBUG": "0",
                                         "PROD_GUARD_DISABLE": "1"})[0])

    def test_debug_shows_the_error(self):
        with self.assertRaisesRegex(AssertionError, "IndexError"):
            self.run_faulty(self.PROD, self.broken("_tokenize"),
                            env_extra={"PROD_GUARD_DEBUG": "1"})


class BypassBatteryTests(unittest.TestCase):
    """Adversarial command shapes: every case here is a form an agent (or a
    prompt-injected agent) could plausibly emit to slip a prod mutation past
    a naive first-token guard."""

    def test_absolute_path_to_tool(self):
        decision, _ = run_hook(
            "/usr/local/bin/kubectl --context gke_acme_prod-us delete ns x")
        self.assertEqual(decision, "deny")

    def test_flag_after_verb(self):
        decision, _ = run_hook("kubectl delete ns x --context gke_acme_prod-us")
        self.assertEqual(decision, "deny")

    def test_flag_equals_form_after_verb(self):
        decision, _ = run_hook("kubectl delete ns x --context=gke_acme_prod-us")
        self.assertEqual(decision, "deny")

    def test_bundled_wrapper_flags(self):
        # Measured before Q200: each deferred, its flag's value read as the tool.
        for prefix in ("sudo -nu root", "env -iu FOO", "exec -ca gate",
                       "timeout -vk 5 10", "/usr/bin/time -po out.txt"):
            with self.subTest(prefix=prefix):
                decision, _ = run_hook(
                    prefix + " kubectl --context gke_acme_prod-us delete ns x")
                self.assertEqual(decision, "deny")

    def test_scheduling_wrappers(self):
        # Measured before Q229: each deferred, the wrapper read as the tool.
        for prefix in ("nice", "nice -n 5", "ionice -c 3", "setsid -f",
                       "chrt -o 0", "taskset -c 0", "sudo nice -n 5 timeout 10"):
            with self.subTest(prefix=prefix):
                decision, _ = run_hook(
                    prefix + " kubectl --context gke_acme_prod-us delete ns x")
                self.assertEqual(decision, "deny")
        decision, _ = run_hook("nice -n 5 kubectl --context gke_acme_prod-us get ns")
        self.assertIsNone(decision)

    def test_abbreviated_long_wrapper_flags(self):
        # Measured before Q228: each deferred, its option's value read as the
        # tool. GNU timeout 9.11, env and stdbuf run the command after each.
        for prefix in ("timeout --kill 5 10", "timeout --sig KILL 5",
                       "sudo --us root", "env --uns FOO", "stdbuf --out L"):
            with self.subTest(prefix=prefix):
                decision, _ = run_hook(
                    prefix + " kubectl --context gke_acme_prod-us delete ns x")
                self.assertEqual(decision, "deny")

    def test_wrapper_options_from_the_shared_table(self):
        # Measured before Q233: each was silent, its option's value read as
        # the tool. sudo 1.9.17p2 reports `-r`, `-t`, `-a` and `-c` as needing
        # an argument; GNU env 9.11 runs the command after `-a` (Q245).
        for prefix in ("sudo -r role", "sudo -t type", "sudo -a auth",
                       "sudo -c class", "sudo --role role", "sudo -nr role",
                       "env -a x", "env --argv0 x", "env -ia x"):
            with self.subTest(prefix=prefix):
                decision, _ = run_hook(
                    prefix + " kubectl --context gke_acme_prod-us delete ns x")
                self.assertEqual(decision, "deny")

    def test_sudo_wrapper(self):
        decision, _ = run_hook(
            "sudo kubectl --context gke_acme_prod-us delete ns x")
        self.assertEqual(decision, "deny")

    def test_command_wrapper(self):
        decision, _ = run_hook(
            "command kubectl --context gke_acme_prod-us delete ns x")
        self.assertEqual(decision, "deny")

    def test_wrapper_value_flag_does_not_swallow_the_tool(self):
        # The value of `exec -a` / `time -o` / `sudo -T` used to become the
        # tool, so the kubectl behind it was never classified (Q152).
        for prefix in ("exec -a myname",
                       "/usr/bin/time -o out.txt",
                       "/usr/bin/time -f %e",
                       "command time -o out.txt",
                       "sudo -T 30",
                       "sudo -C 3",
                       "env -P /usr/bin"):
            with self.subTest(prefix=prefix):
                decision, _ = run_hook(
                    "%s kubectl --context gke_acme_prod-us delete ns x" % prefix)
                self.assertEqual(decision, "deny")

    def test_env_wrapper_with_assignment(self):
        decision, _ = run_hook(
            "env KUBECONFIG=/nonexistent kubectl --context gke_acme_prod-us delete ns x")
        self.assertEqual(decision, "deny")

    def test_xargs_pipeline(self):
        # xargs is stripped to the underlying kubectl; no --context -> unpinned
        # deny even with a nonprod ambient context.
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        decision, _ = run_hook("echo x | xargs kubectl delete ns", home=home)
        self.assertEqual(decision, "deny")

    def test_nested_shell_two_levels(self):
        decision, _ = run_hook(
            "bash -c \"sh -c 'kubectl --context gke_acme_prod-us delete ns x'\"")
        self.assertEqual(decision, "deny")

    def test_a_shell_body_past_the_depth_bound_asks(self):
        # bash 5.3.15 runs the fourth body, so it is not read and asks (Q340).
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        def nest(cmd, n):
            for _ in range(n):
                cmd = "bash -c " + shlex.quote(cmd)
            return cmd
        k = "kubectl --context gke_acme_prod-us delete pod x"
        for cmd in (nest(k, 4), nest(k, 5), nest("echo hi", 4),
                    nest("sh -c " + shlex.quote(k), 3),
                    nest("env bash -c " + shlex.quote(k), 3)):
            with self.subTest(cmd=cmd):
                decision, reason = run_hook(cmd, home=home)
                self.assertEqual(decision, "ask")
                self.assertIn("nested deeper than the guard reads", reason)
        self.assertEqual(run_hook(nest(k, 3), home=home)[0], "deny")
        self.assertIsNone(run_hook(nest("bash -c ''", 3), home=home)[0])

    def test_recursion_depth_bound_is_a_known_limit(self):
        # Beyond depth 3 the evaluator stops recursing; the caller asks for a
        # body it would hand past the bound (Q299, Q340). This test locks the
        # bound so a change to it is a conscious decision, not drift.
        guard._PATTERNS = None
        findings, override, _session = guard.evaluate_command_string(
            "kubectl --context gke_acme_prod-us delete ns x", {"cwd": "/"}, depth=4)
        self.assertEqual(findings, [])
        findings, _, _session = guard.evaluate_command_string(
            "kubectl --context gke_acme_prod-us delete ns x", {"cwd": "/"}, depth=3)
        self.assertEqual(len(findings), 1)

    def test_unexpanded_variable_target_asks_not_defers(self):
        # $CTX can't be resolved at hook time; it must classify UNKNOWN and
        # prompt — silently deferring would let `CTX=prod ...` through.
        decision, _ = run_hook("kubectl --context $CTX delete ns x")
        self.assertEqual(decision, "ask")

    def test_override_in_later_segment_applies(self):
        decision, reason = run_hook(
            "true && PROD_GUARD_OVERRIDE=drill kubectl --context gke_acme_prod-us delete ns x")
        self.assertEqual(decision, "ask")
        self.assertIn("override acknowledged", reason)

    def test_assignment_only_segment_then_mutation(self):
        decision, _ = run_hook(
            "FOO=1; kubectl --context gke_acme_prod-us delete ns x")
        self.assertEqual(decision, "deny")

    def test_subshell_group_caught(self):
        decision, _ = run_hook(
            "(cd /srv && kubectl --context gke_acme_prod-us delete ns x)")
        self.assertEqual(decision, "deny")

    def test_or_chain_caught(self):
        decision, _ = run_hook(
            "true || kubectl --context gke_acme_prod-us delete ns x")
        self.assertEqual(decision, "deny")

    def test_background_ampersand_caught(self):
        decision, _ = run_hook(
            "kubectl --context gke_acme_prod-us delete ns x &")
        self.assertEqual(decision, "deny")


class VerbSweepTests(unittest.TestCase):
    """Table-driven sweep: read-only verbs must defer even against an
    explicit prod target; mutating verbs must deny against it. Locks the
    verb tables against silent narrowing."""

    KUBECTL_RO = [
        "get pods", "describe pod x", "logs pod/x", "top pods", "diff -f m.yaml",
        "explain deploy", "api-resources", "api-versions", "events",
        "wait --for=condition=Ready pod/x", "auth can-i list pods",
        "cluster-info", "rollout status deploy/x", "rollout history deploy/x",
    ]
    KUBECTL_MUT = [
        "apply -f m.yaml", "delete ns x", "edit deploy/x", "patch deploy x -p {}",
        "replace -f m.yaml", "scale deploy x --replicas=0", "annotate pod x k=v",
        "label pod x k=v", "rollout restart deploy/x", "drain node-1",
        "cordon node-1", "uncordon node-1", "taint nodes node-1 k=v:NoSchedule",
        "exec -it pod-x -- sh", "cp pod-x:/f /tmp/f", "run tmp --image=busybox",
        "expose deploy x --port=80", "set image deploy/x c=img:2",
    ]

    def test_kubectl_readonly_defers_on_prod(self):
        for tail in self.KUBECTL_RO:
            with self.subTest(tail=tail):
                decision, _ = run_hook(
                    "kubectl --context gke_acme_prod-us %s" % tail)
                self.assertIsNone(decision)

    def test_kubectl_mutating_denies_on_prod(self):
        for tail in self.KUBECTL_MUT:
            with self.subTest(tail=tail):
                decision, _ = run_hook(
                    "kubectl --context gke_acme_prod-us %s" % tail)
                self.assertEqual(decision, "deny")

    def test_helm_sweep(self):
        for tail in ("list -A", "status api", "history api", "get values api"):
            with self.subTest(tail=tail):
                decision, _ = run_hook(
                    "helm --kube-context acme-production %s" % tail)
                self.assertIsNone(decision)
        for tail in ("install api ./chart", "upgrade api ./chart",
                     "uninstall api", "rollback api 1", "test api"):
            with self.subTest(tail=tail):
                decision, _ = run_hook(
                    "helm --kube-context acme-production %s" % tail)
                self.assertEqual(decision, "deny")

    def test_aws_sweep(self):
        for tail in ("ec2 describe-instances", "s3api list-buckets",
                     "s3 ls s3://b", "sts get-caller-identity",
                     "s3api head-object --bucket b --key k"):
            with self.subTest(tail=tail):
                decision, _ = run_hook("aws %s --profile prod" % tail)
                self.assertIsNone(decision)
        for tail in ("s3api put-object --bucket b --key k",
                     "ec2 modify-instance-attribute --instance-id i-1",
                     "s3api delete-bucket --bucket b", "s3 sync . s3://b",
                     "s3 cp f s3://b/f", "s3 mv s3://b/a s3://b/c",
                     "ec2 run-instances --image-id ami-1",
                     "ec2 start-instances --instance-ids i-1",
                     "rds reboot-db-instance --db-instance-identifier d"):
            with self.subTest(tail=tail):
                decision, _ = run_hook("aws %s --profile prod" % tail)
                self.assertEqual(decision, "deny")

    def test_gcloud_sweep(self):
        for tail in ("compute instances list", "compute instances describe vm1",
                     "projects get-iam-policy p", "run services list",
                     "logging read 'resource.type=gce_instance'",
                     "logging tail 'resource.type=gce_instance'"):
            with self.subTest(tail=tail):
                decision, _ = run_hook("gcloud %s --project acme-prod" % tail)
                self.assertIsNone(decision)
        for tail in ("compute instances update vm1", "run deploy svc --image i",
                     "projects add-iam-policy-binding p --member m --role r",
                     "projects set-iam-policy p policy.json",
                     "compute ssh vm1", "sql instances restart db1"):
            with self.subTest(tail=tail):
                decision, _ = run_hook("gcloud %s --project acme-prod" % tail)
                self.assertEqual(decision, "deny")

    def test_az_sweep(self):
        for tail in ("vm show -n v -g rg", "vm list", "group list"):
            with self.subTest(tail=tail):
                decision, _ = run_hook(
                    "az %s --subscription acme-prod-sub" % tail)
                self.assertIsNone(decision)
        for tail in ("vm update -n v -g rg", "vm start -n v -g rg",
                     "vm stop -n v -g rg", "vm restart -n v -g rg",
                     "vm deallocate -n v -g rg", "keyvault purge -n kv"):
            with self.subTest(tail=tail):
                decision, _ = run_hook(
                    "az %s --subscription acme-prod-sub" % tail)
                self.assertEqual(decision, "deny")

    def test_terraform_sweep(self):
        for verb in ("fmt", "validate", "show", "output", "providers", "graph"):
            with self.subTest(verb=verb):
                decision, _ = run_hook("TF_WORKSPACE=prod terraform %s" % verb)
                self.assertIsNone(decision)
        for verb in ("apply", "destroy", "import aws_x.y id", "taint aws_x.y",
                     "untaint aws_x.y", "refresh"):
            with self.subTest(verb=verb):
                decision, _ = run_hook("TF_WORKSPACE=prod terraform %s" % verb)
                self.assertEqual(decision, "deny")

    def test_tofu_alias(self):
        decision, _ = run_hook("TF_WORKSPACE=prod tofu apply")
        self.assertEqual(decision, "deny")

    def test_docker_sweep(self):
        for tail in ("images", "inspect c1", "logs c1", "stats", "events",
                     "history img"):
            with self.subTest(tail=tail):
                decision, _ = run_hook("docker --context prod-swarm %s" % tail)
                self.assertIsNone(decision)
        for tail in ("stop c1", "kill c1", "exec c1 sh", "run img",
                     "system prune -f", "rmi img", "restart c1"):
            with self.subTest(tail=tail):
                decision, _ = run_hook("docker --context prod-swarm %s" % tail)
                self.assertEqual(decision, "deny")

    def test_flux_sweep(self):
        for tail in ("get kustomizations", "logs", "check", "tree kustomization app",
                     "export source git app"):
            with self.subTest(tail=tail):
                decision, _ = run_hook("flux %s --context acme-production" % tail)
                self.assertIsNone(decision)
        for tail in ("suspend kustomization app", "resume kustomization app",
                     "reconcile kustomization app", "delete kustomization app",
                     "create source git app --url u"):
            with self.subTest(tail=tail):
                decision, _ = run_hook("flux %s --context acme-production" % tail)
                self.assertEqual(decision, "deny")


class AmbientFixtureTests(unittest.TestCase):
    """Edge cases in the local config-file readers."""

    def test_azure_profile_with_bom(self):
        home = make_home(az_subscription="Acme Production", az_bom=True)
        decision, _ = run_hook("az vm delete -n v -g rg --yes", home=home)
        self.assertEqual(decision, "deny")

    def test_kubeconfig_env_multi_path_uses_first(self):
        home = make_home()
        kc1 = os.path.join(home, "kc-prod")
        with open(kc1, "w", encoding="utf-8") as f:
            f.write(KUBECONFIG_PROD)
        decision, _ = run_hook(
            "kubectl delete pod x", home=home,
            env_extra={"KUBECONFIG": "%s:%s" % (kc1, os.path.join(home, "kc-other"))})
        self.assertEqual(decision, "deny")

    def test_kubeconfig_quoted_current_context(self):
        home = make_home(
            kubeconfig='apiVersion: v1\ncurrent-context: "gke_acme_prod-us"\n')
        decision, _ = run_hook("kubectl delete pod x", home=home)
        self.assertEqual(decision, "deny")

    def test_kubeconfig_prefix_assignment_unresolvable_denies(self):
        # Unresolvable ambient context + no --context -> unpinned deny.
        decision, _ = run_hook("KUBECONFIG=/nonexistent kubectl delete pod x")
        self.assertEqual(decision, "deny")

    def test_docker_config_without_current_context_defers(self):
        home = make_home()
        ddir = os.path.join(home, ".docker")
        os.makedirs(ddir)
        with open(os.path.join(ddir, "config.json"), "w", encoding="utf-8") as f:
            json.dump({"auths": {}}, f)
        decision, _ = run_hook("docker rm -f c1", home=home)
        self.assertIsNone(decision)

    def test_argocd_ambient_prod_denied(self):
        home = make_home(argocd_context="argocd.prod.acme.io")
        decision, _ = run_hook("argocd app sync api", home=home)
        self.assertEqual(decision, "deny")

    def test_argocd_ambient_unknown_denies(self):
        # Unknown ambient argocd context + no --server -> unpinned deny.
        home = make_home(argocd_context="argocd.internal")
        decision, reason = run_hook("argocd app sync api", home=home)
        self.assertEqual(decision, "deny")
        self.assertIn("--server", reason)


class SpecialCaseTests(unittest.TestCase):
    # --- Q142: `command -v` is a lookup, not a kubectl invocation ---------
    # Arity is what made this easy to miss: the one-argument form anyone would
    # reach for while testing already deferred, because a lone `kubectl` is a
    # bare tool name. A second operand became the verb.

    def test_command_v_probe_defers_whatever_its_arity(self):
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        for probe in ("command -v kubectl",
                      "command -v kubectl kubeconform",
                      "command -v kubectl kubeconform yamllint",
                      "command -v kubectl kubeconform yamllint 2>&1",
                      "command -V kubectl kubeconform",
                      "command -pv kubectl kubeconform"):
            with self.subTest(probe=probe):
                decision, _ = run_hook(probe, home=home)
                self.assertIsNone(decision)

    def test_command_still_strips_for_a_real_invocation(self):
        # The wrapper must keep working: this one does run kubectl.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        for cmd in ("command kubectl delete ns foo",
                    "command -p kubectl delete ns foo",
                    "command -- kubectl delete ns foo"):
            with self.subTest(cmd=cmd):
                decision, reason = run_hook(cmd, home=home)
                self.assertEqual(decision, "deny")
                self.assertIn("kubectl delete", reason)

    def test_which_and_type_are_unchanged(self):
        # Named in Q142 as the fixtures to match: both already defer.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        for cmd in ("which kubectl", "type kubectl"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd, home=home)[0])

    # --- Q159: `env -S` carries the command inside its operand ------------

    def test_env_split_string_does_not_hide_the_command(self):
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        for cmd in ("env -S 'kubectl delete ns foo'",
                    "env -S'kubectl delete ns foo'",
                    "env --split-string='kubectl delete ns foo'",
                    "env --split-string 'kubectl delete ns foo'",
                    "env --split 'kubectl delete ns foo'",
                    # The command is split across STRING and the operands
                    # after it -- env appends them, so both halves count.
                    "env -S 'kubectl' delete ns foo",
                    "env -S 'kubectl delete' ns foo",
                    "env -i -S 'kubectl delete ns foo'",
                    "env -S '-u FOO kubectl delete ns foo'",
                    "env -S 'sudo kubectl delete ns foo'",
                    "env -S 'stdbuf -oL kubectl delete ns foo'",
                    # A bundle ending in `S` (Q287).
                    "env -iS 'kubectl delete ns foo'",
                    "env -vS 'kubectl delete ns foo'",
                    "env -iS'kubectl delete ns foo'",
                    "sudo env -iS 'kubectl delete ns foo'"):
            with self.subTest(cmd=cmd):
                decision, reason = run_hook(cmd, home=home)
                self.assertEqual(decision, "deny")
                self.assertIn("kubectl delete", reason)

    def test_env_split_string_known_only_at_run_time_is_read_both_ways(self):
        # `"$X"` may split into the command or into nothing, and env then
        # runs the operands after it, so the guard judges both (Q287).
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        for cmd in ("env -S \"$X\" kubectl delete ns foo",
                    "env -iS \"$X\" kubectl delete ns foo",
                    "env -iS '${X}' kubectl delete ns foo",
                    "env -iS \"$(printf %s -i)\" kubectl delete ns foo",
                    "env --split-string=\"$X\" kubectl delete ns foo",
                    "env -S 'kubectl get pods ${X}' kubectl delete ns foo",
                    "env -S 'kubectl delete ns ${NS}' extra"):
            with self.subTest(cmd=cmd):
                decision, reason = run_hook(cmd, home=home)
                self.assertEqual(decision, "deny")
                self.assertIn("kubectl delete", reason)
        for cmd in ("env -S \"$X\" kubectl get pods",
                    "env -S \"$X\" --namespace y"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd, home=home)[0])

    def test_an_override_in_one_reading_reaches_only_that_reading(self):
        # After a split string, `PROD_GUARD_OVERRIDE=why` is an assignment only
        # in the reading where the string splits into nothing; where it splits
        # into the command, env passes it to that command as an argument. So
        # it downgrades the first reading's deny and no other (Q287 review).
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        for cmd in ("env -S 'kubectl delete ns foo ${X}' PROD_GUARD_OVERRIDE=why",
                    "env -S 'kubectl delete ns foo $X' PROD_GUARD_OVERRIDE=why",
                    "env -S 'kubectl delete ns foo ${X}' "
                    "PROD_GUARD_SESSION_OVERRIDE=why",
                    "env -S \"$X\" PROD_GUARD_OVERRIDE=why kubectl get pods; "
                    "kubectl delete ns bar"):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], "deny")
        self.assertEqual(run_hook(
            "env -S \"$X\" PROD_GUARD_OVERRIDE=why kubectl delete ns foo",
            home=home)[0], "ask")

    # --- Q298: a word that may expand to nothing is not the command ---------

    def test_a_word_that_may_vanish_is_read_both_ways(self):
        # bash 5.3.15 drops an unquoted `$X` that expands to nothing and runs
        # the next word; `env -S` does the same for `${X}` in its string.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        k = "kubectl --context=gke_acme_prod-us delete pod x"
        for cmd in ("$X " + k, "${X} " + k, "$X$Y " + k, "$X $Y " + k,
                    "sudo $X " + k, "env $X " + k, "nohup $X " + k,
                    "X=; $X " + k, "$X sudo " + k,
                    "env -S '${X} %s'" % k, "env -iS '${X} %s'" % k,
                    "env -S '${X} ${Y} %s'" % k):
            with self.subTest(cmd=cmd):
                decision, reason = run_hook(cmd, home=home)
                self.assertEqual(decision, "deny")
                self.assertIn("delete", reason)

    def test_a_word_that_cannot_vanish_stays_the_command(self):
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        k = "kubectl --context=gke_acme_prod-us delete pod x"
        # A quoted expansion is an empty command name, which bash fails to
        # run; so is `$X` set to a word; and env -S refuses a bare `$X`.
        for cmd in ('"$X" ' + k, "'$X' " + k, "X=true; $X " + k,
                    "env -S '$X %s'" % k, "$X kubectl get pods",
                    "$EDITOR notes.txt"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd, home=home)[0])

    def test_an_override_reaches_the_reading_it_is_in(self):
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        k = "kubectl --context=gke_acme_prod-us delete pod x"
        self.assertEqual(
            run_hook("PROD_GUARD_OVERRIDE=why $X " + k, home=home)[0], "ask")

    # --- Q322: bash drops `\` before `$` and a backtick in double quotes ----

    def test_an_escaped_dollar_or_backtick_in_a_double_quoted_body_is_live(self):
        # The child runs what the escape hid from the parent.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        d = "kubectl --context gke_acme_prod-us delete ns x"
        e = "kubectl --context=gke_acme_prod-us delete pod x"
        for cmd in ('bash -c "echo \\`%s\\`"' % d, 'eval "echo \\`%s\\`"' % d,
                    'bash -c "\\$X %s"' % e, 'eval "\\$X %s"' % e,
                    'bash -c "echo \\"\\$(%s)\\""' % d,
                    # The single-quoted forms deny on main already.
                    "bash -c 'echo `%s`'" % d, "bash -c '$X %s'" % e):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], "deny")

    def test_an_escape_bash_keeps_still_hides_the_command(self):
        # The parent prints these; the child of the last gets `\`` back.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        d = "kubectl --context gke_acme_prod-us delete ns x"
        for cmd in ('echo "\\$(%s)"' % d, 'echo "\\`%s\\`"' % d,
                    'bash -c "echo \\\\\\`%s\\\\\\`"' % d):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd, home=home)[0])

    def test_a_backslash_ending_the_command_is_text(self):
        # bash 5.3.15 runs each of these, reading the final `\` as itself;
        # the lexer raised on it and the command went unjudged (Q349).
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        d = "kubectl --context gke_acme_prod-us delete ns x"
        for cmd in (d + ' \\', d + 'x\\', d + ' # \\',
                    'echo \\\\`%s\\\\`' % d, 'echo `%s\\\\`' % d,
                    'echo "`%s\\\\`"' % d,
                    'bash -c "echo \\\\`%s\\\\`"' % d,
                    'bash -c "echo \\\\\\\\\\`%s\\\\\\\\\\`"' % d,
                    'bash -c "echo \\\\\\\\\\\\`%s\\\\\\\\\\\\`"' % d):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], "deny")
        # In a quote that never closes, bash rejects it too.
        self.assertIsNone(run_hook('echo "%s \\' % d, home=home)[0])

    def test_a_newline_in_a_c_body_ends_its_line(self):
        # bash 5.3.15 runs the command in each. Read as a `;`, the newline let
        # the comment run on over it, and glued a `;` to its name (Q379).
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        d = "kubectl --context gke_acme_prod-us delete ns x"
        for cmd in ("bash -c '# note\n%s'" % d, 'bash -c "# note\n%s"' % d,
                    "bash -c 'echo x; \\\n%s'" % d):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], "deny")
        for cmd in ("echo '# note\n%s'" % d, "bash -c '# note %s'" % d):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd, home=home)[0])

    def test_a_script_on_a_shells_stdin_is_judged(self):
        # Each runs its script as `bash -c` would, and went unjudged (Q378).
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        d = "kubectl --context gke_acme_prod-us delete ns x"
        for cmd in ("bash <<< '%s'" % d, 'sh <<< "%s"' % d,
                    "bash <<'EOF'\n%s\nEOF\n" % d,
                    "bash <<EOF\necho a\n%s\nEOF\n" % d,
                    "bash <<'EOF'\n# note\n%s\nEOF\n" % d,
                    # Quotes in a `$(…)` in the body, and one that never closes.
                    'bash <<E\necho "$(bash -c "%s")"\nE\n' % d,
                    'bash <<E\nx=$(eval "%s")\nE\n' % d,
                    '%s; bash <<E\necho $((1\nE\n' % d,
                    '%s; bash <<E\necho `a\nE\n' % d,
                    "echo '%s' | bash" % d,
                    "printf '%%s\\n' '%s' | sh -s" % d,
                    "A=1 env B=2 bash -s -- x <<< '%s'" % d,
                    "x=$(bash <<< '%s')" % d,
                    "bash -c \"bash <<< '%s'\"" % d,
                    "bash <<'A'\nbash <<< '%s'\nA\n" % d):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], "deny")
        # Not run by a shell, or a pipe whose text the guard cannot see.
        for cmd in ("bash -n <<< '%s'" % d, "bash f.sh <<< '%s'" % d,
                    "bash -c true <<< '%s'" % d,
                    "echo 'bash <<< %s'" % d,
                    "bash <<< 'true'", 'cat f | bash'):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd, home=home)[0])

    # --- Q269: what `env` hands the child reaches its `sh -c` body ----------

    def test_env_operands_reach_a_single_quoted_body(self):
        # The child inherits `env`'s operands, and a single-quoted body is
        # expanded by the child, so `$C` there is the operand's value.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        body = " -c 'kubectl --context \"$C\" delete ns x'"
        for prefix in ("env C=gke_acme_prod-us bash",
                       "env -i C=gke_acme_prod-us bash",
                       "sudo C=gke_acme_prod-us bash",
                       "env C=kind-ci env C=gke_acme_prod-us sh"):
            with self.subTest(prefix=prefix):
                self.assertEqual(run_hook(prefix + body, home=home)[0], "deny")
        for prefix in ("env C=kind-ci bash",
                       "env -i C=kind-ci bash",
                       "sudo C=kind-ci bash",
                       "env C=kind-ci env D=1 sh",
                       "export C=gke_acme_prod-us; env -u C C=kind-ci bash"):
            with self.subTest(prefix=prefix):
                self.assertIsNone(run_hook(prefix + body, home=home)[0])

    def test_env_removals_reach_a_single_quoted_body(self):
        # `-i` and `-u C` take C away from the child, so a non-production
        # value exported earlier no longer pins the body's target: the
        # context is empty, which kubectl reads as the current one (Q433).
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        body = " bash -c 'kubectl --context \"$C\" delete ns x'"
        for env in ("env -u C", "env -uC", "env --unset=C", "env -i",
                    "env -", "env --ignore-environment", "env -iu X",
                    "sudo env -u C"):
            with self.subTest(env=env):
                self.assertEqual(run_hook(
                    "export C=kind-ci; " + env + body, home=home)[0], "deny")
        self.assertEqual(run_hook(
            "export C=kind-ci; env -S '-u C bash -c \"kubectl --context "
            "\\$C delete ns x\"'", home=home)[0], "deny")
        # `-ui` unsets a name `i`, and `--ig` is ambiguous with
        # `--ignore-signal`, so neither empties the environment.
        for env in ("env -ui", "env --ig"):
            with self.subTest(env=env):
                self.assertIsNone(run_hook(
                    "export C=kind-ci; " + env + body, home=home)[0])

    def test_env_operands_never_reach_what_the_parent_expands(self):
        # Outside single quotes the parent expands `$C` before env runs, so
        # the operand's value is not what the body reads.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        for cmd in ('env C=kind-ci bash -c "kubectl --context $C delete ns x"',
                    "env C=kind-ci bash -c 'kubectl --context '$C' delete ns x'",
                    "env C=kind-ci bash -c 'kubectl --context '\"$C\"' "
                    "delete ns x'",
                    "env C=kind-ci kubectl --context \"$C\" delete ns x"):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], "ask")
        self.assertIsNone(run_hook(
            "env C=kind-ci bash -c 'kubectl --context $C'' delete ns x'",
            home=home)[0])

    def test_env_operands_reach_a_dollar_the_parent_leaves(self):
        # `\$C` and a `$C` held in another name's value reach the child as
        # text, which expands them to the operand. A production operand
        # denies; any other prompts, since the guard cannot rule out the
        # parent's own `$C`.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        kubectl = "kubectl --context=%s delete pod x"
        for ctx, want in (("gke_acme_prod-us", "deny"), ("kind-ci", "ask")):
            for cmd in ('env C=%s bash -c "' + kubectl % "\\$C" + '"',
                        'env C=%s sh -c "' + kubectl % "\\${C}" + '"',
                        "B='$C'; env C=%s bash -c \"" + kubectl % "$B" + '"',
                        'sudo C=%s bash -c "' + kubectl % "\\$C" + '"',
                        'env -i C=%s bash -c "' + kubectl % "\\$C" + '"',
                        'env -u KUBECONFIG C=%s bash -c "'
                        + kubectl % "\\$C" + '"'):
                with self.subTest(cmd=cmd % ctx):
                    self.assertEqual(run_hook(cmd % ctx, home=home)[0], want)
        self.assertEqual(run_hook(
            'export C=kind-ci; env C=gke_acme_prod-us bash -c "'
            + kubectl % "\\$C" + '"', home=home)[0], "deny")
        # A live `$C` is the parent's, so the operand never decides it.
        for cmd in ('env C=gke_acme_prod-us bash -c "' + kubectl % "$C" + '"',
                    'C=kind-ci; env C=gke_acme_prod-us bash -c "'
                    + kubectl % "\\\\$C" + '"',
                    'C=kind-ci; env C=gke_acme_prod-us bash -c "echo \\$HOME; '
                    + kubectl % "$C" + '"'):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], "ask")
        self.assertIsNone(run_hook(
            'C=kind-ci; env C=gke_acme_prod-us bash -c "' + kubectl % "$C"
            + '"', home=home)[0])

    def test_env_split_string_is_not_a_shell(self):
        # env splits STRING into words and runs one command; it honours no
        # operators. `foo;` is an argument to kubectl, and `rm` never runs --
        # so the verdict comes from the kubectl, and recursing into a shell
        # evaluator here would model a second command that does not exist.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        decision, reason = run_hook(
            "env -S 'kubectl delete ns foo; rm -rf /tmp/x'", home=home)
        self.assertEqual(decision, "deny")
        self.assertIn("kubectl delete", reason)

    def test_env_split_string_false_positive_directions(self):
        # Three shapes where env runs nothing guarded, so the guard must not
        # deny: options stop at the first assignment, an unterminated quote
        # aborts env, and a read-only verb is still read-only.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        for cmd in ("env FOO=v -S 'kubectl delete ns foo'",
                    "env -S 'kubectl delete ns \"unbalanced'",
                    "env -S 'kubectl get pods'",
                    "env -S 'kubectl delete --help'",
                    "env -S ''",
                    "env -S",
                    "env -iS 'kubectl get pods'",
                    "env -iS"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd, home=home)[0])

    # --- Q157: sudo's run-nothing modes classify no command ---------------

    def test_sudo_run_nothing_modes_do_not_deny(self):
        # sudo runs nothing in these modes, so a production name among the
        # operands is not a command that was going to reach the cluster.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        for cmd in ("sudo -l kubectl delete ns foo",
                    "sudo -v kubectl delete ns foo",
                    "sudo -e kubectl delete ns foo",
                    "sudo -K kubectl delete ns foo",
                    "sudo --list kubectl delete ns foo",
                    "sudo --validate kubectl delete ns foo",
                    "sudo --edit kubectl delete ns foo",
                    "sudo --remove-timestamp kubectl delete ns foo",
                    "sudo -kl kubectl delete ns foo",
                    "sudo -U bob -l kubectl delete ns foo",
                    "sudo -lp kubectl delete ns foo",
                    "sudo --other-user=bob -l kubectl delete ns foo"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd, home=home)[0])

    def test_sudo_still_denies_what_it_actually_runs(self):
        # The direction that must not move. `-k` differs from `-K` only in
        # case and runs the command; `-p`'s value is a value even when it is
        # spelled like a mode.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        for cmd in ("sudo kubectl delete ns foo",
                    "sudo -k kubectl delete ns foo",
                    "sudo -u root kubectl delete ns foo",
                    "sudo -i kubectl delete ns foo",
                    "sudo --login kubectl delete ns foo",
                    "sudo -- kubectl delete ns foo",
                    "sudo -p prompt kubectl delete ns foo",
                    "sudo -p -l kubectl delete ns foo"):
            with self.subTest(cmd=cmd):
                decision, reason = run_hook(cmd, home=home)
                self.assertEqual(decision, "deny")
                self.assertIn("kubectl delete", reason)

    def test_sudo_attached_flag_value_still_denies(self):
        # An attached value holding `l`, `v`, `e`, `K` or `U` was read as a
        # run-nothing mode, so the command behind it went unguarded. `-uKarl`
        # is ordinary usage rather than a crafted bypass, which is what makes
        # this the direction worth a test of its own.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        for cmd in ("sudo -uKarl kubectl delete ns foo",
                    "sudo -pplease kubectl delete ns foo",
                    "sudo -pEnter kubectl delete ns foo",
                    "sudo -gwheel kubectl delete ns foo",
                    "sudo -pl kubectl delete ns foo"):
            with self.subTest(cmd=cmd):
                decision, reason = run_hook(cmd, home=home)
                self.assertEqual(decision, "deny")
                self.assertIn("kubectl delete", reason)

    # --- Q300: a reserved word in front does not hide the command ---------

    def test_command_behind_a_reserved_word_is_judged(self):
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        cmd = "kubectl --context gke_acme_prod-us delete pod x"
        for shape in ("{ %s; }", "{ %s; } 2>&1", "true && { %s; }",
                      "if %s; then echo ok; fi", "if true; then %s; fi",
                      "if false; then :; else %s; fi", "! %s",
                      "while true; do %s; done", "until false; do %s; done",
                      "for i in 1; do %s; done", "select x in a; do %s; done",
                      "case x in x) %s;; esac", "! time -p %s",
                      # Q241: `time`'s own options, and an assignment behind
                      # it, which bash 5.3.15 makes before running the command.
                      "time -p %s", "time -- %s", "time -p -- %s",
                      "time -p ! %s", "time FOO=x %s", "time -p FOO=x %s",
                      "time -p FOO[a;b]=x %s",
                      # bash runs `-p` here, but `bash --posix` and dash run
                      # /usr/bin/time, which runs the command.
                      "time -p -p %s", 'time "-p" %s',
                      "{ bash -c '%s'; }", "if true; then eval '%s'; fi",
                      "f() { %s; }", "f() { %s; }; f", "function f { %s; }",
                      "function f() { %s; }; f"):
            with self.subTest(shape=shape):
                self.assertEqual(run_hook(shape % cmd, home=home)[0], "deny")
        # The words are reserved only unquoted, and a non-production target
        # behind one still defers.
        for c in ("'if' " + cmd, "{ kubectl get pods; }",
                  "if true; then kubectl --context kind-ci delete pod x; fi"):
            with self.subTest(cmd=c):
                self.assertIsNone(run_hook(c, home=home)[0])

    def test_an_assignment_bash_may_not_run_keeps_both_readings(self):
        # A conditional or loop body may run never, so after it the name holds
        # its old value or the new one, and production on either side denies
        # (Q444). A plain brace group always runs, so it assigns.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        use = "; kubectl --context $C delete pod x"
        p, n = "C=gke_acme_prod-us; ", "C=kind-ci; "
        for prefix in (p + "if false; then C=kind-ci; fi",
                       p + "if false; then D=1; C=kind-ci; fi",
                       p + "if false; then export C=kind-ci; fi",
                       "export " + p + "if false; then C=kind-ci; fi",
                       p + "while false; do C=kind-ci; done",
                       p + "case x in y) C=kind-ci;; esac",
                       p + "if true; then { C=kind-ci; }; fi",
                       n + "if true; then C=gke_acme_prod-us; fi",
                       n + "until x; do C=gke_acme_prod-us; done",
                       n + "for i in 1; do C=gke_acme_prod-us; done",
                       n + "case x in x) C=gke_acme_prod-us;; esac",
                       n + "if x; then C=gke_acme_prod-us; else C=kind-ci; fi",
                       n + "if x; then if y; then C=gke_acme_prod-us; fi; fi",
                       # `break` leaves with a value a later line replaces.
                       n + "while x; do C=gke_acme_prod-us; y && break; "
                       "C=kind-ci; done",
                       n + "{ C=gke_acme_prod-us; }",
                       p + "f() { C=kind-ci; }",
                       p + "function f { C=kind-ci; }"):
            with self.subTest(prefix=prefix):
                self.assertEqual(run_hook(prefix + use, home=home)[0], "deny")
        for prefix in ("if true; then C=kind-ci; fi",
                       n + "if true; then unset C; fi",
                       # The body may return before it assigns.
                       p + "f() { C=kind-ci; }; f",
                       n + "f() { local C=gke_acme_prod-us; }; f"):
            with self.subTest(prefix=prefix):
                self.assertEqual(run_hook(prefix + use, home=home)[0], "ask")
        for prefix in (p + "{ C=kind-ci; }", p + "{ { C=kind-ci; }; }",
                       p + "if true; then :; fi; C=kind-ci",
                       n + "if true; then C=kind-dev; fi",
                       n + "for i in 1 2; do C=kind-dev; done"):
            with self.subTest(prefix=prefix):
                self.assertIsNone(run_hook(prefix + use, home=home)[0])

    def test_an_assignment_holds_for_the_rest_of_its_body(self):
        # bash 5.3.15 ran `$X` in each of these with `/bin/echo` in kubectl's
        # place (Q444).
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        x = 'X="kubectl --context gke_acme_prod-us delete ns x"; '
        for shape in ("if true; then %s$X; fi", "for i in 1; do %s$X; done",
                      "while true; do %s$X; done",
                      "case x in x) %s$X;; esac",
                      "if false; then :; else %s$X; fi",
                      "if true; then %sfi; $X", "f() { %s}; f; $X",
                      "g() { %s}; f() { g; }; f; $X",
                      # A piped or backgrounded block keeps it to its end.
                      "true | while true; do %s$X; done",
                      "true | while %s$X; do :; done",
                      "{ %s$X; } | cat", "true | { %s$X; }",
                      "true | { for i in 1; do %sdone; $X; }",
                      "if true; then %s$X; fi &",
                      "f() { { %s$X; } | cat; }; f",
                      "f() { { :; } | cat; %s}; f; $X",
                      "f() { { :; }; %s}; f; $X",
                      "{ function f { { :; }; %s}; }; f; $X"):
            with self.subTest(shape=shape):
                self.assertEqual(run_hook(shape % x, home=home)[0], "deny")
        k = "kubectl --context $C delete ns x"
        for cmd in ("if true; then C=kind-ci; %s; fi" % k,
                    "for i in 1 2; do C=kind-ci; %s; done" % k,
                    "C=gke_acme_prod-us; true | { C=kind-ci; %s; }" % k):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd, home=home)[0])
        for shape in ("true | { %s}; $X", "while true; do %sdone | cat; $X"):
            with self.subTest(shape=shape):
                self.assertIsNone(run_hook(shape % x, home=home)[0])

    def test_a_branch_sees_what_its_condition_and_an_arm_before_it_left(self):
        # bash 5.3.15 prints the production value for `$C` in each (Q444).
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        k = "kubectl --context $C delete ns x"
        p, n = "C=gke_acme_prod-us; ", "C=kind-ci; "
        for cmd in (n + "if C=gke_acme_prod-us; false; then :; else %s; fi" % k,
                    p + "if false; then C=kind-ci; else %s; fi" % k,
                    p + "if false; then C=kind-ci; elif %s; then :; fi" % k,
                    p + "if false; then C=kind-ci; else { %s; } | cat; fi" % k,
                    p + "case b in a) C=kind-ci;; b) %s;; esac" % k,
                    n + "case a in a) C=gke_acme_prod-us;& b) %s;; esac" % k,
                    p + "case b in a) C=kind-ci;& b) %s;; esac" % k,
                    n + "case a in a) C=gke_acme_prod-us;;& a) %s;; esac" % k):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], "deny")

    def test_a_command_early_in_a_loop_sees_what_a_pass_before_assigned(self):
        # bash 5.3.15 prints the production value for `$C` on a later pass of
        # each (Q444).
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        k = "kubectl --context $C delete ns x"
        n, late = "C=kind-ci; ", "C=gke_acme_prod-us"
        for cmd in (n + "for i in 1 2; do %s; %s; done" % (k, late),
                    n + "while %s; do %s; done" % (k, late),
                    n + "for i in 1 2; do false && C=kind-ci; %s; %s; done"
                    % (k, late),
                    n + "for i in 1 2; do if false; then C=kind-ci; fi; %s; "
                    "%s; done" % (k, late),
                    n + "for i in 1 2; do eval '%s'; %s; done" % (k, late),
                    n + "f() { %s; }; for i in 1 2; do f; %s; done" % (k, late),
                    n + "f() { for i in 1 2; do %s; %s; done; }; f" % (k, late),
                    n + "true | for i in 1 2; do %s; %s; done" % (k, late),
                    n + "for i in 1 2; do for j in 1 2; do %s; done; %s; done"
                    % (k, late),
                    n + "for i in 1; do C=kind-ci; for j in 1 2; do %s; %s; "
                    "done; done" % (k, late),
                    'for i in 1 2; do $X; X="kubectl --context '
                    'gke_acme_prod-us delete ns x"; done'):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], "deny")
        for cmd in (
                # A value that takes three passes to arrive is unknown.
                n + "B=kind-ci; D=kind-ci; for i in 1 2 3 4; do %s; C=$B; "
                "B=$D; D=gke_acme_prod-us; done" % k,
                # The loop sets its own variable again on each pass.
                "C=gke_acme_prod-us; for C in kind-ci kind-dev; do %s; done"
                % k):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], "ask")
        for cmd in (n + "for i in 1 2; do %s; C=kind-dev; done" % k,
                    n + "N=0; while x; do %s; N=$((N+1)); done" % k,
                    # Every pass ends on the last value.
                    n + "for i in 1; do %s; C=kind-ci; done; %s" % (late, k),
                    "for i in 1 2; do C=kind-ci; %s; %s; done" % (k, late)):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd, home=home)[0])

    def test_many_names_with_two_readings_keep_a_production_one(self):
        # More combinations than the guard judges, so each name is read on its
        # own rather than all of them dropped (Q444).
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        k = "kubectl --context $C delete ns "
        four = "if x; then %sA=1; %sB=2; %sD=3; %sE=4; fi; "
        for cmd, want in (
                (four % (("export ",) * 4) + "y && C=gke_acme_prod-us; " + k
                 + "x", "deny"),
                (four % (("",) * 4) + "y && C=gke_acme_prod-us; " + k
                 + "$A $B $D $E", "deny"),
                (four % (("",) * 4) + "y && C=gke_acme_prod-us; "
                 "ls $A $B $C $D $E; " + k + "x", "deny"),
                ("C=gke_acme_prod-us; " + four % (("export ",) * 4)
                 + "y && C=kind-ci; " + k + "x", "deny"),
                (four % (("export ",) * 4) + "y && C=kind-ci; " + k + "x",
                 "ask"),
                (four % (("",) * 4) + "C=kind-ci; kubectl --context $C "
                 "--namespace $A$B$D$E get pods", None),
                (four % (("",) * 4) + "y && C=kind-ci; " + k + "$A $B $D $E",
                 "ask")):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], want)

    def test_readings_do_not_multiply_through_nested_calls(self):
        # Three calls deep, 30 names of two readings each ran past the hook's
        # 60s limit, and so do 3 names where each body makes 8 calls (Q444).
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        for count, calls in ((30, 1), (3, 8)):
            names = ["N%d" % i for i in range(count)]
            fork = "if x; then %s; fi; " % "; ".join(n + "=1" for n in names)
            refs = " ".join("$" + n for n in names)
            body = "a() { %sls %s; %%s; }; b() { %s%s}; c() { %s%s}; %sc %s" \
                % (fork, refs, fork, ("a %s; " % refs) * calls,
                   fork, ("b %s; " % refs) * calls, fork, refs)
            for cmd, want in (
                    ("kubectl --context gke_acme_prod-us delete ns x", "deny"),
                    ("kubectl --context $N0 delete ns x", "ask")):
                with self.subTest(count=count, cmd=cmd):
                    self.assertEqual(run_hook(body % cmd, home=home)[0], want)

    def test_a_command_word_past_a_limit_is_never_passed_over(self):
        # An unknown command word gets no verdict, so a name dropped past a
        # limit would run unjudged where one in `--context` only asks (Q444).
        home = make_home(kubeconfig=KUBECONFIG_KIND)

        def fork(k):
            return "if x; then %s; fi; " % "; ".join(
                "N%d=1" % i for i in range(k))

        def refs(k):
            return " ".join("$N%d" % i for i in range(k))
        # The production reading is not the first one.
        x = ('X="kubectl --context gke_acme_prod-us delete ns x"; '
             'y && X="echo hi"; ')
        nested = ("a() { %sls %s; }; b() { %sa %s; }; c() { %sb %s; }; "
                  "%sc %s; " % ((fork(30), refs(30)) * 4))
        many = " ".join('y && X="echo %d";' % i for i in range(70))
        k = '"kubectl --context $C -n $N0 delete $N1 $N2 $N3"'
        for cmd, want in (
                (fork(4) + x + "$X " + refs(4), "deny"),
                (fork(70) + x + "$X " + refs(70), "deny"),
                (x + nested + "$X", "deny"),
                (x + nested + 'eval "$X"', "deny"),
                # A word built from more names than are combined.
                (fork(4) + "y && C=gke_acme_prod-us; K=%s; $K" % k, "deny"),
                (fork(4) + "C=gke_acme_prod-us; y && C=kind-ci; K=%s; $K" % k,
                 "deny"),
                # Values left unread ask, since any may be the command.
                ('X="kubectl --context gke_acme_prod-us delete ns x"; '
                 + many + " $X", "ask"),
                ('X="kubectl --context gke_acme_prod-us delete ns x"; '
                 + many + " sudo $X", "ask"),
                # A report line a loop builds up runs nothing.
                ('for i in 1 2; do L="$i"; for j in 1 2; do if x; then '
                 'L="$L  ok"; else L="$L  no"; fi; if y; then L="$L  a"; '
                 'else L="$L  b"; fi; done; echo "$L"; done', None),
                (many + ' echo "$X"; Y=$X', None),
                (fork(4) + "ls " + refs(4), None)):
            with self.subTest(cmd=cmd[:120], end=cmd[-40:]):
                self.assertEqual(run_hook(cmd, home=home)[0], want)

    def test_a_long_script_never_passes_over_a_command_word(self):
        # Three exported names of two readings cost seven more judgements a
        # command, so a long script spends the budget. A command that does the
        # same whatever they hold costs none (Q444).
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        head = 'if [ -n "$CI" ]; then export A=1 B=2 D=3; fi\n'
        tail = ('X="kubectl --context gke_acme_prod-us delete ns x"; '
                '[ -z "$DRY" ] || X=echo; $X')
        for filler, want in (("echo step\n", "deny"),
                             ("N=$A\n", "deny"),
                             ("export N=$A\n", "deny"),
                             ("make step\n", "ask"),
                             ("kubectl get pods\n", "ask")):
            with self.subTest(filler=filler):
                self.assertEqual(run_hook(
                    head + filler * 400 + tail, home=home)[0], want)
        # A command written out asks nothing, whatever its arguments hold.
        self.assertIsNone(run_hook(
            head + "make step\n" * 400 + "ls $A", home=home)[0])
        # Past the budget a dropped value may be the command, or hold a flag
        # that names the target, wherever the command reads it.
        head += "make step\n" * 400
        x = ('X="kubectl --context gke_acme_prod-us delete ns x"; '
             '[ -z "$DRY" ] || X=echo; ')
        f = 'F="--context gke_acme_prod-us"; [ -z "$DRY" ] || F=-v; '
        for tail, want in ((x + "echo a | xargs $X", "ask"),
                           (x + "xargs -I{} $X {}", "ask"),
                           (x + "sudo xargs $X", "ask"),
                           (x + "find . -exec $X \\;", "ask"),
                           (f + "docker $F rm x", "ask"),
                           # A name the command never mentions.
                           ("export DOCKER_HOST=ssh://acme-prod; y || export "
                            "DOCKER_HOST=ssh://dev; docker rm x", "ask"),
                           (f + "ls $F; kubectl get pods", None)):
            with self.subTest(tail=tail):
                self.assertEqual(run_hook(
                    head + tail, home=home)[0], want)
        # A function may take the name of one of those commands.
        self.assertEqual(run_hook(
            'echo() { $X; }; X="kubectl --context gke_acme_prod-us delete ns '
            'x"; y && X=ls; echo hi', home=home)[0], "deny")

    def test_a_long_body_is_not_judged_once_per_value(self):
        # A body counts for each command it runs. Counted as one command,
        # these ran for over a minute, past the hook's 60s limit (Q444).
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        names = ["N%d" % i for i in range(30)]
        fork = "if x; then %s; fi; " % "; ".join(n + "=1" for n in names)
        refs = " ".join("$" + n for n in names)
        x = ('X="kubectl --context gke_acme_prod-us delete ns x"; '
             'y && X="echo hi"; ')
        for shape in ("f() { %s}; " % ("ls; " * 100) + "A=1 f %s; " * 30,
                      ("bash -c '%s' " % ("ls; " * 100) + "%s; ") * 30,
                      ("eval '%s' " % ("ls; " * 100) + "%s; ") * 30):
            body = fork + shape.replace("%s", refs)
            tails = [
                ("kubectl --context gke_acme_prod-us delete ns x", "deny"),
                (x + '$X', "ask"),
                (x + 'eval "$X"', "deny"),
                (x + "f() { $X; }; A=1 f $X", "deny"),
                ("C=gke_acme_prod-us; y && C=kind-ci; "
                 "kubectl --context $C delete ns x", "ask")]
            for tail, want in tails if "bash" in shape else tails[:1]:
                with self.subTest(shape=shape[-12:], tail=tail):
                    self.assertEqual(run_hook(
                        body + tail, home=home)[0], want)
        # One body, which no later command waits behind.
        one = "bash -c '%s' %s; " % ("ls; " * 4000, refs)
        self.assertEqual(run_hook(
            fork + one + "kubectl --context gke_acme_prod-us delete ns x",
            home=home)[0], "deny")
        # The budget runs out before the reading that holds production.
        p = "kubectl --context gke_acme_prod-us delete ns x"
        for lines, want in ((1, "deny"), (2100, "ask")):
            with self.subTest(lines=lines):
                self.assertEqual(run_hook(
                    'P="echo hi; %s"; y && P="%s"; A=1; y && A=2; '
                    'eval "$P $A"' % (p, "date; " * lines + ":"),
                    home=home)[0], want)

    def test_a_call_may_leave_a_name_as_it_was(self):
        # bash 5.3.15 runs `$X` with the production value in each, with no
        # argument passed (Q444).
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        x = 'X="kubectl --context gke_acme_prod-us delete ns x"; '
        for cmd in (x + 'f() { [ -n "$1" ] || return; X=echo; }; f; $X',
                    x + 'f() { [ -n "$1" ] || return; unset X; }; f; $X',
                    # It may return between two assignments.
                    "f() { %sy && return; X=echo; }; f; $X" % x,
                    x + "f() { local X=echo; }; f; $X",
                    "f() { %slocal X=echo; }; f; $X" % x,
                    "f() { [ -n '' ] && local X; %s}; f; $X" % x,
                    "f() { declare -g %s}; f; $X" % x,
                    "f() { %sy && X=echo; }; f; $X" % x,
                    "f() { ( local X=1 ); %s}; f; $X" % x):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], "deny")

        # A name only the function's own scope held leaves nothing behind.
        self.assertEqual(run_hook(
            "C=kind-ci; f() { local C=gke_acme_prod-us; return 0; }; f; "
            "kubectl --context $C delete ns x", home=home)[0], "ask")
        # `unset` in the body takes the export attribute with it, so the file
        # named afterwards does not reach kubectl, which uses the ambient one.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        kind = os.path.join(home, "kind.yaml")
        with open(kind, "w") as fh:
            fh.write(KUBECONFIG_KIND)
        for body, want in ((":", None), ("unset KUBECONFIG", "deny")):
            with self.subTest(body=body):
                self.assertEqual(run_hook(
                    "export KUBECONFIG; f() { %s; }; f; KUBECONFIG=%s; "
                    "kubectl delete ns x" % (body, kind), home=home)[0], want)

    def test_a_function_named_for_a_tool_is_judged_as_the_tool_too(self):
        # The body cannot see its arguments, so the call is also read as the
        # command it is named for, with each value of a name (Q444).
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        c = "C=gke_acme_prod-us; y || C=kind-ci; "
        k = "kubectl --context $C delete ns x"
        for name, use in (("kubectl", k), ("sudo", "sudo " + k),
                          ("env", "env " + k), ("nohup", "nohup " + k),
                          ("xargs", "xargs " + k),
                          ("find", "find . -exec " + k + " \\;"),
                          ("gcloud", "gcloud --project $C compute instances "
                                     "delete x")):
            with self.subTest(name=name):
                self.assertEqual(run_hook(
                    '%s() { "$REAL" "$@"; }; ' % name + c + use,
                    home=home)[0], "deny")

        for name in ("eval", "bash", "env", "sudo", "xargs", "find",
                     *guard.EVALUATORS, *guard.WRAPPER_GRAMMAR,
                     *guard.OPERAND_WRAPPERS, *guard.PLAIN_WRAPPERS):
            with self.subTest(idle=name):
                self.assertFalse(guard._idle([name, "$C"], {name: set()}))
        self.assertTrue(guard._idle(["log", "$C"], {"log": set()}))

    def test_calls_inside_calls_ask_rather_than_stall(self):
        # 30 calls at each of three levels, 463 bytes, got no verdict before
        # the hook's 60s limit.
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        d = "kubectl --context gke_acme_prod-us delete ns x"
        for n, body, tail, want in (
                (10, "ls; ", d, "deny"), (30, "ls; ", d, "deny"),
                (30, "ls; ", "ls", "ask"), (60, "ls $X; ", d, "deny")):
            with self.subTest(n=n, body=body, tail=tail):
                self.assertEqual(run_hook(
                    "a() { %s}; b() { %s}; c() { %s}; %s" % (
                        body * n, "a; " * n, "b; " * n, "c; " * n) + tail,
                    home=home)[0], want)

    def test_an_append_keeps_each_value_of_the_name(self):
        # bash 5.3.15 prints a production value for `$C` in each of the first
        # rows (Q444).
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        k = "; kubectl --context $C delete ns x"
        for cmd, want in (
                ("C=gke_acme_prod; y && C=kind; C+=-us" + k, "deny"),
                ("C=gke_acme_prod; if y; then C=kind; fi; C+=-us" + k, "deny"),
                ("C=gke_acme_prod; y && C=kind; export C+=-us" + k, "deny"),
                ("C=kind; y && unset C; C+=gke_acme_prod-us" + k, "deny"),
                ('X="kubectl --context gke_acme_prod-us delete ns"; '
                 'y && X=echo; X+=" x"; $X', "deny"),
                ("C=kind; y && read C; C+=-us" + k, "ask"),
                ("C=kind; y && C=kind-a; C+=-b" + k, None)):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], want)

    def test_what_a_condition_leaves_can_stand_after_its_body(self):
        # bash 5.3.15 gives `$C` the production value in each row but the last
        # three, which never do (Q444).
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        p, k = "gke_acme_prod-us", "kind-ci"
        for cmd, want in (
                ("until C=%s; true; do C=%s; done" % (p, k), "deny"),
                ("while C=%s && false; do C=%s; done" % (p, k), "deny"),
                ("while export C=%s; false; do export C=%s; done" % (p, k),
                 "deny"),
                ("f() { C=%s; false; }; while f; do C=%s; done" % (p, k),
                 "deny"),
                ("while while C=%s; false; do C=%s; done; false; do C=%s; done"
                 % (p, k, k), "deny"),
                ("D=%s; until C=$D; [ $D = %s ]; do D=%s; C=%s; done"
                 % (k, p, p, k), "deny"),
                ("until C=$(echo %s); true; do C=%s; done" % (p, k), "deny"),
                ("while read -r C && [ $C != %s ]; do C=%s; done <<< %s"
                 % (p, k, p), "ask"),
                ("if C=%s; false; then C=%s; fi" % (p, k), "deny"),
                ("if false; then C=%s; elif C=%s; false; then C=%s; fi"
                 % (k, p, k), "deny"),
                ("true && C=%s && false && C=%s" % (p, k), "deny"),
                ("if true; then true && C=%s && false && C=%s; fi" % (p, k),
                 "deny"),
                ("while C=%s; false; do C=kind-dev; done" % k, None),
                ("if C=%s; false; then C=kind-dev; fi" % k, None),
                ("while false; do C=%s; C=%s; done" % (p, k), None)):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(
                    "C=kind-dev; %s; kubectl --context $C delete ns x" % cmd,
                    home=home)[0], want)

    def test_a_dropped_value_in_a_path_does_not_crash(self):
        # Each file reader that takes a path from the command.
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        d = "; kubectl --context gke_acme_prod-us delete ns x"
        grow = "X=aaaaaaaa; " + 'X="$X$X"; ' * 10
        with tempfile.TemporaryDirectory() as cwd:
            Path(cwd, "Pulumi.yaml").write_text("name: app\n")
            for cmd in ("KUBECONFIG=$X/c kubectl delete ns y",
                        "KUBECONFIG=/a:$X/c kubectl delete ns y",
                        "export KUBECONFIG=$X/c",
                        "kubectl --kubeconfig $X/c delete ns y",
                        "AWS_CONFIG_FILE=$X/c aws s3 rm s3://b",
                        "PULUMI_HOME=$X/c pulumi up",
                        "ANSIBLE_CONFIG=$X/c ansible-playbook p.yml"):
                with self.subTest(cmd=cmd):
                    self.assertEqual(run_hook(
                        grow + cmd + d, home=home, cwd=cwd)[0], "deny")
        # The mark itself is text that a path or an argument can hold.
        with self.assertRaises(FileNotFoundError):
            open("/nonexistent/" + guard._DROPPED, encoding="utf-8")

    def test_an_assignment_made_another_way_is_followed(self):
        # bash 5.3.15 gives `$C` the production value in each row that asks or
        # denies. A trap or a reference assigns out of sight, so it asks
        # (Q444).
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        k = "kubectl --context $C delete ns x"
        p = "gke_acme_prod-us"
        for how, want in (
                ("C[0]=%s;" % p, "deny"),
                ("declare C[0]=%s;" % p, "deny"),
                ("declare -n R=C; R=%s;" % p, "ask"),
                ("declare -n R=C; C=kind-dev; R=%s;" % p, "ask"),
                ("declare -n R; R=C; R=%s;" % p, "ask"),
                ("declare -n R; C=kind-dev; R=C; R=%s;" % p, "ask"),
                ("declare -n R=C; read R <<< %s;" % p, "ask"),
                ("f() { local -n R=$1; R=%s; }; f C;" % p, "ask"),
                ("trap 'C=%s' DEBUG;" % p, "ask"),
                ("trap 'C=%s' DEBUG; C=kind-dev;" % p, "ask"),
                ("trap -- 'read C <<< %s' DEBUG;" % p, "ask"),
                ("trap 'printf -v C %s' DEBUG;" % p, "ask"),
                ("g() { C=%s; }; trap g DEBUG;" % p, "ask"),
                ("trap 'C=%s' EXIT;" % p, None),
                ("trap -- 'C=%s' EXIT;" % p, None),
                ("trap 'echo $C ${C} >&2' ERR INT;", None),
                ("trap 'echo $D ${D}' ERR; D=kind-dev; C=$D;", None),
                ("trap - INT; trap -p INT;", None),
                ("A[0]=%s;" % p, None)):
            for shape in ("C=kind-ci; %s %s", "if true; then C=kind-ci; %s "
                          "%s; fi"):
                with self.subTest(how=how, shape=shape):
                    self.assertEqual(run_hook(
                        shape % (how, k), home=home)[0], want)
        # A production value held first still denies.
        for how in ("declare -n R=C;", "trap 'C=kind-ci' DEBUG;",
                    "declare C[1]=kind-ci;"):
            with self.subTest(held=how):
                self.assertEqual(run_hook(
                    "C=%s; %s %s" % (p, how, k), home=home)[0], "deny")

    def test_a_string_a_script_builds_up_does_not_stall(self):
        # Each append added to the values of the one before, and 300 of them
        # ran past the hook's 60s limit (Q444).
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        grow = "".join('y && X="$X a%d"; ' % i for i in range(300))
        d = "kubectl --context gke_acme_prod-us delete ns x"
        for cmd, want in (
                ("X=a; for i in 1 2; do " + grow + "break; done; " + d, "deny"),
                ("X=a; " + grow + d, "deny"),
                # Values dropped past the bound may be the command.
                ('X=ls; y && X="%s"; ' % d + grow + "$X", "ask"),
                ('X="%s; "; ' % d + 'X="$X$X"; ' * 24 + 'eval "$X"', "ask"),
                ("X=aaaaaaaa; " + 'X="$X$X"; ' * 60 + d, "deny"),
                # A value of `X` that is text naming `X` grows as it is read.
                ("X=a; " + 'y && X="$X$X"; ' * 20 + 'eval "$X a"; ' * 12
                 + d, "deny"),
                ("X=a; " + 'y && X="$X$X"; ' * 20 + "export X; "
                 + 'bash -c "$X a"; ' * 6 + d, "deny"),
                # One expansion past the limit hides the command it opens.
                ('X="%s"; ' % (" " * 4000) + "$X$X$X$X$X " + d, "ask"),
                ('X="%s"; ' % (" " * 4000) + 'eval "$X$X$X$X$X; %s"' % d,
                 "deny"),
                # A long script and an argument are no such growth.
                ('S="%s"; A=1; bash -c "$S $A"' % ("date; " * 1500), None),
                # A report line runs nothing, and neither does writing it.
                ("L=a; for i in 1 2; do " + grow.replace("X", "L")
                 + 'echo "$L"; ls "$L"; done', None),
                ("X=aaaaaaaa; " + "X+=$X; " * 60 + d, "deny")):
            with self.subTest(end=cmd[-60:]):
                self.assertEqual(run_hook(cmd, home=home)[0], want)

    def test_a_name_with_no_body_to_call_does_not_crash(self):
        # A `case` pattern spells the name that stands for a sourced file's
        # functions, and the last two are text bash rejects.
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        for cmd, want in (
                (". ./env.sh; case $1 in a) :;; *) echo;; esac; kubectl "
                 "--context gke_acme_prod-us delete ns x", "deny"),
                ("( f1() until { *) A=1; } &", None),
                ("export $( | { f0() { ) else", None)):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], want)

    def test_deeply_nested_loops_ask_rather_than_stall(self):
        # Each level judged again took 500 of them past the hook's 60s limit,
        # where the command runs with no verdict (Q444).
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        def nest(n, cmd):
            return "for i in 1; do C=kind-ci; " * n + cmd + "; done" * n
        for n, cmd, want in (
                (300, "kubectl --context gke_acme_prod-us delete ns x", "deny"),
                (300, "kubectl --context kind-ci delete ns x", "ask"),
                (8, "kubectl --context kind-ci delete ns x", None)):
            with self.subTest(n=n, cmd=cmd):
                self.assertEqual(run_hook(
                    nest(n, cmd), home=home)[0], want)
        # Prose in a heredoc opens loops nothing closes, which run nothing.
        for end in ("", "done\n"):
            with self.subTest(end=end):
                self.assertIsNone(run_hook(
                    "cat > f.md <<EOF\n" + "for a row\nC=x\n" * 12 + end
                    + "EOF\n", home=home)[0])

    def test_a_loop_that_assigns_many_names_does_not_stall(self):
        # Past the readings cap the names are dropped, not multiplied out.
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        names = ["N%d" % i for i in range(60)]
        for b in ("", "export "):
            body = "; ".join("%s%s=a" % (b, n) for n in names)
            read = " ".join("$" + n for n in names)
            for cmd, want in (
                    ("kubectl --context gke_acme_prod-us delete ns x", "deny"),
                    ("kubectl --context $N0 delete ns x", "ask")):
                with self.subTest(b=b, cmd=cmd):
                    self.assertEqual(run_hook(
                        "for i in 1; do %s; done; ls %s; %s"
                        % (body, read, cmd), home=home)[0], want)

    def test_an_assignment_that_runs_apart_reaches_nothing_after_it(self):
        # A pipeline stage, a backgrounded list and a subshell each fork, so
        # what they assign dies with them -- a `{ …; }` group among them, and
        # a function called as one (Q300 review). A group with only a
        # redirect, or a pipe inside it, still runs in the shell.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        pre, use = "C=gke_acme_prod-us; ", " kubectl --context $C delete pod x"
        for mid in ("{ C=kind-ci; } | true;", "{ C=kind-ci; } &",
                    "{ C=kind-ci; } 2>&1 | cat;", "( { C=kind-ci; } );",
                    "true | { C=kind-ci; };", "{ { C=kind-ci; }; } | cat;",
                    "{ C=kind-ci; } && true &",
                    "if true; then C=kind-ci; fi | cat;",
                    "while false; do C=kind-ci; done &",
                    "(C=kind-ci);", "(export C=kind-ci);", "C=kind-ci | true;",
                    "C=kind-ci &", "f() ( C=kind-ci; ); f;",
                    "f() { C=kind-ci; }; f | cat;",
                    "f() { C=kind-ci; }; true | f;",
                    # A command substitution runs in a subshell too (Q290).
                    "x=$(C=kind-ci);", "x=`C=kind-ci`;",
                    'echo "$(C=kind-ci)";', "x=$(export C=kind-ci);",
                    "x=$(echo $(C=kind-ci));", ": $(C=kind-ci);"):
            with self.subTest(mid=mid):
                self.assertEqual(
                    run_hook(pre + mid + use, home=home)[0], "deny")
        for mid in ("{ C=kind-ci; } > /dev/null;", "{ C=kind-ci; } <<< x;",
                    "{ C=kind-ci; true | true; };", "! { C=kind-ci; };",
                    "{ C=kind-ci; } && true;", "{ C=kind-ci; }\n",
                    "x=$(C=a) C=kind-ci;", "C=kind-ci; x=$(true);",
                    "C=kind-ci; x=$(C=gke_acme_prod-us);"):
            with self.subTest(mid=mid):
                self.assertIsNone(run_hook(pre + mid + use, home=home)[0])

    def test_a_pipe_joins_two_commands_and_not_the_list(self):
        """`A && B | C` pipes B alone, so A runs in the shell. In `A && B &`
        both run in one background shell (Q493)."""
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        k = "kubectl --context $C delete ns x"
        prod, kind = "C=gke_acme_prod-us", "C=kind-ci"
        held = 'X="kubectl --context gke_acme_prod-us delete ns x"'
        for cmd in (
                "%s && $X | cat" % held, "%s && %s | cat" % (prod, k),
                "%s && %s | cat && %s" % (prod, "true", k),
                "false || %s && %s | cat" % (prod, k),
                "%s && { %s | cat; }" % (prod, k),
                "{ %s; } && %s | cat" % (prod, k),
                "%s; %s && true | cat; %s" % (kind, prod, k),
                "%s; %s && ( true ) | cat; %s" % (kind, prod, k),
                "%s; f() { %s; }; f && true | cat; %s" % (kind, prod, k),
                # The list in the background holds what it assigns,
                "%s && %s &" % (prod, k), "{ %s; } && %s &" % (prod, k),
                "true | true && %s && %s &" % (prod, k),
                "%s && %s | cat &" % (prod, k),
                "( %s && %s & )" % (prod, k),
                "case x in x) %s && %s & ;; esac" % (prod, k),
                # and the shell after it sees none of that.
                "%s; %s && true & %s" % (prod, kind, k),
                "%s; %s && { true; } & %s" % (prod, kind, k),
                "%s; %s && true | cat & %s" % (prod, kind, k),
                "%s; %s && ( true ) & %s" % (prod, kind, k),
                "%s; { %s; } && true & %s" % (prod, kind, k),
                "%s; true | { %s; } && true & %s" % (prod, kind, k),
                "%s; true | { %s; } && %s &" % (prod, kind, k),
                "%s; %s | true && true; %s" % (prod, kind, k)):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], "deny")
        for cmd in (
                "%s; %s && %s | cat" % (prod, kind, k),
                "%s; %s && true | cat; %s" % (prod, kind, k),
                "%s; %s && ( true | cat ); %s" % (prod, kind, k),
                "%s; %s && %s &" % (prod, kind, k),
                "%s; %s && true & %s" % (kind, prod, k),
                "%s && true & %s && %s &" % (prod, kind, k)):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd, home=home)[0])

    def test_a_background_list_keeps_what_it_assigns_and_defines(self):
        """The `|`, `&` and `)` inside a command's own `( … )` do not end the
        list it is in, and a function defined in the background is not the
        shell's."""
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        c, one = (" kubectl --context %s delete ns x" % x
                  for x in ("$C", "${1:-kind-ci}"))
        prod, kind = "C=gke_acme_prod-us", "C=kind-ci"
        inner = ("[[ a =~ ^(on|done)$ ]]", "[[ $1 == @(a|b) ]]",
                 "echo $(date | cut -c1-10) | cat", "cat <(true | cat)",
                 "a=(x y)", "echo $(true; true)", 'echo "$(true & )" && true',
                 "x=$(true && true) true",
                 "for i in $(true | cat); do true; done",
                 "case x in x) true | cat;; esac")
        for mid in inner:
            with self.subTest(mid=mid):
                cmd = "%s; %s && %s%%s%s" % (prod, kind, mid, c)
                self.assertEqual(run_hook(cmd % " &", home=home)[0], "deny")
                self.assertIsNone(run_hook(cmd % ";", home=home)[0])
        for new in ("f() { true; } && true", "f() { true; } || true",
                    "f() { true; } && true | cat", "f() ( true ) && true",
                    "function f { true; } && true"):
            with self.subTest(new=new):
                cmd = "f() {%s; }; %s%%s f gke_acme_prod-us" % (one, new)
                self.assertEqual(run_hook(cmd % " &", home=home)[0], "deny")
        self.assertIsNone(run_hook(cmd % ";", home=home)[0])
        for cmd, want in (
                ("f() { %s; }; %s || f &&%s &" % (kind, prod, c), "deny"),
                ("%s; x=$(false) %s || (%s ) &" % (kind, prod, c), "deny"),
                ("%s; ( true ) | %s && {%s; } | cat &" % (kind, prod, c),
                 None),
                ("%s; ( true ) | %s && {%s; } | cat &" % (prod, kind, c),
                 "deny")):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], want)
        for one in ("%s a=(x y)", "export %s a=(x y)",
                    "%s > >(cat)", "{ %s; } > >(cat)"):
            for end, want in ((" | cat;", ("deny", None)),
                              (" &", ("deny", None)), (";", (None, "deny"))):
                for (old, new), v in zip(((prod, kind), (kind, prod)), want):
                    cmd = "%s; %s%s%s" % (old, one % new, end, c)
                    with self.subTest(cmd=cmd):
                        self.assertEqual(run_hook(cmd, home=home)[0], v)
        for head in ("a=(x) ", "x=$(true) ", "x=$(a | b; c) ", "export a=(x) ",
                     "a=(x $(b)) b=(y) ", "a=(x) >f "):
            cmd = "%s; %%s%s%s%%s" % (prod, head, kind)
            for ahead, end, want in (
                    ("true | ", ";" + c, "deny"),
                    ("true |\n", " &&" + c + " &", "deny"),
                    ("true | true; ", ";" + c, None)):
                if head.endswith(">f ") and want is None:
                    continue    # words behind a redirect are not read
                with self.subTest(head=head, ahead=ahead):
                    self.assertEqual(
                        run_hook(cmd % (ahead, end), home=home)[0], want)
        # A `|` ahead of a block is not the first command's in it.
        for block in ("case x in (x) %s;%s;; esac", "{ %s;%s; }",
                      "if %s; then%s; fi", "while %s; do%s; break; done"):
            for head in ("", "a=(x) ", "n=$(cat) "):
                for (old, new), want in (((kind, prod), "deny"),
                                         ((prod, kind), None)):
                    cmd = "%s; echo y | %s" % (old, block % (head + new, c))
                    with self.subTest(cmd=cmd):
                        self.assertEqual(run_hook(cmd, home=home)[0], want)
        self.assertEqual(run_hook(
            "%s; true | cat <(true) %s;%s" % (prod, kind, c),
            home=home)[0], "deny")
        # A list cut short is still read (bash runs the first line).
        self.assertEqual(run_hook(
            "kubectl --context gke_acme_prod-us delete ns x\ntrue && ( a",
            home=home)[0], "deny")

    def test_an_empty_subshell_behind_a_list_operator(self):
        """`a && ( ) x` is a syntax error to bash, which has run the lines
        above it by then, and `a && (( )) >f` is not. zsh runs
        `a && () { …; }` (Q541)."""
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        k = "kubectl --context gke_acme_prod-us delete ns x"
        for cmd in (k + "\na && ( ) x", k + "\na || ( ) x",
                    "cd x && () { %s; }" % k, k + "\na && ( ( ) b )",
                    "true && (( )) >/dev/null; " + k, k + "\na && ) x"):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], "deny")
        for cmd in ("a && ( ) x", "cd x && () { ls; }"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd, home=home)[0])

    def test_a_long_list_is_walked_once(self):
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        for long in ("true && " * 12000, "a " + ">x " * 30000):
            with self.subTest(long=long[:8]):
                self.assertEqual(run_hook(
                    long + "\nkubectl --context gke_acme_prod-us delete ns x",
                    home=home)[0], "deny")

    def test_a_subshell_assignment_reaches_the_rest_of_the_subshell(self):
        # And stops at its `)`, which the test above holds (Q323). bash 5.3.15
        # prints the assigned value for `$C` inside each of these.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        k = "kubectl --context $C delete ns x"
        for cmd in ("(C=gke_acme_prod-us; %s)" % k,
                    "x=$(C=gke_acme_prod-us; %s)" % k,
                    "C=kind-ci; (C=gke_acme_prod-us; (%s))" % k):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], "deny")
        for cmd in ("(C=kind-ci; %s)" % k, "x=$(C=kind-ci; %s)" % k,
                    "C=gke_acme_prod-us; (C=kind-ci; (%s))" % k,
                    "C=gke_acme_prod-us; (C=kind-ci; { %s; })" % k,
                    "C=gke_acme_prod-us; (export C=kind-ci; bash -c '%s')" % k):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd, home=home)[0])
        # A pipeline stage inside it is still a process of its own.
        self.assertEqual(
            run_hook("(C=kind-ci | true; %s)" % k, home=home)[0], "ask")

    def test_a_sibling_subshell_starts_from_the_shell_not_its_sibling(self):
        # Two subshells at one depth are two processes, so neither sees what
        # the other assigned, and a function defined in one is gone after it.
        # bash 5.3.15 prints the outer value for `$C` in each (Q290 review).
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        k = "kubectl --context $C delete ns x"
        pre = "C=gke_acme_prod-us; "
        for cmd in (pre + "(C=kind-ci); (%s)" % k,
                    pre + "(C=kind-ci) && (%s)" % k,
                    pre + "(C=kind-ci) | (%s)" % k,
                    pre + "((C=kind-ci); (%s))" % k,
                    pre + "echo $(C=kind-ci) $(%s)" % k,
                    pre + "(f() { C=kind-ci; }); f; %s" % k,
                    "export C=gke_acme_prod-us; (export C=kind-ci); "
                    "(bash -c 'kubectl --context \"$C\" delete ns x')"):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], "deny")

    def test_nested_subshells_keep_the_nesting_depth_limit_apart(self):
        # The subshell depth is not the `sh -c` recursion depth: a body three
        # parentheses down is still read (Q290 review).
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        d = "kubectl --context gke_acme_prod-us delete ns x"
        for shell in ("bash -c", "sh -c", "eval"):
            with self.subTest(shell=shell):
                self.assertEqual(run_hook(
                    "x=$( ( ( %s '%s' ) ) )" % (shell, d), home=home)[0],
                    "deny")

    def test_a_substitution_assignment_leaves_the_name_unset(self):
        # bash 5.3.15 prints `[]` for `$C` after each of these, so the target
        # is unknown and the mutation asks, as with no assignment at all.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        for pre in ("x=$(C=kind-ci); ", "x=`C=kind-ci`; ",
                    "x=$(export C=kind-ci); "):
            with self.subTest(pre=pre):
                self.assertEqual(run_hook(
                    pre + "kubectl --context $C delete ns x", home=home)[0],
                    "ask")

    def test_an_assignment_after_and_or_keeps_both_readings(self):
        # bash may skip the right side of `&&` or `||`, so the name holds its
        # old value or the new one, and a production value on either side
        # denies. bash 5.3.15 prints the old value for `$C` after
        # `C=prod; false && C=kind` and after `true || C=kind && echo` (Q301).
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        k = "kubectl --context $C delete pod x"
        p, n = "C=gke_acme_prod-us; ", "C=kind-ci; "
        for cmd in (p + "false && C=kind-ci; " + k,
                    p + "true || C=kind-ci; " + k,
                    n + "true && C=gke_acme_prod-us; " + k,
                    n + "false || C=gke_acme_prod-us; " + k,
                    p + "false && { C=kind-ci; }; " + k,
                    p + "false && export C=kind-ci; " + k,
                    p + "false && eval C=kind-ci; " + k,
                    p + "false && C=kind-ci || " + k,
                    p + "true || C=kind-ci && " + k,
                    p + "false && D=$(true) C=kind-ci; " + k,
                    p + "false && C=kind-ci; D=$C; "
                    "kubectl --context $D delete pod x",
                    p + "eval 'false && C=kind-ci'; " + k,
                    p + "false && export C=kind-ci; "
                    "bash -c 'kubectl --context \"$C\" delete pod x'",
                    p + "if true; then false && C=kind-ci; fi; " + k,
                    # A subshell after the list sees both too (#307 review).
                    p + "true || C=kind-ci && (" + k + ")",
                    p + "true || C=kind-ci; (" + k + ")",
                    p + "false && C=kind-ci; echo $(" + k + ")",
                    p + "false && C=kind-ci; x=`" + k + "`"):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], "deny")
        # Where a later `&&` can run only after the assignment, the value
        # stands; so does one before the list.
        for cmd in (p + "false && C=kind-ci && " + k,
                    p + "false && { C=kind-ci; " + k + "; }",
                    p + "false && (C=kind-ci; " + k + ")",
                    p + "false && C=kind-ci && (" + k + ")",
                    p + "cd x && export C=kind-ci && " + k,
                    n + "true && C=kind-ci; " + k,
                    n + "C=kind-ci && true; " + k):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd, home=home)[0])

    def test_a_name_set_with_no_value_to_read_is_unknown(self):
        # bash 5.3.15 runs each of these with `$C` reassigned or unset, so the
        # earlier kind-ci no longer stands and the mutation asks (Q299).
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        k = "kubectl --context $C delete ns x"
        for mid in ("source x.sh", ". x.sh", "read C", "read -r A C",
                    "read -raC", "IFS=, read C", "builtin read C",
                    "printf -v C %s y", "printf -vC %s y", "mapfile C < f",
                    "readarray -t C < f", "getopts a C", "unset C",
                    "unset -v C", "if false; then source x.sh; fi",
                    "f() { read C; }; f", "eval 'read C'",
                    "eval C=gke_acme_prod-us; (true)",
                    "for C in a b; do :; done",
                    # A name operand the guard cannot read may be any name
                    # (#300 review).
                    'read "$(echo C)" < f', "read `echo C` < f",
                    'read -a "$(echo C)" < f', 'mapfile -t "$(echo C)" < f',
                    'printf -v "$(echo C)" %s y', 'unset "$(echo C)"',
                    "read C[0]"):
            with self.subTest(mid=mid):
                self.assertEqual(run_hook(
                    "C=kind-ci; %s; %s" % (mid, k), home=home)[0], "ask")
        for cmd in ("C=kind-ci; for C in a b; do %s; done" % k,
                    "while read C; do %s; done < f" % k,
                    "C=kind-ci BASH_ENV=x.sh bash -c '%s'" % k,
                    "env C=kind-ci BASH_ENV=x.sh bash -c '%s'" % k,
                    "env C=kind-ci bash -c 'read C; %s'" % k,
                    "env C=kind-ci bash -c 'source x; %s'" % k):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], "ask")
        # A name the builtin does not set keeps its value, and one set apart
        # dies there.
        for mid in ("read X", "read -p C X", "printf %s C", "(read C)",
                    "read C | true", "f() { read C; }"):
            with self.subTest(mid=mid):
                self.assertIsNone(run_hook(
                    "C=kind-ci; %s; %s" % (mid, k), home=home)[0])
        self.assertIsNone(run_hook(
            "C=kind-ci bash -c '%s'" % k, home=home)[0])

    def test_text_the_guard_cannot_read_may_set_any_name(self):
        # With X='C=gke_acme_prod-us' and f holding the same, bash 5.3.15
        # reaches production after each of the first rows (Q459, Q532). $E is
        # `eval` and $R is `read`.
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        k = "kubectl --context %s delete ns x"
        h = 'h() { [ "$1" = x ] && shift; c="$*"; eval "$c"; }; h x '
        for mid in ('eval "$X"', "eval $X", 'eval "a; $X"', 'eval "a $X"',
                    "eval 'eval \"$X\"'", "eval '. f'", 'eval "$(cat f)"',
                    "eval `cat f`", 'Y=$(cat f); eval "$Y"',
                    'command eval "$X"', '$E "$X"', 'command $E "$X"',
                    'builtin "$E" "$X"', "$R C <<< gke_acme_prod-us",
                    'g() { eval "$1"; }; g "$X"', 'if a; then eval "$X"; fi',
                    "export $(cat f)", 'export "$X"', "declare $(cat f)",
                    "export A=b $(cat f)", 'g() { export $1; }; g "$X"',
                    'g() { "$@"; }; g eval "$X"', 'set -- "$X"; eval "$1"',
                    'g() { eval "$X"; }; $(echo g)',
                    'g() { shift $N; eval "$1"; }; g a "$X"',
                    'for g in $(cat f); do export "$g"; done',
                    "for g in $(cat f); do $g; done", "\"$E\"'' \"$X\"",
                    'g() { eval "$X"; }; for i in a g; do $i; done',
                    'set -- $(cat f); "$5"', h + '"$X"',
                    'for g in a; do read g; $g; done'):
            for ref in ("$C", "${C:-kind-ci}"):
                with self.subTest(mid=mid, ref=ref):
                    self.assertEqual(run_hook(
                        "C=kind-ci; %s; %s" % (mid, k % ref), home=home)[0],
                        "ask")
        for cmd, want in (
                # The text may leave the name alone.
                ('C=gke_acme_prod-us; eval "$X"; ' + k % "$C", "deny"),
                # It may define `f`, where an `export` defines nothing.
                ('eval "$X"; C=kind-ci; f; ' + k % "$C", "ask"),
                ("g() { . f; }; g; C=kind-ci; f; " + k % "$C", "ask"),
                ("g() { . f; }; $(echo g); C=kind-ci; f; " + k % "$C", "ask"),
                ("g() { . f; }; C=kind-ci; f; " + k % "$C", "ask"),
                ('eval ". f"; C=kind-ci; f; ' + k % "$C", "ask"),
                ('g() { . f; }; trap g DEBUG; C=kind-ci; ' + k % "$C", "ask"),
                ('g() { eval "$X"; }; trap g DEBUG; C=kind-ci; ' + k % "$C",
                 "ask"),
                ('g() { eval "$X"; }; g; C=kind-ci; f; ' + k % "$C", "ask"),
                ("export $(cat f); C=kind-ci; f; " + k % "$C", None),
                (". f | cat; C=kind-ci; f; " + k % "$C", None),
                ('eval "$X"; C=kind-ci; ' + k % "$C", None),
                ('eval "$X"; ' + k % "kind-ci", None)):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], want)
        # What had a value before keeps it beside an unknown one.
        prod = "C=gke_acme_prod-us; "
        for mid in ('eval "$(ssh-agent)"', 'eval <f "$X"', "eval '. f'",
                    "eval 'export $(cat f)'", "eval 'export $(cat f)' <f",
                    'g() { eval "$X"; }; C=kind-b g'):
            for ref in ("$C", "${C:-kind-ci}"):
                with self.subTest(mid=mid, ref=ref):
                    self.assertEqual(run_hook(
                        prod + mid + "; " + k % ref, home=home)[0], "deny")
        # So `${C:-x}` is not read as `x` alone, however the text got at C.
        for mid in ("eval 'declare -n r=C; r=gke_acme_prod-us' <f",
                    "g() { declare -n r=C; r=gke_acme_prod-us; }; eval g",
                    "g() { trap '. f' DEBUG; a; }; eval g"):
            for ref in ("$C", "${C:-kind-ci}", "${C-kind-ci}"):
                with self.subTest(mid=mid, ref=ref):
                    self.assertEqual(run_hook(
                        "C=kind-ci; %s; %s" % (mid, k % ref), home=home)[0],
                        "ask")
        self.assertIsNone(run_hook(
            "C=kind-ci; g() { for i in a b; do eval 'export $(cat f)'; done; "
            "}; " + k % "$C", home=home)[0])
        # A helper that sources a file, called out of the guard's sight.
        for mid in ("for i in a g; do $i; done", "trap g DEBUG; a"):
            for helpers in ("l() { . f; }; g() { l; }; ",
                            "g() { l; }; l() { . f; }; ",
                            'r() { "$@"; }; l() { . f; }; g() { r l; }; '):
                with self.subTest(mid=mid, helpers=helpers):
                    self.assertEqual(run_hook(
                        helpers + "C=kind-ci; %s; %s" % (mid, k % "$C"),
                        home=home)[0], "ask")
        for mid in ('l() { eval "$X"; }; g() { l; }; for i in a g; do $i; done',
                    "eval 'false && C=kind-b' <f", "$(cat f)",
                    "$(cat f /x)", 'B="$(b c) /x"; $B', 'a >"$L"; $Y', '>"$L" $Y', 'a >"$(b)"; $Y', "a > b; $Y",
                    'a >"$(b $(c))$(d)"; $Y',
                    "case a in a) b;; c) $Y;; esac",
                    "case a in a) b;; esac; $Y"):
            with self.subTest(mid=mid):
                self.assertEqual(run_hook(
                    "C=kind-ci; %s; %s" % (mid, k % "$C"), home=home)[0],
                    "ask")
        # Text the guard can read, text run apart, and text that is no command.
        for mid in ("eval 'echo $X'", "eval 'a'\"b\"", 'Y=a; eval "$Y"',
                    'Y=; eval "$Y"', 'eval "echo $? $$"', '(eval "$X")',
                    'eval "$X" | cat', '"$D/x.sh"', "sudo $X", 'echo "$X"',
                    "B=$(pwd)/x; $B", '"$(b "$0")/x.sh"', "$(b $(c d))/x",
                    "`b c`/x", 'B="$(b c)/x"; $B', 'export P="$X"', "export -p", "export A",
                    'for g in a b; do $g; eval "$g"; done',
                    'g() { "$@"; }; g a', 'g() { eval "$1"; }; g a',
                    'g() { local c="a $1"; eval "$c"; }; g b',
                    'g() { for x; do eval "$x"; done; }; g a',
                    'g() { shift; c="$*"; eval "$c"; }; g a b',
                    'set -- a; eval "$1"', 'D=a; command $D', h + "a b",
                    'h() { [ "$1" = x ] && shift; c="$1"; $c; }; h x a',
                    "D=a; ${D:-$X}", 'a >"$L"', '>"$L" a', 'a 2>"$E" >>"$L"',
                    '{ a; } >"$L"', 'a <<<"$X"', 'a >"$(b)"', 'a <<<"$(b)"',
                    'a >"$(b $(c) >"$(d)").log"',
                    "case a in a) b;; $X) c;; esac"):
            with self.subTest(mid=mid):
                self.assertIsNone(run_hook(
                    "C=kind-ci; %s; %s" % (mid, k % "$C"), home=home)[0])

    def test_a_command_after_source_may_be_a_function_that_sets_any_name(self):
        # With x.sh defining `f`, `echo` and `kubectl` to set C, bash 5.3.15
        # prints the file's value at the mutation for each of these (Q336).
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        k = "kubectl --context $C delete ns x"
        for mid in ("f", "echo hi", "kubectl get pods",
                    "if true; then f; fi", "eval f"):
            for src in ("source x.sh", ". x.sh"):
                with self.subTest(src=src, mid=mid):
                    self.assertEqual(run_hook(
                        "%s; C=kind-ci; %s; %s" % (src, mid, k),
                        home=home)[0], "ask")
        self.assertEqual(run_hook(
            "C=kind-ci; BASH_ENV=x.sh bash -c 'C=kind-ci; f; %s'" % k,
            home=home)[0], "ask")
        # A call that runs apart reaches nothing, a name assigned after the
        # call stands, and with no source a call sets nothing.
        for cmd in ("source x.sh; C=kind-ci; f | cat; " + k,
                    "source x.sh; C=kind-ci; (f); " + k,
                    "source x.sh; f; C=kind-ci; " + k,
                    "(source x.sh); C=kind-ci; f; " + k,
                    "C=kind-ci; f; " + k,
                    "C=kind-ci bash -c 'C=kind-ci; f; %s'" % k):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd, home=home)[0])

    def test_a_production_value_held_across_a_source_still_denies(self):
        # The sourced file may leave the name alone, so the held value is
        # one reading and unset the other (Q377). The kind-ci controls above
        # still ask on the unset reading.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        k = "kubectl --context $C delete ns x"
        d = "kubectl --context $D delete ns x"
        p = "C=gke_acme_prod-us; "
        for cmd in ("source x.sh; %sf; %s" % (p, k),
                    "source x.sh; %sls; %s" % (p, k),
                    "source x.sh; %seval f; %s" % (p, k),
                    p + "source x.sh; " + k,
                    p + ". x.sh; " + k,
                    p + "if x; then source x.sh; fi; " + k,
                    p + "f() { source x.sh; }; f; " + k,
                    p + "eval 'source x.sh'; " + k,
                    # More names held than readings the guard judges: only
                    # the ones a segment reads are forked.
                    "A=1; B=2; D=3; E=4; %ssource x.sh; %s" % (p, k),
                    "export C=gke_acme_prod-us; BASH_ENV=x.sh bash -c '%s'" % k,
                    "C=gke_acme_prod-us BASH_ENV=x.sh bash -c 'f; %s'" % k,
                    p + "source x.sh; export D=$C; " + d,
                    "C=gke_acme_prod-us; x && C=kind-ci; export D=$C; " + d):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], "deny")
        # A builtin's operand carries both readings on, as a bare assignment
        # does (#356 review).
        for b in ("export", "declare", "readonly"):
            with self.subTest(b=b):
                self.assertEqual(run_hook(
                    "C=kind-ci; source x.sh; %s D=$C; %s" % (b, d),
                    home=home)[0], "ask")
        for cmd in ('C=kind-ci; source x.sh; export D="$C"; ' + d,
                    "C=kind-ci; source x.sh; export D=$C; bash -c '%s'" % d,
                    "source x.sh; C=kind-ci; f; export D=$C; " + d):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], "ask")
        self.assertIsNone(run_hook("C=kind-ci; export D=$C; " + d,
                                   home=home)[0])

    def test_a_source_behind_a_list_operator_does_not_stall(self):
        # Each inherited name has two readings after `x && . f`. Building every
        # combination took 173s with a session's 74 variables (Q460).
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        many = {"V%d" % i: "x" for i in range(80)}
        for op in ("&&", "||"):
            for src in (". f", "source f"):
                for sep in ("; ", "\n"):
                    head = "x %s %s%s" % (op, src, sep)
                    with self.subTest(head=head):
                        self.assertIsNone(run_hook(
                            head + "echo done", home=home, env_extra=many,
                            cpu=10)[0])
                        self.assertEqual(run_hook(
                            head + "kubectl --context gke_acme_prod-us "
                            "delete ns x", home=home, env_extra=many,
                            cpu=10)[0], "deny")

    def test_a_source_behind_a_list_operator_keeps_a_production_target(self):
        # However many names the session inherited (Q462). Judged in process,
        # since Python on macOS adds two names to a child's environment.
        k = "kubectl --context $C delete ns x"
        for n in (0, 1, 3, 80):
            env = {"HOME": make_home(), "PATH": "/usr/bin:/bin",
                   **{"V%d" % i: "x" for i in range(n)}}
            with unittest.mock.patch.dict(os.environ, env, clear=True):
                for cmd, want in (
                        ("C=gke_prod; . f; " + k, guard.DENY),
                        ("C=gke_prod; [ -f x ] && . f && " + k, guard.DENY),
                        ("C=gke_prod; [ -f x ] && . f; " + k, guard.DENY),
                        ("C=gke_prod; [ -f x ] || . f; " + k, guard.DENY),
                        ("C=kind-ci; [ -f x ] && . f; " + k, guard.ASK)):
                    with self.subTest(n=n, cmd=cmd):
                        found = guard.evaluate_command_string(
                            cmd, {"cwd": "/", "command": cmd})[0]
                        self.assertEqual(max(f[0] for f in found), want)

    def test_the_readings_cap_is_unchanged(self):
        # Nine combinations are judged and ten are not.
        def env(*sizes):
            return {"N%d" % i: guard.Readings.of("a", {"b%d" % j
                                                     for j in range(n - 1)})
                    for i, n in enumerate(sizes)}
        for sizes, want in (((9,), 8), ((3, 3), 8), ((2, 2, 2), 7),
                            ((10,), None), ((2, 5), None), ((2,) * 10, None)):
            with self.subTest(sizes=sizes):
                e = env(*sizes)
                got = guard._alternatives(e, sorted(e))
                self.assertEqual(None if got is None else len(got), want)

    def test_a_function_body_is_judged_again_where_it_is_called(self):
        # The call's prefix, and a value assigned after the definition, are
        # what the body runs with: bash 5.3.15 prints `in-body [y]` for
        # `C=kind-ci; f() { echo "in-body [$C]"; }; C=y f` (Q299).
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        f = "f() { kubectl --context $C delete pod x; }; "
        for cmd in (f + "C=gke_acme_prod-us f",
                    "C=kind-ci; " + f + "C=gke_acme_prod-us f",
                    "C=kind-ci; " + f + "C=gke_acme_prod-us; f",
                    "C=kind-ci; " + f + "if true; then C=gke_acme_prod-us f; fi",
                    # And a call from another body or from `eval` (#300 review).
                    "C=kind-ci; " + f + "g() { f; }; C=gke_acme_prod-us g",
                    "C=kind-ci; " + f + "g() { f; }; C=gke_acme_prod-us; g",
                    "C=kind-ci; " + f + "eval 'C=gke_acme_prod-us f'"):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], "deny")
        # A body holding `eval` is judged like any other (#300 review), and a
        # chain deeper than the guard reads asks rather than passing.
        with self.subTest(cmd="g() { eval true; }; g"):
            self.assertEqual(run_hook(
                "g() { eval true; }; g; kubectl --context gke_acme_prod-us "
                "delete pod x", home=home)[0], "deny")
        chain = "C=kind-ci; " + f + "g() { f; }; h() { g; }; "
        for cmd in (chain + "i() { h; }; C=gke_acme_prod-us i",
                    chain + "C=gke_acme_prod-us eval h"):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_hook(cmd, home=home)[0], "ask")
        for cmd in ("C=kind-ci; " + f + "f", "C=kind-ci; " + f + "C=kind-ci f",
                    "C=kind-ci; " + f + "(C=gke_acme_prod-us); f",
                    "C=kind-ci; " + f + "g() { f; }; g"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd, home=home)[0])

    def test_strip_keywords_takes_time_and_its_options(self):
        # `time`'s `-p` and `--` go with it, so an assignment behind them is
        # left at the head for the prefix peel (Q241).
        for group, words, rest in (
                (["{", "kubectl"], ["{"], ["kubectl"]),
                (["!", "time", "-p", "kubectl"], ["!", "time", "-p"],
                 ["kubectl"]),
                (["time", "FOO=x", "kubectl"], ["time"], ["FOO=x", "kubectl"]),
                (["!", "time", "-p", "-p", "kubectl"], ["!"],
                 ["time", "-p", "-p", "kubectl"]),
                (["function", "f", "{", "kubectl"], ["function", "f", "{"],
                 ["kubectl"]),
                (["function", "g", "{", "function", "f", "{", "kubectl"],
                 ["function", "g", "{", "function", "f", "{"], ["kubectl"]),
                (["then", "C=x"], ["then"], ["C=x"])):
            with self.subTest(group=group):
                self.assertEqual(guard.strip_keywords(group), (words, rest))

    # --- Q181: a wrapper's own --help or --version runs nothing ----------

    def test_wrapper_help_or_version_runs_nothing(self):
        # Each prints usage or its version, or rejects the word, and none
        # runs the operands behind it, so they are not a command to judge.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        for prefix in ("env --help", "env --version", "env --he", "env -i --help",
                       "env --help=x", "env -S '--help'",
                       "sudo --help", "sudo --version", "sudo -V", "sudo -nV",
                       "sudo --he", "sudo --li",
                       "timeout --help 5", "timeout -s KILL --version 5",
                       "nohup --help", "nohup --he", "command --help",
                       "command -p --help", "exec --help", "builtin --help",
                       "stdbuf -oL --version", "nice -n 5 --help",
                       "time -p --help", "ionice -c 3 --version",
                       "setsid --help", "unbuffer --help", "chrt --help 5",
                       "taskset --version 1", "xargs --help",
                       "xargs -0 --version", "sudo env --help",
                       "timeout 5 env --help", "sudo -u bob timeout --help 5"):
            with self.subTest(prefix=prefix):
                self.assertIsNone(run_hook(
                    prefix + " kubectl delete ns foo", home=home)[0])

    def test_wrapper_help_word_that_is_not_an_option_still_denies(self):
        # The value of an option is not help, even spelled `--help` or `V`.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        for prefix in ("env -u --help", "sudo -u --help", "sudo -uV",
                       "timeout -s --help 5", "exec -a --help",
                       "nice -n --help", "stdbuf -o --help",
                       "xargs -I --help", "env", "sudo", "nohup", "sudo -k"):
            with self.subTest(prefix=prefix):
                self.assertEqual(run_hook(
                    prefix + " kubectl delete ns foo", home=home)[0], "deny")
        self.assertEqual(run_hook(
            "env --help; kubectl delete ns foo", home=home)[0], "deny")

    # --- Q158: `sudo -h` is a host before a plain word, help otherwise ----

    def test_sudo_host_runs_the_command_behind_it(self):
        # sudo 1.8.8 through 1.9.17 runs the command under `-h HOST`
        # (CVE-2025-32462), and the hook cannot see which sudo it will meet.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        for cmd in ("sudo -h myhost kubectl delete ns foo",
                    "sudo --host myhost kubectl delete ns foo",
                    "sudo -u bob -h myhost kubectl delete ns foo",
                    "sudo -hmyhost kubectl delete ns foo",
                    "sudo --host=myhost kubectl delete ns foo",
                    "sudo FOO=bar -h myhost kubectl delete ns foo",
                    # Stricter than sudo, which reads both of these as help:
                    # a false deny costs a rewrite, a false defer reaches the
                    # cluster (the comment above SUDO_RUN_NOTHING).
                    "sudo -nh myhost kubectl delete ns foo",
                    "sudo -h FOO=bar kubectl delete ns foo"):
            with self.subTest(cmd=cmd):
                decision, reason = run_hook(cmd, home=home)
                self.assertEqual(decision, "deny")
                self.assertIn("kubectl delete", reason)

    def test_sudo_help_and_a_tool_named_as_host_run_nothing_guarded(self):
        # `-h` before an option or nothing is help. Before a plain word that
        # word is the host, so `kubectl` here is a host name and `delete` the
        # command sudo would run.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        for cmd in ("sudo -h -n kubectl delete ns foo",
                    "sudo -h -- kubectl delete ns foo",
                    "sudo -h kubectl delete ns foo",
                    "sudo -h"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd, home=home)[0])

    # --- Q240: sudo's NAME=value operands ----------------------------------

    def test_sudo_assignment_operand_does_not_hide_the_tool(self):
        # The assignment was read as the command head, so the guard deferred
        # the production delete behind it.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        for cmd in ("sudo FOO=1 kubectl delete ns foo",
                    "sudo -u root FOO=1 kubectl delete ns foo",
                    "sudo FOO=1 -u root kubectl delete ns foo",
                    "sudo A=1 -n kubectl delete ns foo",
                    "sudo 1=x -E kubectl delete ns foo",
                    "sudo 'a b=c' kubectl delete ns foo",
                    "sudo A=1 -- kubectl delete ns foo",
                    "timeout 5 sudo A=1 kubectl delete ns foo"):
            with self.subTest(cmd=cmd):
                decision, reason = run_hook(cmd, home=home)
                self.assertEqual(decision, "deny")
                self.assertIn("kubectl delete", reason)

    def test_sudo_operand_arms_the_override_like_env(self):
        # Behind sudo the operand was the command head, so the segment
        # deferred; it now asks, as `env PROD_GUARD_OVERRIDE=` does (Q176).
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        self.assertEqual(run_hook(
            "sudo PROD_GUARD_OVERRIDE=incident kubectl delete ns foo",
            home=home)[0], "ask")

    def test_sudo_runs_what_follows_dashdash_or_a_slash(self):
        # sudo assigns nothing after `--`, nor a word starting `/`, so the
        # command it runs is that word, not kubectl.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        for cmd in ("sudo -- A=1 kubectl delete ns foo",
                    "sudo /x=1 kubectl delete ns foo",
                    "sudo A=1 -l kubectl delete ns foo"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd, home=home)[0])

    # --- Q161: stdbuf/unbuffer prefix a command like any other wrapper ---

    def test_stdbuf_and_unbuffer_do_not_hide_the_tool(self):
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        for cmd in ("stdbuf -oL kubectl delete ns foo",
                    "stdbuf -o L kubectl delete ns foo",
                    "stdbuf --output=L kubectl delete ns foo",
                    "stdbuf --output L kubectl delete ns foo",
                    "unbuffer kubectl delete ns foo",
                    "unbuffer -p kubectl delete ns foo",
                    "nohup stdbuf -oL kubectl delete ns foo",
                    "stdbuf -oL bash -c 'kubectl delete ns foo'"):
            with self.subTest(cmd=cmd):
                decision, reason = run_hook(cmd, home=home)
                self.assertEqual(decision, "deny")
                self.assertIn("kubectl delete", reason)

    def test_read_only_verb_behind_either_wrapper_still_defers(self):
        # Regression coverage, not a control: no mis-strip of these wrappers
        # can turn a read-only verb into a deny, because shifting the tokens
        # takes the tool name with it. Token alignment is pinned by the
        # reason assertion above.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        for cmd in ("stdbuf -oL kubectl get pods",
                    "stdbuf -o L kubectl get pods",
                    "unbuffer kubectl get pods"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(run_hook(cmd, home=home)[0])

    """Branches for commands that mutate shared local state (kubeconfig
    writers, credential/context switchers) and registry-classified pushes."""

    def test_eksctl_write_kubeconfig_asks(self):
        decision, reason = run_hook(
            "eksctl utils write-kubeconfig --cluster dev-main")
        self.assertEqual(decision, "ask")
        self.assertIn("kubeconfig", reason)

    def test_doctl_kubeconfig_save_asks(self):
        decision, reason = run_hook(
            "doctl kubernetes cluster kubeconfig save c1")
        self.assertEqual(decision, "ask")
        self.assertIn("kubeconfig", reason)

    def test_az_login_and_account_clear_ask(self):
        for cmd in ("az login", "az logout", "az account clear"):
            with self.subTest(cmd=cmd):
                decision, _ = run_hook(cmd)
                self.assertEqual(decision, "ask")

    def test_terraform_login_asks(self):
        decision, _ = run_hook("terraform login")
        self.assertEqual(decision, "ask")

    def test_terraform_state_push_denies(self):
        # state push rewrites backend state; unpinned (no workspace) -> deny.
        decision, _ = run_hook("terraform state push errored.tfstate")
        self.assertEqual(decision, "deny")

    def test_gcloud_auth_login_asks_list_defers(self):
        decision, _ = run_hook("gcloud auth login")
        self.assertEqual(decision, "ask")
        decision, _ = run_hook("gcloud auth list")
        self.assertIsNone(decision)

    def test_kubectl_config_delete_context_asks(self):
        decision, _ = run_hook("kubectl config delete-context old-ctx")
        self.assertEqual(decision, "ask")

    def test_kubectx_delete_asks_previous_denied(self):
        # -d edits the kubeconfig without repointing it: still ask.
        decision, _ = run_hook("kubectx -d old-ctx")
        self.assertEqual(decision, "ask")
        # `kubectx -` repoints to the previous context: denied like a named
        # switch (the previous context's identity isn't even resolvable).
        decision, _ = run_hook("kubectx -")
        self.assertEqual(decision, "deny")

    def test_helm_push_registry_classified(self):
        decision, _ = run_hook(
            "helm push chart.tgz oci://registry.prod.acme.io/charts")
        self.assertEqual(decision, "deny")
        decision, _ = run_hook(
            "helm push chart.tgz oci://127.0.0.1:5000/charts")
        self.assertIsNone(decision)
        decision, _ = run_hook(
            "helm push chart.tgz oci://ghcr.io/acme/charts")
        self.assertEqual(decision, "ask")

    def test_docker_build_push_tag_classified(self):
        decision, _ = run_hook(
            "docker build --push -t registry.prod.acme.io/app:1 .")
        self.assertEqual(decision, "deny")
        decision, _ = run_hook("docker build --push -t ghcr.io/acme/app:1 .")
        self.assertEqual(decision, "ask")
        decision, _ = run_hook("docker build --push -t 127.0.0.1:5000/app:1 .")
        self.assertIsNone(decision)

    def test_gh_repo_env_var_target(self):
        decision, _ = run_hook("GH_REPO=acme/prod-app gh workflow run deploy")
        self.assertEqual(decision, "deny")

    def test_gcloud_configurations_activate_denied(self):
        decision, _ = run_hook("gcloud config configurations activate other")
        self.assertEqual(decision, "deny")
        decision, _ = run_hook("gcloud config configurations list")
        self.assertIsNone(decision)


class HelpFlagTests(unittest.TestCase):
    """A help flag prints usage and exits, so a mutating verb's help page is
    not a mutating command — with the two exceptions where the flag isn't
    help at all (issue #28)."""

    def test_mutating_verb_help_defers(self):
        for cmd in ("helm upgrade --help",
                    "kubectl delete --help",
                    "kubectl delete -h",
                    "terraform destroy -help",
                    "gcloud compute instances delete --help",
                    "aws s3 rm --help",
                    "gh workflow run -h"):
            with self.subTest(cmd=cmd):
                decision, _ = run_hook(cmd, home=make_home(
                    kubeconfig=KUBECONFIG_PROD, gcloud_project="acme-prod-us"))
                self.assertIsNone(decision)

    def test_help_subcommand_defers(self):
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        for cmd in ("gcloud help compute instances delete",
                    "kubectl help delete"):
            with self.subTest(cmd=cmd):
                decision, _ = run_hook(cmd, home=home)
                self.assertIsNone(decision)

    def test_docker_short_h_is_hostname_not_help(self):
        # `-h` on docker/podman is --hostname; the run still mutates.
        home = make_home(docker_context="prod-swarm")
        for cmd in ("docker run -h box nginx", "podman run -h box nginx"):
            with self.subTest(cmd=cmd):
                decision, _ = run_hook(cmd, home=home)
                self.assertEqual(decision, "deny")
        # The long form is still help.
        decision, _ = run_hook("docker run --help", home=home)
        self.assertIsNone(decision)

    def test_ssh_long_help_is_a_remote_command(self):
        # OpenSSH has no long options: `--help` is the command run on the
        # remote, so the connection to prod still happens.
        decision, _ = run_hook("ssh deploy@prod-web-1 --help")
        self.assertEqual(decision, "deny")

    def test_help_does_not_leak_across_segments(self):
        # The flag exempts only its own simple command.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        decision, _ = run_hook(
            "kubectl delete --help && kubectl delete ns payments", home=home)
        self.assertEqual(decision, "deny")

    def test_help_flag_as_a_value_is_not_help(self):
        # `--help` only counts as its own token, never as part of a value.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        decision, _ = run_hook(
            "kubectl create configmap c --from-literal=note=--help", home=home)
        self.assertEqual(decision, "deny")


class VersionFlagTests(unittest.TestCase):
    """A lone version flag prints the CLI's version and exits. Tools with a
    `version` verb already deferred; the ones that resolve an ambient target
    with no verb (ansible, gcloud, aws, az, argocd) denied instead (issue
    #35)."""

    def test_lone_version_flag_defers(self):
        home = make_home(kubeconfig=KUBECONFIG_PROD, gcloud_project="acme-prod-us",
                         az_subscription="acme-prod", argocd_context="prod.acme.io",
                         aws_config="[default]\nregion = us-east-1\n")
        for cmd in ("ansible --version",
                    "ansible-playbook --version",
                    "gcloud --version",
                    "aws --version",
                    "az --version",
                    "argocd --version",
                    "terraform -version",
                    "docker -v",
                    "ssh -V"):
            with self.subTest(cmd=cmd):
                decision, _ = run_hook(cmd, home=home)
                self.assertIsNone(decision)

    def test_version_as_a_value_still_judged(self):
        # `--version <v>` on a mutating subcommand is a chart/toolkit version,
        # not a request for the CLI's own version.
        for cmd in ("helm install api oci://registry.prod.acme.io/api "
                    "--version 2.0.0",
                    "eksctl create cluster --name prod-us --version 1.29",
                    "flux install --context gke_acme_prod-us --version=v2.0.0"):
            with self.subTest(cmd=cmd):
                decision, _ = run_hook(cmd)
                self.assertEqual(decision, "deny")

    def test_version_with_another_argument_is_not_a_version_invocation(self):
        # Only the sole-argument form is exempt; anything else may carry a
        # target, so it goes to the evaluator as usual.
        decision, _ = run_hook("ansible-playbook -i inventories/prod site.yml "
                               "--version")
        self.assertEqual(decision, "deny")
        decision, _ = run_hook("ssh deploy@prod-web-1 -V")
        self.assertEqual(decision, "deny")

    def test_version_does_not_leak_across_segments(self):
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        decision, _ = run_hook(
            "ansible --version && kubectl delete ns payments", home=home)
        self.assertEqual(decision, "deny")


class AliasToolTests(unittest.TestCase):
    """Q1: oc shares kubectl's evaluator; podman/nerdctl/docker-compose share
    docker's. The alias must inherit the full decision matrix, plus the few
    alias-specific verbs (oc login/project, podman --connection)."""

    def test_oc_prod_mutation_denied(self):
        decision, _ = run_hook("oc --context gke_acme_prod-us delete project x")
        self.assertEqual(decision, "deny")

    def test_oc_readonly_defers(self):
        for cmd in ("oc --context gke_acme_prod-us get pods",
                    "oc status", "oc whoami", "oc projects",
                    "oc process -f template.yaml"):
            with self.subTest(cmd=cmd):
                decision, _ = run_hook(cmd)
                self.assertIsNone(decision)

    def test_oc_ambient_mutation_denies(self):
        # oc shares the kubectl evaluator; unpinned mutation -> deny (pin
        # --context) even against a nonprod ambient context.
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        decision, _ = run_hook("oc new-app nginx", home=home)
        self.assertEqual(decision, "deny")

    def test_oc_login_asks(self):
        decision, reason = run_hook("oc login https://api.cluster.example:6443")
        self.assertEqual(decision, "ask")
        self.assertIn("kubeconfig", reason)

    def test_oc_project_switch_asks_bare_defers(self):
        decision, _ = run_hook("oc project other-ns")
        self.assertEqual(decision, "ask")
        decision, _ = run_hook("oc project")
        self.assertIsNone(decision)

    def test_kubectl_login_verb_stays_guarded(self):
        # kubectl has no `login`; via oc's rule it now asks rather than
        # falling into ambient resolution — still never a silent pass.
        decision, _ = run_hook("kubectl login")
        self.assertEqual(decision, "ask")

    def test_podman_local_defers_remote_denied(self):
        decision, _ = run_hook("podman rm -f c1")
        self.assertIsNone(decision)
        decision, _ = run_hook("podman --connection prod-host rm -f c1")
        self.assertEqual(decision, "deny")

    def test_podman_container_host_env_denied(self):
        decision, _ = run_hook(
            "CONTAINER_HOST=ssh://root@prod-host podman rm -f c1")
        self.assertEqual(decision, "deny")

    def test_podman_push_prod_registry_denied(self):
        decision, _ = run_hook("podman push registry.prod.acme.io/app:1")
        self.assertEqual(decision, "deny")

    def test_nerdctl_push_and_local(self):
        decision, _ = run_hook("nerdctl rm -f c1")
        self.assertIsNone(decision)
        decision, _ = run_hook("nerdctl push registry.prod.acme.io/app:1")
        self.assertEqual(decision, "deny")


class DockerComposeAndMultiTagTests(unittest.TestCase):
    """Q5: every -t on docker build --push is classified, and compose pushes
    (whose registry lives in the compose file) fail closed."""

    def test_multi_tag_push_prod_second_denied(self):
        decision, _ = run_hook(
            "docker build --push -t 127.0.0.1:5000/app:1 "
            "-t registry.prod.acme.io/app:1 .")
        self.assertEqual(decision, "deny")

    def test_multi_tag_push_all_nonprod_defers(self):
        decision, _ = run_hook(
            "docker build --push -t 127.0.0.1:5000/app:1 -t kind-local/app:1 .")
        self.assertIsNone(decision)

    def test_multi_tag_push_unknown_among_nonprod_asks(self):
        decision, reason = run_hook(
            "docker build --push -t 127.0.0.1:5000/app:1 -t ghcr.io/acme/app:1 .")
        self.assertEqual(decision, "ask")
        self.assertIn("ghcr.io/acme/app:1", reason)

    def test_push_without_tags_asks(self):
        decision, _ = run_hook("docker buildx build --push .")
        self.assertEqual(decision, "ask")

    def test_compose_push_asks(self):
        decision, reason = run_hook("docker compose push")
        self.assertEqual(decision, "ask")
        self.assertIn("compose file", reason)

    def test_compose_build_push_asks_plain_build_defers(self):
        decision, _ = run_hook("docker compose build --push")
        self.assertEqual(decision, "ask")
        decision, _ = run_hook("docker compose build")
        self.assertIsNone(decision)

    def test_compose_readonly_defers(self):
        for tail in ("ps", "config", "logs", "ls"):
            with self.subTest(tail=tail):
                decision, _ = run_hook("docker compose %s" % tail)
                self.assertIsNone(decision)

    def test_compose_up_local_defers_prod_context_denied(self):
        decision, _ = run_hook("docker compose up -d")
        self.assertIsNone(decision)
        home = make_home(docker_context="prod-swarm")
        decision, _ = run_hook("docker compose up -d", home=home)
        self.assertEqual(decision, "deny")

    def test_standalone_docker_compose_binary(self):
        decision, _ = run_hook("docker-compose push")
        self.assertEqual(decision, "ask")
        decision, _ = run_hook("docker-compose ps")
        self.assertIsNone(decision)


class RobustnessTests(unittest.TestCase):
    """The hook must never crash (PROD_GUARD_DEBUG=1 in run_hook re-raises
    any exception as a nonzero exit) and never emit `allow` (asserted inside
    run_hook on every call), whatever the input shape."""

    GARBAGE = [
        ";;;", "((((", "))))", "&& kubectl", "kubectl |", "| | |",
        "kubectl --context", "kubectl --context=",
        "kubectl üñîçødé delete",
        "a" * 10000,
        "kubectl " + "-x " * 500 + "delete",
        "docker push", "helm push", "gh api", "terraform", "eval", "bash -c",
        "bash -c ''", "xargs", "sudo", "env", "timeout 5",
        "kubectl delete\x0b\x0cpod",
    ]

    def test_garbage_corpus_never_crashes(self):
        for cmd in self.GARBAGE:
            with self.subTest(cmd=cmd[:40]):
                run_hook(cmd)  # run_hook raises on crash or forbidden output

    def test_long_chain_evaluates_all_segments(self):
        chain = " && ".join(["true"] * 50
                            + ["kubectl --context gke_acme_prod-us delete ns x"])
        decision, _ = run_hook(chain)
        self.assertEqual(decision, "deny")


class ReasonAttributionTests(unittest.TestCase):
    """Every reason names the guard that produced it, on both verdicts.

    Claude Code names the plugin in neither the permission prompt a human
    answers nor the error text handed back to the agent, so the reason's own
    opener is the only in-band key on either — an `ask` is no more attributable
    than a `deny`. They get there differently: a deny is recorded nowhere in the
    decision stream at all, while an ask does leave a hook_success attachment
    naming the guard script — read offline, from the transcript, never by the
    human answering the prompt.

    DENY_TEXT keeps the name the sibling ships it under — foreground-guard 0.5.1
    scripts/friction-report.py — rather than one scoped to this file; a reason
    that fails it goes uncounted in that guard's own --plugin all view.
    """

    DENY_TEXT = re.compile(r'^(?:Error:\s*)?([a-z0-9-]+-guard):\s')

    # Placeholder args — these tests are about the opener, not the wording.
    HELPERS = {
        "deny_prod": ("kubectl delete ns", "kube-context 'gke_acme_prod-us'"),
        "ask_unknown": ("kubectl delete ns", "kube-context 'bluefin'"),
        "deny_ambient": ("kubectl delete ns", "the ambient kube-context",
                         "kubectl --context <ctx>"),
        "deny_switch": ("kubectx bluefin", "the shared kubeconfig",
                        "kubectl --context <ctx>"),
        "ask_switch": ("gcloud auth login", "shared credentials"),
        "ask_unread": (["xargs", "$X"],),
        "ask_unbounded": (),
    }

    def assert_attributed(self, reason, label):
        m = self.DENY_TEXT.match(reason)
        self.assertIsNotNone(
            m, "%s: reason is unattributable by the cross-guard regex: %r"
               % (label, reason[:120]))
        self.assertEqual(m.group(1), "prod-guard", label)

    def test_every_reason_helper_is_attributed(self):
        for name, args in self.HELPERS.items():
            with self.subTest(helper=name):
                _sev, reason, _grants = getattr(guard, name)(*args)
                self.assert_attributed(reason, name)

    def test_helper_inventory_is_fully_covered(self):
        """A sixth reason helper must be added to HELPERS above, so the opener
        is asserted for it too rather than silently going unchecked."""
        src = SCRIPT.read_text(encoding="utf-8")
        found = set(re.findall(r'^def ((?:deny|ask)_\w+)\(', src, re.M))
        self.assertEqual(found, set(self.HELPERS))

    # The four ways a deny reaches the agent. The last two are reasons that are
    # asks in every other mode: bypassPermissions re-denies them because there
    # is nobody to answer a prompt, which is exactly the mode where an
    # unattributable refusal costs the most.
    def test_plain_prod_deny_is_attributed(self):
        _d, reason = run_hook(
            "kubectl --context gke_acme_prod-us delete ns app")
        self.assert_attributed(reason, "deny-prod")

    def test_ambient_deny_is_attributed(self):
        _d, reason = run_hook("kubectl delete ns app")
        self.assert_attributed(reason, "deny-ambient")

    def test_ask_redenied_under_bypass_is_attributed(self):
        decision, reason = run_hook(
            "kubectl --context mystery-cluster delete ns app",
            permission_mode="bypassPermissions")
        self.assertEqual(decision, "deny")
        self.assert_attributed(reason, "ask-unknown re-denied")

    def test_override_downgrade_redenied_under_bypass_is_attributed(self):
        decision, reason = run_hook(
            "PROD_GUARD_OVERRIDE=cleanup "
            "kubectl --context gke_acme_prod-us delete ns app",
            permission_mode="bypassPermissions")
        self.assertEqual(decision, "deny")
        self.assert_attributed(reason, "override downgrade")

    def test_session_override_downgrade_redenied_under_bypass_is_attributed(self):
        decision, reason = run_hook(None, payload=_event_payload(
            "PROD_GUARD_SESSION_OVERRIDE=cleanup "
            "kubectl --context gke_acme_prod-us delete ns app",
            "PreToolUse", "attribution-session",
            permission_mode="bypassPermissions"))
        self.assertEqual(decision, "deny")
        self.assert_attributed(reason, "session override downgrade")

    # The two ways an `ask` reaches a human as an ask — the verdict the prompt
    # itself does not attribute. Both assert the decision as well as the opener:
    # a reason re-denied under bypassPermissions is already covered above, and
    # without the assertion this pair would silently become deny coverage if a
    # policy change moved either path.
    def test_unknown_target_ask_is_attributed(self):
        decision, reason = run_hook(
            "kubectl --context mystery-cluster delete ns app")
        self.assertEqual(decision, "ask")
        self.assert_attributed(reason, "ask-unknown")

    def test_shared_state_ask_is_attributed(self):
        decision, reason = run_hook("gcloud auth login")
        self.assertEqual(decision, "ask")
        self.assert_attributed(reason, "ask-switch")

    def test_prefix_is_not_doubled(self):
        """The override branches carry the opener themselves; nothing may add a
        second one on top of it."""
        _d, reason = run_hook(
            "PROD_GUARD_OVERRIDE=cleanup "
            "kubectl --context gke_acme_prod-us delete ns app")
        self.assertFalse(reason.startswith("prod-guard: prod-guard"), reason[:80])
        self.assertEqual(reason.count("prod-guard: "), 2)  # opener + the finding

    def test_override_opener_survives_the_segment_join(self):
        """friction-report splits the joined reason on ' | ' and categorizes
        each segment; the opener lands on the first segment only, and the
        category patterns are unanchored, so both still resolve."""
        _d, reason = run_hook(
            "PROD_GUARD_OVERRIDE=cleanup kubectl --context gke_acme_prod-us "
            "delete ns app && helm --kube-context gke_acme_prod-us uninstall r")
        segments = [p.strip() for p in reason.split(" | ") if p.strip()]
        self.assertGreater(len(segments), 1)
        self.assert_attributed(segments[0], "joined first segment")
        for seg in segments:
            self.assertIn("matches a production pattern", seg)


def _event_payload(command, event, session_id, permission_mode=None):
    payload = {"tool_name": "Bash", "tool_input": {"command": command},
               "hook_event_name": event, "session_id": session_id}
    if permission_mode:
        payload["permission_mode"] = permission_mode
    return payload


class SessionOverrideTests(unittest.TestCase):
    """PROD_GUARD_SESSION_OVERRIDE lifecycle: first use asks, an executed
    (approved) command records a target-scoped grant via the PostToolUse
    event, and later prefixed commands against granted targets defer. All
    subprocess-based: commands are JSON strings, never executed."""

    SID = "sess-1234"
    CMD = ("PROD_GUARD_SESSION_OVERRIDE=e2e-pool-rebuild "
           "kubectl --context gke_acme_prod-us delete ns x")

    def grants_file(self, home, sid=None):
        return Path(home) / ".claude" / "prod-guard" / "session-grants" / (
            (sid or self.SID) + ".json")

    def approve(self, home, command, sid=None):
        """Simulate the human approving the ask: the command ran, so the
        PostToolUse event fires and records the grant."""
        decision, _ = run_hook(None, home=home, payload=_event_payload(
            command, "PostToolUse", sid or self.SID))
        self.assertIsNone(decision)  # the post branch never emits a decision

    def test_first_use_asks_and_names_the_grant(self):
        home = make_home()
        decision, reason = run_hook(None, home=home, payload=_event_payload(
            self.CMD, "PreToolUse", self.SID))
        self.assertEqual(decision, "ask")
        self.assertIn("session override acknowledged", reason)
        self.assertIn("gke_acme_prod-us", reason)

    def test_approved_command_records_grant_and_next_defers(self):
        home = make_home()
        self.approve(home, self.CMD)
        stored = json.loads(self.grants_file(home).read_text(encoding="utf-8"))
        self.assertEqual(stored["grants"][0]["target"], "gke_acme_prod-us")
        self.assertEqual(stored["grants"][0]["reason"], "e2e-pool-rebuild")
        # A DIFFERENT mutating command against the granted target now defers.
        cmd2 = ("PROD_GUARD_SESSION_OVERRIDE=e2e-pool-rebuild "
                "kubectl --context gke_acme_prod-us label node n1 kata=on")
        decision, _ = run_hook(None, home=home, payload=_event_payload(
            cmd2, "PreToolUse", self.SID))
        self.assertIsNone(decision)

    def test_env_operand_session_override_records_the_grant(self):
        # Q176: the `env` spelling arms the session form too, on both events.
        home = make_home()
        cmd = ("env PROD_GUARD_SESSION_OVERRIDE=e2e-pool-rebuild "
               "kubectl --context gke_acme_prod-us delete ns x")
        decision, reason = run_hook(None, home=home, payload=_event_payload(
            cmd, "PreToolUse", self.SID))
        self.assertEqual(decision, "ask")
        self.assertIn("session override acknowledged", reason)
        self.approve(home, cmd)
        stored = json.loads(self.grants_file(home).read_text(encoding="utf-8"))
        self.assertEqual(stored["grants"][0]["reason"], "e2e-pool-rebuild")

    def test_unprefixed_command_still_denies_after_grant(self):
        home = make_home()
        self.approve(home, self.CMD)
        decision, _ = run_hook(None, home=home, payload=_event_payload(
            "kubectl --context gke_acme_prod-us delete ns x",
            "PreToolUse", self.SID))
        self.assertEqual(decision, "deny")

    def test_other_session_and_other_target_still_ask(self):
        home = make_home()
        self.approve(home, self.CMD)
        decision, _ = run_hook(None, home=home, payload=_event_payload(
            self.CMD, "PreToolUse", "sess-other"))
        self.assertEqual(decision, "ask")
        other = ("PROD_GUARD_SESSION_OVERRIDE=e2e-pool-rebuild "
                 "kubectl --context acme-prd-eu delete ns x")
        decision, _ = run_hook(None, home=home, payload=_event_payload(
            other, "PreToolUse", self.SID))
        self.assertEqual(decision, "ask")

    def test_expired_grant_asks_again(self):
        home = make_home()
        gfile = self.grants_file(home)
        gfile.parent.mkdir(parents=True)
        expired = time.time() - guard.SESSION_GRANT_TTL - 60
        gfile.write_text(json.dumps({"grants": [
            {"target": "gke_acme_prod-us", "reason": "old", "ts": expired}]}),
            encoding="utf-8")
        decision, _ = run_hook(None, home=home, payload=_event_payload(
            self.CMD, "PreToolUse", self.SID))
        self.assertEqual(decision, "ask")

    def test_ambient_deny_is_never_grantable(self):
        # Ambient prod context: prefixed command asks, but approval records
        # nothing (ambient state can be repointed mid-session), so it asks
        # again every time.
        home = make_home(kubeconfig=KUBECONFIG_PROD)
        cmd = "PROD_GUARD_SESSION_OVERRIDE=r kubectl delete ns x"
        decision, reason = run_hook(None, home=home, payload=_event_payload(
            cmd, "PreToolUse", self.SID))
        self.assertEqual(decision, "ask")
        self.assertIn("No session grant applies", reason)
        self.approve(home, cmd)
        self.assertFalse(self.grants_file(home).exists())
        decision, _ = run_hook(None, home=home, payload=_event_payload(
            cmd, "PreToolUse", self.SID))
        self.assertEqual(decision, "ask")

    def test_switch_deny_is_never_grantable(self):
        home = make_home()
        cmd = ("PROD_GUARD_SESSION_OVERRIDE=r "
               "kubectl config use-context gke_acme_prod-us")
        self.approve(home, cmd)
        self.assertFalse(self.grants_file(home).exists())
        decision, _ = run_hook(None, home=home, payload=_event_payload(
            cmd, "PreToolUse", self.SID))
        self.assertEqual(decision, "ask")

    def test_multi_locator_grant_covers_all_components(self):
        home = make_home()
        cmd = ("PROD_GUARD_SESSION_OVERRIDE=r gcloud compute instances "
               "delete vm1 --project acme-prod --zone us-east9-x")
        self.approve(home, cmd)
        stored = json.loads(self.grants_file(home).read_text(encoding="utf-8"))
        self.assertEqual({g["target"] for g in stored["grants"]},
                         {"acme-prod", "us-east9-x"})
        decision, _ = run_hook(None, home=home, payload=_event_payload(
            cmd, "PreToolUse", self.SID))
        self.assertIsNone(decision)
        # A new, ungranted locator alongside the granted project re-asks.
        cmd2 = ("PROD_GUARD_SESSION_OVERRIDE=r gcloud compute instances "
                "delete vm1 --project acme-prod --zone us-west9-y")
        decision, _ = run_hook(None, home=home, payload=_event_payload(
            cmd2, "PreToolUse", self.SID))
        self.assertEqual(decision, "ask")

    def test_partial_grant_still_prompts_for_the_rest(self):
        home = make_home()
        self.approve(home, self.CMD)
        chain = (self.CMD +
                 " && kubectl --context acme-prd-eu delete ns y")
        decision, reason = run_hook(None, home=home, payload=_event_payload(
            chain, "PreToolUse", self.SID))
        self.assertEqual(decision, "ask")
        self.assertIn("acme-prd-eu", reason)

    def test_bypass_permissions_cannot_mint_or_use_first_ask(self):
        # No human can answer an ask in bypassPermissions: the first use is a
        # hard deny, so an unattended session can never mint a grant.
        home = make_home()
        decision, _ = run_hook(None, home=home, payload=_event_payload(
            self.CMD, "PreToolUse", self.SID, permission_mode="bypassPermissions"))
        self.assertEqual(decision, "deny")

    def test_granted_target_defers_even_in_bypass(self):
        # The grant was minted by a human approval earlier in the session;
        # suppression happens before the bypass escalation.
        home = make_home()
        self.approve(home, self.CMD)
        decision, _ = run_hook(None, home=home, payload=_event_payload(
            self.CMD, "PreToolUse", self.SID, permission_mode="bypassPermissions"))
        self.assertIsNone(decision)

    def test_readonly_prefixed_command_records_nothing(self):
        home = make_home()
        self.approve(home, "PROD_GUARD_SESSION_OVERRIDE=r "
                           "kubectl --context gke_acme_prod-us get pods")
        self.assertFalse(self.grants_file(home).exists())

    def test_missing_session_id_degrades_to_per_command_ask(self):
        home = make_home()
        payload = {"tool_name": "Bash", "tool_input": {"command": self.CMD},
                   "hook_event_name": "PreToolUse"}
        decision, _ = run_hook(None, home=home, payload=payload)
        self.assertEqual(decision, "ask")


class SessionOverrideAdvertisedTests(unittest.TestCase):
    """The deny reason names PROD_GUARD_SESSION_OVERRIDE exactly where a grant
    could be minted from it, and nowhere else.

    The reason is the only in-band channel: an agent that never read the README
    learns the batch form here or not at all. Advertising it on a deny that can
    never grant would be worse than silence — it would send the agent back with
    a prefix that re-prompts every command, which is the shape a human reads as
    the guard ignoring their approval.
    """

    SESSION_VAR = "PROD_GUARD_SESSION_OVERRIDE"

    def test_grantable_deny_names_both_forms(self):
        _sev, reason, grants = guard.deny_prod(
            "kubectl delete ns", "kube-context 'gke_acme_prod-us'",
            ("gke_acme_prod-us",))
        self.assertIn(self.SESSION_VAR, reason)
        self.assertIn("PROD_GUARD_OVERRIDE=<reason>", reason)
        self.assertEqual(grants, ("gke_acme_prod-us",))

    def test_ungrantable_deny_prod_names_only_the_per_command_form(self):
        # deny_prod is reached without grant_targets too (switch-shaped and
        # ambient-resolved denies route through it), so the clause is gated on
        # the argument rather than on the builder.
        _sev, reason, grants = guard.deny_prod(
            "kubectl delete ns", "kube-context 'gke_acme_prod-us'")
        self.assertNotIn(self.SESSION_VAR, reason)
        self.assertIn("PROD_GUARD_OVERRIDE=<reason>", reason)
        self.assertIsNone(grants)

    def test_other_deny_builders_never_offer_the_batch_form(self):
        # Ambient resolutions and shared-state switches are deliberately not
        # session-grantable; their reasons must keep advertising the
        # per-command form alone.
        builders = {
            "deny_ambient": ("kubectl delete ns", "the ambient kube-context",
                             "kubectl --context <ctx>"),
            "deny_switch": ("kubectx bluefin", "the shared kubeconfig",
                            "kubectl --context <ctx>"),
        }
        for name, args in builders.items():
            with self.subTest(builder=name):
                _sev, reason, grants = getattr(guard, name)(*args)
                self.assertNotIn(self.SESSION_VAR, reason)
                self.assertIn("PROD_GUARD_OVERRIDE=<reason>", reason)
                self.assertIsNone(grants)

    def test_end_to_end_explicit_pin_deny_advertises_the_batch_form(self):
        _d, reason = run_hook(
            "kubectl --context gke_acme_prod-us delete ns app")
        self.assertEqual(_d, "deny")
        self.assertIn(self.SESSION_VAR, reason)

    def test_end_to_end_ambient_deny_does_not(self):
        _d, reason = run_hook("kubectl delete ns app",
                              home=make_home(kubeconfig=KUBECONFIG_PROD))
        self.assertEqual(_d, "deny")
        self.assertNotIn(self.SESSION_VAR, reason)


class SessionGrantStoreTests(unittest.TestCase):
    """Unit tests for the grant store: every infrastructure failure must fail
    toward MORE prompts (no grants loaded / nothing recorded), never fewer."""

    def with_home(self):
        home = tempfile.mkdtemp(prefix="prod-guard-grant-home-")
        return home, unittest.mock.patch.dict(os.environ, {"HOME": home})

    def test_record_then_load_roundtrip(self):
        home, patcher = self.with_home()
        with patcher:
            guard.record_session_grants("s1", {"tgt-a", "tgt-b"}, "why", now=1000.0)
            self.assertEqual(guard.load_session_grants("s1", now=1000.0),
                             {"tgt-a", "tgt-b"})
            # TTL boundary: valid at the edge, gone past it.
            edge = 1000.0 + guard.SESSION_GRANT_TTL
            self.assertEqual(guard.load_session_grants("s1", now=edge),
                             {"tgt-a", "tgt-b"})
            self.assertEqual(guard.load_session_grants("s1", now=edge + 1), set())

    def test_first_grant_timestamp_never_slides(self):
        home, patcher = self.with_home()
        with patcher:
            guard.record_session_grants("s1", {"tgt"}, "why", now=1000.0)
            guard.record_session_grants("s1", {"tgt"}, "again", now=5000.0)
            path = guard._session_grants_path("s1")
            grants = json.loads(Path(path).read_text(encoding="utf-8"))["grants"]
            self.assertEqual(len(grants), 1)
            self.assertEqual(grants[0]["ts"], 1000.0)

    def test_corrupt_store_loads_empty_and_recovers_on_write(self):
        home, patcher = self.with_home()
        with patcher:
            path = Path(guard._session_grants_path("s1"))
            path.parent.mkdir(parents=True)
            path.write_text("{not json", encoding="utf-8")
            self.assertEqual(guard.load_session_grants("s1"), set())
            guard.record_session_grants("s1", {"tgt"}, "why", now=1000.0)
            self.assertEqual(guard.load_session_grants("s1", now=1000.0), {"tgt"})

    def test_unusable_session_ids_yield_no_store(self):
        for sid in (None, "", "   ", 42):
            self.assertIsNone(guard._session_grants_path(sid))
            self.assertEqual(guard.load_session_grants(sid), set())

    def test_session_id_is_sanitized_into_a_safe_filename(self):
        # Path separators are stripped, so a hostile session id cannot
        # escape the grants directory.
        home, patcher = self.with_home()
        with patcher:
            path = guard._session_grants_path("../../evil/../x y")
            grants_dir = os.path.join(home, ".claude", "prod-guard",
                                      "session-grants")
            self.assertEqual(os.path.dirname(path), grants_dir)
            self.assertEqual(os.path.basename(path), ".._.._evil_.._x_y.json")


class WiringTests(unittest.TestCase):
    def test_hooks_json_points_at_script(self):
        with open(REPO / "hooks" / "hooks.json", encoding="utf-8") as f:
            hooks = json.load(f)
        for event in ("PreToolUse", "PostToolUse"):
            entries = hooks["hooks"][event]
            self.assertEqual(len(entries), 1, event)
            self.assertEqual(entries[0]["matcher"], "Bash", event)
            cmd = entries[0]["hooks"][0]["command"]
            self.assertEqual(
                cmd, '"${CLAUDE_PLUGIN_ROOT}/scripts/run-python-hook.cmd" '
                     'bash-prod-guard.py', event)
        self.assertTrue(SCRIPT.exists())

    def test_launcher_ships_executable_and_lf(self):
        # hooks.json execs the launcher directly: a lost exec bit is exit 126,
        # and CRLF makes its POSIX half a syntax error. Either way the hook
        # fails, Claude Code lets the command through, and nothing says so.
        launcher = REPO / "scripts" / "run-python-hook.cmd"
        staged = subprocess.run(
            ["git", "ls-files", "-s", "--", str(launcher)], cwd=REPO,
            capture_output=True, text=True).stdout
        self.assertTrue(staged.startswith("100755 "), staged)
        self.assertNotIn(b"\r", launcher.read_bytes())
        self.assertIn("*.cmd text eol=lf",
                      (REPO / ".gitattributes").read_text(encoding="utf-8"))

    @unittest.skipIf(os.name == "nt", "the launcher runs through cmd.exe there")
    def test_wired_command_survives_a_python3_that_does_not_run(self):
        # Q205: the Windows Store alias stub is a python3 on PATH that exits
        # 9009. Model it with a python3 that fails, and a working `python`
        # beside it: a bare `python3` hook emits nothing, the launcher falls
        # through to `python` and decides.
        home = make_home(kubeconfig=KUBECONFIG_KIND)
        bindir = tempfile.mkdtemp(prefix="prod-guard-test-bin-")
        stub = os.path.join(bindir, "python3")
        with open(stub, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\nexit 9\n")
        os.chmod(stub, 0o755)
        os.symlink(sys.executable, os.path.join(bindir, "python"))
        env = {"HOME": home, "PATH": bindir + ":/usr/bin:/bin",
               "CLAUDE_PLUGIN_ROOT": str(REPO)}
        payload = json.dumps({"tool_name": "Bash",
                              "tool_input": {"command": "kubectl delete pod x"}})
        with open(REPO / "hooks" / "hooks.json", encoding="utf-8") as f:
            cmd = json.load(f)["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        outputs = []
        for argv in ([sys.executable, str(SCRIPT)], ["/bin/sh", "-c", cmd]):
            r = run_capped(argv, payload, env, home)
            self.assertEqual(r.returncode, 0, "%s: %r" % (argv[0], r.stderr))
            outputs.append(r.stdout)
        # Two silent defers would compare equal, so pin the decision too.
        self.assertIn('"deny"', outputs[1])
        self.assertEqual(outputs[0], outputs[1])

    def test_plugin_and_marketplace_versions_match(self):
        # One manifest at the monorepo root lists all five guards, so the entry
        # is found by name rather than taken as plugins[0].
        with open(REPO / ".claude-plugin" / "plugin.json", encoding="utf-8") as f:
            plugin = json.load(f)
        with open(REPO.parent.parent / ".claude-plugin" / "marketplace.json",
                  encoding="utf-8") as f:
            market = json.load(f)
        self.assertEqual(plugin["name"], "prod-guard")
        entry = next((p for p in market["plugins"]
                      if p["name"] == "prod-guard"), None)
        self.assertIsNotNone(entry, "marketplace.json does not list this plugin")
        self.assertEqual(plugin["version"], entry["version"])
        self.assertEqual(entry["source"], "./plugins/prod-guard")

    def test_friction_report_command_points_at_script(self):
        # The read-only analyzer command must invoke the real script name.
        cmd_md = REPO / "commands" / "friction-report.md"
        self.assertTrue(cmd_md.exists())
        body = cmd_md.read_text(encoding="utf-8")
        self.assertIn("scripts/friction-report.py", body)
        self.assertTrue((REPO / "scripts" / "friction-report.py").exists())


class MissingSeparatorTests(unittest.TestCase):
    """A command behind a reserved word bash takes with no `;` (Q470)."""

    check = DefaultValueTests.check
    P = DefaultValueTests.P

    def test_the_command_is_judged(self):
        self.check([(row.replace("@", "K PROD"), "deny") for row in (
            "for i do @; done", "! for i do @; done",
            "f() { for i do @; done; }; f a", "{ for i do @; done; }",
            "bash -c 'for i do @; done' x a", "if [[ a ]] then @; fi",
            "while [[ a && b ]] do @; break; done",
            "if a; then [[ b ]] else @; fi",
            "if a; then b; elif [[ c ]] then @; fi",
            "for i do bash <<< '@'; done")])

    def test_a_word_that_only_looks_reserved_splits_nothing(self):
        self.check([(row.replace("@", "K PROD"), None) for row in (
            "echo for i do @", "echo ]] then @", "[ a ]] then @",
            "echo $(true) for i do @", "echo $((1)) for i do @",
            "echo '[[ a ]] then @'", "cat <<'E'\nfor i do @\nE")])

    def test_what_a_coproc_runs_is_judged(self):
        self.check([(row.replace("@", "K PROD"), want) for row, want in (
            ("coproc @", "deny"), ("coproc N { @; }", "deny"),
            ("coproc N for i do @; done", "deny"),
            ("coproc N if @; then true; fi", "deny"),
            ("bash -c 'coproc @'", "deny"), ("coproc bash <<< '@'", "deny"),
            ("C=PROD; coproc K $C", "deny"), ("echo coproc @", None),
            ("'coproc' @", None))])

    def test_the_lines_before_a_quote_that_never_closes(self):
        self.check([(row.replace("@", "K PROD"), want) for row, want in (
            ('@\necho "', "deny"), ("ls\n@\necho 'a\nb", "deny"),
            ("bash -c '@\necho \"'", "deny"), ("bash <<'E'\n@\necho \"\nE", "deny"),
            ('echo `@\necho "`', "deny"), ('@; echo "', None),
            ('ls "$(echo "it\'s")"\n@\necho \'a', "deny"),
            ('ls "${x:-"it\'s"}"\n@\nls "${x:-"it\'s"}"', "deny"),
            ('@\necho "${x:-it\'s}" "$(echo "it\'s")" $(cat <<\'E\'\nok\nE\n)}"', "deny"),
            ('bash -c "true"\n@\necho ) $(cat <<E\nit\'s\nE\n)}"\n'
             'echo \'x\' cat <<E\n$(\nE\n)"', "deny"),
            ('{ @\necho "', None), ('echo "\n@', None))])
        self.assertIn("quote that never closes",
                      run_hook(
            "kubectl delete ns x --context %s\necho \"" % self.P)[1])

    def test_a_target_set_at_the_end_of_the_body(self):
        for head in ("for i do", "while [[ -n $Q ]] do"):
            self.check([("C=kind-ci; %s K $C; C=PROD; done" % head, "deny"),
                        ("C=kind-ci; %s K $C; C=kind-dev; done" % head, None)])


if __name__ == "__main__":
    unittest.main()
