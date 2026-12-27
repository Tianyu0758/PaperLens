"""本机入口。只监听回环地址，单进程运行账号、模型设置及论文服务。"""

import uvicorn

from .main import DEFAULT_ORIGIN, app

if __name__ == "__main__":
    print(f"PaperLens 2.0  {DEFAULT_ORIGIN}/", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=18191, access_log=False, proxy_headers=False)
