#!/usr/bin/env python3
"""WebDAV Sync plugin entry point for Winc.

Serve mode (default): speaks the Winc code plugin protocol (JSON-RPC 2.0 over stdin/stdout).
CLI mode (`--cli <command>`): runs one operation with settings taken from WDS_* environment
variables, used by the command palette entry of the plugin.
"""

import contextlib
import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _safe_stdio():
    # Under pythonw (no console) stderr may be missing; only a real TextIOWrapper has reconfigure().
    if isinstance(sys.stderr, io.TextIOWrapper):
        with contextlib.suppress(Exception):
            sys.stderr.reconfigure(errors="replace")


def _binary_stdio():
    """Put Windows stdin/stdout into binary mode so the framing is not translated."""
    if os.name == "nt":
        try:
            import msvcrt

            msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
            msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
        except Exception:
            pass


def serve():
    _binary_stdio()
    from webdav_sync.rpc import Transport, Worker
    from webdav_sync.ui import Ui

    transport = Transport(sys.stdin.buffer, sys.stdout.buffer)
    worker = Worker()
    ui = Ui(transport, worker)
    ui.start()
    try:
        while True:
            message = transport.read_message()
            if message is None:
                break
            if not isinstance(message, dict):
                continue
            method = message.get("method")
            if method == "winc/exit":
                break
            if method is not None:
                worker.submit(ui.handle, message)
            elif "id" in message:
                transport._answer(message)
    except KeyboardInterrupt:
        pass
    finally:
        transport.close()
    return 0


# -- CLI mode ---------------------------------------------------------------


def _out(text=""):
    data = (text + "\n").encode("utf-8", "replace")
    try:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
    except Exception:
        sys.stdout.write((text + "\n").encode("ascii", "replace").decode("ascii"))
        sys.stdout.flush()


def _cli(argv):
    command = argv[0] if argv else "sync"
    rest = argv[1:]
    from webdav_sync import SyncError
    from webdav_sync.engine import Engine, Settings
    from webdav_sync.i18n import msg, set_locale
    from webdav_sync.webdav import WebDAVError

    with contextlib.suppress(Exception):
        set_locale(os.environ.get("WDS_LOCALE") or os.environ.get("LANG") or "zh-CN")
    settings = Settings.from_env(os.environ)
    log_lines = []

    def on_progress(text):
        log_lines.append(text)

    try:
        engine = Engine(settings)
        engine.on_progress = on_progress
        if command == "sync":
            result = engine.sync({})
            _out(result.message)
            if result.status == "conflict":
                for change in result.conflicts:
                    title = "/".join(change["path"]) if change["kind"] == "config" else change["path"][0]
                    _out(
                        "  - %s: %s"
                        % (msg("设置", "setting") if change["kind"] == "config" else msg("插件", "plugin"), title)
                    )
                return 2
            return 0
        if command == "check":
            plan = engine.check({})
            if plan.conflicts:
                _out(msg("发现 %d 处冲突：", "%d conflict(s):") % len(plan.conflicts))
            for change in plan.changes:
                title = "/".join(change["path"]) if change["kind"] == "config" else change["path"][0]
                _out("  [%s] %s" % (change["origin"], title))
            if not plan.changes:
                _out(msg("已是最新，没有需要同步的更改", "Already up to date; nothing to sync"))
            return 2 if plan.conflicts else 0
        if command == "upload":
            result = engine.upload()
            _out(result.message)
            return 0
        if command == "pull":
            result = engine.pull_latest()
            _out(result.message)
            return 0
        if command == "history":
            info = engine.list_history()
            if not info["snapshots"]:
                _out(msg("远端还没有历史快照。", "There are no snapshots on the remote yet."))
            for snap in info["snapshots"]:
                _out(
                    "%s  %s  %s  %s"
                    % (snap["name"], snap.get("time") or "", snap.get("device") or "", snap.get("size") or 0)
                )
            return 0
        if command == "restore":
            if not rest:
                _out(msg("用法：restore <快照文件名>", "Usage: restore <snapshot name>"))
                return 2
            result = engine.restore(rest[0])
            _out(result.message)
            return 0
        if command == "test":
            info = engine.test_connection()
            _out(info["message"])
            return 0
        _out(msg("未知命令：%s" % command, "Unknown command: %s" % command))
        return 2
    except (SyncError, WebDAVError) as exc:
        _out(str(exc))
        return 1
    except Exception as exc:  # pragma: no cover - defensive
        import traceback

        traceback.print_exc(file=sys.stderr)
        _out(msg("发生意外错误：%s" % exc, "Unexpected error: %s" % exc))
        return 1


def main(argv=None):
    _safe_stdio()
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "--cli":
        return _cli(argv[1:])
    if argv and argv[0] in ("--help", "-h"):
        _out(
            "winc-webdav-sync: run without arguments to serve the Winc plugin protocol, or --cli <sync|check|upload|pull|history|restore|test>"
        )
        return 0
    return serve()


if __name__ == "__main__":
    sys.exit(main())
