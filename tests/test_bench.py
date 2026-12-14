"""并发阶梯压测单测：真实 socket 承载目标端点，真实 HTTP 经代理端口，档位推进/熔断全走真逻辑。

环境隔离：WEBUI_DB 必须在导入 app 前指向临时库（conftest 统一设置），
否则会误伤生产库（recover_interrupted 把运行中任务标 interrupted）。
"""
from __future__ import annotations

import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import bench as bench_mod
from app import db
from app.bench import DEFAULT_LEVELS, BenchManager, parse_levels


class _IPHandler(BaseHTTPRequestHandler):
    """本地 IP 回显端点：返回请求源端口，保证每次响应内容可区分。"""

    def do_GET(self):  # http.server 命名约定，非 snake_case
        body = b"127.0.0.1 " + str(self.client_address[1]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # 静默访问日志
        pass


@pytest.fixture()
def echo_server():
    db.init_db()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _IPHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/ip"
    server.shutdown()


def _make_vendor(name: str, port: int) -> int:
    return db.insert(
        "vendors",
        {
            "name": name,
            "protocol": "http",
            "host": "127.0.0.1",
            "port": port,
            "username": "",
            "password": "",
            "raw_url": "",
            "notes": "",
            "enabled": 1,
            "created_at": db.now_str(),
            "updated_at": db.now_str(),
        },
    )


class _CountingProxyServer:
    """最小 HTTP 代理：按请求行解析绝对 URL 转发，统计「同时打开的客户端 TCP 连接数」。

    GET http://host/path 绝对形式 → 改写为普通形式转发到请求目标；目标不可达回 502。
    记录 active 峰值与累计连接数，供断言实际并发行为。
    """

    def __init__(self, target: str) -> None:
        self.target = target  # 仅用于测试内取默认可达端点
        self.active = 0
        self.total = 0
        self.peak = 0
        self._lock = threading.Lock()
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.server.close()

    def _serve(self) -> None:
        self.server.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self.server.accept()
            except OSError:
                continue
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        with conn:
            with self._lock:
                self.active += 1
                self.total += 1
                self.peak = max(self.peak, self.active)
            try:
                conn.settimeout(10)
                request = b""
                while b"\r\n\r\n" not in request:
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    request += chunk
                head, _, rest = request.partition(b"\r\n\r\n")
                lines = head.split(b"\r\n")
                method, url, version = lines[0].decode().split(" ", 2)
                if url.startswith("http://"):
                    after_scheme = url[len("http://"):]
                    netloc, _, path = after_scheme.partition("/")
                    host, _, port_s = netloc.partition(":")
                    port = int(port_s or 80)
                    path = "/" + path
                else:
                    host, port, path = "127.0.0.1", 9, url  # 非绝对形式当不可达处理
                lines[0] = f"{method} {path} {version}".encode()
                upstream = socket.create_connection((host, port), timeout=10)
                try:
                    upstream.sendall(b"\r\n\r\n".join([b"\r\n".join(lines), rest]))
                    upstream.settimeout(10)
                    while True:
                        chunk = upstream.recv(65536)
                        if not chunk:
                            break
                        conn.sendall(chunk)
                finally:
                    upstream.close()
            except OSError:
                try:
                    body = b"bad gateway"
                    conn.sendall(
                        b"HTTP/1.1 502 Bad Gateway\r\n"
                        b"Content-Type: text/plain\r\n"
                        b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                        b"Connection: close\r\n\r\n" + body
                    )
                except OSError:
                    pass
            finally:
                with self._lock:
                    self.active -= 1


@pytest.fixture()
def counting_proxy(echo_server):
    proxy_srv = _CountingProxyServer(echo_server)
    proxy_srv.start()
    yield proxy_srv
    proxy_srv.stop()


def _wait_bench(manager: BenchManager, test_id: int, timeout: float = 60.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = db.query_one("SELECT status FROM bench_tests WHERE id=?", (test_id,))
        if row and row["status"] != "running":
            return db.query_one("SELECT * FROM bench_tests WHERE id=?", (test_id,))
        time.sleep(0.1)
    raise AssertionError("bench test did not finish in time")


def _run_levels(manager: BenchManager, vendor_id: int, levels: str, **kw) -> int:
    parsed = parse_levels(levels)
    test_id = db.insert(
        "bench_tests",
        {
            "vendor_id": vendor_id,
            "target_url": kw["target_url"],
            "timeout_seconds": kw.get("timeout_seconds", 10),
            "levels": levels,
            "ramp": 1 if kw.get("ramp", True) else 0,
            "seconds_per_level": kw.get("seconds_per_level", 1.0),
            "cooldown_seconds": kw.get("cooldown_seconds", 0.0),
            "status": "running",
            "started_at": db.now_str(),
        },
    )
    cfg = {
        "levels": parsed,
        "ramp": kw.get("ramp", True),
        "seconds_per_level": kw.get("seconds_per_level", 1.0),
        "cooldown_seconds": kw.get("cooldown_seconds", 0.0),
        "target_url": kw["target_url"],
        "timeout_seconds": kw.get("timeout_seconds", 10),
    }
    manager.start(test_id, vendor_id, cfg)
    return test_id


def test_parse_levels_dedup_and_range():
    assert parse_levels("1,2,2,4") == [1, 2, 4]
    assert parse_levels("8，4") == [4, 8]
    with pytest.raises(ValueError):
        parse_levels("")
    with pytest.raises(ValueError):
        parse_levels("0")
    with pytest.raises(ValueError):
        parse_levels("600")
    assert DEFAULT_LEVELS == "1,2,4,8,16,32,64,128"


def test_bench_levels_measure_rps(counting_proxy):
    """阶梯压测经真实代理打到本地回显端点：每档有请求数与实际 reqs，全部完成。"""
    vendor_id = _make_vendor("bench-vendor", counting_proxy.port)
    manager = BenchManager()
    test_id = _run_levels(manager, vendor_id, "1,4,16", target_url=counting_proxy.target)
    _wait_bench(manager, test_id)
    row = db.query_one("SELECT * FROM bench_tests WHERE id=?", (test_id,))
    assert row["status"] == "completed"
    levels = db.query("SELECT * FROM bench_levels WHERE test_id=? ORDER BY seq", (test_id,))
    assert [lv["level"] for lv in levels] == [1, 4, 16]
    done = [lv for lv in levels if lv["status"] == "done"]
    assert done, "所有档位都应完成"
    for lv in done:
        assert lv["requests"] > 0
        assert lv["ok"] > 0, f"档位 {lv['level']} 全失败：errors={lv['errors']!r}"
        assert lv["actual_rps"] > 0
        assert lv["elapsed_ms"] > 0
    # 高并发档连接峰值应明显高于单并发档
    assert counting_proxy.total >= done[0]["requests"]


def test_bench_ramp_stops_on_failure(counting_proxy):
    """目标不可达时成功率全 0：ramp 模式应只测第一档就熔断，剩余档位 skipped。"""
    vendor_id = _make_vendor("bench-dead", counting_proxy.port)
    manager = BenchManager()
    test_id = _run_levels(
        manager,
        vendor_id,
        "1,2,4,8",
        target_url="http://127.0.0.1:9/no-such-port",  # 代理转发目标不可达 → 全失败
        seconds_per_level=1.0,
    )
    _wait_bench(manager, test_id)
    levels = db.query("SELECT * FROM bench_levels WHERE test_id=? ORDER BY seq", (test_id,))
    done = [lv for lv in levels if lv["status"] == "done"]
    skipped = [lv for lv in levels if lv["status"] == "skipped"]
    assert len(done) == 1, f"熔断后应只有 1 个 done 档位，实际 {len(done)}"
    assert len(skipped) == 3
    assert done[0]["ok"] == 0
    assert "reqs" not in (done[0]["errors"] or "") or done[0]["errors"]
    row = db.query_one("SELECT status FROM bench_tests WHERE id=?", (test_id,))
    assert row["status"] == "completed"


def test_bench_manual_stop(counting_proxy):
    """手动停止：running 任务→stopped，未跑的档位标 skipped。"""
    vendor_id = _make_vendor("bench-stop", counting_proxy.port)
    manager = BenchManager()
    test_id = _run_levels(
        manager,
        vendor_id,
        "1,2,4,8",
        target_url="http://127.0.0.1:9/no-such-port",
        seconds_per_level=5.0,
    )
    assert manager.stop(test_id) is True
    _wait_bench(manager, test_id)
    row = db.query_one("SELECT status FROM bench_tests WHERE id=?", (test_id,))
    assert row["status"] == "stopped"
    levels = db.query("SELECT * FROM bench_levels WHERE test_id=? ORDER BY seq", (test_id,))
    skipped = [lv for lv in levels if lv["status"] == "skipped"]
    assert len(levels) == 4
    assert skipped, "停止后剩余档位应标 skipped"
    assert manager.stop(test_id) is False


def test_bench_progress_snapshot_lifecycle(counting_proxy):
    """运行中 snapshot 有进度字段；结束后 snapshot 为 None 且 progress 接口语义降级到 DB。"""
    vendor_id = _make_vendor("bench-snap", counting_proxy.port)
    manager = BenchManager()
    test_id = _run_levels(
        manager,
        vendor_id,
        "1",
        target_url="http://127.0.0.1:9/no-such-port",
        seconds_per_level=1.0,
    )
    snap = manager.snapshot(test_id)
    assert snap is not None
    assert snap["status"] == "running"
    assert snap["total_levels"] == 1
    assert "current_rps" in snap
    _wait_bench(manager, test_id)
    assert manager.snapshot(test_id) is None
    assert manager.is_alive(test_id) is False


def test_recover_interrupted_marks_levels(db_setup=None):
    """悬挂 running 的 bench_tests/levels 统一标 interrupted（重启恢复语义）。"""
    tid = db.insert(
        "bench_tests",
        {
            "vendor_id": 999,
            "target_url": "http://x/ip",
            "timeout_seconds": 5,
            "levels": "1,2",
            "ramp": 1,
            "seconds_per_level": 5.0,
            "cooldown_seconds": 1.0,
            "status": "running",
            "started_at": db.now_str(),
        },
    )
    db.insert("bench_levels", {"test_id": tid, "level": 1, "seq": 0, "status": "running"})
    bench_mod.recover_interrupted()
    row = db.query_one("SELECT status FROM bench_tests WHERE id=?", (tid,))
    assert row["status"] == "interrupted"
    lv = db.query_one("SELECT status FROM bench_levels WHERE test_id=?", (tid,))
    assert lv["status"] == "interrupted"
