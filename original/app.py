#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import time
import subprocess
import psutil
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from typing import Dict, List

app = FastAPI(title="NAS Monitor")

STATIC_DIR = Path(__file__).parent / "static"
STATIC_DIR.mkdir(exist_ok=True)

_last_net: Dict[str, dict] = {}
_last_disk = {"read": 0, "write": 0}
_last_time = time.time()

# 温度最高值记录
_max_cpu_temp = None
_max_disk_temps = {}

# 每块盘的IO记录
_last_disk_io = {}

def run_cmd(cmd: str, timeout: int = 8) -> str:
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
        return r.stdout.strip()
    except Exception:
        return ""

def bytes_to_human(n: float) -> str:
    for unit in ["B", "KB", "MB", "GB", "TB", "PB"]:
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} EB"

def get_arc_stats() -> dict:
    data = {
        "arc_size": 0, "arc_max": 0, "arc_hit_rate": 0.0,
        "l2arc_size": 0, "l2arc_hit_rate": 0.0
    }
    try:
        arcstats = {}
        with open("/proc/spl/kstat/zfs/arcstats") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 3 and parts[0] not in ("name", "type", "class"):
                    try:
                        arcstats[parts[0]] = int(parts[2])
                    except ValueError:
                        pass

        hits = arcstats.get("hits", 0)
        misses = arcstats.get("misses", 0)
        total = hits + misses
        data["arc_hit_rate"] = round(hits / total * 100, 1) if total else 0.0
        data["arc_size"] = arcstats.get("size", 0)
        data["arc_max"] = arcstats.get("c_max", 0)
        data["l2arc_size"] = arcstats.get("l2_size", 0)

        l2_hits = arcstats.get("l2_hits", 0)
        l2_misses = arcstats.get("l2_misses", 0)
        l2_total = l2_hits + l2_misses
        data["l2arc_hit_rate"] = round(l2_hits / l2_total * 100, 1) if l2_total else 0.0
    except Exception:
        pass
    return data

def get_zpool_status() -> List[dict]:
    pools = []
    try:
        out = run_cmd("zpool list -H -o name,size,alloc,free,fragmentation,capacity,health")
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 7:
                pools.append({
                    "name": parts[0],
                    "size": parts[1],
                    "alloc": parts[2],
                    "free": parts[3],
                    "frag": parts[4],
                    "capacity": parts[5],
                    "health": parts[6],
                })
    except Exception:
        pass
    return pools

def get_cpu_temp() -> float | None:
    global _max_cpu_temp
    temp = None
    try:
        for zone in sorted(Path("/sys/class/thermal").glob("thermal_zone*")):
            type_file = zone / "type"
            temp_file = zone / "temp"
            if type_file.exists() and temp_file.exists():
                ztype = type_file.read_text().strip().lower()
                if "x86_pkg_temp" in ztype or "pkg" in ztype:
                    temp = round(int(temp_file.read_text().strip()) / 1000.0, 1)
                    break

        if temp is None:
            out = run_cmd("sensors -A 2>/dev/null")
            for line in out.splitlines():
                if "Package id" in line or "Tctl" in line:
                    part = line.split(":")[-1].strip().split()[0].replace("+", "").replace("°C", "")
                    try:
                        temp = round(float(part), 1)
                        break
                    except ValueError:
                        continue

        if temp is None:
            for zone in sorted(Path("/sys/class/thermal").glob("thermal_zone*")):
                temp_file = zone / "temp"
                if temp_file.exists():
                    t = int(temp_file.read_text().strip()) / 1000.0
                    if 10 < t < 120:
                        temp = round(t, 1)
                        break
    except Exception:
        pass

    if temp is not None:
        if _max_cpu_temp is None or temp > _max_cpu_temp:
            _max_cpu_temp = temp
    return temp

def get_disk_temps() -> List[dict]:
    global _max_disk_temps, _last_disk_io
    disks = []

    CRITICAL_ATTRS = {
        5:   {"hex": "05", "name": "重分配扇区计数"},
        14:  {"hex": "0E", "name": "媒体与数据完整性错误计数"},
        187: {"hex": "BB", "name": "报告的无法纠正错误"},
        188: {"hex": "BC", "name": "命令超时"},
        197: {"hex": "C5", "name": "当前待映射扇区"},
        198: {"hex": "C6", "name": "离线无法纠正错误"},
        199: {"hex": "C7", "name": "UDMA CRC错误计数"},
    }

    try:
        out = run_cmd("lsblk -d -n -o NAME,TYPE | grep disk")
        devices = [f"/dev/{line.split()[0]}" for line in out.splitlines()]
        perdisk_io = psutil.disk_io_counters(perdisk=True)
        now = time.time()

        for dev in devices:
            temp = None
            model = ""
            serial = ""
            short_name = dev.replace("/dev/", "")
            problems = []
            health = "健康"
            read_speed = 0.0
            write_speed = 0.0

            try:
                info = run_cmd(f"smartctl -i {dev} 2>/dev/null")
                for line in info.splitlines():
                    if "Device Model:" in line or "Model Number:" in line:
                        model = line.split(":", 1)[-1].strip()
                    elif "Serial Number:" in line:
                        serial = line.split(":", 1)[-1].strip()

                smart = run_cmd(f"smartctl -A {dev} 2>/dev/null")
                for line in smart.splitlines():
                    parts = line.split()
                    if len(parts) < 10:
                        continue

                    if "Temperature_Celsius" in line or "Airflow_Temperature_Cel" in line:
                        for p in reversed(parts):
                            if p.isdigit():
                                temp = int(p)
                                break

                    try:
                        attr_id = int(parts[0])
                        if attr_id in CRITICAL_ATTRS:
                            raw_value = parts[-1]
                            value = int(raw_value.split("/")[0])
                            if value > 0:
                                attr = CRITICAL_ATTRS[attr_id]
                                problems.append({
                                    "id": attr["hex"],
                                    "name": attr["name"],
                                    "value": value
                                })
                    except (ValueError, IndexError):
                        pass

                health_out = run_cmd(f"smartctl -H {dev} 2>/dev/null")
                if "PASSED" not in health_out and "OK" not in health_out:
                    if "FAILED" in health_out or "FAILING" in health_out:
                        health = "警告"

                if problems:
                    health = "警告"

            except Exception:
                pass

            # 计算该盘实时读写速度
            try:
                if short_name in perdisk_io:
                    io = perdisk_io[short_name]
                    last = _last_disk_io.get(short_name)
                    if last:
                        interval = max(now - last["time"], 0.1)
                        read_speed = (io.read_bytes - last["read"]) / interval
                        write_speed = (io.write_bytes - last["write"]) / interval
                    _last_disk_io[short_name] = {
                        "read": io.read_bytes,
                        "write": io.write_bytes,
                        "time": now
                    }
            except Exception:
                pass

            # 记录最高温度
            if temp is not None:
                if short_name not in _max_disk_temps or temp > _max_disk_temps[short_name]:
                    _max_disk_temps[short_name] = temp

            short_model = model.split()[0] if model else "Unknown"

            disks.append({
                "device": short_name,
                "serial": serial or "N/A",
                "model": short_model,
                "temp": temp,
                "max_temp": _max_disk_temps.get(short_name),
                "health": health,
                "problems": problems,
                "read_speed": max(0.0, read_speed),
                "write_speed": max(0.0, write_speed),
                "read_human": bytes_to_human(max(0.0, read_speed)) + "/s",
                "write_human": bytes_to_human(max(0.0, write_speed)) + "/s",
            })
    except Exception:
        pass
    return disks

def is_physical_nic(name: str) -> bool:
    name = name.lower()
    virtual_prefixes = (
        "lo", "docker", "veth", "br-", "virbr", "tun", "tap", "wg",
        "vnet", "kube", "cni", "flannel", "cali", "dummy", "sit",
        "ip6tnl", "tailscale", "zt", "nebula"
    )
    if name == "lo" or any(name.startswith(p) for p in virtual_prefixes):
        return False
    return True

def get_network_speeds() -> List[dict]:
    global _last_net, _last_time
    now = time.time()
    interval = max(now - _last_time, 0.1)

    result = []
    current = psutil.net_io_counters(pernic=True)
    stats_addr = psutil.net_if_stats()

    for name, stats in current.items():
        if not is_physical_nic(name):
            continue
        if name in stats_addr and not stats_addr[name].isup:
            continue

        last = _last_net.get(name)
        if last:
            up_speed = (stats.bytes_sent - last["sent"]) / interval
            down_speed = (stats.bytes_recv - last["recv"]) / interval
        else:
            up_speed = down_speed = 0.0

        result.append({
            "name": name,
            "up_speed": max(0.0, up_speed),
            "down_speed": max(0.0, down_speed),
            "up_human": bytes_to_human(max(0.0, up_speed)) + "/s",
            "down_human": bytes_to_human(max(0.0, down_speed)) + "/s",
            "total_sent": bytes_to_human(stats.bytes_sent),
            "total_recv": bytes_to_human(stats.bytes_recv),
        })
        _last_net[name] = {"sent": stats.bytes_sent, "recv": stats.bytes_recv}

    result.sort(key=lambda x: x["name"])
    return result

def get_disk_speeds() -> dict:
    global _last_disk, _last_time
    now = time.time()
    interval = max(now - _last_time, 0.1)

    io = psutil.disk_io_counters()
    if io is None:
        return {"read_speed": 0, "write_speed": 0, "read_human": "0 B/s", "write_human": "0 B/s"}

    read_speed = (io.read_bytes - _last_disk["read"]) / interval
    write_speed = (io.write_bytes - _last_disk["write"]) / interval

    _last_disk = {"read": io.read_bytes, "write": io.write_bytes}
    _last_time = now

    return {
        "read_speed": max(0.0, read_speed),
        "write_speed": max(0.0, write_speed),
        "read_human": bytes_to_human(max(0.0, read_speed)) + "/s",
        "write_human": bytes_to_human(max(0.0, write_speed)) + "/s",
    }

def get_hardware_info() -> dict:
    info = {
        "cpu": "未知",
        "cpu_cores": 0,
        "cpu_threads": 0,
        "memory_total": "",
        "motherboard": "未知",
        "bios": "未知",
        "gpu": [],
        "nics": [],
        "disks": [],
    }

    try:
        cpu_model = run_cmd("lscpu | grep 'Model name' | cut -d: -f2").strip()
        if not cpu_model:
            cpu_model = run_cmd("cat /proc/cpuinfo | grep 'model name' | head -1 | cut -d: -f2").strip()
        info["cpu"] = cpu_model or "未知"
        info["cpu_cores"] = psutil.cpu_count(logical=False) or 0
        info["cpu_threads"] = psutil.cpu_count(logical=True) or 0

        mem = psutil.virtual_memory()
        info["memory_total"] = bytes_to_human(mem.total)

        board_vendor = run_cmd("dmidecode -s baseboard-manufacturer 2>/dev/null").strip()
        board_name = run_cmd("dmidecode -s baseboard-product-name 2>/dev/null").strip()
        if board_vendor or board_name:
            info["motherboard"] = f"{board_vendor} {board_name}".strip()

        bios_vendor = run_cmd("dmidecode -s bios-vendor 2>/dev/null").strip()
        bios_version = run_cmd("dmidecode -s bios-version 2>/dev/null").strip()
        bios_date = run_cmd("dmidecode -s bios-release-date 2>/dev/null").strip()
        bios_parts = [p for p in [bios_vendor, bios_version, bios_date] if p]
        if bios_parts:
            info["bios"] = " | ".join(bios_parts)

        gpu_lines = run_cmd("lspci | grep -iE 'vga|3d|display'").splitlines()
        for line in gpu_lines:
            parts = line.split(": ", 1)
            info["gpu"].append(parts[1].strip() if len(parts) > 1 else line.strip())

        nic_lines = run_cmd("lspci | grep -iE 'ethernet|network'").splitlines()
        for line in nic_lines:
            parts = line.split(": ", 1)
            info["nics"].append(parts[1].strip() if len(parts) > 1 else line.strip())

        lsblk = run_cmd("lsblk -d -n -o NAME,SIZE,MODEL,TYPE | grep disk")
        for line in lsblk.splitlines():
            parts = line.split()
            if len(parts) >= 3:
                name = parts[0]
                size = parts[1]
                model = " ".join(parts[2:-1]) if len(parts) > 3 else parts[2]
                if model == "disk":
                    model = "未知型号"
                info["disks"].append({
                    "name": name,
                    "size": size,
                    "model": model
                })
    except Exception:
        pass

    return info

@app.get("/api/stats")
def get_stats():
    cpu_percent = psutil.cpu_percent(interval=0.1)
    load_avg = psutil.getloadavg()
    mem = psutil.virtual_memory()

    arc = get_arc_stats()
    pools = get_zpool_status()
    cpu_temp = get_cpu_temp()
    disk_temps = get_disk_temps()
    net_speeds = get_network_speeds()
    disk_speeds = get_disk_speeds()

    total_down = sum(n["down_speed"] for n in net_speeds)
    total_up = sum(n["up_speed"] for n in net_speeds)

    return {
        "timestamp": int(time.time()),
        "cpu": {
            "percent": round(cpu_percent, 1),
            "load_1": round(load_avg[0], 2),
            "load_5": round(load_avg[1], 2),
            "load_15": round(load_avg[2], 2),
            "cores": psutil.cpu_count(),
            "temp": cpu_temp,
            "max_temp": _max_cpu_temp,
        },
        "memory": {
            "total": mem.total,
            "used": mem.used,
            "percent": round(mem.percent, 1),
            "total_human": bytes_to_human(mem.total),
            "used_human": bytes_to_human(mem.used),
        },
        "arc": {
            "size_human": bytes_to_human(arc["arc_size"]),
            "max_human": bytes_to_human(arc["arc_max"]),
            "hit_rate": arc["arc_hit_rate"],
            "l2_size_human": bytes_to_human(arc["l2arc_size"]),
            "l2_hit_rate": arc["l2arc_hit_rate"],
            "size": arc["arc_size"],
            "max": arc["arc_max"],
        },
        "pools": pools,
        "network": net_speeds,
        "network_total": {
            "down_speed": total_down,
            "up_speed": total_up,
            "down_human": bytes_to_human(total_down) + "/s",
            "up_human": bytes_to_human(total_up) + "/s",
        },
        "disk_io": disk_speeds,
        "disk_temps": disk_temps,
    }

@app.get("/api/hardware")
def api_hardware():
    return get_hardware_info()

@app.get("/", response_class=HTMLResponse)
def index():
    html_path = STATIC_DIR / "index.html"
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>index.html not found</h1>")

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=3088)