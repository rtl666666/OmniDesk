"""Manage a private persistent MySQL process. Never connect to a pre-existing server."""

import json
import os
import secrets
import shutil
import socket
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

import pymysql

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
MYSQL = DATA / "mysql"
PRIVATE = DATA / "private"
CREDS = PRIVATE / "local-db.json"
INIT = PRIVATE / "mysql-bootstrap.sql"


@contextmanager
def database():
    server = shutil.which("mysqld")
    if not server:
        raise RuntimeError("请将 MySQL 8.4 或更新版本的 bin 目录加入 PATH")
    PRIVATE.mkdir(exist_ok=True, parents=True)
    if not CREDS.exists():
        if MYSQL.exists() and any(MYSQL.iterdir()):
            raise RuntimeError("本地库已有数据，请先恢复 data/private/local-db.json")
        with CREDS.open("x", encoding="ascii") as file:
            json.dump({k: secrets.token_hex(32) for k in ("root", "app", "control")}, file)
    creds = json.loads(CREDS.read_text(encoding="ascii"))
    if not all(len(v) == 64 and all(c in "0123456789abcdef" for c in v) for v in creds.values()):
        raise RuntimeError("本地数据库配置校验失败")
    base = DATA
    if os.name == "nt" and not str(DATA).isascii():
        # Windows MySQL can misinterpret Unicode paths. Verify the ASCII junction every time.
        base = Path(os.environ["LOCALAPPDATA"]) / "OmniDesk-LocalData-1218"
        if not base.exists():
            subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "New-Item -ItemType Junction -Path $env:OMNI_LINK -Target $env:OMNI_DATA | Out-Null",
                ],
                env={**os.environ, "OMNI_LINK": str(base), "OMNI_DATA": str(DATA)},
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                check=True,
            )
        if not base.samefile(DATA):
            raise RuntimeError("本机 MySQL 路径映射指向其他目录，已终止")
    opts = [
        server,
        "--no-defaults",
        f"--datadir={base / 'mysql'}",
        "--skip-log-bin",
        "--mysqlx=OFF",
        "--innodb-buffer-pool-size=64M",
        "--innodb-redo-log-capacity=32M",
        "--secure-file-priv=NULL",
    ]
    hidden = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if not MYSQL.exists() or not any(MYSQL.iterdir()):
        INIT.write_text(
            f"ALTER USER 'root'@'localhost' IDENTIFIED BY '{creds['root']}';\n"
            "CREATE DATABASE IF NOT EXISTS omnidesk DEFAULT CHARACTER SET utf8mb4;\n"
            f"CREATE USER IF NOT EXISTS 'desk'@'127.0.0.1' IDENTIFIED BY '{creds['app']}';\n"
            "GRANT ALL ON omnidesk.* TO 'desk'@'127.0.0.1';\n"
            f"CREATE USER IF NOT EXISTS 'desk_ctl'@'127.0.0.1' IDENTIFIED BY '{creds['control']}';\n"
            "GRANT SHUTDOWN ON *.* TO 'desk_ctl'@'127.0.0.1';\n",
            encoding="ascii",
        )
        subprocess.run(
            [*opts, "--initialize-insecure"], check=True, cwd=ROOT, timeout=120, creationflags=hidden
        )
    if INIT.is_file():
        opts.append(f"--init-file={base / 'private' / INIT.name}")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with (DATA / "mysql-error.log").open("ab") as log:
        proc = subprocess.Popen(
            [*opts, "--bind-address=127.0.0.1", "--skip-name-resolve", f"--port={port}", "--console"],
            cwd=ROOT,
            creationflags=hidden,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    control = None
    try:
        for _ in range(240):
            if proc.poll() is not None:
                raise RuntimeError(
                    "本地 MySQL 启动失败 (%d)，请查看 data/mysql-error.log，确认没有重复启动"
                    % proc.returncode
                )
            try:
                control = pymysql.connect(
                    host="127.0.0.1",
                    port=port,
                    user="desk_ctl",
                    password=creds["control"],
                    connect_timeout=1,
                    read_timeout=5,
                    write_timeout=5,
                )
                break
            except pymysql.OperationalError:
                time.sleep(0.25)
        if control is None:
            raise RuntimeError("本地 MySQL 启动超时")
        with control.cursor() as cursor:
            cursor.execute("SELECT @@datadir")
            if not MYSQL.samefile(Path(cursor.fetchone()[0])):
                control.close()
                control = None
                raise RuntimeError("数据库目录与项目不符")
        if INIT.exists():
            INIT.unlink()
        os.environ.update(
            MYSQL_HOST="127.0.0.1",
            MYSQL_PORT=str(port),
            MYSQL_USER="desk",
            MYSQL_DATABASE="omnidesk",
            MYSQL_PASSWORD=creds["app"],
        )
        yield
    finally:
        try:
            if control and control.open and proc.poll() is None:
                with control.cursor() as cursor:
                    cursor.execute("SHUTDOWN")
                control.close()
                proc.wait(timeout=45)
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=20)
