"""
Shared scorecard question loading, prompt building, score parsing, and parallel execution.
Used by run_scorecard_cursor.py (Cursor SDK runner) and run_scorecard_gemini.py (Gemini CLI runner).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from scorecard_db import (
    CATEGORY_WEIGHTS,
    compute_scores,
    create_run,
    finalize_run,
    gcs_download,
    get_answered_question_ids,
    get_answers,
    get_or_create_partial_run,
    get_sp500_list,
    init_db,
    save_answer,
    set_run_partial,
)

_ROOT = Path(__file__).resolve().parent
QUESTIONS_PATH = _ROOT / "scorecard_questions.json"
DEFAULT_REFERENCE_TZ = "America/Mexico_City"

SCORE_SUFFIX = (
    "\n\n---\n"
    "INSTRUCCIÓN FINAL: Responde en español. "
    "Al final de tu respuesta, en una línea separada, escribe ÚNICAMENTE:\n"
    "CALIFICACION: [número entero entre 0 y 10]\n"
    "Incluye también una sección titulada exactamente:\n"
    "Fuentes terceras:\n"
    "Enumera 2–3 fuentes de terceros usadas (con etiqueta Alta, Media o Exploratoria) "
    "o declara explícitamente que el 10-Q/10-K bastó sin fuentes adicionales."
)

RESEARCH_SKILL_PATH = "skills/engineering/research/SKILL.md"

THIRD_PARTY_SOURCES_BLOCK = (
    "\n\n---\n"
    "FUENTES DE TERCEROS (complemento sistemático):\n"
    "Complementa el análisis con fuentes de terceros de calidad además del filing SEC; "
    "no las reserves solo para cuando el 10-Q/10-K sea insuficiente.\n"
    "Prioriza en este orden: (1) fuentes citadas en el 10-K/10-Q, "
    "(2) comunicados sectoriales o de reguladores, (3) prensa especializada reconocida.\n"
    "Busca 2–3 fuentes de terceros de calidad cuando existan.\n"
    "Considera también fuentes exploratorias (blogs, foros, redes) si aportan señal "
    "no obvia que no aparecería solo con EDGAR o prensa reconocida; "
    "etiquétalas como Exploratoria (menor confianza que Alta o Media).\n"
    "No uses fuentes exploratorias para establecer cifras materiales que deben anclarse "
    "en el 10-Q/10-K.\n"
)


def scorecard_reference_tz() -> ZoneInfo:
    name = os.environ.get("SCORECARD_REFERENCE_TZ", DEFAULT_REFERENCE_TZ).strip()
    if not name:
        name = DEFAULT_REFERENCE_TZ
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo(DEFAULT_REFERENCE_TZ)


def format_scorecard_reference_date(when: datetime | None = None) -> str:
    tz = scorecard_reference_tz()
    if when is None:
        when = datetime.now(tz)
    elif when.tzinfo is None:
        when = when.replace(tzinfo=tz)
    else:
        when = when.astimezone(tz)
    date_part = when.strftime("%Y-%m-%d")
    return f"Fecha de referencia del sistema: {date_part} ({tz.key})"


def filing_freshness_block(reference_line: str) -> str:
    return (
        "\n\n---\n"
        "VIGENCIA DE DATOS (SEC EDGAR):\n"
        f"{reference_line}\n"
        "Ancla hechos y cifras en el 10-Q y/o 10-K más recientes ya presentados en SEC EDGAR "
        "para el emisor analizado, usando la fecha de referencia anterior (no infieras otra fecha).\n"
        "Cuando cites métricas o hechos del periodo, incluye una línea explícita:\n"
        "Periodo base: [periodo fiscal / fecha del filing usado]\n"
    )


# Backward-compatible name for imports that expect a constant (tests/docs); prefer build-time block.
FILING_FRESHNESS_BLOCK = filing_freshness_block(format_scorecard_reference_date())

RESEARCH_PREAMBLE = (
    "Tarea aislada del Scorecard de Value Investing (una sola pregunta).\n"
    f"Lee y aplica la metodología del skill research en `{RESEARCH_SKILL_PATH}` "
    "(fuentes primarias; sigue cada afirmación hasta su fuente). "
    "Realiza la investigación en este turno; integra los hallazgos solo en tu respuesta final "
    "— no generes un archivo Markdown aparte por esta pregunta.\n"
    "Responde ÚNICAMENTE a la pregunta indicada abajo; no anticipes otras preguntas del scorecard.\n"
    "Si la pregunta pide una calificación numérica, sigue la instrucción CALIFICACION al final.\n"
    "Si es solo contexto (sin calificación), omite la línea CALIFICACION.\n\n"
)


def agent_message_for_question(question_prompt: str) -> str:
    """Full agent message: research preámbulo + prompt construido por build_prompt."""
    return RESEARCH_PREAMBLE + question_prompt


def load_questions() -> list[dict]:
    with open(QUESTIONS_PATH, encoding="utf-8") as f:
        return json.load(f)


def extract_score(text: str) -> int | None:
    m = re.search(r"CALIFICACION\s*:\s*(\d+)", text, re.IGNORECASE)
    if m:
        v = int(m.group(1))
        return max(0, min(10, v))
    nums = re.findall(r"\b(\d+)\b", text[-300:])
    for n in reversed(nums):
        if 0 <= int(n) <= 10:
            return int(n)
    return None


def build_prompt(
    q: dict,
    ticker: str,
    version: str,
    company_info: dict | None = None,
) -> str:
    raw = (
        q[f"prompt_{version}"]
        if f"prompt_{version}" in q and q[f"prompt_{version}"]
        else q["pregunta"]
    )
    prompt = raw.replace("[EMPRESA]", ticker).replace("[empresa]", ticker)
    if company_info:
        name = company_info.get("name", "")
        index = company_info.get("index_member", "")
        sector = company_info.get("sector", "")
        sic = company_info.get("sic_code", "")
        sic_d = company_info.get("sic_desc", "")
        sic_str = f"{sic} — {sic_d}" if sic and sic_d else sic or "N/D"
        header = (
            f"=== EMPRESA A ANALIZAR ===\n"
            f"Ticker: {ticker}  |  Nombre: {name}  |  Índice: {index}\n"
            f"Sector: {sector}  |  SIC: {sic_str}\n"
            f"==========================\n\n"
        )
        prompt = header + prompt
    reference_line = format_scorecard_reference_date()
    prompt = prompt + filing_freshness_block(reference_line)
    prompt = prompt + THIRD_PARTY_SOURCES_BLOCK
    scored = q["categoria"] != "Circulo de Competencia"
    return prompt + (SCORE_SUFFIX if scored else "")


def company_info_for_ticker(ticker: str, companies: list[dict]) -> dict | None:
    t = ticker.upper()
    for row in companies:
        if row.get("ticker", "").upper() == t:
            return row
    return None


def call_cursor_research_agent(
    prompt: str,
    *,
    model: str,
    api_key: str,
    workspace: str,
    max_retries: int = 4,
    base_delay: float = 15.0,
) -> str:
    from scorecard_cursor_bridge_win32 import patch_cursor_sdk_bridge_on_windows

    patch_cursor_sdk_bridge_on_windows()
    from cursor_sdk import Agent, AgentOptions, CursorAgentError, LocalAgentOptions, RateLimitError

    message = agent_message_for_question(prompt)
    options = AgentOptions(
        model=model,
        api_key=api_key,
        local=LocalAgentOptions(cwd=workspace),
        mode="agent",
    )
    last_err: Exception | None = None
    for attempt in range(max_retries):
        try:
            result = Agent.prompt(message, options)
            if result.error_message:
                raise RuntimeError(result.error_message)
            return (result.result or "").strip()
        except RateLimitError as err:
            last_err = err
            wait = float(err.retry_after) if err.retry_after else base_delay * (2 ** attempt)
            time.sleep(wait)
        except CursorAgentError as err:
            last_err = err
            if not err.is_retryable or attempt >= max_retries - 1:
                raise
            time.sleep(base_delay * (2 ** attempt))
    raise RuntimeError(f"Cursor agent failed after retries: {last_err}")


def all_scored_categories() -> list[str]:
    return list(CATEGORY_WEIGHTS.keys())


MIN_WORKERS = 1
MAX_WORKERS = 10
DEFAULT_WORKERS = 3
DEFAULT_STAGGER = 1.0

DEFAULT_GEMINI_MODEL = "gemini-4-hydrogen-low"
VALID_AGY_EFFORTS = ("low", "medium", "high", "xhigh", "max")


def clamp_workers(n: int) -> int:
    if n < MIN_WORKERS or n > MAX_WORKERS:
        raise SystemExit(
            f"--workers must be between {MIN_WORKERS} and {MAX_WORKERS} (got {n})"
        )
    return n


def resolve_workers(
    cli_workers: int | None,
    *,
    env_var: str = "CURSOR_SCORECARD_WORKERS",
) -> int:
    if cli_workers is not None:
        return clamp_workers(cli_workers)
    env = os.environ.get(env_var, "").strip()
    if env:
        try:
            return clamp_workers(int(env))
        except ValueError:
            raise SystemExit(f"Invalid {env_var}: {env!r}")
    return DEFAULT_WORKERS


def parse_categories(raw: str | None) -> tuple[bool, list[str]]:
    """Return (run_circulo, scored_category_names)."""
    if not raw or raw.lower() in ("all", "todas", "*"):
        return True, all_scored_categories()
    names = [c.strip() for c in raw.split(",") if c.strip()]
    run_circulo = any(c.lower().startswith("circulo") for c in names)
    scored = [c for c in names if not c.lower().startswith("circulo")]
    return run_circulo, scored


def normalize_agy_effort(raw: str | None) -> str | None:
    """Validate optional agy --effort ('low'..'max'), or None to use model default."""
    if raw is None:
        return None
    cleaned = raw.strip().lower()
    if not cleaned or cleaned in ("none", "default", "off"):
        return None
    if cleaned not in VALID_AGY_EFFORTS:
        valid = ", ".join(VALID_AGY_EFFORTS)
        raise SystemExit(
            f"--effort must be one of: {valid}, or 'default' (got {raw!r})"
        )
    return cleaned


def resolve_agy_cli_bin(agy_bin: str | None = None) -> str:
    """Resolve the Antigravity CLI (`agy`) executable path."""
    candidate = (agy_bin or os.environ.get("AGY_CLI_BIN", "")).strip() or "agy"
    found = shutil.which(candidate)
    if not found and os.name == "nt" and candidate == "agy":
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            agy_exe = os.path.join(local_app, "agy", "bin", "agy.exe")
            if os.path.isfile(agy_exe):
                found = agy_exe
    if not found:
        raise RuntimeError(
            "Antigravity CLI (`agy`) not found on PATH. Install it or pass "
            "--agy-bin / set AGY_CLI_BIN, and ensure you are signed in."
        )
    return found


def parse_agy_cli_output(stdout: str) -> str:
    """Extract response text from `agy --output-format json`, falling back to raw text."""
    text = (stdout or "").strip()
    if not text:
        return ""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return text
    if isinstance(payload, dict):
        err = payload.get("error")
        if err:
            if isinstance(err, dict):
                raise RuntimeError(err.get("message") or json.dumps(err))
            raise RuntimeError(str(err))
        status = payload.get("status")
        if status and str(status).upper() != "SUCCESS":
            detail = payload.get("response") or payload.get("message") or status
            raise RuntimeError(f"agy status={status}: {detail}")
        resp = payload.get("response")
        if isinstance(resp, str):
            return resp.strip()
    return text


def _is_retryable_agy_error(msg: str) -> bool:
    lower = msg.lower()
    if any(
        sig in lower
        for sig in ("unauthorized", "unauthenticated", "sign in", "login", "not found")
    ):
        return False
    return any(
        sig in lower
        for sig in (
            "429",
            "rate limit",
            "resource_exhausted",
            "too many requests",
            "quota",
            "temporarily unavailable",
            "503",
            "502",
            "timed out",
            "timeout",
        )
    )


def call_agy_research_agent(
    prompt: str,
    *,
    model: str = DEFAULT_GEMINI_MODEL,
    effort: str | None = None,
    workspace: str = ".",
    agy_bin: str | None = None,
    timeout: float = 600.0,
    max_retries: int = 4,
    base_delay: float = 15.0,
) -> str:
    """Run one isolated headless `agy --print` turn for a single scorecard question."""
    exe = resolve_agy_cli_bin(agy_bin)
    message = agent_message_for_question(prompt)
    norm_effort = normalize_agy_effort(effort)

    cmd = [
        exe,
        "--model",
        model,
        "--output-format",
        "json",
        "--dangerously-skip-permissions",
        "--disable-slash-commands",
    ]
    if norm_effort:
        cmd.extend(["--effort", norm_effort])
    if timeout and timeout > 0:
        cmd.extend(["--print-timeout", f"{int(timeout)}s"])
    cmd.append(f"--print={message}")

    last_err: Exception | None = None
    for attempt in range(max_retries):
        try:
            proc = subprocess.run(
                cmd,
                cwd=workspace,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout + 30.0 if timeout > 0 else None,
            )
        except subprocess.TimeoutExpired as err:
            last_err = RuntimeError(f"agy timed out after {timeout:.0f}s")
            if attempt >= max_retries - 1:
                raise last_err from err
            time.sleep(base_delay * (2 ** attempt))
            continue

        stdout = proc.stdout or ""
        stderr = (proc.stderr or "").strip()
        if proc.returncode == 0:
            try:
                answer = parse_agy_cli_output(stdout)
            except RuntimeError as err:
                err_msg = str(err)
                last_err = err
                if _is_retryable_agy_error(err_msg) and attempt < max_retries - 1:
                    time.sleep(base_delay * (2 ** attempt))
                    continue
                raise
            if answer:
                return answer
            last_err = RuntimeError("agy returned empty output")
        else:
            detail = stderr or stdout.strip() or f"exit code {proc.returncode}"
            last_err = RuntimeError(f"agy failed: {detail}")
            if not _is_retryable_agy_error(detail) or attempt >= max_retries - 1:
                raise last_err
        if attempt < max_retries - 1:
            time.sleep(base_delay * (2 ** attempt))

    raise RuntimeError(f"agy failed after retries: {last_err}")


def run_parallel_phase(
    questions: list[dict],
    *,
    phase_label: str,
    total: int,
    run_id: int,
    ticker: str,
    prompt_version: str,
    co_info: dict | None,
    workers: int,
    stagger: float,
    scored: bool,
    persist_lock: threading.Lock,
    progress_lock: threading.Lock,
    done_counter: list[int],
    errors: list[str],
    errors_lock: threading.Lock,
    agent_call: Callable[..., str],
    agent_kwargs: dict | None = None,
    save_fn: Callable[..., None] | None = None,
    progress_ticker_interval: float = 5.0,
) -> None:
    if not questions:
        return

    persist_fn = save_fn or save_answer
    call_kwargs = dict(agent_kwargs or {})
    running_lock = threading.Lock()
    running_count = [0]
    durations_lock = threading.Lock()
    completed_durations: list[float] = []
    ticker_stop = threading.Event()

    def _progress_ticker() -> None:
        while not ticker_stop.is_set():
            with progress_lock:
                done = done_counter[0]
            with running_lock:
                running = running_count[0]
            pending = total - done
            eta_s: float | None = None
            with durations_lock:
                if completed_durations and pending > 0:
                    avg = sum(completed_durations) / len(completed_durations)
                    eta_s = avg * pending
            eta_part = f" ETA~{eta_s:.0f}s" if eta_s is not None else ""
            print(
                f"[progress] phase={phase_label} running={running} "
                f"pending={pending} done={done}/{total}{eta_part}",
                flush=True,
            )
            if ticker_stop.wait(progress_ticker_interval):
                break

    ticker_thread = threading.Thread(target=_progress_ticker, daemon=True)
    ticker_thread.start()

    def _run_one(q: dict) -> None:
        qid = q["id"]
        cat = q.get("categoria", "")
        if phase_label == "circulo":
            print(f"START {phase_label} id={qid} (context)", flush=True)
        else:
            print(
                f"START {phase_label} id={qid} category={cat}",
                flush=True,
            )
        with running_lock:
            running_count[0] += 1
        t0 = time.monotonic()
        prompt = build_prompt(q, ticker, prompt_version, co_info)
        score = None
        err_msg: str | None = None
        try:
            ans = agent_call(prompt, **call_kwargs)
            if scored:
                score = extract_score(ans)
        except Exception as e:
            err_msg = str(e)
            ans = f"[Error: {e}]"
            with errors_lock:
                errors.append(err_msg)
        elapsed = time.monotonic() - t0
        with durations_lock:
            completed_durations.append(elapsed)
        with running_lock:
            running_count[0] -= 1
        with persist_lock:
            persist_fn(
                run_id,
                q["id"],
                q["categoria"],
                q["pregunta"],
                score,
                ans,
                prompt_version,
            )
        with progress_lock:
            done_counter[0] += 1
            d = done_counter[0]
            if err_msg:
                print(
                    f"[{d}/{total}] ERROR {phase_label} id={qid} "
                    f"after {elapsed:.1f}s: {err_msg}",
                    flush=True,
                )
            elif phase_label == "circulo":
                print(
                    f"[{d}/{total}] Context id={qid} done "
                    f"(elapsed={elapsed:.1f}s)",
                    flush=True,
                )
            else:
                print(
                    f"[{d}/{total}] {cat} id={qid}: "
                    f"{q['pregunta'][:60]}… done "
                    f"(elapsed={elapsed:.1f}s, score={score})",
                    flush=True,
                )

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = []
            for i, q in enumerate(questions):
                if i > 0 and stagger > 0:
                    time.sleep(stagger)
                futures.append(pool.submit(_run_one, q))
            for fut in as_completed(futures):
                fut.result()
    finally:
        ticker_stop.set()
        ticker_thread.join(timeout=2.0)


def run_parallel_scorecard(
    ticker: str,
    *,
    llm_key: str,
    model_name: str,
    prompt_version: str,
    categories: str | None,
    fresh: bool,
    workers: int,
    stagger: float,
    agent_call: Callable[..., str],
    agent_kwargs: dict | None = None,
) -> int:
    ticker = ticker.upper().strip()
    prompt_version = prompt_version.lower()
    if prompt_version not in ("v1", "v2"):
        raise SystemExit("prompt-version must be v1 or v2")

    workers = clamp_workers(workers)
    if stagger < 0:
        raise SystemExit("--stagger must be >= 0")

    gcs_download()
    init_db()

    questions = load_questions()
    circulo_qs = [q for q in questions if q["categoria"] == "Circulo de Competencia"]
    scored_qs = [q for q in questions if q["categoria"] != "Circulo de Competencia"]
    all_q_ids = {q["id"] for q in questions}

    companies = get_sp500_list()
    co_info = company_info_for_ticker(ticker, companies)

    is_all_categories = categories is None
    run_circulo, selected_cats = parse_categories(
        "all" if is_all_categories else categories
    )

    if fresh:
        run_id = create_run(ticker, llm_key, prompt_version, model_name)
    elif not is_all_categories:
        run_id, _ = get_or_create_partial_run(ticker, llm_key, prompt_version, model_name)
    else:
        run_id = create_run(ticker, llm_key, prompt_version, model_name)

    already = get_answered_question_ids(run_id)
    to_circulo = [q for q in circulo_qs if q["id"] not in already] if run_circulo else []
    to_scored = [
        q
        for q in scored_qs
        if q["id"] not in already and q["categoria"] in selected_cats
    ]
    total = len(to_circulo) + len(to_scored)
    if total == 0:
        print("No pending questions for this run.")
    else:
        print(
            f"Run id={run_id} · {ticker} · {llm_key} · {prompt_version} · "
            f"{total} question(s) · workers={workers} · stagger={stagger}s",
            flush=True,
        )
        done_counter = [0]
        errors: list[str] = []
        persist_lock = threading.Lock()
        progress_lock = threading.Lock()
        errors_lock = threading.Lock()

        phase_kw = dict(
            total=total,
            run_id=run_id,
            ticker=ticker,
            prompt_version=prompt_version,
            co_info=co_info,
            workers=workers,
            stagger=stagger,
            persist_lock=persist_lock,
            progress_lock=progress_lock,
            done_counter=done_counter,
            errors=errors,
            errors_lock=errors_lock,
            agent_call=agent_call,
            agent_kwargs=agent_kwargs,
        )

        run_parallel_phase(
            to_circulo,
            phase_label="circulo",
            scored=False,
            **phase_kw,
        )
        run_parallel_phase(
            to_scored,
            phase_label="scored",
            scored=True,
            **phase_kw,
        )

        if errors:
            print(f"Completed with {len(errors)} error(s).", file=sys.stderr)

    answered = get_answered_question_ids(run_id)
    if all_q_ids <= answered:
        answers = get_answers(run_id)
        cat_avgs, total_score = compute_scores(answers)
        finalize_run(run_id, cat_avgs, total_score)
        print(f"Scorecard complete · total {total_score:.2f} / 10 · run_id={run_id}")
    else:
        set_run_partial(run_id)
        remaining = len(all_q_ids - answered)
        print(f"Partial run saved · {remaining} question(s) remaining · run_id={run_id}")

    return run_id
