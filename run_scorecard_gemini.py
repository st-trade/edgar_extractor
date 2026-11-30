#!/usr/bin/env python3
"""
Run the Value Investing scorecard via Antigravity CLI (`agy`) using your Gemini subscription.

One isolated headless `agy --print` invocation per question, results saved to
scorecard.db (+ GCS if configured) under llm="gemini". View runs in Streamlit.

Requires:
  agy   # Antigravity CLI installed and signed in with your Google subscription

Example:
  python run_scorecard_gemini.py AAPL --prompt-version v2
  python run_scorecard_gemini.py MSFT --categories "Finance,MOAT Company" --workers 3
  python run_scorecard_gemini.py AAPL --model gemini-4-hydrogen-low --fresh
"""

from __future__ import annotations

import argparse
import os

from scorecard_cloud import load_dotenv

load_dotenv()

from scorecard_runner import (
    DEFAULT_GEMINI_MODEL,
    DEFAULT_STAGGER,
    DEFAULT_WORKERS,
    MAX_WORKERS,
    call_agy_research_agent,
    normalize_agy_effort,
    resolve_agy_cli_bin,
    resolve_workers as _resolve_workers,
    run_parallel_scorecard,
)

LLM_KEY = "gemini"
DEFAULT_TIMEOUT = 600.0


def resolve_workers(cli_workers: int | None) -> int:
    return _resolve_workers(cli_workers, env_var="GEMINI_SCORECARD_WORKERS")


def format_model_label(model: str, effort: str | None) -> str:
    return f"{model}:{effort}" if effort else model


def run_scorecard(
    ticker: str,
    *,
    prompt_version: str,
    model: str,
    effort: str | None,
    workspace: str,
    agy_bin: str | None,
    timeout: float,
    categories: str | None,
    fresh: bool,
    workers: int,
    stagger: float,
) -> int:
    norm_effort = normalize_agy_effort(effort)
    if timeout <= 0:
        raise SystemExit("--timeout must be > 0")
    resolve_agy_cli_bin(agy_bin)

    return run_parallel_scorecard(
        ticker,
        llm_key=LLM_KEY,
        model_name=format_model_label(model, norm_effort),
        prompt_version=prompt_version,
        categories=categories,
        fresh=fresh,
        workers=workers,
        stagger=stagger,
        agent_call=call_agy_research_agent,
        agent_kwargs={
            "model": model,
            "effort": norm_effort,
            "workspace": workspace,
            "agy_bin": agy_bin,
            "timeout": timeout,
        },
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Run scorecard via Antigravity CLI (`agy`, Gemini subscription). "
            f"Questions run in parallel (default {DEFAULT_WORKERS} workers, max {MAX_WORKERS})."
        ),
    )
    parser.add_argument("ticker", help="Ticker symbol, e.g. AAPL")
    parser.add_argument(
        "--prompt-version",
        default="v2",
        help="Prompt set from scorecard_questions.json (default: v2)",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("GEMINI_SCORECARD_MODEL", DEFAULT_GEMINI_MODEL),
        help=(
            f"Antigravity model id from `agy models` (default: {DEFAULT_GEMINI_MODEL} "
            "or GEMINI_SCORECARD_MODEL)"
        ),
    )
    parser.add_argument(
        "--effort",
        default=os.environ.get("GEMINI_SCORECARD_EFFORT"),
        help=(
            "Optional reasoning effort override: low, medium, high, xhigh, max "
            "(default: model's own effort)"
        ),
    )
    parser.add_argument(
        "--agy-bin",
        default=os.environ.get("AGY_CLI_BIN"),
        help="Path to agy CLI executable (default: agy on PATH or AGY_CLI_BIN)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=float(os.environ.get("GEMINI_SCORECARD_TIMEOUT", DEFAULT_TIMEOUT)),
        help=f"Per-question timeout in seconds (default: {int(DEFAULT_TIMEOUT)})",
    )
    parser.add_argument(
        "--workspace",
        default=os.path.dirname(os.path.abspath(__file__)),
        help="Local cwd for the agent (default: repo root)",
    )
    parser.add_argument(
        "--categories",
        default="all",
        help='Comma-separated categories, or "all". Include "Circulo de Competencia" explicitly for context questions.',
    )
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="Discard prior run for this ticker/llm/prompt and start fresh",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help=(
            f"Max concurrent question agents (default: {DEFAULT_WORKERS} or "
            "GEMINI_SCORECARD_WORKERS; max 10)"
        ),
    )
    parser.add_argument(
        "--stagger",
        type=float,
        default=DEFAULT_STAGGER,
        help="Seconds between starting each new agent (default: 1; use 0 for none)",
    )
    args = parser.parse_args()

    cats = (
        None
        if args.categories.lower() in ("all", "todas", "*")
        else args.categories
    )
    run_scorecard(
        args.ticker,
        prompt_version=args.prompt_version,
        model=args.model,
        effort=args.effort,
        workspace=args.workspace,
        agy_bin=args.agy_bin,
        timeout=args.timeout,
        categories=cats,
        fresh=args.fresh,
        workers=resolve_workers(args.workers),
        stagger=args.stagger,
    )


if __name__ == "__main__":
    main()
