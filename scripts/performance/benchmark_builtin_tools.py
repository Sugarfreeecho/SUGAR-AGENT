"""Bounded local calls through _invoke_plain_tool. Run the same script on both trees."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time

if __package__:
    from .benchmark_tool_cost import Guard, child_cpu, isolate
else:
    from benchmark_tool_cost import Guard, child_cpu, isolate


async def completed_job(root):
    """Exercise managed output formatting and state reporting without a process."""
    import agent_tools
    from execution_services import jobs, shell
    from types import SimpleNamespace
    from unittest.mock import patch

    service = jobs.ExecutionService()
    job = jobs.Job("sample", "owner", "process", "synthetic", visible=False)
    job.stdout.append("消息 42\n".encode() * 28000)
    job.stderr.append(b"warning\n" * 5000)
    job.done.set()
    job.status, job.exit_code = "completed", 0
    service.jobs[job.id] = job
    states = []

    async def spawn(_owner, spec, **kwargs):
        spec["scratch_lease"].release()
        return job.id

    async def direct(operation, *args, **kwargs):
        return await operation(*args, **kwargs)

    service.spawn_process, service.call = spawn, direct
    with agent_tools.run_shell_runtime_context(state_sink=states.append), patch.object(
            jobs, "execution_service", lambda: service):
        output = await shell.execute_prepared(
            SimpleNamespace(argv=["fixture"], env={}), root, {}, "fixture", 3, False, [],
            {"session_id": job.owner, "context": SimpleNamespace(mode="test")})
    assert [s["status"] for s in states] == ["running", "completed"]
    assert states[-1]["stdout"].encode() == job.stdout.data and not service.jobs
    return output


async def main(work, group):
    import agent_loop
    import agent_tools

    guard = Guard()
    root = work / "fixture"
    folder = root / "many"
    folder.mkdir(parents=True)
    for i in range(1200 if group in ("directory", "regex", "all") else 0):
        (folder / f"sample{i:04d}.py").write_text("small\n", encoding="utf-8")
    text = "content 42\n" * 90000 + "needle 07\n"
    (root / "data.txt").write_text(text, encoding="utf-8")
    (root / "tiny.txt").write_text("needle 07\n", encoding="utf-8")
    lines = [f"    token {i:06d}" for i in range(28000)]
    raw = "\n".join(lines) + "\n"
    hunk = "\n".join([" " + line.strip() for line in lines[17000:17060]] +
                     ["-" + lines[17060].strip(), "+changed"])
    many = "\n".join(f"@@\n-{lines[i]}\n+changed {i}" for i in range(20, 27500, 500))
    header = "*** Begin Patch\n*** Update File: edit.txt\n"
    tail = "\n*** End Patch"
    probe = root / "edit.txt"
    patch_cases = {"patch_small": ("one\ntwo\n", "@@\n-two\n+after"),
                   "patch_fuzzy": (raw, "@@\n" + hunk), "patch_many": (raw, many)}
    shell = dict(login=False, workdir=str(root))
    grep = dict(pattern="needle", path="data.txt", mode="fixed")
    read = dict(path="data.txt", start_line=2, line_count=4)
    cases = [
        *[(key, "apply_patch", {"patch": header + body + tail}) for key, (_, body) in patch_cases.items()],
        ("grep_small", "grep", dict(grep, path="tiny.txt")),
        ("grep_large", "grep", grep),
        ("grep_regex", "grep", dict(pattern=r"(?<=needle )\d+", path="data.txt")),
        ("grep_directory", "grep", dict(pattern=r"(?<=absent )\d+", path="many")),
        ("read_exact", "read_file", read), ("read_warm", "read_file", read),
        ("read_prefix", "read_file", dict(read, include_total=False)),
        ("ls_short", "ls", dict(path="many", max_entries=12)),
        ("ls_full", "ls", dict(path="many", max_entries=1300)),
        ("glob_miss", "glob", dict(path="many", pattern="**/*.absent")),
        ("glob_hits", "glob", dict(path="many", pattern="**/sample00*.py")),
        ("shell_short", "run_shell", dict(shell, command="printf tool-check")),
        ("shell_managed", "completed_job", {}),
        ("shell_output", "run_shell", dict(shell, command="cat data.txt")),
    ]
    groups = {"files": cases[:5] + cases[7:10], "regex": cases[5:7],
              "read": cases[7:10], "directory": cases[10:14], "shell": cases[14:], "all": cases}
    if group in ("regex", "all") and not agent_tools._resolve_ripgrep_path():
        raise RuntimeError("This benchmark requires rg on PATH")
    with agent_tools.tool_work_dir_override(root):
        async def invoke(name, args):
            if name == "completed_job":
                return await completed_job(root)
            return await agent_loop._invoke_plain_tool(agent_loop.tools[name], args)

        await invoke("read_file", dict(path="tiny.txt"))
        await invoke("grep", dict(grep, path="tiny.txt"))
        if group in ("all", "shell"):
            await invoke("run_shell", dict(shell, command="printf warm"))
            await completed_job(root)
        for label, name, args in groups[group]:
            if name == "apply_patch":
                probe.write_text(patch_cases[label][0], encoding="utf-8")
            if label == "read_prefix":
                # Cold source on both versions. A pre-option host filters the kwarg.
                (root / "other.txt").write_text(text, encoding="utf-8")
                args["path"] = "other.txt"
            guard.reset()
            child, cpu, start = child_cpu(), time.process_time(), time.perf_counter()
            task = asyncio.create_task(invoke(name, args))
            while not task.done():
                await asyncio.wait([task], timeout=.02)
                guard.check()
            value = task.result()
            wall = time.perf_counter() - start
            parent, sub = time.process_time() - cpu, child_cpu() - child
            if sub > 1.2 or (value.startswith(("Error:", "Failed", "Grep search failed"))):
                raise RuntimeError((label, sub, value[:180]))
            if name == "apply_patch":
                assert value.startswith("Done!")
                value += probe.read_text(encoding="utf-8")
            if name == "grep":
                if label == "grep_directory":
                    assert value == "No matches found", value[:100]
                else:
                    assert value.endswith(": needle 07"), value[:100]
            if name == "glob" and label == "glob_hits":
                assert len(value.splitlines()) == 100
                value = "\n".join(sorted(value.splitlines()))
            if name == "read_file":
                assert value.partition("\n")[2] == "content 42\n" * 4
                if label == "read_prefix":
                    value = value.partition("\n")[2]
            if name == "run_shell":
                assert ("tool-check" if label == "shell_short" else text.rstrip()) in value
            digest = hashlib.sha256(value.replace(str(root), "<work>").encode()).hexdigest()
            print(json.dumps(dict(case=label, parent_ms=round(parent*1000, 3),
                                  child_ms=round(sub*1000, 3), cpu_ms=round((parent+sub)*1000, 3),
                                  wall_ms=round(wall*1000, 3), rss_mib=round(guard.peak/2**20, 2),
                                  sha256=digest)), flush=True)
            await asyncio.sleep(.012)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group", choices=("files", "regex", "read", "directory", "shell", "all"), default="all")
    args = parser.parse_args()
    Guard().check()
    with tempfile.TemporaryDirectory() as tmp:
        isolate(Path(tmp).resolve())
        os.environ.update(GREP_TIMEOUT_SEC="3", GLOB_TIMEOUT_SEC="3")
        asyncio.run(main(Path(os.environ["WORK_DIR"]), args.group))
