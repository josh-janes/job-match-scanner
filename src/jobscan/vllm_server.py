"""Start, health-check, and stop the local vLLM server."""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from collections import deque
from pathlib import Path
from typing import IO

import httpx

from jobscan.models import LocalModelSettings

log = logging.getLogger(__name__)

POLL_INTERVAL_S = 2.0
STOP_GRACE_S = 30.0


class VLLMStartError(Exception):
    """The server did not become healthy. Message includes the tail of logs/vllm.log."""


def tail(path: Path, lines: int = 30) -> str:
    if not path.exists():
        return "(no log file)"
    with path.open(encoding="utf-8", errors="replace") as fh:
        return "".join(deque(fh, maxlen=lines))


def vllm_executable() -> str:
    """Prefer the vllm next to this interpreter (the uv venv), then PATH."""
    candidate = Path(sys.executable).parent / "vllm"
    if candidate.exists():
        return str(candidate)
    found = shutil.which("vllm")
    if not found:
        raise VLLMStartError(
            "vllm is not installed. Run `uv sync --extra local` (Linux/WSL2 with an NVIDIA GPU)."
        )
    return found


class VLLMServer:
    """Context manager that reuses a running server or starts (and later stops) one."""

    def __init__(
        self,
        settings: LocalModelSettings,
        log_path: Path,
        *,
        keep_running: bool = False,
    ) -> None:
        self.settings = settings
        self.port = int(os.environ.get("VLLM_PORT") or settings.port)
        self.base_url = f"http://{settings.host}:{self.port}"
        self.log_path = log_path
        self.keep_running = keep_running
        self.process: subprocess.Popen[bytes] | None = None
        self._log_fh: IO[bytes] | None = None
        self.reused = False

    @property
    def api_url(self) -> str:
        return f"{self.base_url}/v1"

    # ------------------------------------------------------------------ probing

    def healthy(self) -> bool:
        try:
            return httpx.get(f"{self.base_url}/health", timeout=3).status_code == 200
        except httpx.HTTPError:
            return False

    def served_models(self) -> list[str]:
        try:
            data = httpx.get(f"{self.api_url}/models", timeout=5).json()
        except (httpx.HTTPError, ValueError):
            return []
        return [m.get("id", "") for m in data.get("data", [])]

    # ------------------------------------------------------------------ lifecycle

    def command(self, max_model_len: int) -> list[str]:
        s = self.settings
        cmd = [
            vllm_executable(),
            "serve",
            s.model,
            "--host",
            s.host,
            "--port",
            str(self.port),
            "--max-model-len",
            str(max_model_len),
            "--gpu-memory-utilization",
            str(s.gpu_memory_utilization),
            # We never have more than max_concurrency requests in flight. vLLM's default (256)
            # also over-reserves per-sequence cache on hybrid models like Qwen3.6 and fails.
            "--max-num-seqs",
            str(s.max_concurrency),
            "--default-chat-template-kwargs",
            json.dumps({"enable_thinking": s.enable_thinking}),
        ]
        if s.prefix_caching:
            cmd.append("--enable-prefix-caching")
        if s.text_only:
            cmd.append("--language-model-only")
        return cmd + list(s.extra_args)

    def start(self) -> None:
        """Reuse a healthy server serving the expected model, otherwise launch one.
        Retries once with the fallback max-model-len (e.g. after a GPU OOM)."""
        if self.healthy():
            models = self.served_models()
            if self.settings.model in models:
                log.info("reusing vLLM server at %s (%s)", self.base_url, self.settings.model)
                self.reused = True
                return
            raise VLLMStartError(
                f"port {self.port} already serves {models}, not {self.settings.model}. "
                "Stop that server or set VLLM_PORT to a free port."
            )
        lens = [self.settings.max_model_len]
        if self.settings.fallback_max_model_len < self.settings.max_model_len:
            lens.append(self.settings.fallback_max_model_len)
        last: VLLMStartError | None = None
        for attempt, max_len in enumerate(lens, start=1):
            try:
                self._launch(max_len)
                return
            except BaseException as e:
                if not isinstance(e, VLLMStartError):  # Ctrl-C while waiting: clean up
                    self._terminate()
                    raise
                last = e
                self._terminate()
                if attempt < len(lens):
                    log.warning("vLLM failed to start; retrying with max-model-len %d", lens[-1])
        assert last is not None
        raise last

    def _launch(self, max_model_len: int) -> None:
        cmd = self.command(max_model_len)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_fh = self.log_path.open("ab")
        self._log_fh.write(f"\n=== {time.ctime()} :: {' '.join(cmd)}\n".encode())
        self._log_fh.flush()
        log.info("starting vLLM (max-model-len %d), logging to %s", max_model_len, self.log_path)
        self.process = subprocess.Popen(
            cmd,
            stdout=self._log_fh,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,  # own process group, so we can stop all its workers
        )
        deadline = time.monotonic() + self.settings.startup_timeout_s
        while time.monotonic() < deadline:
            code = self.process.poll()
            if code is not None:
                raise VLLMStartError(
                    f"vllm serve exited with code {code}. Last lines of {self.log_path}:\n"
                    + tail(self.log_path)
                )
            if self.healthy():
                log.info("vLLM is healthy at %s", self.base_url)
                return
            time.sleep(POLL_INTERVAL_S)
        raise VLLMStartError(
            f"vLLM did not become healthy within {self.settings.startup_timeout_s:.0f}s. "
            f"Last lines of {self.log_path}:\n" + tail(self.log_path)
        )

    def _terminate(self) -> None:
        proc = self.process
        if proc is not None and proc.poll() is None:
            log.info("stopping vLLM server (pid %d)", proc.pid)
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=STOP_GRACE_S)
            except subprocess.TimeoutExpired:
                log.warning("vLLM did not exit after %.0fs; sending SIGKILL", STOP_GRACE_S)
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=10)
            except ProcessLookupError:
                pass
        self.process = None
        if self._log_fh:
            self._log_fh.close()
            self._log_fh = None

    def stop(self) -> None:
        """Stop only a server this run started, unless --keep-server was given."""
        if self.process is None:
            return
        if self.keep_running:
            log.info("leaving vLLM running at %s (pid %d)", self.base_url, self.process.pid)
            if self._log_fh:
                self._log_fh.close()
                self._log_fh = None
            return
        self._terminate()

    def __enter__(self) -> VLLMServer:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()
