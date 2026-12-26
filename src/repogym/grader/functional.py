import re
from typing import Dict

_VERBOSE = re.compile(r"^(\S+?::.+?) (PASSED|FAILED|ERROR)\b")
_SUMMARY = re.compile(r"^(FAILED|ERROR) (?:collecting )?(\S+?\.py(?:::.+?)?)(?: - .*)?$")
_STATUS = {"PASSED": "PASS", "FAILED": "FAIL", "ERROR": "ERROR"}

def calculate_test_reward(prev_results: Dict[str, str], current_results: Dict[str, str]) -> float:
    """
    Calculates a reward based on the change in test statuses.
    Status can be 'PASS', 'FAIL', or 'ERROR'.
    
    Reward logic:
    - +1.0 for each test that goes from FAIL/ERROR to PASS.
    - -1.0 for each test that goes from PASS to FAIL/ERROR.
    - 0.0 otherwise.

    Pass current_results through merge_results first, so that tests hidden by a
    broken import count as ERROR.
    """
    reward = 0.0
    
    # Iterate through current tests
    for test_id, current_status in current_results.items():
        # A test unseen because its file could not be imported was broken before
        prev_status = prev_results.get(test_id, prev_results.get(_file(test_id)))
        
        if current_status == "PASS" and prev_status in ["FAIL", "ERROR"]:
            reward += 1.0
        elif current_status in ["FAIL", "ERROR"] and prev_status == "PASS":
            reward -= 1.0
            
    return reward

def merge_results(prev_results: Dict[str, str], current_results: Dict[str, str]) -> Dict[str, str]:
    """
    Combines a test run with what was known before it.

    Tests outside the run keep their status, so running one file does not forget
    the others. If a file failed to import, its known tests become ERROR.
    """
    files_run = {_file(test_id) for test_id in current_results}
    merged = {
        test_id: "ERROR" if current_results.get(_file(test_id)) == "ERROR" else status
        for test_id, status in prev_results.items()
        # A file's own import error is over once the file reports again
        if test_id not in files_run
    }
    merged.update(current_results)
    return merged

def _file(test_id: str) -> str:
    return test_id.split("::", 1)[0]

def parse_pytest_output(output: str) -> Dict[str, str]:
    """
    Parses the output of `pytest -v` into {node id: 'PASS' | 'FAIL' | 'ERROR'}.

    A file that could not be imported appears under its path, without '::'. The
    "FAILED <id> - reason" summary lines are read too, so output without -v still
    yields the failures.
    """
    results = {}
    for line in output.splitlines():
        line = line.rstrip()
        if match := _VERBOSE.match(line):
            test_id, status = match.groups()
        elif match := _SUMMARY.match(line):
            status, test_id = match.groups()
        else:
            continue
        results[test_id] = _STATUS[status]
    return results
