"""Tests for Antigravity CLI (`agy`) scorecard runner and shared parallel helpers."""

from __future__ import annotations

import json
import os
import subprocess
import unittest
from unittest.mock import patch

import run_scorecard_gemini as rsg
import scorecard_runner as sr


class AgyScorecardTests(unittest.TestCase):
    def test_resolve_workers_uses_gemini_env_var(self):
        with patch.dict(os.environ, {"GEMINI_SCORECARD_WORKERS": "5"}):
            self.assertEqual(rsg.resolve_workers(None), 5)
        with patch.dict(os.environ, {"GEMINI_SCORECARD_WORKERS": "5"}):
            self.assertEqual(rsg.resolve_workers(2), 2)
        with patch.dict(os.environ, {"GEMINI_SCORECARD_WORKERS": "bad"}):
            with self.assertRaises(SystemExit):
                rsg.resolve_workers(None)

    def test_effort_and_model_label(self):
        self.assertEqual(sr.normalize_agy_effort("LOW"), "low")
        self.assertIsNone(sr.normalize_agy_effort("default"))
        with self.assertRaises(SystemExit):
            sr.normalize_agy_effort("turbo")

        self.assertEqual(
            rsg.format_model_label("gemini-4-hydrogen-low", None),
            "gemini-4-hydrogen-low",
        )
        self.assertEqual(
            rsg.format_model_label("gemini-4-hydrogen-high", "medium"),
            "gemini-4-hydrogen-high:medium",
        )

    def test_parse_agy_cli_output(self):
        self.assertEqual(
            sr.parse_agy_cli_output(
                json.dumps({"status": "SUCCESS", "response": "Hola\nCALIFICACION: 8\n"})
            ),
            "Hola\nCALIFICACION: 8",
        )
        self.assertEqual(sr.parse_agy_cli_output("plain answer"), "plain answer")
        with self.assertRaises(RuntimeError):
            sr.parse_agy_cli_output('{"error": {"message": "429 rate limit"}}')
        with self.assertRaises(RuntimeError):
            sr.parse_agy_cli_output('{"status": "ERROR", "response": "boom"}')

    def test_call_agy_cli_passes_flags_and_print_prompt(self):
        captured: dict = {}

        def fake_run(cmd, *, cwd, **kwargs):
            captured["cmd"] = cmd
            captured["cwd"] = cwd
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {"status": "SUCCESS", "response": "Analisis completo\nCALIFICACION: 9\n"}
                ),
                stderr="",
            )

        with patch.object(sr, "resolve_agy_cli_bin", return_value="agy.exe"):
            with patch.object(sr.subprocess, "run", side_effect=fake_run):
                out = sr.call_agy_research_agent(
                    "Pregunta prueba",
                    model="gemini-4-hydrogen-low",
                    effort=None,
                    workspace="/tmp/repo",
                    timeout=120.0,
                )

        self.assertIn("CALIFICACION: 9", out)
        self.assertEqual(captured["cmd"][0], "agy.exe")
        self.assertIn("--model", captured["cmd"])
        self.assertIn("gemini-4-hydrogen-low", captured["cmd"])
        self.assertIn("--output-format", captured["cmd"])
        self.assertIn("json", captured["cmd"])
        self.assertIn("--dangerously-skip-permissions", captured["cmd"])
        self.assertIn("--disable-slash-commands", captured["cmd"])
        self.assertIn("--print-timeout", captured["cmd"])
        self.assertIn("120s", captured["cmd"])
        print_arg = next(a for a in captured["cmd"] if a.startswith("--print="))
        self.assertIn("Pregunta prueba", print_arg)
        self.assertEqual(captured["cwd"], "/tmp/repo")

    def test_call_agy_cli_retries_rate_limit_and_fails_fast_on_auth(self):
        attempts = [0]

        def fake_rate_limit(cmd, **_kwargs):
            attempts[0] += 1
            if attempts[0] == 1:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="429 rate limit")
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout='{"status": "SUCCESS", "response": "OK CALIFICACION: 7"}',
                stderr="",
            )

        with patch.object(sr, "resolve_agy_cli_bin", return_value="agy.exe"):
            with patch.object(sr.subprocess, "run", side_effect=fake_rate_limit):
                with patch.object(sr.time, "sleep") as mock_sleep:
                    out = sr.call_agy_research_agent("P", base_delay=0.1)
        self.assertEqual(attempts[0], 2)
        self.assertIn("OK", out)
        mock_sleep.assert_called_once()

        def fake_auth(cmd, **_kwargs):
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="Unauthorized: please sign in"
            )

        with patch.object(sr, "resolve_agy_cli_bin", return_value="agy.exe"):
            with patch.object(sr.subprocess, "run", side_effect=fake_auth):
                with self.assertRaises(RuntimeError):
                    sr.call_agy_research_agent("P", max_retries=3, base_delay=0.01)

    def test_run_scorecard_persists_gemini_llm_and_model_label(self):
        questions = [
            {"id": 1, "categoria": "Circulo de Competencia", "pregunta": "Q1"},
            {"id": 2, "categoria": "Finance", "pregunta": "Q2"},
        ]
        saved: list[tuple] = []
        finalized: list[tuple] = []

        with (
            patch.object(rsg, "resolve_agy_cli_bin", return_value="agy.exe"),
            patch.object(sr, "gcs_download"),
            patch.object(sr, "init_db"),
            patch.object(sr, "load_questions", return_value=questions),
            patch.object(sr, "get_sp500_list", return_value=[]),
            patch.object(sr, "create_run", return_value=42) as mock_create,
            patch.object(sr, "get_answered_question_ids", side_effect=[set(), {1, 2}]),
            patch.object(
                rsg,
                "call_agy_research_agent",
                side_effect=["Contexto", "Detalle\nCALIFICACION: 8"],
            ),
            patch.object(sr, "save_answer", side_effect=lambda *a: saved.append(a)),
            patch.object(sr, "get_answers", return_value=[]),
            patch.object(sr, "compute_scores", return_value=({"Finance": 8.0}, 8.0)),
            patch.object(sr, "finalize_run", side_effect=lambda *a: finalized.append(a)),
        ):
            run_id = rsg.run_scorecard(
                "aapl",
                prompt_version="v2",
                model="gemini-4-hydrogen-low",
                effort=None,
                workspace=".",
                agy_bin=None,
                timeout=120.0,
                categories=None,
                fresh=True,
                workers=2,
                stagger=0.0,
            )

        self.assertEqual(run_id, 42)
        mock_create.assert_called_once_with(
            "AAPL", "gemini", "v2", "gemini-4-hydrogen-low"
        )
        self.assertEqual(len(saved), 2)
        self.assertEqual(finalized, [(42, {"Finance": 8.0}, 8.0)])


if __name__ == "__main__":
    unittest.main()
