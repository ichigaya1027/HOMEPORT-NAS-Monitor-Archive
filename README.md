# HOMEPORT-NAS-Monitor-Archive

> HOMEPORT-NAS-Monitor 的前身——最初由 Grok 创建的早期 NAS 监控原型。  
> *HOMEPORT-NAS-Monitor's predecessor — an early NAS monitoring prototype originally created by Grok.*

---

## 项目状态 / Status

本仓库仅作为**历史原型留档**，已停止功能更新。

持续迭代的正式版本请移步：  
**[HOMEPORT-NAS-Monitor](https://github.com/ichigaya1027/HOMEPORT-NAS-Monitor)**

---

## 仓库说明

本仓库保存了两套早期代码，均由 Grok 编写：

| 目录 | 说明 |
|------|------|
| `original/` | **完整原版**（失而复得）。包含 systemd 服务、硬件信息接口、每盘独立 IO、最高温度记录、更完整的 SMART 属性检测 |
| `reconstructed/` | **重建简化版**。在原版前端代码丢失后，根据残留的 `index.html` 紧急重建的后端与前端 |

两套代码都保留，作为项目起源的完整记录。

---

## original/（完整原版）

- 后端：`app.py`（FastAPI）
- 前端：`static/index.html`
- 服务：`nas-monitor.service`
- 端口：`3088`
- 额外接口：`/api/hardware`（CPU / 主板 / BIOS / 显卡 / 网卡 / 磁盘列表）
- 特性：每块盘独立读写速度、CPU/硬盘最高温度记录、更完整的 SMART 关键属性

## reconstructed/（重建简化版）

- 后端：`main.py`
- 前端：`index.html`
- 端口：`8080`
- 功能相对精简，主要用于应急恢复

---

## 正式项目

完整功能、权限最小化、持续维护的版本请使用：

**[HOMEPORT-NAS-Monitor](https://github.com/ichigaya1027/HOMEPORT-NAS-Monitor)**

---

*Every great project starts somewhere.*