"""临时 RAG 子进程。使用真实解析与数据库，替换嵌入服务，并可在索引事务提交后退出。"""

import asyncio
import os
from pathlib import Path
import sys
import time

from app.main import create_app
from app.rag.settings import RagSettings
from app.tasks.rag_worker import serve


def main(root):
    api = create_app(root/"agent.sqlite3", rag_settings=RagSettings(
        embedding_url="http://127.0.0.1:1", embedding_model="fixture"), rag_queue=True)
    papers = api.state.rag.service
    extract = papers.processor.extract

    def parse(*args):
        with (root/"parses").open("a") as f:
            f.write("parsed\n")
        return extract(*args)

    def embed(texts):
        with (root/"vectors").open("a") as f:
            f.write("embedded\n")
        deadline = time.monotonic()+30
        while (root/"pause_embed").exists() and time.monotonic() < deadline:
            time.sleep(.05)
        return [[1., 0.] for _ in texts]

    papers.processor.extract = parse
    papers.processor.embed = embed
    if (root/"crash").exists():
        def crash(*args, **kwargs):
            os._exit(22)
        papers.store.finish = crash
    asyncio.run(serve(api.state.chat))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
