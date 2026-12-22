"""Entry point for ReelPorter."""
from __future__ import annotations

import argparse
import logging
import os
import sys
import webbrowser

from reelporter import config
from reelporter.server import create_app


def main() -> None:
    parser = argparse.ArgumentParser(description="ReelPorter local control panel")
    parser.add_argument("--host", default=config.DEFAULT_HOST, help="Bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=config.DEFAULT_PORT, help="Port (default: 8765)")
    parser.add_argument("--no-browser", action="store_true", help="Do not open the browser automatically")
    args = parser.parse_args()

    # Make project-bundled optional tools (N_m3u8DL-RE) visible to the parsing engine via PATH.
    tools_dir = config.ROOT_DIR / "tools"
    if tools_dir.is_dir():
        os.environ["PATH"] = str(tools_dir) + os.pathsep + os.environ.get("PATH", "")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    app = create_app()
    url = f"http://127.0.0.1:{args.port}" if args.host in ("0.0.0.0", "::") else f"http://{args.host}:{args.port}"
    print("\n  ReelPorter 已启动")
    print(f"  控制面板: {url}")
    print(f"  数据目录: {config.DATA_DIR}")
    print("  按 Ctrl+C 停止服务\n", flush=True)
    if not args.no_browser and not os.environ.get("REELPORTER_NO_BROWSER"):
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        app.run(host=args.host, port=args.port, threaded=True, use_reloader=False, debug=False)
    except OSError as exc:
        print(f"启动失败：{exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
