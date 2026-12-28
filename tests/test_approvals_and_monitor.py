"""Unit tests for waiting-step inspection, interaction payloads, and approval alerts."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "000000:TEST_TOKEN")
os.environ.setdefault("ALLOWED_USER_ID", "123456789")

from antigravity_client import AntigravityClient
import bot


class TrajectoryInspectionTests(unittest.TestCase):
    def test_detects_waiting_run_command_and_background_tasks(self) -> None:
        traj = {
            "status": "CASCADE_RUN_STATUS_RUNNING",
            "numTotalSteps": 4,
            "trajectory": {
                "trajectoryId": "traj-123",
                "steps": [
                    {"type": "CORTEX_STEP_TYPE_USER_INPUT", "status": "CORTEX_STEP_STATUS_DONE"},
                    {"type": "CORTEX_STEP_TYPE_RUN_COMMAND", "status": "CORTEX_STEP_STATUS_RUNNING"},
                    {"type": "CORTEX_STEP_TYPE_INVOKE_SUBAGENT", "status": "CORTEX_STEP_STATUS_PENDING"},
                    {
                        "type": "CORTEX_STEP_TYPE_RUN_COMMAND",
                        "status": "CORTEX_STEP_STATUS_WAITING",
                        "stepIndex": 3,
                        "requestedInteraction": {
                            "runCommand": {"proposedCommandLine": "npm test"}
                        },
                    },
                ],
            },
        }
        info = AntigravityClient.inspect_trajectory_state(traj)
        self.assertEqual(info["status"], "CASCADE_RUN_STATUS_RUNNING")
        self.assertEqual(info["trajectory_id"], "traj-123")
        self.assertEqual(info["running_background_count"], 2)
        self.assertEqual(len(info["waiting_steps"]), 1)
        w = info["waiting_steps"][0]
        self.assertEqual(w["step_index"], 3)
        self.assertEqual(w["kind"], "runCommand")
        self.assertEqual(w["spec"]["proposedCommandLine"], "npm test")

    def test_idle_with_zero_running_background_tasks(self) -> None:
        traj = {
            "status": "CASCADE_RUN_STATUS_IDLE",
            "numTotalSteps": 2,
            "trajectory": {
                "trajectoryId": "traj-456",
                "steps": [
                    {"type": "CORTEX_STEP_TYPE_RUN_COMMAND", "status": "CORTEX_STEP_STATUS_DONE"},
                    {"type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE", "status": "CORTEX_STEP_STATUS_DONE"},
                ],
            },
        }
        info = AntigravityClient.inspect_trajectory_state(traj)
        self.assertEqual(info["status"], "CASCADE_RUN_STATUS_IDLE")
        self.assertEqual(info["running_background_count"], 0)
        self.assertEqual(info["waiting_steps"], [])


class InteractionPayloadTests(unittest.TestCase):
    def test_build_run_command_approve_and_reject(self) -> None:
        spec = {"proposedCommandLine": "git status"}
        approve_payload = AntigravityClient.build_interaction_payload("runCommand", spec, approve=True)
        reject_payload = AntigravityClient.build_interaction_payload("runCommand", spec, approve=False)
        self.assertEqual(
            approve_payload,
            {
                "runCommand": {
                    "confirm": True,
                    "proposedCommandLine": "git status",
                    "submittedCommandLine": "git status",
                }
            },
        )
        self.assertFalse(reject_payload["runCommand"]["confirm"])

    def test_build_permission_and_ask_question_payloads(self) -> None:
        perm_spec = {"absolutePathUri": "file:///C:/secret.txt"}
        perm_payload = AntigravityClient.build_interaction_payload("permission", perm_spec, approve=True)
        self.assertEqual(
            perm_payload,
            {
                "permission": {
                    "allow": True,
                    "scope": "PERMISSION_SCOPE_ONCE",
                    "absolutePathUri": "file:///C:/secret.txt",
                }
            },
        )

        q_spec = {
            "questions": [
                {
                    "question": "Which mode?",
                    "isMultiSelect": False,
                    "options": [{"id": "opt1", "text": "Fast"}, {"text": "Safe"}],
                }
            ]
        }
        q_ans = AntigravityClient.build_interaction_payload("askQuestion", q_spec, approve=True, option_index=0)
        self.assertEqual(q_ans["askQuestion"]["cancelled"], False)
        self.assertEqual(q_ans["askQuestion"]["responses"][0]["selectedOptionIds"], ["opt1"])

        q_ans2 = AntigravityClient.build_interaction_payload("askQuestion", q_spec, approve=True, option_index=1)
        self.assertEqual(q_ans2["askQuestion"]["responses"][0]["writeInResponse"], "Safe")

        q_cancel = AntigravityClient.build_interaction_payload("askQuestion", q_spec, approve=False)
        self.assertEqual(q_cancel, {"askQuestion": {"cancelled": True, "responses": []}})

    def test_unknown_interaction_returns_none(self) -> None:
        self.assertIsNone(AntigravityClient.build_interaction_payload("confirmBrowserSetup", {}, approve=True))


class TelegramAlertTests(unittest.TestCase):
    def tearDown(self) -> None:
        bot.pending_interactions.clear()
        bot.notified_waiting_steps.clear()

    def test_callback_data_under_64_bytes_for_run_command(self) -> None:
        step = {
            "step_index": 12,
            "step_type": "CORTEX_STEP_TYPE_RUN_COMMAND",
            "kind": "runCommand",
            "spec": {"proposedCommandLine": "rm -rf build && npm run build"},
        }
        text, kb, token = bot._build_waiting_alert("Long Chat Title", "conv-uuid-1234", "traj-99", step)
        self.assertIn("Waiting for Command Approval", text)
        self.assertIn("npm run build", text)
        self.assertIsNotNone(kb)
        for row in kb.inline_keyboard:
            for btn in row:
                self.assertLessEqual(len(btn.callback_data.encode("utf-8")), 64)
        self.assertIn(token, bot.pending_interactions)

    def test_ask_question_alert_builds_option_buttons(self) -> None:
        step = {
            "step_index": 5,
            "step_type": "CORTEX_STEP_TYPE_GENERIC",
            "kind": "askQuestion",
            "spec": {
                "questions": [
                    {
                        "question": "Deploy now?",
                        "isMultiSelect": False,
                        "options": [{"text": "Yes"}, {"text": "No"}],
                    }
                ]
            },
        }
        text, kb, _ = bot._build_waiting_alert("Deploy Chat", "conv-2", "traj-2", step)
        self.assertIn("Deploy now?", text)
        self.assertEqual(len(kb.inline_keyboard), 3)
        self.assertTrue(kb.inline_keyboard[0][0].callback_data.endswith(":opt:0"))

    def test_workflows_menu_and_aliases(self) -> None:
        text, kb, mode = bot._render_workflows({"rich_messages": True})
        self.assertEqual(mode, "rich")
        self.assertIn("Antigravity Workflows", text)
        self.assertEqual(bot.AG_WORKFLOW_ALIASES["grill_me"], "/grill-me")
        self.assertEqual(bot.AG_WORKFLOW_ALIASES["brainstorm"], "/brainstorming")
        self.assertGreaterEqual(len(kb.inline_keyboard), 4)


if __name__ == "__main__":
    unittest.main()
