# SPDX-License-Identifier: Apache-2.0

"""Background recipe writer: takes jobs from Skafferi, writes cards with a strong model.

Runs on the host next to Skafferi, outside the server and outside any assistant thread, so the
writer sees only a small brief (dish, type, portions, what is at hand, allergy rules,
preferences and the quality rules). Standard library only.

    SKAFFERI_CMD   command that runs the Skafferi CLI (default: "skafferi"; for the container:
                   "docker exec -i skafferi-skafferi-1 skafferi")
    WRITER_CMD     the writer (default: Claude Code on the existing subscription, Opus 5.5)
    FALLBACK_CMD   used when the writer fails (default: opencode with Gemini 4 Neon); cards
                   written by it are marked for a rewrite

One job at a time. Each job is one writer call; a second call happens only to repair a card
that failed Skafferi's deterministic checks.
"""

import argparse
import contextlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import cast

_WRITER = (
    "claude -p --model claude-opus-5-5 --tools '' --strict-mcp-config --setting-sources '' "
    "--no-session-persistence --output-format json"
)
_FALLBACK = "opencode run --pure -m github-copilot/gemini-4-neon --format json"
_TIMEOUT_S = 420


class WriterError(RuntimeError):
    pass


def _skafferi(
    args: list[str], *, stdin: str | None = None, timeout: float = 600
) -> tuple[int, dict[str, object]]:
    cmd = [*shlex.split(os.environ.get("SKAFFERI_CMD", "skafferi")), *args]
    proc = subprocess.run(  # noqa: S603
        cmd, input=stdin, capture_output=True, text=True, timeout=timeout, check=False
    )
    out = proc.stdout.strip().splitlines()
    try:
        data = json.loads(out[-1]) if out else {}
    except json.JSONDecodeError:
        data = {"raw": proc.stdout[-500:]}
    if proc.returncode not in (0, 3):
        detail = (proc.stderr or proc.stdout)[-400:]
        raise WriterError(f"skafferi {args[0:2]} failed ({proc.returncode}): {detail}")
    return proc.returncode, data if isinstance(data, dict) else {"value": data}


def _run_writer(job: dict[str, object], prompt: str, workdir: Path) -> dict[str, object]:
    cmd = shlex.split(os.environ.get("WRITER_CMD", _WRITER))
    cmd += [
        "--system-prompt",
        str(job["system"]),
        "--json-schema",
        json.dumps(job["schema"]),
        prompt,
    ]
    proc = subprocess.run(  # noqa: S603
        cmd, cwd=workdir, capture_output=True, text=True, timeout=_TIMEOUT_S, check=False
    )
    if proc.returncode != 0:
        raise WriterError(f"writer exit {proc.returncode}: {(proc.stderr or proc.stdout)[-300:]}")
    data = json.loads(proc.stdout)
    if not isinstance(data, dict):
        raise WriterError("writer answered with something other than a JSON object")
    if data.get("is_error"):
        raise WriterError(f"writer error: {str(data.get('result'))[:300]}")
    card = data.get("structured_output")
    if not isinstance(card, dict):
        card = _json_in(str(data.get("result") or ""))
    return cast("dict[str, object]", card)


def _json_in(text: str) -> dict[str, object]:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise WriterError("no JSON object in the answer")
    parsed = json.loads(text[start : end + 1])
    if not isinstance(parsed, dict):
        raise WriterError("answer is not a JSON object")
    return parsed


def _run_fallback(job: dict[str, object], prompt: str, workdir: Path) -> dict[str, object]:
    cmd = shlex.split(os.environ.get("FALLBACK_CMD", _FALLBACK))
    full = f"{job['system']}\n\nJSON schema of the answer:\n{json.dumps(job['schema'])}\n\n{prompt}"
    proc = subprocess.run(  # noqa: S603
        [*cmd, "--dir", str(workdir), full],
        cwd=workdir,
        capture_output=True,
        text=True,
        timeout=_TIMEOUT_S,
        check=False,
    )
    if proc.returncode != 0:
        raise WriterError(f"fallback exit {proc.returncode}: {proc.stderr[-300:]}")
    texts: list[str] = []
    for line in proc.stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        part = event.get("part") if isinstance(event, dict) else None
        if isinstance(part, dict) and part.get("type") == "text":
            texts.append(str(part.get("text") or ""))
    return _json_in("".join(texts) or proc.stdout)


# OSError covers a writer missing from PATH, e.g. under a systemd user unit.
_WRITE_ERRORS = (WriterError, subprocess.TimeoutExpired, json.JSONDecodeError, OSError)


def handle(job: dict[str, object]) -> str:
    job_id = str(job["job_id"])
    token = ["--attempt", str(job.get("attempt", ""))] if job.get("attempt") else []
    prompt = str(job["prompt"])
    with tempfile.TemporaryDirectory(prefix="recipe-writer-") as tmp:
        workdir = Path(tmp)
        model, fallback = "claude-opus-5-5", False
        try:
            card = _run_writer(job, prompt, workdir)
        except _WRITE_ERRORS as exc:
            print(f"job {job_id}: writer failed ({exc}); trying fallback", file=sys.stderr)
            model, fallback = "gemini-4-neon", True
            try:
                card = _run_fallback(job, prompt, workdir)
            except _WRITE_ERRORS as exc2:
                _skafferi(["recipes", "fail-job", job_id, *token, f"--error={str(exc2)[:400]}"])
                return "failed"
        for attempt in (1, 2):
            args = ["recipes", "save-job", job_id, *token, "--model", model]
            if fallback:
                args.append("--fallback")
            code, res = _skafferi(args, stdin=json.dumps(card, ensure_ascii=False))
            if code == 0:
                return "saved"
            issues = str(res.get("error") or res.get("issues"))
            if attempt == 2:
                _skafferi(["recipes", "fail-job", job_id, *token, f"--error={issues[:400]}"])
                return "rejected"
            repair = (
                f"{prompt}\n\nYour previous card failed these checks. Fix exactly these and "
                f"answer with the full corrected card:\n{issues}\n\nPrevious card:\n"
                f"{json.dumps(card, ensure_ascii=False)}"
            )
            try:
                card = (
                    _run_fallback(job, repair, workdir)
                    if fallback
                    else _run_writer(job, repair, workdir)
                )
            except _WRITE_ERRORS as exc:
                _skafferi(["recipes", "fail-job", job_id, *token, f"--error={str(exc)[:400]}"])
                return "failed"
    return "failed"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Handle at most one job, then exit")
    parser.add_argument("--wait", type=float, default=240.0, help="Seconds to wait for a job")
    args = parser.parse_args(argv)
    while True:
        try:
            _code, got = _skafferi(
                ["recipes", "next-job", "--wait", str(args.wait)], timeout=args.wait + 60
            )
        except (WriterError, subprocess.TimeoutExpired) as exc:
            print(f"queue unavailable: {exc}", file=sys.stderr)
            if args.once:
                return 1
            time.sleep(30)
            continue
        job = got.get("job")
        if isinstance(job, dict):
            started = time.perf_counter()
            try:
                outcome = handle(job)
            except Exception as exc:
                print(f"job {job.get('job_id')}: crashed ({exc!r})", file=sys.stderr)
                outcome = "crashed"
                token = [f"--attempt={job['attempt']}"] if job.get("attempt") else []
                with contextlib.suppress(Exception):
                    _skafferi(
                        [
                            "recipes",
                            "fail-job",
                            str(job["job_id"]),
                            *token,
                            f"--error={exc!r}"[:400],
                        ]
                    )
            took = time.perf_counter() - started
            print(f"job {job['job_id']} {job['kind']} {job['recipe_id']}: {outcome} in {took:.0f}s")
            sys.stdout.flush()
            if outcome == "saved":
                _refresh_middag_page()
        if args.once:
            return 0


def _refresh_middag_page() -> None:
    """Best-effort refresh of the Middag page right after a rewritten card is saved."""
    admin_pub = os.environ.get("ADMIN_PUB_CMD", "admin-pub")
    if shutil.which(shlex.split(admin_pub)[0]) is None:
        return
    publisher = Path(__file__).with_name("middag_publish.py")
    if not publisher.exists():
        return
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        proc = subprocess.run(  # noqa: S603
            [sys.executable, str(publisher)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()[-200:]
            print(f"middag refresh skipped: {detail}", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
