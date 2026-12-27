"""4C 命令行。默认只做本地演练，只有显式 --send 才会发送新生成的固定合成样例。"""

import argparse
import asyncio
import sys

import httpx

from . import auth, cloud, wire


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--send", action="store_true", help="仅发送本次生成的双轮合成样例，并回读")
    mode.add_argument("--verify", action="store_true", help="仅回读上一次提交，不上传")
    mode.add_argument("--check", action="store_true", help="仅校验专用项目权限，不上传")
    args = parser.parse_args()
    credentials = None
    if args.send or args.verify or args.check:
        if not auth.location().is_file():
            raise cloud.CloudError("未配置本机测试凭据。请运行 python -m tests.langfuse_4c.auth")
        credentials = auth.load()
    if args.check or args.send:
        async def check():
            async with cloud.connect(credentials) as client:
                await cloud.preflight(client, credentials[1])
        asyncio.run(check())
        print("已确认专用测试项目 PaperLens-4C。")
        if args.check:
            return
    if args.verify:
        asyncio.run(cloud.run(credentials))
        return

    from .synthetic import collect
    rows = collect()
    wire.encode(rows)
    print("本地验证通过 · 2 轮任务、27 个节点、7 次工具调用、10 次模拟请求、210 个模拟 Token。")
    if args.send:
        asyncio.run(cloud.run(credentials, rows))
    else:
        print("仅本地演练，没有读取云端密钥，没有上报。")


if __name__ == "__main__":
    try:
        main()
    except cloud.CloudError as exc:
        sys.exit(str(exc))
    except httpx.HTTPError as exc:
        sys.exit("网络异常 " + type(exc).__name__ + "。提交状态可能未知，不自动重发。")
    except Exception as exc:
        sys.exit("本地检查未完成 " + type(exc).__name__ + "。请检查 Docker、测试依赖和配置。")
