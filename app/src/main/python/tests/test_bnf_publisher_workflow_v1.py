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

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", "..", "..", ".."))
WF = os.path.join(REPO, ".github", "workflows", "bnf-artifact-publisher.yml")


def load():
    with open(WF, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def publish_step():
    steps = load()["jobs"]["publish"]["steps"]
    return next(s for s in steps if s.get("name") == "Build and (optionally) publish")


class WorkflowStructure(unittest.TestCase):
    def test_no_expression_is_interpolated_into_any_script_text(self):
        for step in load()["jobs"]["publish"]["steps"]:
            run = step.get("run") or ""
            self.assertNotIn("${{", run, "an expression inside a run: script is shell injection: %r" % step.get("name"))

    def test_inputs_reach_the_script_only_through_environment_variables_and_the_key_is_env_only(self):
        env = publish_step()["env"]
        self.assertEqual(env["INPUT_SESSION"], "${{ github.event.inputs.session }}")
        self.assertEqual(env["INPUT_PUBLISH"], "${{ github.event.inputs.publish }}")
        self.assertEqual(env["EVENT_NAME"], "${{ github.event_name }}")
        self.assertEqual(env["SUPABASE_SERVICE_ROLE_KEY"], "${{ secrets.SUPABASE_SERVICE_ROLE_KEY }}")
        self.assertNotIn("SUPABASE_SERVICE_ROLE_KEY", publish_step()["run"].replace('SUPABASE_SERVICE_ROLE_KEY"', ""), "the key is never expanded in the script text")

    def test_the_job_is_inert_unless_enabled_and_on_main(self):
        cond = load()["jobs"]["publish"]["if"]
        self.assertIn("vars.BNF_ARTIFACT_PUBLISHER_ENABLED == 'true'", cond)
        self.assertIn("github.ref == 'refs/heads/main'", cond)


class WorkflowShell(unittest.TestCase):
    """Executes the real step script. `python3` inside it is the real interpreter, but the job script is a recorder."""

    def run_step(self, event="workflow_dispatch", session="auto", publish="false"):
        script = publish_step()["run"]
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "tools"))
            os.makedirs(os.path.join(root, "research", "bnf_legacy_panel_20261205", "out_v2"))
            with open(os.path.join(root, "tools", "bnf_artifact_job.py"), "w") as fh:
                fh.write("import json, sys\nopen('args.json','w').write(json.dumps(sys.argv[1:]))\n")
            env = dict(os.environ, SUPABASE_URL="https://example.invalid", SUPABASE_SERVICE_ROLE_KEY="TEST_NOT_A_SECRET",
                       INPUT_SESSION=session, INPUT_PUBLISH=publish, EVENT_NAME=event)
            p = subprocess.run(["bash", "-c", script], cwd=root, env=env, capture_output=True, text=True, timeout=60)
            args = None
            if os.path.exists(os.path.join(root, "args.json")):
                import json
                with open(os.path.join(root, "args.json")) as fh:
                    args = json.load(fh)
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
