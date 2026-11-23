"""Flask 日志回收页面。

路由：
  GET  /                  总览页面
  POST /rotate            轮转当前日志（重命名 + 新建空文件），重开期间也允许调用
  POST /delete            删除磁盘上的旧轮转文件（删除后若仍被持有则进入"已删除持有"列表）
  POST /reopen            对选中的已删除持有 inode 发起一路重开（可带延迟复现交错）
  GET  /api/state         JSON 快照（自测/前端轮询使用）
  GET  /api/tasks         重开任务列表
  POST /tasks/dismiss     清理已结束的任务记录
"""
from __future__ import annotations

import glob
import os
import time
from typing import Any

from flask import Flask, jsonify, redirect, render_template, request, url_for

from . import control, procinspect


def create_app(log_dir: str | None = None, control_dir: str | None = None,
               current_log_name: str | None = None) -> Flask:
    log_dir = os.path.abspath(log_dir or os.environ.get("LOG_DIR", "/var/log/recycler"))
    control_dir = os.path.abspath(control_dir or os.environ.get("CONTROL_DIR", "/var/run/log-recycler"))
    current_log_name = current_log_name or os.environ.get("CURRENT_LOG_NAME", "app.log")
    current_log_path = os.path.join(log_dir, current_log_name)
    os.makedirs(log_dir, exist_ok=True)
    control.ensure_dirs(control_dir)

    # 模板/静态目录位于仓库根（Dockerfile 同样按此布局拷贝）
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    app = Flask(
        __name__,
        template_folder=os.path.join(base_dir, "templates"),
        static_folder=os.path.join(base_dir, "static"),
    )
    app.config["LOG_DIR"] = log_dir
    app.config["CONTROL_DIR"] = control_dir
    app.config["CURRENT_LOG_PATH"] = current_log_path

    # ---------------------------------------------------------------- 内部工具
    def _safe_path_in_logdir(raw: str) -> str | None:
        """把表单传入的文件名限制在日志目录内，防路径穿越。"""
        if not raw:
            return None
        candidate = os.path.abspath(os.path.join(log_dir, raw))
        if os.path.dirname(candidate) != log_dir:
            return None
        return candidate

    def _list_rotated_files() -> list[dict[str, Any]]:
        files = []
        for path in sorted(glob.glob(os.path.join(log_dir, "*"))):
            if not os.path.isfile(path) or os.path.islink(path):
                continue
            if os.path.abspath(path) == os.path.abspath(current_log_path):
                continue
            st = os.stat(path)
            files.append({
                "name": os.path.basename(path),
                "size_bytes": st.st_size,
                "allocated_bytes": st.st_blocks * 512,
                "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
            })
        return files

    def _build_state() -> dict[str, Any]:
        held = procinspect.scan_held_files(log_dir)

        current = None
        if os.path.exists(current_log_path):
            st = os.stat(current_log_path)
            current = {
                "name": current_log_name,
                "path": current_log_path,
                "inode": st.st_ino,
                "size_bytes": st.st_size,
                "allocated_bytes": st.st_blocks * 512,
                "holders": [h.as_dict() for h in procinspect.find_holders_for_path(log_dir, current_log_path)],
            }

        deleted_held = []
        live_held = []
        for held_file in held.values():
            item = {
                "key": held_file.key,
                "dev": held_file.dev,
                "inode": held_file.inode,
                "path": held_file.deleted_path,
                "name": os.path.basename(held_file.deleted_path),
                "exists_on_disk": held_file.exists_on_disk,
                "size_bytes": held_file.size_bytes,
                "allocated_bytes": held_file.allocated_bytes,
                "blocks": held_file.blocks,
                "nlink": held_file.nlink,
                "holders": [h.as_dict() for h in held_file.holders],
            }
            (deleted_held if not held_file.exists_on_disk else live_held).append(item)

        return {
            "log_dir": log_dir,
            "control_dir": control_dir,
            "current_log": current,
            "rotated_files": _list_rotated_files(),
            "deleted_held": sorted(deleted_held, key=lambda x: x["inode"]),
            "live_held": sorted(live_held, key=lambda x: x["inode"]),
            "writers": control.list_writer_pids(control_dir),
            "tasks": control.list_tasks(control_dir),
        }

    # ---------------------------------------------------------------- 页面
    @app.get("/")
    def index() -> str:
        return render_template("index.html", state=_build_state())

    @app.get("/api/state")
    def api_state() -> Any:
        return jsonify(_build_state())

    @app.get("/api/tasks")
    def api_tasks() -> Any:
        return jsonify(control.list_tasks(control_dir))

    # ---------------------------------------------------------------- 轮转
    @app.post("/rotate")
    def rotate() -> Any:
        os.makedirs(log_dir, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(3).hex()
        rotated_path = os.path.join(log_dir, f"{current_log_name}.{stamp}")
        if os.path.exists(current_log_path):
            os.rename(current_log_path, rotated_path)
        # 立刻新建空的当前日志；写进程仍持有旧 inode，直到它们被重开
        fd = os.open(current_log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        os.close(fd)
        if request.headers.get("Accept") == "application/json":
            return jsonify({"ok": True, "rotated_to": os.path.basename(rotated_path),
                            "new_inode": os.stat(current_log_path).st_ino})
        return redirect(url_for("index"))

    # ---------------------------------------------------------------- 删除旧文件
    @app.post("/delete")
    def delete_file() -> Any:
        target = _safe_path_in_logdir(request.form.get("name", ""))
        if target is None or not os.path.exists(target):
            if request.headers.get("Accept") == "application/json":
                return jsonify({"ok": False, "error": "文件不存在或路径非法"}), 400
            return redirect(url_for("index"))
        if os.path.abspath(target) == os.path.abspath(current_log_path):
            if request.headers.get("Accept") == "application/json":
                return jsonify({"ok": False, "error": "不能删除当前日志，请先轮转"}), 400
            return redirect(url_for("index"))
        removed_inode = os.stat(target).st_ino
        os.remove(target)
        if request.headers.get("Accept") == "application/json":
            # 删除后立刻回报剩余持有者（若有，空间尚未释放）
            remaining = [h.as_dict() for h in procinspect.find_holders_for_inode(log_dir, removed_inode)]
            return jsonify({"ok": True, "removed_inode": removed_inode,
                            "released": not remaining, "remaining_holders": remaining})
        return redirect(url_for("index"))

    # ---------------------------------------------------------------- 发起重开
    @app.post("/reopen")
    def reopen() -> Any:
        try:
            inode = int(request.form.get("inode", ""))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "inode 参数非法"}), 400

        # 只允许对扫描得到的 inode 发起
        known = {hf.inode for hf in procinspect.scan_held_files(log_dir).values()}
        if inode not in known:
            return jsonify({"ok": False, "error": "该 inode 当前没有任何持有者"}), 400

        try:
            delay1 = max(0.0, float(request.form.get("delay_before_open", 0)))
            delay2 = max(0.0, float(request.form.get("delay_after_open", 0)))
        except ValueError:
            return jsonify({"ok": False, "error": "延迟参数非法"}), 400
        simulate_fail = request.form.get("simulate_fail") in ("1", "true", "on")

        req_id = control.issue_reopen_request(
            control_dir, inode,
            delay_before_open=delay1,
            delay_after_open=delay2,
            simulate_fail=simulate_fail,
        )
        if request.headers.get("Accept") == "application/json":
            return jsonify({"ok": True, "req_id": req_id})
        return redirect(url_for("index"))

    # ---------------------------------------------------------------- 释放确认
    @app.get("/api/release-check")
    def release_check() -> Any:
        """确认所选文件是否已无人持有；否则列出剩余进程。"""
        try:
            inode = int(request.args.get("inode", ""))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "inode 参数非法"}), 400
        holders = [h.as_dict() for h in procinspect.find_holders_for_inode(log_dir, inode)]
        return jsonify({
            "inode": inode,
            "released": not holders,
            "message": "已释放：没有任何进程持有该 inode" if not holders
                       else f"仍有 {len(holders)} 个持有者，空间未释放",
            "remaining_holders": holders,
        })

    @app.post("/tasks/dismiss")
    def tasks_dismiss() -> Any:
        req_id = request.form.get("req_id", "")
        ok = control.dismiss_task(control_dir, req_id)
        if request.headers.get("Accept") == "application/json":
            return jsonify({"ok": ok})
        return redirect(url_for("index"))

    @app.get("/healthz")
    def healthz() -> Any:
        return jsonify({"ok": True})

    return app


def main() -> None:
    app = create_app()
    app.run(host="0.0.0.0", port=int(os.environ.get("WEB_PORT", "8080")), threaded=True)


if __name__ == "__main__":
    main()
