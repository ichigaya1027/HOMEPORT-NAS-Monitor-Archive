#!/usr/bin/env python3
"""
NAS 实时监控后端
适配 TrueNAS SCALE / CORE / 普通 Linux + ZFS
依赖: fastapi uvicorn psutil
可选: smartctl (smartmontools), zfs/zpool 命令
"""

import asyncio
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

import psutil
from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

app = FastAPI(title="NAS Monitor")

# 静态文件
STATIC_DIR = Path(__file__).parent
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def human_bytes(n: float) -> str:
    if n is None:
        return "--"
    for unit in ["B", "KB", "MB", "GB", "TB", "PB"]:
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} EB"


def human_rate(n: float) -> str:
    """字节/秒 转人类可读"""
    return human_bytes(n) + "/s"


# ---------- 缓存上一次网络/磁盘计数，用来算速度 ----------
_last_net = None
_last_disk = None
_last_time = None


def get_cpu() -> dict:
    percent = psutil.cpu_percent(interval=None)
    load = os.getloadavg() if hasattr(os, "getloadavg") else (0, 0, 0)
    temp = None
    try:
        temps = psutil.sensors_temperatures()
        # 常见键名
        for key in ("coretemp", "k10temp", "cpu_thermal", "acpitz", "zenpower"):
            if key in temps and temps[key]:
                temp = round(temps[key][0].current)
                break
        if temp is None and temps:
            # 随便取第一个
            first = next(iter(temps.values()))
            if first:
                temp = round(first[0].current)
    except Exception:
        pass
    return {
        "percent": round(percent, 1),
        "load_1": round(load[0], 2),
        "load_5": round(load[1], 2),
        "load_15": round(load[2], 2),
        "temp": temp,
    }


def get_memory() -> dict:
    mem = psutil.virtual_memory()
    return {
        "percent": round(mem.percent, 1),
        "used": mem.used,
        "total": mem.total,
        "used_human": human_bytes(mem.used),
        "total_human": human_bytes(mem.total),
    }


def get_arc() -> dict:
    """读取 /proc/spl/kstat/zfs/arcstats (Linux) 或 sysctl (FreeBSD)"""
    result = {
        "hit_rate": 0,
        "size": 0,
        "max": 0,
        "size_human": "--",
        "max_human": "--",
        "l2_hit_rate": 0,
        "l2_size": 0,
        "l2_size_human": "--",
    }
    # Linux TrueNAS SCALE / OpenZFS
    arc_path = Path("/proc/spl/kstat/zfs/arcstats")
    if arc_path.exists():
        stats = {}
        with open(arc_path) as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 3 and parts[0] not in ("name", "hits"):
                    try:
                        stats[parts[0]] = int(parts[2])
                    except ValueError:
                        pass
        hits = stats.get("hits", 0)
        misses = stats.get("misses", 0)
        total = hits + misses
        result["hit_rate"] = round(hits / total * 100, 1) if total else 0
        result["size"] = stats.get("size", 0)
        result["max"] = stats.get("c_max", stats.get("c", 0))
        result["size_human"] = human_bytes(result["size"])
        result["max_human"] = human_bytes(result["max"])

        l2_hits = stats.get("l2_hits", 0)
        l2_misses = stats.get("l2_misses", 0)
        l2_total = l2_hits + l2_misses
        result["l2_hit_rate"] = round(l2_hits / l2_total * 100, 1) if l2_total else 0
        result["l2_size"] = stats.get("l2_size", 0)
        result["l2_size_human"] = human_bytes(result["l2_size"])
        return result

    # FreeBSD / TrueNAS CORE
    try:
        out = subprocess.check_output(
            ["sysctl", "-n", "kstat.zfs.misc.arcstats.hits",
             "kstat.zfs.misc.arcstats.misses",
             "kstat.zfs.misc.arcstats.size",
             "kstat.zfs.misc.arcstats.c_max"],
            text=True, timeout=2
        )
        vals = [int(x) for x in out.strip().split("\n")]
        hits, misses, size, c_max = vals
        total = hits + misses
        result["hit_rate"] = round(hits / total * 100, 1) if total else 0
        result["size"] = size
        result["max"] = c_max
        result["size_human"] = human_bytes(size)
        result["max_human"] = human_bytes(c_max)
    except Exception:
        pass
    return result


def get_disk_io() -> dict:
    global _last_disk, _last_time
    now = time.time()
    counters = psutil.disk_io_counters()
    if counters is None:
        return {"read_human": "--", "write_human": "--", "read": 0, "write": 0}

    read_bytes = counters.read_bytes
    write_bytes = counters.write_bytes

    read_rate = write_rate = 0
    if _last_disk and _last_time:
        dt = now - _last_time
        if dt > 0:
            read_rate = (read_bytes - _last_disk.read_bytes) / dt
            write_rate = (write_bytes - _last_disk.write_bytes) / dt

    _last_disk = counters
    # _last_time 在 network 一起更新

    return {
        "read": read_rate,
        "write": write_rate,
        "read_human": human_rate(read_rate),
        "write_human": human_rate(write_rate),
    }


def get_network() -> tuple[list, dict]:
    global _last_net, _last_time
    now = time.time()
    counters = psutil.net_io_counters(pernic=True)

    interfaces = []
    total_down = 0
    total_up = 0

    for name, cnt in counters.items():
        # 过滤掉虚拟/回环
        if name.startswith(("lo", "veth", "br-", "docker", "virbr", "tun", "tap")):
            continue
        if ":" in name:  # vlan 之类
            continue

        down_rate = up_rate = 0
        if _last_net and name in _last_net and _last_time:
            dt = now - _last_time
            if dt > 0:
                down_rate = (cnt.bytes_recv - _last_net[name].bytes_recv) / dt
                up_rate = (cnt.bytes_sent - _last_net[name].bytes_sent) / dt

        total_down += down_rate
        total_up += up_rate

        interfaces.append({
            "name": name,
            "down_human": human_rate(down_rate),
            "up_human": human_rate(up_rate),
            "total_recv": human_bytes(cnt.bytes_recv),
            "total_sent": human_bytes(cnt.bytes_sent),
            "down_speed": down_rate,
            "up_speed": up_rate,
        })

    _last_net = counters
    _last_time = now

    # 按名字排序
    interfaces.sort(key=lambda x: x["name"])

    network_total = {
        "down_speed": total_down,
        "up_speed": total_up,
        "down_human": human_rate(total_down),
        "up_human": human_rate(total_up),
    }
    return interfaces, network_total


def get_disk_temps() -> list:
    """通过 smartctl 获取硬盘温度与健康"""
    disks = []
    try:
        # 列出磁盘
        out = subprocess.check_output(
            ["lsblk", "-d", "-n", "-o", "NAME,TYPE"],
            text=True, timeout=3
        )
        devices = []
        for line in out.strip().split("\n"):
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "disk":
                devices.append(parts[0])
    except Exception:
        # 兜底
        devices = [f"sd{c}" for c in "abcdefgh"] + [f"nvme{i}n1" for i in range(4)]

    for dev in devices:
        path = f"/dev/{dev}"
        if not os.path.exists(path):
            continue
        try:
            # 基础信息
            info = subprocess.check_output(
                ["smartctl", "-i", path],
                text=True, timeout=5, stderr=subprocess.DEVNULL
            )
            model = serial = "Unknown"
            for line in info.splitlines():
                if "Device Model:" in line or "Model Number:" in line:
                    model = line.split(":", 1)[1].strip()
                if "Serial Number:" in line:
                    serial = line.split(":", 1)[1].strip()

            # 温度 & 健康
            health_out = subprocess.check_output(
                ["smartctl", "-H", "-A", path],
                text=True, timeout=8, stderr=subprocess.DEVNULL
            )
            temp = None
            health = "健康"
            problems = []

            # 健康状态
            if "SMART overall-health self-assessment test result: PASSED" in health_out:
                health = "健康"
            elif "FAILED" in health_out or "FAILING" in health_out:
                health = "警告"

            # 温度
            m = re.search(r"Temperature_Celsius.*?(\d+)\s*(?:\(|$)", health_out)
            if not m:
                m = re.search(r"Current Temperature:\s*(\d+)", health_out)
            if not m:
                m = re.search(r"Temperature:\s*(\d+)", health_out)
            if m:
                temp = int(m.group(1))

            # 常见问题属性
            for attr_id, name in [
                (5, "Reallocated_Sector_Ct"),
                (187, "Reported_Uncorrect"),
                (188, "Command_Timeout"),
                (197, "Current_Pending_Sector"),
                (198, "Offline_Uncorrectable"),
            ]:
                m = re.search(rf"^\s*{attr_id}\s+\S+\s+\S+\s+\S+\s+\S+\s+\S+\s+\S+\s+\S+\s+\S+\s+(\d+)", health_out, re.M)
                if m and int(m.group(1)) > 0:
                    problems.append({"id": attr_id, "name": name, "value": m.group(1)})

            disks.append({
                "device": dev,
                "serial": serial,
                "model": model,
                "temp": temp,
                "health": health,
                "problems": problems,
            })
        except Exception:
            continue

    return disks


def get_pools() -> list:
    """zpool list -Hp"""
    pools = []
    try:
        out = subprocess.check_output(
            ["zpool", "list", "-Hp", "-o", "name,size,allocated,capacity,fragmentation,health"],
            text=True, timeout=5
        )
        for line in out.strip().split("\n"):
            if not line.strip():
                continue
            parts = line.split("\t")
            if len(parts) < 6:
                continue
            name, size, alloc, cap, frag, health = parts[:6]
            pools.append({
                "name": name,
                "size": human_bytes(int(size)),
                "alloc": human_bytes(int(alloc)),
                "capacity": int(cap),
                "frag": frag if frag != "-" else "0%",
                "health": health,
            })
    except Exception:
        pass
    return pools


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/stats")
async def stats():
    # 先拿 CPU 百分比（非阻塞）
    cpu = get_cpu()
    memory = get_memory()
    arc = get_arc()
    disk_io = get_disk_io()
    network, network_total = get_network()
    disk_temps = get_disk_temps()
    pools = get_pools()

    return {
        "cpu": cpu,
        "memory": memory,
        "arc": arc,
        "disk_io": disk_io,
        "network": network,
        "network_total": network_total,
        "disk_temps": disk_temps,
        "pools": pools,
        "timestamp": time.time(),
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8080)
