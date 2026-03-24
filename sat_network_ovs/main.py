#!/usr/bin/env python3
"""
TinyLEO 动态卫星网络模拟器 — 用户态 OVS + Network Namespace

主入口: 加载拓扑数据 → 创建 namespace/OVS → 循环动态更新拓扑。

使用方法 (需要 root 权限):
    sudo python3 main.py [--config config.json] [--dry-run]

参数说明:
    --config    配置文件路径 (默认 config.json)
    --dry-run   仅打印拓扑变化, 不执行实际网络操作 (调试用)

整体运行流程:
    ┌─────────────────────────────────────────────────────┐
    │  1. main() 解析命令行参数, 加载 config.json         │
    │                    ↓                                │
    │  2. SatNetworkSimulator.__init__()                  │
    │     ├─ 创建 SatelliteTopology (加载卫星轨道数据)    │
    │     └─ 创建 OVSNetworkManager (网络操作管理器)      │
    │                    ↓                                │
    │  3. sim.run()                                       │
    │     ├─ initialize()     ← 时间步 0: 创建初始网络    │
    │     └─ for ts in 1..N:  ← 时间步 1~N: 动态更新     │
    │         ├─ sleep(间隔)                              │
    │         └─ update_topology(ts)                      │
    │                    ↓                                │
    │  4. cleanup()  ← 清理所有 namespace/OVS/链路        │
    └─────────────────────────────────────────────────────┘
"""

import argparse
import json
import os
import sys
import time
import signal

from sat_topo import SatelliteTopology
from ovs_network import OVSNetworkManager


def sat_name(sat_id: int) -> str:
    """
    卫星 ID (整数) -> namespace 名称 (字符串)
    例: sat_name(100) -> "SAT100"
    """
    return f"SAT{sat_id}"


def load_config(path: str) -> dict:
    """读取 JSON 配置文件, 返回字典"""
    with open(path) as f:
        return json.load(f)


class SatNetworkSimulator:
    """
    主模拟器: 协调拓扑计算与网络操作

    职责:
      - 管理整个仿真生命周期 (初始化 → 运行 → 清理)
      - 在每个时间步调用 SatelliteTopology 计算新拓扑
      - 通过 OVSNetworkManager 执行实际网络变更
    """

    def __init__(self, config: dict, dry_run: bool = False):
        """
        初始化模拟器

        Args:
            config:  config.json 解析后的字典
            dry_run: True 则只打印操作, 不执行真实网络命令
        """
        self.config = config
        self.dry_run = dry_run

        # 从配置读取仿真参数
        self.duration = config.get("duration", 5)              # 总时间步数 (最大 308)
        self.update_interval = config.get("update_interval_sec", 20)  # 每步间隔秒数

        # ──────────────────────────────────────────────
        # 步骤 A: 创建拓扑计算引擎
        #   SatelliteTopology 负责:
        #   - 从 .npy 文件加载 1762 颗卫星的轨道参数和 308 个时间步的位置
        #   - 加载 11×11 网格的流量需求矩阵
        #   - 根据卫星可见性和流量需求, 计算每个时间步的 ISL 拓扑
        # ──────────────────────────────────────────────
        topo_dir = os.path.abspath(config["topo_dir"])
        self.topo = SatelliteTopology(
            topo_dir=topo_dir,
            satellite_file=config["satellite_file"],           # 卫星参数 (高度/倾角/位置)
            traffic_matrix_file=config["traffic_matrix_file"], # 网格间流量需求
            grid_satellites_file=config["grid_satellites_file"],# 每时间步的网格-卫星映射
            ground_stations=config.get("ground_stations", []), # 地面站列表
            max_satellites=config.get("max_satellites", 50),   # 限制模拟卫星数 (控制规模)
        )

        # ──────────────────────────────────────────────
        # 步骤 B: 创建网络操作管理器
        #   OVSNetworkManager 负责:
        #   - 创建/删除 Linux network namespace
        #   - 在每个 namespace 内启动独立的用户态 OVS
        #   - 创建/删除/更新 veth pair 链路
        #   - 配置 tc netem (延迟/带宽/丢包)
        # ──────────────────────────────────────────────
        self.net = None if dry_run else OVSNetworkManager(config)

        # 保存当前时间步的拓扑, 用于下一步做 diff
        self.current_isls = []     # 当前 ISL 列表: [(sat1, sat2, delay_ms), ...]
        self.current_glinks = []   # 当前地面站链路: [(gs_name, sat_id, delay_ms), ...]

        # 注册信号处理: Ctrl+C 或 kill 时优雅清理
        signal.signal(signal.SIGINT, self._signal_handler)
        signal.signal(signal.SIGTERM, self._signal_handler)

    def _signal_handler(self, signum, frame):
        """收到 SIGINT/SIGTERM 时, 清理所有 namespace 和 OVS 再退出"""
        print("\n[SIG] 收到退出信号, 清理环境...")
        self.cleanup()
        sys.exit(0)

    # ================================================================
    #  阶段一: 初始化 (时间步 0)
    #
    #  流程:
    #    1) 计算时间步 0 的拓扑 (哪些卫星可见, 哪些有 ISL)
    #    2) 为每颗活跃卫星创建 namespace + OVS 网桥
    #    3) 为每个地面站创建 namespace + OVS 网桥
    #    4) 按拓扑建立所有 ISL (veth pair)
    #    5) 为每个地面站连接最近的可见卫星 (GSL)
    # ================================================================

    def initialize(self):
        """创建所有卫星/地面站 namespace 和初始链路 (时间步 0)"""
        print("=" * 60)
        print("  初始化卫星网络仿真环境 (时间步 0)")
        print("=" * 60)

        # ── 1) 计算时间步 0 的完整拓扑 ──
        # 返回: satellites (位置), isls (卫星间链路), ground_links (地面站链路)
        topo = self.topo.get_topology(0)

        # ── 2) 为每颗卫星创建独立 namespace ──
        # 每个 namespace 内会自动启动一个独立的用户态 OVS 实例
        # 例: SAT100 -> namespace "SAT100" -> OVS 网桥 "br-SAT100"
        print(f"\n[INIT] 创建 {len(topo['satellites'])} 个卫星节点...")
        for sid in sorted(topo["satellites"].keys()):
            name = sat_name(sid)
            if self.dry_run:
                print(f"  [DRY] 创建 namespace {name}")
            else:
                self.net.create_namespace(name, "sat")

        # ── 3) 为每个地面站创建 namespace ──
        for gs in self.config.get("ground_stations", []):
            gs_ns = gs["name"]
            if self.dry_run:
                print(f"  [DRY] 创建 namespace {gs_ns}")
            else:
                self.net.create_namespace(gs_ns, "gs")

        # ── 4) 建立初始 ISL (卫星间链路) ──
        # 对于每条 ISL: 创建 veth pair → 放入两端 namespace →
        #   配置 IPv6/MAC → 设置 tc netem → 挂载到 OVS 网桥
        print(f"\n[INIT] 建立 {len(topo['isls'])} 条 ISL...")
        for s1, s2, delay in topo["isls"]:
            n1, n2 = sat_name(s1), sat_name(s2)
            if self.dry_run:
                print(f"  [DRY] ISL: {n1} <-> {n2}  delay={delay:.2f}ms")
            else:
                self.net.add_link(n1, n2, delay, id1=s1, id2=s2)
        # 保存当前 ISL 拓扑, 下一时间步需要用来做 diff
        self.current_isls = topo["isls"]

        # ── 5) 建立初始地面站链路 (GSL) ──
        # 每个地面站连接距离最近的可见卫星
        print(f"\n[INIT] 建立 {len(topo['ground_links'])} 条地面站链路...")
        for gs_name_str, sid, delay in topo["ground_links"]:
            sn = sat_name(sid)
            if self.dry_run:
                print(f"  [DRY] GSL: {gs_name_str} <-> {sn}  delay={delay:.2f}ms")
            else:
                self.net.add_link(gs_name_str, sn, delay,
                                  bw_gbps=self.net.gsl_bw,
                                  loss_pct=self.net.gsl_loss,
                                  id1=0, id2=sid)
        self.current_glinks = topo["ground_links"]

        if not self.dry_run:
            self.net.print_status()

    # ================================================================
    #  阶段二: 动态拓扑更新 (时间步 1, 2, 3, ...)
    #
    #  为什么拓扑会变化?
    #    LEO 卫星以 ~7 km/s 运动, 每颗卫星覆盖一个地理区域仅约 3 分钟,
    #    随后移出视野。因此不同时间步, 卫星与网格的映射关系不同,
    #    ISL 的连接和延迟也随之变化。
    #
    #  更新策略 (增量更新, 而非全量重建):
    #    1) 计算新时间步的拓扑
    #    2) 与上一时间步做 diff:
    #       - remove: 旧链路中新拓扑不存在的 → 删除 veth
    #       - add:    新拓扑中旧链路不存在的 → 创建 veth
    #       - update: 两步都有但延迟变化的   → 修改 tc netem
    #    3) 更新地面站链路 (卫星移动后, 地面站需要切换到新的最近卫星)
    # ================================================================

    def update_topology(self, timestamp: int):
        """
        更新到指定时间步的拓扑

        Args:
            timestamp: 目标时间步编号 (1 ~ duration-1)
        """
        print(f"\n{'='*60}")
        print(f"  时间步 {timestamp}: 更新拓扑")
        print(f"{'='*60}")

        t_start = time.time()

        # ── 1) 计算新时间步的拓扑 ──
        # 卫星位置已变化, ISL 连接和延迟都不同
        new_topo = self.topo.get_topology(timestamp)
        new_isls = new_topo["isls"]

        # ── 2) 与上一时间步做 diff ──
        # diff = {
        #   "add":    [(s1, s2, delay), ...],  新增的链路
        #   "remove": [(s1, s2), ...],          删除的链路
        #   "update": [(s1, s2, delay), ...],  延迟变化的链路
        # }
        diff = self.topo.compute_topology_diff(self.current_isls, new_isls)
        print(f"  ISL 变化: +{len(diff['add'])} -{len(diff['remove'])} ~{len(diff['update'])}")

        # ── 2a) 删除不再存在的 ISL ──
        # 原因: 卫星已移出对方视野, 或不再属于相邻网格
        for s1, s2 in diff["remove"]:
            n1, n2 = sat_name(s1), sat_name(s2)
            if self.dry_run:
                print(f"  [DRY] 删除 ISL: {n1} <-> {n2}")
            else:
                self.net.remove_link(n1, n2)

        # ── 2b) 创建新出现的 ISL ──
        # 原因: 新的卫星移入视野, 且满足相邻网格间的流量需求
        for s1, s2, delay in diff["add"]:
            n1, n2 = sat_name(s1), sat_name(s2)
            if not self.dry_run:
                # create_namespace 是幂等的, 已存在则直接返回
                self.net.create_namespace(n1, "sat")
                self.net.create_namespace(n2, "sat")
                self.net.add_link(n1, n2, delay, id1=s1, id2=s2)
            else:
                print(f"  [DRY] 新增 ISL: {n1} <-> {n2}  delay={delay:.2f}ms")

        # ── 2c) 更新延迟变化的链路 ──
        # 原因: 两颗卫星仍可见, 但距离变了, 传播延迟不同
        for s1, s2, delay in diff["update"]:
            n1, n2 = sat_name(s1), sat_name(s2)
            if self.dry_run:
                print(f"  [DRY] 更新 ISL: {n1} <-> {n2}  delay={delay:.2f}ms")
            else:
                self.net.update_link(n1, n2, delay)

        # 记录当前 ISL 拓扑, 供下一时间步 diff
        self.current_isls = new_isls

        # ── 3) 更新地面站链路 ──
        # 卫星移动后, 地面站最近的可见卫星可能已变, 需要重新连接
        new_glinks = new_topo["ground_links"]
        old_glink_set = {(g, sat_name(s)) for g, s, _ in self.current_glinks}
        new_glink_set = {(g, sat_name(s)) for g, s, _ in new_glinks}

        # 删除旧的 GSL (卫星已离开地面站视野)
        for g, sn in old_glink_set - new_glink_set:
            if self.dry_run:
                print(f"  [DRY] 删除 GSL: {g} <-> {sn}")
            else:
                self.net.remove_link(g, sn)

        # 创建新的 GSL (新的最近卫星)
        for gs_name_str, sid, delay in new_glinks:
            sn = sat_name(sid)
            if (gs_name_str, sn) not in old_glink_set:
                if self.dry_run:
                    print(f"  [DRY] 新增 GSL: {gs_name_str} <-> {sn}  delay={delay:.2f}ms")
                else:
                    self.net.create_namespace(sn, "sat")
                    self.net.add_link(gs_name_str, sn, delay,
                                      bw_gbps=self.net.gsl_bw,
                                      loss_pct=self.net.gsl_loss,
                                      id1=0, id2=sid)
        self.current_glinks = new_glinks

        elapsed = time.time() - t_start
        print(f"  拓扑更新耗时: {elapsed:.2f}s")

    # ================================================================
    #  阶段三: 主循环 — 串联初始化与动态更新
    # ================================================================

    def run(self):
        """
        运行完整仿真:
          时间步 0:     initialize()    创建初始网络
          时间步 1~N-1: update_topology() 增量更新拓扑
          结束:         cleanup()       清理环境
        """
        # ── 时间步 0: 初始化 ──
        self.initialize()

        # ── 时间步 1 ~ duration-1: 循环更新 ──
        for ts in range(1, self.duration):
            print(f"\n等待 {self.update_interval}s 后进入时间步 {ts}...")
            time.sleep(self.update_interval)  # 模拟卫星运行的时间间隔
            self.update_topology(ts)
            if not self.dry_run:
                self.net.print_status()

        # ── 仿真结束 ──
        print("\n[完成] 所有时间步已执行")
        self._prompt_cleanup()

    def _prompt_cleanup(self):
        """仿真结束后, 询问用户是否清理 namespace 和 OVS"""
        try:
            ans = input("清理仿真环境? [y/n] ").strip().lower()
        except EOFError:
            ans = "y"
        if ans.startswith("y"):
            self.cleanup()

    def cleanup(self):
        """清理所有 namespace、OVS 进程、veth 链路"""
        if self.net:
            self.net.cleanup()


# ================================================================
#  程序入口
# ================================================================

def main():
    """
    入口函数:
      1. 解析命令行参数 (--config, --dry-run)
      2. 加载配置文件
      3. 创建 SatNetworkSimulator
      4. 调用 sim.run() 启动仿真
    """
    parser = argparse.ArgumentParser(description="TinyLEO 用户态 OVS 卫星网络模拟器")
    parser.add_argument("--config", default="config.json",
                        help="配置文件路径 (默认: config.json)")
    parser.add_argument("--dry-run", action="store_true",
                        help="仅打印拓扑变化, 不执行网络操作 (调试用)")
    args = parser.parse_args()

    # 检查配置文件是否存在
    config_path = os.path.abspath(args.config)
    if not os.path.exists(config_path):
        print(f"配置文件不存在: {config_path}")
        sys.exit(1)

    # 加载配置 → 创建模拟器 → 运行
    config = load_config(config_path)
    sim = SatNetworkSimulator(config, dry_run=args.dry_run)
    sim.run()


if __name__ == "__main__":
    main()
