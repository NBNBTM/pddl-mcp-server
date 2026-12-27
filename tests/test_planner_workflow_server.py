import contextlib
import json
import subprocess
import sys
import threading
from pathlib import Path

from pddl_mcp.config import load_settings
from pddl_mcp.models import PlannerResult
from pddl_mcp.planner import FastDownwardPlanner, parse_plan_from_output, planner_available
from pddl_mcp.workflow import PlanningWorkflow, generate_plan_response, plan_from_text_response


def test_parse_plan_from_output():
    output = "Solution found\n(move r1 room1 room2)\n; cost = 1\n"
    assert parse_plan_from_output(output) == ["(move r1 room1 room2)"]


def test_build_command_for_python_script(monkeypatch):
    monkeypatch.setenv("PDDL_MCP_DISABLE_DOTENV", "1")
    monkeypatch.setenv("FAST_DOWNWARD_PATH", "/tmp/downward/fast-downward.py")
    settings = load_settings()
    command = FastDownwardPlanner(settings).build_command(Path("domain.pddl"), Path("problem.pddl"))

    assert command[0].endswith("python") or "python" in command[0]
    assert command[1] == "/tmp/downward/fast-downward.py"
    assert "--search" in command


def test_generate_plan_without_planner_returns_standard_shape(monkeypatch, tmp_path):
    monkeypatch.setenv("PDDL_MCP_DISABLE_DOTENV", "1")
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path))
    monkeypatch.delenv("FAST_DOWNWARD_PATH", raising=False)
    result = plan_from_text_response("Move robot r1 from room1 to room3")

    assert result["success"] is False
    assert set(["success", "task_id", "plan_content", "explanation", "artifacts", "workflow_steps", "warnings", "error"]).issubset(result)
    assert result["artifacts"]["domain_path"].endswith("domain.pddl")
    assert "FAST_DOWNWARD_PATH" in result["error"]


def test_workflow_success_with_mocked_planner(monkeypatch, tmp_path):
    monkeypatch.setenv("PDDL_MCP_DISABLE_DOTENV", "1")
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path))
    monkeypatch.delenv("FAST_DOWNWARD_PATH", raising=False)

    def fake_plan(self, domain_path, problem_path, work_dir):
        return PlannerResult(
            success=True,
            plan=["(move r1 room1 room3)"],
            plan_path=work_dir / "sas_plan",
            log_path=work_dir / "planner.log",
        )

    monkeypatch.setattr("pddl_mcp.planner.FastDownwardPlanner.plan", fake_plan)
    result = PlanningWorkflow().run_from_text("Move robot r1 from room1 to room3").to_dict()

    assert result["success"] is True
    assert result["plan_content"] == "(move r1 room1 room3)"
    assert result["workflow_steps"][-1]["name"] == "validation"


def test_generate_plan_accepts_description(monkeypatch, tmp_path):
    monkeypatch.setenv("PDDL_MCP_DISABLE_DOTENV", "1")
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path))

    def fake_plan(self, domain_path, problem_path, work_dir):
        return PlannerResult(success=True, plan=["(move r1 room1 room3)"])

    monkeypatch.setattr("pddl_mcp.planner.FastDownwardPlanner.plan", fake_plan)
    result = generate_plan_response({"description": "Move robot r1 from room1 to room3"})

    assert result["success"] is True
    assert result["plan_content"] == "(move r1 room1 room3)"


def test_planner_passes_stdin_devnull(monkeypatch, tmp_path):
    monkeypatch.setenv("PDDL_MCP_DISABLE_DOTENV", "1")
    stub = tmp_path / "fake_fd.py"
    stub.write_text("print('Solution found')\n", encoding="utf-8")
    monkeypatch.setenv("FAST_DOWNWARD_PATH", str(stub))
    captured = {}

    def fake_run(command, **kwargs):
        captured.update(kwargs)
        return subprocess.CompletedProcess(command, 0, stdout="Solution found\n(step a)\n", stderr="")

    monkeypatch.setattr("pddl_mcp.planner.subprocess.run", fake_run)
    result = FastDownwardPlanner(load_settings()).plan(tmp_path / "d.pddl", tmp_path / "p.pddl", tmp_path / "work")

    assert result.success is True
    assert captured.get("stdin") == subprocess.DEVNULL


def test_planner_does_not_deadlock_with_blocked_parent_stdin(tmp_path):
    stub = tmp_path / "stub_fd.py"
    stub.write_text("print('Solution found')\nprint('(step a)')\n", encoding="utf-8")
    domain = tmp_path / "domain.pddl"
    problem = tmp_path / "problem.pddl"
    domain.write_text("(define (domain d))", encoding="utf-8")
    problem.write_text("(define (problem p) (:domain d))", encoding="utf-8")
    work_dir = tmp_path / "work"
    src_dir = Path(__file__).resolve().parents[1] / "src"

    worker = f"""
import json, os, sys, threading, time
from pathlib import Path
sys.path.insert(0, {str(src_dir)!r})
os.environ["PDDL_MCP_DISABLE_DOTENV"] = "1"
os.environ["FAST_DOWNWARD_PATH"] = {str(stub)!r}
os.environ["MAX_PLANNING_TIME"] = "10"
from pddl_mcp.config import load_settings
from pddl_mcp.planner import FastDownwardPlanner

sys.stdin.buffer.readline()
reader = threading.Thread(target=sys.stdin.buffer.readline)
reader.start()
time.sleep(0.2)
res = FastDownwardPlanner(load_settings()).plan(Path({str(domain)!r}), Path({str(problem)!r}), Path({str(work_dir)!r}))
print(json.dumps({{"success": res.success, "plan": res.plan, "error": res.error}}), flush=True)
reader.join(timeout=5)
"""
    with subprocess.Popen(
        [sys.executable, "-c", worker],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            assert proc.stdin is not None
            assert proc.stdout is not None
            assert proc.stderr is not None
            proc.stdin.write("go\n")
            proc.stdin.flush()

            lines: list[str] = []
            stdout_reader = threading.Thread(target=lambda: lines.append(proc.stdout.readline()), daemon=True)
            stdout_reader.start()
            stdout_reader.join(timeout=4.0)
            if stdout_reader.is_alive():
                with contextlib.suppress(BrokenPipeError, OSError):
                    proc.stdin.write("\n")
                    proc.stdin.flush()
                proc.wait(timeout=5)
                raise AssertionError("FastDownwardPlanner.plan deadlocked while parent stdin reader was blocked")

            if proc.poll() is None:
                with contextlib.suppress(BrokenPipeError, OSError):
                    proc.stdin.write("\n")
                    proc.stdin.flush()
            proc.wait(timeout=5)
            stderr = proc.stderr.read()
            assert proc.returncode == 0, f"worker failed: {stderr}"
            assert lines and lines[0], f"worker produced empty stdout (stderr: {stderr})"
            payload = json.loads(lines[0])
            assert payload["success"] is True
            assert payload["plan"] == ["(step a)"]
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


def test_planner_timeout_handles_bytes_output(monkeypatch, tmp_path):
    monkeypatch.setenv("PDDL_MCP_DISABLE_DOTENV", "1")
    slow_stub = tmp_path / "slow_fd.py"
    slow_stub.write_text(
        "import sys, time\nprint('starting', flush=True)\nprint('warn', file=sys.stderr, flush=True)\ntime.sleep(5)\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FAST_DOWNWARD_PATH", str(slow_stub))
    monkeypatch.setenv("MAX_PLANNING_TIME", "1")

    result = FastDownwardPlanner(load_settings()).plan(tmp_path / "d.pddl", tmp_path / "p.pddl", tmp_path / "work")

    assert result.success is False
    assert "timed out" in result.error.lower()
    assert isinstance(result.stdout, str)
    assert isinstance(result.stderr, str)
    assert result.log_path is not None and result.log_path.is_file()
    assert "starting" in result.log_path.read_text(encoding="utf-8")


def test_planner_timeout_coerces_bytes_from_timeout_expired(monkeypatch, tmp_path):
    monkeypatch.setenv("PDDL_MCP_DISABLE_DOTENV", "1")
    stub = tmp_path / "fd.py"
    stub.write_text("# stub\n", encoding="utf-8")
    monkeypatch.setenv("FAST_DOWNWARD_PATH", str(stub))
    monkeypatch.setenv("MAX_PLANNING_TIME", "1")

    def fake_run(command, **kwargs):
        raise subprocess.TimeoutExpired(command, 1, output=b"partial stdout\n", stderr=b"partial stderr\n")

    monkeypatch.setattr("pddl_mcp.planner.subprocess.run", fake_run)
    result = FastDownwardPlanner(load_settings()).plan(tmp_path / "d.pddl", tmp_path / "p.pddl", tmp_path / "work")

    assert result.success is False
    assert "timed out" in result.error.lower()
    assert result.stdout == "partial stdout\n"
    assert result.stderr == "partial stderr\n"
    assert "partial stdout" in result.log_path.read_text(encoding="utf-8")


def test_planner_available_accepts_existing_native_path(monkeypatch, tmp_path):
    monkeypatch.setenv("PDDL_MCP_DISABLE_DOTENV", "1")
    stub = tmp_path / "fast-downward.py"
    stub.write_text("# stub\n", encoding="utf-8")
    monkeypatch.setenv("FAST_DOWNWARD_PATH", str(stub))

    assert planner_available(load_settings()) is True


def test_build_command_and_planner_available_handle_quoted_multi_token_native_path(monkeypatch, tmp_path):
    monkeypatch.setenv("PDDL_MCP_DISABLE_DOTENV", "1")
    stub = tmp_path / "dir with space" / "fast-downward.py"
    stub.parent.mkdir()
    stub.write_text("# stub\n", encoding="utf-8")
    monkeypatch.setenv("FAST_DOWNWARD_PATH", f'"{stub}" --alias lama-first')
    settings = load_settings()

    assert planner_available(settings) is True
    command = FastDownwardPlanner(settings).build_command(Path("d.pddl"), Path("p.pddl"))
    assert command[0] == sys.executable
    assert command[1] == str(stub)
    assert command[2:4] == ["--alias", "lama-first"]
    assert "--search" in command


def test_planner_available_rejects_directory_path(monkeypatch, tmp_path):
    monkeypatch.setenv("PDDL_MCP_DISABLE_DOTENV", "1")
    monkeypatch.setenv("FAST_DOWNWARD_PATH", str(tmp_path))

    assert planner_available(load_settings()) is False


def test_build_command_expands_tilde_in_multi_token_path(monkeypatch, tmp_path):
    monkeypatch.setenv("PDDL_MCP_DISABLE_DOTENV", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    stub = tmp_path / "downward" / "fast-downward.py"
    stub.parent.mkdir()
    stub.write_text("# stub\n", encoding="utf-8")
    monkeypatch.setenv("FAST_DOWNWARD_PATH", "~/downward/fast-downward.py --alias lama-first")
    settings = load_settings()

    assert planner_available(settings) is True
    command = FastDownwardPlanner(settings).build_command(Path("d.pddl"), Path("p.pddl"))
    assert command[0] == sys.executable
    assert command[1] == str(stub)
    assert not command[1].startswith("~")
    assert command[2:4] == ["--alias", "lama-first"]
