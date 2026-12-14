"""隧道真实并发阶梯压测：并发档位逐级爬升，实测每档每秒完成请求数（reqs/s）。

口径（承接 AGENT.md 硬约束）：
- 每请求全新 Session + trust_env=False：直接复用 proxy.probe_ip（fallbacks=[] 只打主端点），
  隧道按 TCP 连接绑出口，复用连接会造出虚假高并发
- 每档固定时间窗口并发打满，统计 实际reqs/s、成功reqs/s、成功率、延迟分位、去重出口IP
- 「档位劣化」判定：成功率 < 0.9，或成功 reqs/s 相比上一档掉超过 30%——
  ramp 模式（默认）在该档停止爬升，剩余档位标 skipped
"""
from __future__ import annotations

import threading
import time

from . import db, proxy
from .db import now_str

FAIL_OK_RATE = 0.90    # 档位成功率低于此值判失败
RPS_DROP_RATIO = 0.70  # 成功 reqs/s 低于上一档的 70% 判并发不再增长

DEFAULT_LEVELS = "1,2,4,8,16,32,64,128"


def parse_levels(raw: str) -> list[int]:
    """"1,2,4,8" → [1,2,4,8]；去重升序，范围 1~512。"""
    levels: list[int] = []
    for part in raw.replace("，", ",").split(","):
        part = part.strip()
        if not part:
            continue
        n = int(part)
        if n < 1 or n > 512:
            raise ValueError(f"并发档位须在 1~512 之间：{n}")
        levels.append(n)
    if not levels:
        raise ValueError("并发档位不能为空")
    return sorted(set(levels))


class BenchManager:
    """每条压测一个调度线程，档位窗口内再开 N 个请求线程；内存进度供 API 轮询。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._threads: dict[int, threading.Thread] = {}
        self._stops: dict[int, threading.Event] = {}
        self._manual_stops: set[int] = set()
        self._progress: dict[int, dict] = {}

    # ---- 生命周期 ----

    def start(self, test_id: int, vendor_id: int, cfg: dict) -> None:
        stop = threading.Event()
        progress = {
            "test_id": test_id,
            "status": "running",
            "levels": list(cfg["levels"]),
            "total_levels": len(cfg["levels"]),
            "level_seq": -1,
            "current_level": None,
            "levels_done": 0,
            "requests_done": 0,
            "ok_count": 0,
            "current_requests": 0,
            "current_ok": 0,
            "current_rps": 0.0,
            "capped_at": None,
            "started_at": now_str(),
            "error": "",
        }
        thread = threading.Thread(target=self._worker, args=(test_id, vendor_id, cfg, stop), daemon=True)
        with self._lock:
            self._threads[test_id] = thread
            self._stops[test_id] = stop
            self._progress[test_id] = progress
        thread.start()

    def stop(self, test_id: int) -> bool:
        with self._lock:
            stop = self._stops.get(test_id)
            thread = self._threads.get(test_id)
            alive = bool(thread and thread.is_alive())
        if stop is None or not alive:
            return False
        with self._lock:
            self._manual_stops.add(test_id)
        stop.set()
        return True

    def is_alive(self, test_id: int) -> bool:
        with self._lock:
            thread = self._threads.get(test_id)
        return bool(thread and thread.is_alive())

    def snapshot(self, test_id: int) -> dict | None:
        """进度快照；运行中按窗口起点折算实时 reqs/s。"""
        with self._lock:
            data = self._progress.get(test_id)
            if data is None:
                return None
            snap = dict(data)
            mono = snap.pop("_level_started_mono", None)
            cur = snap.get("current_requests", 0)
            if snap.get("current_level") and mono:
                snap["current_rps"] = round(cur / max(0.001, time.monotonic() - mono), 2)
            else:
                snap["current_rps"] = 0.0
        return snap

    # ---- 调度线程 ----

    def _worker(self, test_id: int, vendor_id: int, cfg: dict, stop: threading.Event) -> None:
        next_seq = 0
        try:
            vendor = db.query_one("SELECT * FROM vendors WHERE id=?", (vendor_id,))
            if vendor is None:
                raise RuntimeError(f"厂商 #{vendor_id} 不存在")
            levels = cfg["levels"]
            prev_ok_rps: float | None = None
            for seq, level in enumerate(levels):
                if stop.is_set():
                    break
                lid = self._level_start(test_id, seq, level)
                result = self._run_level(vendor, test_id, seq, level, cfg, stop, lid)
                ok_rate = result["ok_rate"]
                ok_rps = result["ok_rps"]
                degraded = ok_rate < FAIL_OK_RATE
                stalled = (
                    prev_ok_rps is not None
                    and prev_ok_rps > 0
                    and ok_rps < prev_ok_rps * RPS_DROP_RATIO
                )
                capped = cfg["ramp"] and (degraded or stalled)
                with self._lock:
                    p = self._progress[test_id]
                    p["levels_done"] += 1
                    p["requests_done"] += result["requests"]
                    p["ok_count"] += result["ok"]
                    p["current_level"] = None
                    p["_level_started_mono"] = None
                    if capped:
                        p["capped_at"] = level
                next_seq = seq + 1
                if capped:
                    self._mark_skipped(test_id, levels[next_seq:], next_seq)
                    break
                prev_ok_rps = ok_rps
                if seq < len(levels) - 1 and not stop.is_set():
                    stop.wait(cfg["cooldown_seconds"])
            if stop.is_set():
                self._mark_skipped(test_id, levels[next_seq:], next_seq)
        except Exception as exc:  # 压测线程内异常不悬挂任务，落库后正常收尾
            self._finish(test_id, error=f"{type(exc).__name__}: {str(exc)[:200]}")
            return
        self._finish(test_id)

    # ---- 档位执行 ----

    def _level_start(self, test_id: int, seq: int, level: int) -> int:
        with self._lock:
            p = self._progress[test_id]
            p["level_seq"] = seq
            p["current_level"] = level
            p["current_requests"] = 0
            p["current_ok"] = 0
            p["_level_started_mono"] = time.monotonic()
        return db.insert(
            "bench_levels",
            {"test_id": test_id, "level": level, "seq": seq, "status": "running"},
        )

    def _run_level(
        self,
        vendor: dict,
        test_id: int,
        seq: int,
        level: int,
        cfg: dict,
        stop: threading.Event,
        lid: int,
    ) -> dict:
        proxy_url = proxy.build_proxy_url(vendor)
        stats = {"requests": 0, "ok": 0, "ips": [], "latencies": [], "errors": {}}
        stats_lock = threading.Lock()
        deadline = time.monotonic() + cfg["seconds_per_level"]
        workers = [
            threading.Thread(
                target=self._request_loop,
                args=(vendor, proxy_url, cfg["target_url"], cfg["timeout_seconds"], deadline, stop, stats, stats_lock, test_id),
                daemon=True,
            )
            for _ in range(level)
        ]
        started = time.monotonic()
        for w in workers:
            w.start()
        for w in workers:
            w.join()
        elapsed = max(0.001, time.monotonic() - started)

        requests = stats["requests"]
        ok = stats["ok"]
        fail = requests - ok
        ok_rate = round(ok / requests, 4) if requests else 0.0
        actual_rps = round(requests / elapsed, 2)
        ok_rps = round(ok / elapsed, 2)
        latencies = sorted(stats["latencies"])
        avg_lat = int(sum(latencies) / len(latencies)) if latencies else None
        p50 = latencies[len(latencies) // 2] if latencies else None
        unique_ips = len(set(stats["ips"]))
        top_errors = sorted(stats["errors"].items(), key=lambda kv: -kv[1])[:3]
        errors_str = "; ".join(f"{k}×{v}" for k, v in top_errors)[:500]

        db.update(
            "bench_levels",
            {
                "status": "done",
                "requests": requests,
                "ok": ok,
                "fail": fail,
                "elapsed_ms": int(elapsed * 1000),
                "actual_rps": actual_rps,
                "ok_rps": ok_rps,
                "avg_latency_ms": avg_lat,
                "p50_latency_ms": p50,
                "unique_ips": unique_ips,
                "errors": errors_str,
            },
            "id=?",
            (lid,),
        )
        with self._lock:
            p = self._progress[test_id]
            p["current_requests"] = 0
            p["current_ok"] = 0
            p["current_rps"] = 0.0
        return {
            "requests": requests,
            "ok": ok,
            "ok_rate": ok_rate,
            "ok_rps": ok_rps,
            "actual_rps": actual_rps,
        }

    def _request_loop(
        self,
        vendor: dict,
        proxy_url: str,
        target_url: str,
        timeout: int,
        deadline: float,
        stop: threading.Event,
        stats: dict,
        stats_lock: threading.Lock,
        test_id: int,
    ) -> None:
        # proxy_url 仅留作日志排查口；probe_ip 内部按 vendor 自行构建
        while not stop.is_set():
            if time.monotonic() >= deadline:
                break
            ok, ip, err, lat_ms = self._one_request(vendor, target_url, timeout)
            with stats_lock:
                stats["requests"] += 1
                if ok:
                    stats["ok"] += 1
                    stats["ips"].append(ip)
                    stats["latencies"].append(lat_ms)
                else:
                    stats["errors"][err] = stats["errors"].get(err, 0) + 1
            with self._lock:
                p = self._progress.get(test_id)
                if p is not None:
                    p["current_requests"] += 1
                    if ok:
                        p["current_ok"] += 1
            if time.monotonic() >= deadline:
                break

    @staticmethod
    def _one_request(vendor: dict, target_url: str, timeout: int) -> tuple[bool, str, str, int]:
        try:
            r = proxy.probe_ip(vendor, target_url, timeout, fallbacks=[])
            return bool(r["ok"]), r["ip"] or "", r["error"] or "", int(r["latency_ms"] or 0)
        except Exception as exc:  # 单请求异常只计失败，不拖垮整档窗口
            return False, "", f"{type(exc).__name__}: {str(exc)[:200]}", 0

    # ---- 收尾 ----

    def _mark_skipped(self, test_id: int, levels: list[int], start_seq: int) -> None:
        for offset, level in enumerate(levels):
            db.insert(
                "bench_levels",
                {"test_id": test_id, "level": level, "seq": start_seq + offset, "status": "skipped"},
            )

    def _finish(self, test_id: int, error: str = "") -> None:
        with self._lock:
            manual = test_id in self._manual_stops
        # 先落库再清内存：避免「alive=False 但 DB 还是 running」的窗口期误导前端轮询
        status = "stopped" if manual else "completed"
        db.execute(
            "UPDATE bench_tests SET status=?, ended_at=?, error=? WHERE id=?",
            (status, now_str(), error, test_id),
        )
        with self._lock:
            self._threads.pop(test_id, None)
            self._stops.pop(test_id, None)
            self._manual_stops.discard(test_id)
            self._progress.pop(test_id, None)


def recover_interrupted() -> None:
    """进程重启后：悬挂的 running 压测统一标 interrupted，档位 running 行同步处理。"""
    db.execute("UPDATE bench_tests SET status='interrupted', ended_at=? WHERE status='running'", (now_str(),))
    db.execute("UPDATE bench_levels SET status='interrupted' WHERE status='running'", ())
