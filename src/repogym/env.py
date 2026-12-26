from typing import Optional, Any, Dict, List
import gymnasium as gym
from gymnasium import spaces
import numpy as np
import json
import os
import posixpath
import tempfile
import time
import uuid
from pydantic import ValidationError
from repogym.actions import ActionWrapper

from repogym.tasks import TaskManager
from repogym.sandbox.docker import DockerSandbox
from repogym.grader.static import get_complexity_score, get_maintainability_score
from repogym.grader.functional import calculate_test_reward, merge_results, parse_pytest_output
from repogym.telemetry import EpisodeLogger

class RepoGymEnv(gym.Env):
    """
    A Gymnasium environment for repository-level software engineering tasks.
    
    This environment provides a structured interface for agents to interact with
    a codebase within an isolated Docker sandbox. It supports file operations,
    command execution, and automated testing with rich reward signals.
    """
    metadata = {"render_modes": ["human"], "render_fps": 4}
    WORKSPACE = "/workspace"
    MAX_TRANSCRIPT = 100000
    COMMAND_TIMEOUT = 300  # seconds before a command is killed with exit code 124

    def __init__(self, render_mode=None):
        super(RepoGymEnv, self).__init__()
        
        # Placeholder spaces: will be refined in Phase 5 (Lifecycle)
        self.observation_space = spaces.Dict({
            "transcript": spaces.Text(min_length=0, max_length=self.MAX_TRANSCRIPT),
            "working_directory": spaces.Text(min_length=0, max_length=1000),
        })
        
        # Action space: JSON string tool calls
        self.action_space = spaces.Text(min_length=0, max_length=10000)
        
        self.render_mode = render_mode
        self.log_dir = "logs"
        self.transcript = "Repository initialized. Ready for agent actions."
        self.task_manager = TaskManager()
        self.current_task = None
        self.sandbox = DockerSandbox()
        
        # Reward-related state
        self.prev_test_results = {}
        self.last_static_scores = {} # path -> score
        
        # Telemetry state
        self.logger = None
        self.step_count = 0

    def reset(self, seed=None, options=None):
        """
        Resets the environment to an initial state.
        """
        super().reset(seed=seed)
        
        if self.logger and self.logger.steps:
            self._save_log()

        self.transcript = "Environment reset."
        self.step_count = 0
        self.prev_test_results = {}
        self.last_static_scores = {}
        
        # Cleanup existing sandbox
        if self.sandbox.container:
            self.sandbox.remove()
        
        # Select task if provided in options
        task_id = options.get("task_id") if options else None
        if task_id:
            try:
                self.current_task = self.task_manager.get_task(task_id)
                self.transcript += f" Loaded task: {self.current_task.name}"
            except KeyError as e:
                self.current_task = None
                self.transcript += f"\n> Warning: Failed to load task. {str(e)}"
        
        # Initialize telemetry
        episode_id = f"ep_{int(time.time())}_{uuid.uuid4().hex[:6]}"
        self.logger = EpisodeLogger(episode_id=episode_id, task_id=task_id)
        
        # Orchestrate sandbox
        self.sandbox.create_container()
        self.sandbox.start()
        
        # If a task is loaded, copy it into the sandbox
        if self.current_task:
            self.transcript += f"\nDeploying task {self.current_task.id} to sandbox..."
            try:
                self.sandbox.copy_to(self.current_task.repo_path_or_url, self.WORKSPACE)
                self.transcript += " Done."
                # Baseline, so a fix is rewarded even if the agent never ran the
                # failing tests before making it
                self.prev_test_results = merge_results(
                    {}, parse_pytest_output(self._run_tests()["output"])
                )
            except Exception as e:
                self.transcript += f" Failed: {str(e)}"
        
        observation = self._get_obs()
        info = self._get_info()
        
        if self.render_mode == "human":
            self.render()
            
        return observation, info

    def step(self, action: str):
        """
        Executes one timestep within the environment.
        """
        self.step_count += 1
        reward = 0.0
        terminated = False
        truncated = False
        info = {}

        try:
            # Dispatch action
            action_data = self._dispatch_action(action)
            action_obj = action_data.action
            
            self.transcript += f"\n> Executing: {action_obj.command}"
            
            # Route to sandbox
            res = None
            if action_obj.command == "list_files":
                res = self.sandbox.execute(["ls", "-R", "--", action_obj.path])
            elif action_obj.command == "read_file":
                res = self.sandbox.execute(["cat", "--", action_obj.path])
            elif action_obj.command == "write_file":
                remote_path = posixpath.normpath(
                    posixpath.join(self.WORKSPACE, action_obj.path)
                )
                with tempfile.TemporaryDirectory() as tmp:
                    local_path = os.path.join(tmp, "content")
                    # newline="" stops Windows from turning \n into \r\n
                    with open(local_path, "w", encoding="utf-8", newline="") as f:
                        f.write(action_obj.content)
                    self.sandbox.copy_to(local_path, remote_path)
                res = {"exit_code": 0, "output": f"File {action_obj.path} written successfully."}
            elif action_obj.command == "run_tests":
                res = self._run_tests(action_obj.path)
            elif action_obj.command == "run_command":
                res = self.sandbox.execute(
                    ["timeout", str(self.COMMAND_TIMEOUT), "sh", "-c", action_obj.cmd]
                )
            
            if res:
                output = res["output"] if isinstance(res, dict) else res.output
                exit_code = res["exit_code"] if isinstance(res, dict) else res.exit_code
                self.transcript += f"\nOutput (exit {exit_code}):\n{output}"
                info["exit_code"] = exit_code

                # Functional rewards: Test deltas
                if action_obj.command == "run_tests":
                    current_results = merge_results(
                        self.prev_test_results, parse_pytest_output(output)
                    )
                    test_reward = calculate_test_reward(self.prev_test_results, current_results)
                    reward += test_reward
                    self.prev_test_results = current_results
                    info["test_reward"] = test_reward

                # Static rewards: Code quality of modified files
                if action_obj.command == "write_file":
                    c_score = get_complexity_score(action_obj.content)
                    m_score = get_maintainability_score(action_obj.content)
                    quality_reward = (c_score + m_score) / 10.0
                    reward += quality_reward
                    info["quality_reward"] = quality_reward
                    self.last_static_scores[action_obj.path] = (c_score, m_score)

            info["action_valid"] = True
            info["action_type"] = action_obj.command
            
        except (ValidationError, json.JSONDecodeError) as e:
            self.transcript += f"\n> Error: Invalid action format. {str(e)}"
            reward = -1.0 # Penalty for invalid action format
            info["action_valid"] = False
            info["error"] = str(e)
        except Exception as e:
            self.transcript += f"\n> Error: Execution failed. {str(e)}"
            reward = -0.5 # Penalty for system/execution errors
            info["action_valid"] = True # It was a valid attempt, but failed
            info["error"] = str(e)
        
        observation = self._get_obs()
        info.update(self._get_info())
        
        # Log step
        if self.logger:
            obs_sum = observation["transcript"][-200:] # Last 200 chars for summary
            self.logger.log_step(
                step=self.step_count,
                action=action,
                reward=reward,
                info=info,
                observation_summary=obs_sum
            )
        
        return observation, reward, terminated, truncated, info

    def render(self):
        """
        Renders the environment state.
        """
        if self.render_mode == "human":
            print(f"--- Transcript ---\n{self.transcript}\n-------------------")

    def close(self):
        """
        Closes the environment and releases resources.
        """
        self._save_log()
        self.logger = None

        if self.sandbox:
            self.sandbox.remove()

    def _save_log(self):
        if self.logger and self.log_dir:
            log_file = os.path.join(self.log_dir, f"{self.logger.episode_id}.jsonl")
            self.logger.write_jsonl(log_file)

    def _run_tests(self, path: Optional[str] = None) -> Dict[str, Any]:
        """
        Runs pytest in the sandbox, installing it first if the image lacks it.
        """
        cmd = [
            "timeout", str(self.COMMAND_TIMEOUT),
            "python", "-m", "pytest", "-v", "--tb=short", "--color=no",
        ]
        if path:
            cmd += ["--", path]
        res = self.sandbox.execute(cmd)
        if "No module named pytest" in res["output"]:
            install = self.sandbox.execute(["python", "-m", "pip", "install", "-q", "pytest"])
            if install["exit_code"] != 0:
                raise RuntimeError(f"pytest could not be installed: {install['output']}")
            res = self.sandbox.execute(cmd)
        return res

    def _dispatch_action(self, action_str: str) -> ActionWrapper:
        """
        Parses and validates a JSON action string.
        
        Args:
            action_str: JSON-encoded action object.
            
        Returns:
            Validated ActionWrapper object.
        """
        data = json.loads(action_str)
        return ActionWrapper(**data)

    def _get_obs(self) -> Dict[str, str]:
        """
        Constructs the current observation for the agent.
        
        Returns:
            Dict containing the interaction transcript and current working directory.
        """
        return {
            "transcript": self.transcript[-self.MAX_TRANSCRIPT:],
            "working_directory": self.WORKSPACE, # Constant for now
        }

    def _get_info(self) -> Dict[str, Any]:
        """
        Constructs auxiliary information for the agent.
        
        Returns:
            Dict containing metadata about the current state and task.
        """
        return {
            "task_id": self.current_task.id if self.current_task else None,
            "step_count": self.step_count
        }
