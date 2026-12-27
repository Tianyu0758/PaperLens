"""由本机维护者在停服时指定首位管理员。只操作已有账号，不允许网页自行提权。"""

import argparse

from app.db.database import Database
from app.db.migrations import ROOT, FILES
from app.files.offline import exclusive


def initialize(path, username):
    database = Database(path)
    try:
        with exclusive(path):
            database.check_version()
            with database.connection(write=True) as db:
                if db.execute("SELECT 1 FROM users WHERE role='admin'").fetchone():
                    raise RuntimeError("已有管理员，未修改账号。")
                result = db.execute("UPDATE users SET role='admin' WHERE username_key=? AND status='active'",
                                    (username.lower(),))
                if result.rowcount != 1:
                    raise RuntimeError("未找到可用的已注册账号。")
    finally:
        database.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("username", help="本人已注册的登录名")
    args = parser.parse_args()
    initialize(ROOT/"data"/FILES["agent"], args.username)
    print("首位管理员已设置，原有登录已失效，请重新登录。")
