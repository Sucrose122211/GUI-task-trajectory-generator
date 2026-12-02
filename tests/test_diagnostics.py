import json
import unittest

from gui_trajectory.diagnostics import summarize


class DiagnosticsTest(unittest.TestCase):
    def test_nested_error_codes_and_status_without_payload_or_secrets(self):
        raw = json.dumps(
            {
                "type": "error",
                "message": json.dumps(
                    {
                        "status": 400,
                        "error": {
                            "code": "model_not_found",
                            "subreason": "model_not_in_accessible_catalog",
                            "token": "PRIVATE_TOKEN",
                        },
                    }
                ),
            }
        )
        result = summarize(raw, "Authorization: Bearer PRIVATE_TOKEN", exit_code=1)
        self.assertEqual(result["event_counts"], {"error": 1})
        self.assertEqual(result["http_error_statuses"], [400])
        self.assertIn("model_not_found", result["error_codes"])
        self.assertIn("model_not_in_accessible_catalog", result["error_codes"])
        self.assertNotIn("PRIVATE_", json.dumps(result))

    def test_untrusted_types_are_ignored(self):
        raw = "\n".join(
            [
                json.dumps({"type": ["PRIVATE_TOKEN"]}),
                json.dumps({"type": "PRIVATE_TOKEN", "item": {"type": [1]}}),
            ]
        )
        result = summarize(raw, "")
        self.assertEqual(result["event_counts"], {})
        self.assertEqual(result["item_counts"], {})

    def test_assistant_and_reasoning_content_cannot_create_false_error_signals(self):
        raw = json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "agent_message",
                    "text": "Select TLS certificate, retrying HTTP 503",
                },
            }
        )
        result = summarize(raw, "", exit_code=0)
        self.assertEqual(result["connection_markers"], {})
        self.assertEqual(result["http_error_statuses"], [])
