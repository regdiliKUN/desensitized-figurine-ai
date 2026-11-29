"""Own a control-center job independently of the HTTP process and browser."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from local_runtime import inherit_lease, lease, write_state

VIEWS = {"front", "back", "left", "right", "front_left", "front_right", "back_left", "back_right"}
SLOTS = {"view": VIEWS, "preview": VIEWS, "model": {"result"}, "image": {"result"},
         "candidate": {"1", "2", "3"}}
LOG_LIMIT = 120000


def artifact(line, state):
    prefix = "[FIG_ARTIFACT] "
    if not line.startswith(prefix):
        return False
    try:
        entry = json.loads(line[len(prefix):])
        kind, slot, path = entry["kind"], entry["slot"], entry["path"]
        if (not isinstance(kind, str) or not isinstance(slot, str)
                or slot not in SLOTS.get(kind, ()) or not isinstance(path, str)
                or not path or len(path) > 32767 or "\0" in path):
            return False
    except (ValueError, KeyError, TypeError):
        return False
    state["artifacts"].setdefault(kind, {})[slot] = path
    if kind == "candidate" and type(entry.get("seed")) is int:
        state.setdefault("candidate_seeds", {})[slot] = entry["seed"]
    return True


PROGRESS_PREFIX = "[FIG_PROGRESS] "
STAGE_MAX_CHARS = 80


def progress(line, state):
    """解析子进程的结构化进度行 ``[FIG_PROGRESS] {"pct": 35, "stage": "Blender 修复"}``。

    与 ``[FIG_ARTIFACT]`` 同一套行协议，前端在 /api/status 的 state.progress 里读到它。
    百分比只允许单调不减：倒退或重复的百分比会让进度条回跳，比缺一次更难排查。
    非法值静默丢弃——进度是装饰，绝不能让它影响任务本身。
    """
    if not line.startswith(PROGRESS_PREFIX):
        return False
    try:
        entry = json.loads(line[len(PROGRESS_PREFIX):])
        pct, stage = int(entry["pct"]), str(entry["stage"]).strip()
    except (ValueError, KeyError, TypeError):
        return False
    if not 0 <= pct <= 100 or not stage or len(stage) > STAGE_MAX_CHARS:
        return False
    current = state.get("progress") or {}
    state["progress"] = {"pct": max(pct, int(current.get("pct", 0))), "stage": stage}
    return True


def snapshot(cache, with_output=True):
    def current():
        return json.loads((cache / "job.json").read_text(encoding="utf-8"))

    for _ in range(3):
        try:
            state = current()
        except FileNotFoundError:
            return {}
        if state["running"]:
            with lease(cache / "job.lock") as vacant:
                if vacant:
                    # The worker may have published success immediately before
                    # releasing its lease. Re-read under the lock.
                    state = current()
                    if state["running"]:
                        state.update(running=False, exit_code=1)
        if not with_output:
            return state
        try:
            with (cache / (state["job_id"] + ".log")).open("rb") as log:
                log.seek(max(0, os.fstat(log.fileno()).st_size - 4 * LOG_LIMIT))
                state["output"] = log.read().decode("utf-8", errors="replace")[-LOG_LIMIT:]
            return state
        except FileNotFoundError:
            continue  # The next worker retired the previous job's log.
    return snapshot(cache, with_output=False)


def run(cache, job_id, mode, command):
    with lease(cache / "job.lock") as guard:
        if not guard:
            return 2
        try:
            previous_id = json.loads((cache / "job.json").read_text(encoding="utf-8"))["job_id"]
        except FileNotFoundError:
            previous_id = None
        state = dict(job_id=job_id, mode=mode, running=True, exit_code=None, artifacts={},
                     started=time.time())
        with (cache / (job_id + ".log")).open("w", encoding="utf-8", buffering=1) as log:
            write_state(cache / "job.json", state)
            if previous_id and previous_id != job_id:
                try:
                    (cache / (previous_id + ".log")).unlink(missing_ok=True)
                except PermissionError:
                    pass  # A status request can briefly hold the previous log open on Windows.
            try:
                with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      encoding="utf-8", errors="replace", **inherit_lease(guard)) as proc:
                    for line in proc.stdout:
                        log.write(line)
                        if artifact(line, state) or progress(line, state):
                            write_state(cache / "job.json", state)
                    code = proc.wait()
            except Exception as exc:
                log.write(f"启动失败：{exc}\n")
                code = 1
            state.update(running=False, exit_code=code)
            write_state(cache / "job.json", state)
        return code


if __name__ == "__main__":
    sys.exit(run(Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4:]))
