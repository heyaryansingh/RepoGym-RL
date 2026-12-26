"""Environment behaviour, on a fake container and, when Docker is running, a real one."""

import io
import json
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from repogym.cli.main import main
from repogym.env import RepoGymEnv
from repogym.grader.functional import (
    calculate_test_reward,
    merge_results,
    parse_pytest_output,
)
from repogym.sandbox.docker import DockerSandbox

BUGGY_REPO = Path(__file__).parent / "data" / "buggy_repo"

# pytest -v --tb=short
FAILING = """\
============================= test session starts ==============================
collecting ... collected 3 items

test_math.py::test_average FAILED                                        [ 33%]
test_math.py::test_range[a b] PASSED                                     [ 66%]
pkg/test_io.py::TestRead::test_open ERROR                                [100%]
=========================== short test summary info ============================
FAILED test_math.py::test_average - assert 1.5 == 2.0
ERROR pkg/test_io.py::TestRead::test_open - OSError: FAILED to open
"""
BROKEN_IMPORT = """\
==================================== ERRORS ====================================
_________________________ ERROR collecting test_math.py ________________________
E   SyntaxError: invalid syntax
=========================== short test summary info ============================
ERROR test_math.py
!!!!!!!!!!!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!!!!!!!!!!!
"""


def test_parses_pytest_statuses():
    assert parse_pytest_output(FAILING) == {
        "test_math.py::test_average": "FAIL",
        "test_math.py::test_range[a b]": "PASS",
        "pkg/test_io.py::TestRead::test_open": "ERROR",
    }
    assert parse_pytest_output(BROKEN_IMPORT) == {"test_math.py": "ERROR"}
    assert parse_pytest_output("FAILED a.py::t - boom\n1 failed") == {"a.py::t": "FAIL"}


def test_breaking_an_import_costs_and_repairing_it_pays_back():
    before = {"test_math.py::a": "PASS", "test_math.py::b": "FAIL", "other.py::c": "PASS"}
    broken = merge_results(before, parse_pytest_output(BROKEN_IMPORT))
    assert calculate_test_reward(before, broken) == -1.0
    assert broken["other.py::c"] == "PASS"  # not part of the run, not forgotten
    repaired = merge_results(broken, {"test_math.py::a": "PASS", "test_math.py::b": "FAIL"})
    assert calculate_test_reward(broken, repaired) == 1.0
    assert repaired == before
    # A file broken from the start: its tests are first seen when they pass
    assert calculate_test_reward({"x.py": "ERROR"}, {"x.py::t": "PASS"}) == 1.0


class FakeContainer:
    """Unpacks archives into a dict and answers commands from a table."""

    def __init__(self):
        self.files, self.commands, self.pytest_output = {}, [], FAILING
        self.has_pytest = True

    def put_archive(self, path, stream):
        assert path == "/"
        with tarfile.open(fileobj=io.BytesIO(stream.read())) as tar:
            for m in tar.getmembers():
                if m.isfile():
                    self.files["/" + m.name] = tar.extractfile(m).read().decode()

    def exec_run(self, cmd, workdir=None):
        self.commands.append(cmd)
        if "pip" in cmd:
            self.has_pytest = True
        elif "pytest" in cmd:
            if not self.has_pytest:
                return SimpleNamespace(exit_code=1, output=b"python: No module named pytest")
            return SimpleNamespace(exit_code=1, output=self.pytest_output.encode())
        return SimpleNamespace(exit_code=0, output=b"ok \xff")


@pytest.fixture
def env(monkeypatch, tmp_path):
    def create(self, *args, **kwargs):
        self.container = FakeContainer()

    monkeypatch.setattr("repogym.sandbox.docker.docker.from_env", lambda: SimpleNamespace(ping=str))
    monkeypatch.setattr(DockerSandbox, "create_container", create)
    monkeypatch.setattr(DockerSandbox, "start", lambda self: None)
    monkeypatch.setattr(DockerSandbox, "remove", lambda self: None)
    env = RepoGymEnv()
    env.log_dir = str(tmp_path / "logs")
    env.task_manager.get_task("bugfix-simple").repo_path_or_url = str(BUGGY_REPO)
    return env


def act(env, command, **fields):
    return env.step(json.dumps({"action": {"command": command, **fields}}))


def test_task_and_written_files_land_in_the_workspace(env):
    env.reset(options={"task_id": "bugfix-simple"})
    files = env.sandbox.container.files
    assert {"/workspace/math_utils.py", "/workspace/test_math.py"} <= set(files)
    act(env, "write_file", path="math_utils.py", content="x = 'é'\ny = 2\n")
    act(env, "write_file", path="/workspace/new/deep.py", content="")
    assert files["/workspace/math_utils.py"] == "x = 'é'\ny = 2\n"
    assert "/workspace/new/deep.py" in files


def test_first_test_run_after_a_fix_is_rewarded(env):
    env.reset(options={"task_id": "bugfix-simple"})
    env.sandbox.container.pytest_output = FAILING.replace(
        "test_average FAILED", "test_average PASSED"
    ).replace("FAILED test_math.py::test_average - assert 1.5 == 2.0\n", "")
    assert act(env, "run_tests")[1] == 1.0
    assert act(env, "run_tests")[1] == 0.0
    env.reset()
    env.sandbox.container.pytest_output = FAILING
    assert act(env, "run_tests")[1] == 0.0  # nothing carried over from the last episode


def test_pytest_is_installed_when_the_image_lacks_it(env):
    env.reset()
    env.sandbox.container.has_pytest = False
    _, _, _, _, info = act(env, "run_tests", path="test_math.py")
    assert "error" not in info
    assert sum("pip" in c for c in env.sandbox.container.commands) == 1


def test_commands_get_a_shell_and_paths_do_not(env):
    env.reset()
    act(env, "run_command", cmd="cd src && ls | wc -l")
    act(env, "read_file", path="my file.py; rm -rf /")
    shell, read = env.sandbox.container.commands
    assert shell[-3:] == ["sh", "-c", "cd src && ls | wc -l"]
    assert read == ["cat", "--", "my file.py; rm -rf /"]


def test_observation_stays_within_its_declared_size(env):
    env.reset()
    env.transcript = "x" * (env.MAX_TRANSCRIPT + 5)
    obs = act(env, "read_file", path="a")[0]
    assert len(obs["transcript"]) == env.MAX_TRANSCRIPT


def test_every_episode_is_logged_and_can_be_inspected(env):
    for _ in range(2):
        env.reset()
        env.step("not json")
        act(env, "write_file", path="a.py", content="é → 1")
    env.close()
    env.close()
    logs = list(Path(env.log_dir).glob("*.jsonl"))
    assert len(logs) == 2
    result = CliRunner().invoke(main, ["inspect", str(logs[0])])
    assert result.exit_code == 0, result.output
    assert "invalid" in result.output and "write_file" in result.output


def _docker_running():
    import docker

    try:
        return docker.from_env(timeout=5).ping()
    except Exception:
        return False


@pytest.mark.skipif(not _docker_running(), reason="Docker is not running")
def test_fixing_the_bug_in_a_real_container(tmp_path):
    env = RepoGymEnv()
    env.log_dir = str(tmp_path)
    env.task_manager.get_task("bugfix-simple").repo_path_or_url = str(BUGGY_REPO)
    try:
        env.reset(options={"task_id": "bugfix-simple"})
        assert env.prev_test_results == {"test_math.py::test_average": "FAIL"}
        source = (BUGGY_REPO / "math_utils.py").read_text()
        act(env, "write_file", path="math_utils.py", content=source.replace(" + 1)", ")"))
        _, reward, _, _, info = act(env, "run_tests")
        assert (reward, info["exit_code"]) == (1.0, 0)
        obs = act(env, "run_command", cmd="echo a b | wc -w > n.txt; cat n.txt")[0]
        assert obs["transcript"].endswith("Output (exit 0):\n2\n")
    finally:
        env.close()
