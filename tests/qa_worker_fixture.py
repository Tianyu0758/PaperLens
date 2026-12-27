"""临时目录中的独立问答进程。替换模型网络出口，按测试标记模拟计费、迟到与 ACK 丢失。"""

import asyncio
import sys
import time
from pathlib import Path

from app.llm import provider
from app.main import create_app
from app.tasks.worker import Worker, serve


def main(root):
    def simulate(url, key, payload):
        with (root/"calls").open("a", encoding="utf-8") as log:
            log.write("called\n")
        until = time.monotonic()+25
        while (root/"pause").exists() and time.monotonic() < until:
            time.sleep(.04)
        if (root/"disconnect").exists():
            raise provider.ProviderError("network_error")
        if (root/"truncated").exists():
            raise provider.ProviderError("invalid_response", diagnostic="output_limit")
        if (root/"reject").exists():
            raise provider.ProviderError("insufficient_balance")
        return {"content": "cedar growth [1]"}

    provider.post_message = simulate
    original = Worker.run
    async def run(worker):
        ack = worker.client.xack
        async def simulate_ack(*args):
            if (root/"drop_ack").exists():
                (root/"drop_ack").unlink()
                (root/"ack_lost").touch()
                raise ConnectionError("模拟确认丢失")
            return await ack(*args)
        worker.client.xack = simulate_ack
        await original(worker)
    Worker.run = run
    api = create_app(root/"agent.sqlite3", qa_queue=True)
    from app.db.graph_checkpoints import run_async
    run_async(serve(api.state.chat))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
