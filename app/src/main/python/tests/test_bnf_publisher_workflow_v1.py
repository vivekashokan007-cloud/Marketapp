"""The publisher step holds the Supabase SERVICE-ROLE key, so workflow inputs must never reach the shell as code (Codex review 8 Dec 2026).

The test extracts the REAL `run:` script of the publish step from the workflow YAML, executes it under bash with hostile `INPUT_*` values in a scratch
directory whose `tools/bnf_artifact_job.py` is a recorder, and checks what reached the job. It also checks the YAML itself: no workflow-input or event
expression is interpolated into any script text; the key is passed through the environment only."""
import os
import re
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", "..", "..", ".."))
WF = os.path.join(REPO, ".github", "workflows", "bnf-artifact-publisher.yml")


def _lines():
    with open(WF, encoding="utf-8") as fh:
        return fh.read().split("\n")


def steps():
    """The job's steps as {name, env:{}, run:str}, read straight from the file (no YAML library: CI's Python has none). The workflow uses one fixed
    layout: steps at 6-space `- ` items, keys at 8, `env:` entries at 10, `run: |` blocks at 10."""
    out, cur = [], None
    ls = _lines()
    start = next(n for n, l in enumerate(ls) if l.strip() == "steps:")
    n = start + 1
    while n < len(ls):
        l = ls[n]
        if re.match(r"^      - ", l):
            cur = {"name": None, "env": {}, "run": ""}
            out.append(cur)
            m = re.match(r"^      - name: (.*)$", l)
            if m:
                cur["name"] = m.group(1).strip()
        elif cur is not None:
            m = re.match(r"^        name: (.*)$", l)
            if m:
                cur["name"] = m.group(1).strip()
            if re.match(r"^        env:\s*$", l):
                n += 1
                while n < len(ls) and (ls[n].startswith("          ") or not ls[n].strip()):
                    mm = re.match(r"^          ([A-Z_]+): (.*)$", ls[n])
                    if mm:
                        cur["env"][mm.group(1)] = mm.group(2).strip()
                    n += 1
                continue
            if re.match(r"^        run: \|\s*$", l):
                n += 1
                block = []
                while n < len(ls) and (ls[n].startswith("          ") or not ls[n].strip()):
                    block.append(ls[n][10:] if ls[n].startswith("          ") else "")
                    n += 1
                cur["run"] = "\n".join(block)
                continue
            m = re.match(r"^        run: (.+)$", l)
            if m and not m.group(1).strip().startswith("|"):
                cur["run"] = m.group(1)
        n += 1
    return out


def job_if():
    return next(l.split("if:", 1)[1].strip() for l in _lines() if l.startswith("    if:"))


def publish_step():
    return next(s for s in steps() if s["name"] == "Build and (optionally) publish")


class WorkflowStructure(unittest.TestCase):
    def test_no_expression_is_interpolated_into_any_script_text(self):
        all_steps = steps()
        self.assertGreaterEqual(len(all_steps), 3)
        for step in all_steps:
            self.assertNotIn("${{", step["run"], "an expression inside a run: script is shell injection: %r" % step["name"])
        self.assertTrue(publish_step()["run"].strip(), "the publish step script was found")

    def test_inputs_reach_the_script_only_through_environment_variables_and_the_key_is_env_only(self):
        env = publish_step()["env"]
        self.assertEqual(env["INPUT_SESSION"], "${{ github.event.inputs.session }}")
        self.assertEqual(env["INPUT_PUBLISH"], "${{ github.event.inputs.publish }}")
        self.assertEqual(env["EVENT_NAME"], "${{ github.event_name }}")
        self.assertEqual(env["SUPABASE_SERVICE_ROLE_KEY"], "${{ secrets.SUPABASE_SERVICE_ROLE_KEY }}")
        self.assertNotIn("SUPABASE_SERVICE_ROLE_KEY", publish_step()["run"], "the key is never named in the script text: it is only in the process environment")

    def test_the_job_condition_lets_manual_dispatch_through_and_keeps_the_schedule_main_and_enable_gated(self):
        cond = job_if()
        self.assertIn("github.event_name == 'workflow_dispatch'", cond)
        self.assertIn("vars.BNF_ARTIFACT_PUBLISHER_ENABLED == 'true'", cond)
        self.assertIn("github.ref == 'refs/heads/main'", cond)
        # the schedule alternative is the ONLY place the enable variable and main are required together at job level
        self.assertEqual(cond.count("github.event_name"), 1)

    def test_the_gate_step_comes_first_holds_no_secret_and_takes_every_value_from_env(self):
        all_steps = steps()
        gate = all_steps[0]
        self.assertEqual(gate["name"], "Gate (no secrets)")
        self.assertFalse([k for k in gate["env"] if "SECRET" in k or "KEY" in k or "secrets." in gate["env"][k]])
        self.assertEqual(gate["env"]["INPUT_REVIEWED_SHA"], "${{ github.event.inputs.reviewed_sha }}")
        self.assertEqual(gate["env"]["ENABLED"], "${{ vars.BNF_ARTIFACT_PUBLISHER_ENABLED }}")
        self.assertEqual(gate["env"]["HEAD_SHA"], "${{ github.sha }}")


class WorkflowGate(unittest.TestCase):
    """Runs the REAL gate script."""
    SHA = "a" * 40

    def gate(self, **kw):
        env = dict(os.environ, EVENT_NAME="workflow_dispatch", REF="refs/heads/main", HEAD_SHA=self.SHA, ENABLED="", INPUT_PUBLISH="false",
                   INPUT_REVIEWED_SHA="")
        env.update(kw)
        script = steps()[0]["run"]
        p = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)
        return p.returncode, p.stdout + p.stderr

    def test_a_dry_run_needs_no_enable_variable_on_main_or_on_a_reviewed_candidate_ref(self):
        self.assertEqual(self.gate()[0], 0)
        self.assertEqual(self.gate(REF="refs/heads/candidate-build/b556-pub", INPUT_REVIEWED_SHA=self.SHA)[0], 0)

    def test_publishing_needs_the_variable(self):
        rc, out = self.gate(INPUT_PUBLISH="true")
        self.assertNotEqual(rc, 0); self.assertIn("disabled", out)
        self.assertEqual(self.gate(INPUT_PUBLISH="true", ENABLED="true")[0], 0)
        self.assertNotEqual(self.gate(INPUT_PUBLISH="true", ENABLED="TRUE")[0], 0)

    def test_a_non_main_ref_needs_a_candidate_build_name_and_the_exact_reviewed_commit(self):
        for ref in ("refs/heads/fix/anything", "refs/heads/candidate-build/", "refs/heads/candidate-build/a b", "refs/heads/candidate-build/x;y",
                    "refs/tags/candidate-build/x", "refs/heads/candidate-build/a/b"):
            self.assertNotEqual(self.gate(REF=ref, INPUT_REVIEWED_SHA=self.SHA)[0], 0, ref)
        ref = "refs/heads/candidate-build/ok-1.2"
        self.assertNotEqual(self.gate(REF=ref)[0], 0, "missing reviewed_sha")
        self.assertNotEqual(self.gate(REF=ref, INPUT_REVIEWED_SHA="b" * 40)[0], 0, "ref moved after review")
        self.assertNotEqual(self.gate(REF=ref, INPUT_REVIEWED_SHA="abc")[0], 0, "short sha")
        self.assertNotEqual(self.gate(REF=ref, INPUT_REVIEWED_SHA=self.SHA.upper())[0], 0)

    def test_the_schedule_runs_only_from_main_and_only_when_enabled(self):
        self.assertNotEqual(self.gate(EVENT_NAME="schedule")[0], 0)
        self.assertNotEqual(self.gate(EVENT_NAME="schedule", ENABLED="true", REF="refs/heads/candidate-build/x")[0], 0)
        self.assertEqual(self.gate(EVENT_NAME="schedule", ENABLED="true")[0], 0)

    def test_publish_input_and_event_are_validated_in_the_gate_too(self):
        for bad in ("TRUE", "yes", "", "true; touch /tmp/bnf_gate_pwned"):
            self.assertNotEqual(self.gate(INPUT_PUBLISH=bad, ENABLED="true")[0], 0, bad)
        self.assertNotEqual(self.gate(EVENT_NAME="push")[0], 0)
        self.assertFalse(os.path.exists("/tmp/bnf_gate_pwned"))


class WorkflowShell(unittest.TestCase):
    """Executes the real step script. `python3` inside it is the real interpreter, but the job script is a recorder."""

    def run_step(self, event="workflow_dispatch", session="auto", publish="false"):
        script = publish_step()["run"]
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "tools"))
            os.makedirs(os.path.join(root, "research", "bnf_legacy_panel_20261205", "out_v2"))
            with open(os.path.join(root, "tools", "bnf_artifact_job.py"), "w") as fh:
                fh.write("import json, pathlib, sys\n"
                         "pathlib.Path('args.json').write_text(json.dumps(sys.argv[1:]))\n"
                         "if '--dry-run-output-dir' in sys.argv:\n"
                         "    pathlib.Path(sys.argv[sys.argv.index('--dry-run-output-dir') + 1]).mkdir(parents=True)\n")
            env = dict(os.environ, SUPABASE_URL="https://example.invalid", SUPABASE_SERVICE_ROLE_KEY="TEST_NOT_A_SECRET",
                       INPUT_SESSION=session, INPUT_PUBLISH=publish, EVENT_NAME=event,
                       RUNNER_TEMP=os.path.join(root, "runner-temp"), GITHUB_SHA="a" * 40)
            p = subprocess.run(["bash", "-c", script], cwd=root, env=env, capture_output=True, text=True, timeout=60)
            args = None
            if os.path.exists(os.path.join(root, "args.json")):
                import json
                with open(os.path.join(root, "args.json")) as fh:
                    args = json.load(fh)
                if "--dry-run-output-dir" in args:
                    retained = os.path.join(root, "runner-temp", "bnf-dry-run")
                    self.assertEqual(args[args.index("--dry-run-output-dir") + 1], retained)
                    if p.returncode == 0:
                        with open(os.path.join(retained, "source_commit.txt")) as fh:
                            self.assertEqual(fh.read(), "a" * 40 + "\n")
            marker = os.path.exists(os.path.join(root, "PWNED")) or os.path.exists("/tmp/bnf_publisher_pwned")
            return p.returncode, args, marker, p.stdout + p.stderr

    def test_a_valid_manual_dry_run_and_a_valid_manual_publish_reach_the_job_exactly(self):
        rc, args, _, out = self.run_step(session="2026-12-08", publish="false")
        self.assertEqual(rc, 0, out)
        self.assertEqual(args[args.index("--session") + 1], "2026-12-08")
        self.assertNotIn("--publish", args)
        rc, args, _, out = self.run_step(session="auto", publish="true")
        self.assertEqual(rc, 0, out)
        self.assertIn("--publish", args); self.assertNotIn("--ensure", args)

    def test_the_schedule_publishes_with_ensure_and_auto_and_ignores_any_input(self):
        rc, args, _, out = self.run_step(event="schedule", session="2020-01-01; x", publish="whatever")
        self.assertEqual(rc, 0, out)
        self.assertEqual(args[args.index("--session") + 1], "auto")
        self.assertIn("--publish", args); self.assertIn("--ensure", args)

    def test_hostile_session_values_are_rejected_before_the_job_runs_and_never_executed(self):
        hostile = ["2026-12-08; touch /tmp/bnf_publisher_pwned", "$(touch /tmp/bnf_publisher_pwned)", "`touch /tmp/bnf_publisher_pwned`",
                   "auto; touch /tmp/bnf_publisher_pwned", "2026-12-08\ntouch /tmp/bnf_publisher_pwned", "auto && true", "2026-13-45", "2026-02-30",
                   "../../x", "", " ", "AUTO", "2026-12-8"]
        for bad in hostile:
            rc, args, pwned, out = self.run_step(session=bad)
            self.assertNotEqual(rc, 0, "accepted %r: %s" % (bad, out))
            self.assertIsNone(args, "the job must not run for %r" % bad)
            self.assertFalse(pwned, "command injection executed for %r" % bad)
        self.assertFalse(os.path.exists("/tmp/bnf_publisher_pwned"))

    def test_publish_must_be_exactly_true_or_false_and_unknown_events_are_refused(self):
        for bad in ("TRUE", "yes", "true; touch /tmp/bnf_publisher_pwned", "", "1"):
            rc, args, pwned, out = self.run_step(publish=bad)
            self.assertNotEqual(rc, 0, bad); self.assertIsNone(args); self.assertFalse(pwned)
        rc, args, _, _ = self.run_step(event="push")
        self.assertNotEqual(rc, 0); self.assertIsNone(args)


if __name__ == "__main__":
    unittest.main()
