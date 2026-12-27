"""启动单个 Python 服务。父启动器关闭输入管道时退出，避免按进程名称或端口杀进程。"""

import asyncio
import sys
import threading

import uvicorn


async def serve(role):
    server = None
    if role in ("api", "models"):
        if role == "models":
            from scripts.qwen import create_models
            application = create_models(sys.argv[2])
            port = int(sys.argv[3])
        else:
            from app.main import app as application
            port = 18191
        server = uvicorn.Server(uvicorn.Config(application, host="127.0.0.1", port=port,
            access_log=False, proxy_headers=False, timeout_graceful_shutdown=10))
        task = asyncio.create_task(server.serve())
    else:
        from app.main import app
        if role == "agent":
            from app.tasks.worker import serve as work
        elif role == "rag":
            from app.tasks.rag_worker import serve as work
        else:
            raise ValueError("未知服务")
        task = asyncio.create_task(work(app.state.chat))

    loop = asyncio.get_running_loop()

    def shutdown():
        if server:
            server.should_exit = True
        else:
            task.cancel()

    def watch():
        try:
            sys.stdin.buffer.read(1)
        finally:
            if not loop.is_closed():
                loop.call_soon_threadsafe(shutdown)

    threading.Thread(target=watch, daemon=True).start()
    try:
        await task
    except asyncio.CancelledError:
        pass


if __name__ == "__main__":
    if sys.argv[1] == "agent":
        from app.db.graph_checkpoints import run_async
        run_async(serve("agent"))
    else:
        asyncio.run(serve(sys.argv[1]))
