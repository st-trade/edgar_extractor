#!/usr/bin/env python3
"""
Run the Value Investing scorecard via Cursor Agent SDK (local machine or cloud VM).

One isolated research agent per question (Agent.prompt one-shot), results saved
to scorecard.db (+ GCS if configured). View runs in the Streamlit Scorecard page.

Requires:
  export CURSOR_API_KEY=...
  pip install cursor-sdk

Example:
  python3 run_scorecard_cursor.py AAPL --prompt-version v2
  python3 run_scorecard_cursor.py MSFT --categories Finance,MOAT Company --workers 4
  python3 run_scorecard_cursor.py AAPL --fresh --stagger 0
"""

from __future__ import annotations

import argparse
import os
import threading
from typing import Callable

from scorecard_cloud import load_dotenv

load_dotenv()

from scorecard_db import save_answer
from scorecard_runner import (
    DEFAULT_STAGGER,
    DEFAULT_WORKERS,
    MAX_WORKERS,
    MIN_WORKERS,
    call_cursor_research_agent,
    clamp_workers,
    parse_categories as _parse_categories,
    resolve_workers as _resolve_workers,
    run_parallel_phase as _shared_run_parallel_phase,
    run_parallel_scorecard,
)

LLM_KEY = "cursor"


def resolve_workers(cli_workers: int | None) -> int:
    return _resolve_workers(cli_workers, env_var="CURSOR_SCORECARD_WORKERS")


def run_parallel_phase(
    questions: list[dict],
    *,
    phase_label: str,
    total: int,
    run_id: int,
    ticker: str,
    prompt_version: str,
    co_info: dict | None,
    model: str,
    api_key: str,
    workspace: str,
    workers: int,
    stagger: float,
    scored: bool,
    persist_lock: threading.Lock,
    progress_lock: threading.Lock,
    done_counter: list[int],
    errors: list[str],
    errors_lock: threading.Lock,
    agent_call: Callable[..., str] = call_cursor_research_agent,
    save_fn: Callable[..., None] = save_answer,
    progress_ticker_interval: float = 5.0,
) -> None:
    _shared_run_parallel_phase(
        questions,
        phase_label=phase_label,
        total=total,
        run_id=run_id,
        ticker=ticker,
        prompt_version=prompt_version,
        co_info=co_info,
        workers=workers,
        stagger=stagger,
        scored=scored,
        persist_lock=persist_lock,
        progress_lock=progress_lock,
        done_counter=done_counter,
        errors=errors,
        errors_lock=errors_lock,
        agent_call=agent_call,
        agent_kwargs={"model": model, "api_key": api_key, "workspace": workspace},
        save_fn=save_fn,
        progress_ticker_interval=progress_ticker_interval,
    )


def run_scorecard(
    ticker: str,
    *,
    prompt_version: str,
    model: str,
    api_key: str,
    workspace: str,
    categories: str | None,
    fresh: bool,
    workers: int,
    stagger: float,
) -> int:
    return run_parallel_scorecard(
        ticker,
        llm_key=LLM_KEY,
        model_name=model,
        prompt_version=prompt_version,
        categories=categories,
        fresh=fresh,
        workers=workers,
        stagger=stagger,
        agent_call=call_cursor_research_agent,
        agent_kwargs={"model": model, "api_key": api_key, "workspace": workspace},
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Run scorecard via Cursor Agent SDK. Questions run in parallel "
            f"(default {DEFAULT_WORKERS} workers, max {MAX_WORKERS})."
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
        default=os.environ.get("CURSOR_SCORECARD_MODEL", "composer-2.5"),
        help="Cursor model id (default: composer-2.5 or CURSOR_SCORECARD_MODEL)",
    )
    parser.add_argument(
        "--api-key",
        default=os.environ.get("CURSOR_API_KEY"),
        help="Cursor API key (default: CURSOR_API_KEY env)",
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
            "CURSOR_SCORECARD_WORKERS; max 10)"
        ),
    )
    parser.add_argument(
        "--stagger",
        type=float,
        default=DEFAULT_STAGGER,
        help="Seconds between starting each new agent (default: 1; use 0 for none)",
    )
    args = parser.parse_args()

    if not args.api_key:
        raise SystemExit("Set CURSOR_API_KEY or pass --api-key")

    cats = (
        None
        if args.categories.lower() in ("all", "todas", "*")
        else args.categories
    )
    run_scorecard(
        args.ticker,
        prompt_version=args.prompt_version,
        model=args.model,
        api_key=args.api_key,
        workspace=args.workspace,
        categories=cats,
        fresh=args.fresh,
        workers=resolve_workers(args.workers),
        stagger=args.stagger,
    )


if __name__ == "__main__":
    main()
