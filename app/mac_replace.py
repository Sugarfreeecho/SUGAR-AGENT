"""Program-only release journal for macOS. Never create or mutate a user profile."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import mac_profile as profile

RUNTIME = Path("Contents/Resources/runtime")


def move(src, dst):
    if os.path.lexists(dst):
        raise FileExistsError(dst)
    src.rename(dst)
    profile.sync_dir(src.parent)
    profile.sync_dir(dst.parent)


def save(path, record):
    profile.publish(path, json.dumps(record).encode())


def restore(app, record, root, manual):
    old, new = record["old"], record["new"]
    generation = root / record["nonce"]
    profile.private(generation)
    current = profile.identity(app)
    previous, retained = generation / "previous.app", generation / "retained.app"
    if ((manual and (not old or current != new)) or current not in (old, new, None)
            or (current != old and profile.identity(previous) != old)
            or (current == old and os.path.lexists(previous))
            or (current == new and os.path.lexists(retained))):
        raise ValueError("安装代次不匹配，全部版本均保留")
    if record["layout"] == "external" and old:
        previous_app = app if current == old else previous
        subprocess.run(["codesign", "--verify", "--deep", "--strict", previous_app], check=True)
    pending, latest = root / "pending", root / "latest"
    if manual:
        record.update(manual=True, owner=os.getppid())
        save(pending, record)
    if current == new:
        move(app, retained)
    if previous.exists():
        move(previous, app)
    if record.get("manual"):
        if (generation / "prior").is_file():
            profile.publish(latest, (generation / "prior").read_bytes())
        elif latest.exists():
            move(latest, generation / "completed")
    move(pending, generation / "rolled-back")
    print(f"已回滚到旧版本。保留本次程序目录 {generation}，未回退用户数据", file=sys.stderr)


def main():
    if sys.platform != "darwin":
        raise RuntimeError("仅支持 macOS")
    action, target, candidate, nonce = sys.argv[1:]
    app = Path(target)
    if (not app.is_absolute() or app.resolve() != app or app.suffix != ".app"
            or app.is_relative_to(profile.USER) or profile.USER.is_relative_to(app)):
        raise ValueError("无效的应用目标目录")
    root = app.parent / ("." + app.name + ".releases")
    pending, latest = root / "pending", root / "latest"
    if action == "check":
        if os.path.lexists(pending):
            raise ValueError("程序替换中断，请先执行 --recover")
        print(profile.check_replacement(app, Path(candidate) / RUNTIME))
        return
    with profile.locked(root):
        profile.private(root)
        if action == "prepare":
            if os.path.lexists(pending):
                raise ValueError("请先恢复未完成的程序替换")
            if not re.fullmatch("[a-f0-9]{32}", nonce):
                raise ValueError("invalid generation id")
            # Repeat the read-only gate after shutdown. A legacy process may
            # have written new data after the standalone migration.
            layout = profile.check_replacement(app, Path(candidate) / RUNTIME)
            generation = root / nonce
            generation.mkdir(mode=0o700)
            if os.path.lexists(latest):
                profile.private(latest, file=True)
                profile.publish(generation / "prior", latest.read_bytes())
            save(pending, dict(app=target, nonce=nonce, owner=os.getppid(), layout=layout,
                               old=profile.identity(app), new=profile.identity(Path(candidate))))
            return
        if action == "abort" and not os.path.lexists(pending):
            return
        if action == "rollback" and os.path.lexists(pending):
            raise ValueError("请先恢复未完成的程序替换")
        path = latest if action == "rollback" else pending
        profile.private(path, file=True)
        record = json.loads(path.read_bytes())
        if record["app"] != target or not re.fullmatch("[a-f0-9]{32}", record["nonce"]):
            raise ValueError("无效的程序恢复记录")
        if action == "recover":
            try:
                os.kill(record["owner"], 0)
            except ProcessLookupError:
                pass
            else:
                raise ValueError("程序替换可能仍在进行")
        elif action != "rollback" and record["nonce"] != nonce:
            raise ValueError("非本次发布")
        if action in ("rollback", "recover", "abort"):
            restore(app, record, root, action == "rollback")
        elif action == "commit":
            saved = root / nonce
            profile.private(saved)
            if (profile.identity(app) != record["new"]
                    or profile.identity(saved / "previous.app") != record["old"]):
                raise ValueError("切换后程序目录不一致")
            profile.sync_dir(app.parent)
            profile.sync_dir(saved)
            pending.replace(latest)
            profile.sync_dir(root)
        else:
            raise ValueError("未知发布操作")


if __name__ == "__main__":
    main()
