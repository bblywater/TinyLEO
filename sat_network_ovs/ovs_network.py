"""
用户态 OVS + Network Namespace 卫星网络模拟器

每颗卫星/地面站对应一个 Linux network namespace,
每个 namespace 内运行一个用户态 OVS 网桥 (ovs-vswitchd),
namespace 之间通过 veth pair 连接, 代表 ISL 或 GSL。

动态拓扑更新时:
  - 新增链路: 创建 veth pair, 分配 IP/MAC, 挂载到两端 OVS 网桥
  - 删除链路: 从 OVS 删除端口, 删除 veth pair
  - 更新链路: 修改 tc netem 参数 (延迟/带宽/丢包)
"""

import subprocess
import os
import json
import time
import signal
import sys
from typing import Dict, List, Tuple, Optional


class OVSNetworkManager:
    """管理所有 namespace 和 OVS 网桥"""

    def __init__(self, config: dict):
        self.isl_bw = str(config.get("isl_bandwidth_gbps", 200))
        self.gsl_bw = str(config.get("gsl_bandwidth_gbps", 96))
        self.isl_loss = str(config.get("isl_loss_percent", 0))
        self.gsl_loss = str(config.get("gsl_loss_percent", 0))

        # 状态跟踪
        self.namespaces = {}      # name -> {"type": "sat"|"gs", "bridge": br_name}
        self.links = {}           # (name1, name2) -> {"veth1", "veth2", "delay"}
        self.link_counter = 0     # 全局链路计数, 用于生成唯一 veth 名称
        self.ovs_pids = {}        # namespace -> ovsdb/vswitchd 的 pid

    # ----------------------------------------------------------------
    #  命令执行辅助
    # ----------------------------------------------------------------

    @staticmethod
    def _run(cmd, check=True, capture=False, ns=None):
        """执行 shell 命令, 可选在指定 namespace 内执行"""
        if ns:
            cmd = ["ip", "netns", "exec", ns] + list(cmd)
        if capture:
            r = subprocess.run(cmd, capture_output=True, text=True, check=check)
            return r.stdout.strip()
        else:
            subprocess.run(cmd, check=check,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return None

    @staticmethod
    def _run_quiet(cmd, ns=None):
        """执行命令, 忽略错误"""
        try:
            OVSNetworkManager._run(cmd, check=False, ns=ns)
        except Exception:
            pass

    # ----------------------------------------------------------------
    #  Namespace 管理
    # ----------------------------------------------------------------

    def create_namespace(self, name: str, node_type: str = "sat"):
        """创建 network namespace 并启动内部 OVS"""
        if name in self.namespaces:
            return
        # 创建 namespace
        self._run(["ip", "netns", "add", name])
        # 启用 loopback
        self._run(["ip", "link", "set", "lo", "up"], ns=name)
        # 启用 IPv6 转发
        self._run(["sysctl", "-w", "net.ipv6.conf.all.forwarding=1"], ns=name)
        self._run(["sysctl", "-w", "net.ipv4.conf.all.forwarding=1"], ns=name)

        br_name = f"br-{name}"
        self._setup_ovs_in_namespace(name, br_name)

        self.namespaces[name] = {"type": node_type, "bridge": br_name}
        print(f"  [NS] 创建 {name} (类型: {node_type}, 网桥: {br_name})")

    def _setup_ovs_in_namespace(self, ns_name: str, br_name: str):
        """
        在 namespace 内启动用户态 OVS 并创建网桥。

        每个 namespace 有独立的 ovsdb-server 和 ovs-vswitchd 进程,
        使用独立的 DB 文件和 socket, 避免冲突。
        """
        run_dir = f"/tmp/ovs-{ns_name}"
        db_file = f"{run_dir}/conf.db"
        db_sock = f"{run_dir}/db.sock"
        pid_dir = run_dir

        # 创建运行目录 (在 namespace 外, 文件系统共享)
        os.makedirs(run_dir, exist_ok=True)

        # 初始化 OVS 数据库
        schema = "/usr/local/share/openvswitch/vswitch.ovsschema"
        if not os.path.exists(schema):
            schema = "/usr/share/openvswitch/vswitch.ovsschema"
        if os.path.exists(db_file):
            os.remove(db_file)
        self._run(["ovsdb-tool", "create", db_file, schema])

        # 在 namespace 内启动 ovsdb-server
        self._run([
            "ovsdb-server", db_file,
            f"--remote=punix:{db_sock}",
            f"--pidfile={pid_dir}/ovsdb-server.pid",
            f"--log-file={pid_dir}/ovsdb-server.log",
            "--detach",
        ], ns=ns_name)

        # 初始化 OVS 配置
        self._run([
            "ovs-vsctl", f"--db=unix:{db_sock}", "--no-wait", "init"
        ], ns=ns_name)

        # 在 namespace 内启动 ovs-vswitchd (用户态)
        self._run([
            "ovs-vswitchd",
            f"unix:{db_sock}",
            f"--pidfile={pid_dir}/ovs-vswitchd.pid",
            f"--log-file={pid_dir}/ovs-vswitchd.log",
            "--detach",
        ], ns=ns_name)

        # 创建网桥
        self._run([
            "ovs-vsctl", f"--db=unix:{db_sock}", "add-br", br_name
        ], ns=ns_name)
        self._run(["ip", "link", "set", br_name, "up"], ns=ns_name)

        self.ovs_pids[ns_name] = {
            "run_dir": run_dir,
            "db_sock": db_sock,
        }

    def _ovs_vsctl(self, ns_name: str, *args):
        """在指定 namespace 的 OVS 上执行 ovs-vsctl 命令"""
        info = self.ovs_pids.get(ns_name)
        if not info:
            raise RuntimeError(f"namespace {ns_name} 的 OVS 未初始化")
        cmd = ["ovs-vsctl", f"--db=unix:{info['db_sock']}"] + list(args)
        self._run(cmd, ns=ns_name)

    def _ovs_ofctl(self, ns_name: str, *args):
        """在指定 namespace 的 OVS 上执行 ovs-ofctl 命令"""
        info = self.ovs_pids.get(ns_name)
        if not info:
            raise RuntimeError(f"namespace {ns_name} 的 OVS 未初始化")
        br = self.namespaces[ns_name]["bridge"]
        cmd = ["ovs-ofctl"] + list(args) + [br]
        self._run(cmd, ns=ns_name)

    # ----------------------------------------------------------------
    #  链路管理
    # ----------------------------------------------------------------

    def _make_veth_names(self, name1: str, name2: str) -> Tuple[str, str]:
        """生成 veth pair 名称 (需保证 <= 15 字符)"""
        self.link_counter += 1
        idx = self.link_counter
        # 使用短 hash 避免超长
        v1 = f"v{idx}a"   # name1 侧
        v2 = f"v{idx}b"   # name2 侧
        return v1, v2

    @staticmethod
    def _gen_ipv6(sat1_id: int, sat2_id: int):
        """按 TinyLEO 方式生成 IPv6 地址对"""
        lo, hi = min(sat1_id, sat2_id), max(sat1_id, sat2_id)
        prefix = f"aaaa:{lo}:aaaa:{hi}::"
        if sat1_id <= sat2_id:
            return f"{prefix}10/64", f"{prefix}40/64"
        else:
            return f"{prefix}40/64", f"{prefix}10/64"

    @staticmethod
    def _gen_mac(sat1_id: int, sat2_id: int):
        """按 TinyLEO 方式生成 MAC 地址对"""
        lo, hi = min(sat1_id, sat2_id), max(sat1_id, sat2_id)
        mac_prefix = "aa:%02x:%02x:%02x:%02x" % (
            (lo >> 8) & 0xFF, lo & 0xFF,
            (hi >> 8) & 0xFF, hi & 0xFF,
        )
        if sat1_id <= sat2_id:
            return f"{mac_prefix}:10", f"{mac_prefix}:40"
        else:
            return f"{mac_prefix}:40", f"{mac_prefix}:10"

    def add_link(self, name1: str, name2: str, delay_ms: float,
                 bw_gbps: str = None, loss_pct: str = None,
                 id1: int = 0, id2: int = 0):
        """
        在两个 namespace 之间创建链路:
          1. 创建 veth pair
          2. 分别放入对应 namespace
          3. 配置 IPv6 地址、MAC 地址
          4. tc netem 设置延迟/带宽/丢包
          5. 将 veth 端口加入各自 OVS 网桥
        """
        key = (min(name1, name2), max(name1, name2))
        if key in self.links:
            return

        if bw_gbps is None:
            bw_gbps = self.isl_bw
        if loss_pct is None:
            loss_pct = self.isl_loss

        v1, v2 = self._make_veth_names(name1, name2)
        delay_str = f"{delay_ms:.2f}"

        # 创建 veth pair (在默认 namespace 中创建, 再移入)
        self._run(["ip", "link", "add", v1, "type", "veth", "peer", "name", v2])
        self._run(["ip", "link", "set", v1, "netns", name1])
        self._run(["ip", "link", "set", v2, "netns", name2])

        # 配置 name1 侧
        ip1, ip2 = self._gen_ipv6(id1, id2)
        mac1, mac2 = self._gen_mac(id1, id2)
        self._configure_interface(name1, v1, ip1, mac1, delay_str, bw_gbps, loss_pct)
        self._configure_interface(name2, v2, ip2, mac2, delay_str, bw_gbps, loss_pct)

        # 加入 OVS 网桥
        self._ovs_vsctl(name1, "add-port", self.namespaces[name1]["bridge"], v1)
        self._ovs_vsctl(name2, "add-port", self.namespaces[name2]["bridge"], v2)

        self.links[key] = {
            "veth1": v1, "veth2": v2,
            "ns1": name1, "ns2": name2,
            "delay": delay_ms,
        }
        print(f"  [LINK+] {name1} <-> {name2}  delay={delay_ms:.2f}ms")

    def _configure_interface(self, ns_name, if_name, ipv6, mac, delay, bw, loss):
        """配置网络接口: MAC、IPv6、tc netem、启用"""
        self._run(["ip", "link", "set", if_name, "address", mac], ns=ns_name)
        self._run(["ip", "addr", "add", ipv6, "dev", if_name], ns=ns_name)
        self._run([
            "tc", "qdisc", "add", "dev", if_name, "root",
            "netem", "delay", f"{delay}ms", "loss", f"{loss}%",
            "rate", f"{bw}Gbit"
        ], ns=ns_name)
        self._run(["ip", "link", "set", if_name, "up"], ns=ns_name)

    def remove_link(self, name1: str, name2: str):
        """删除两个 namespace 之间的链路"""
        key = (min(name1, name2), max(name1, name2))
        info = self.links.get(key)
        if not info:
            return

        # 从 OVS 删除端口 (复用 _ovs_vsctl 辅助方法)
        try:
            self._ovs_vsctl(info["ns1"], "del-port", info["veth1"])
        except Exception:
            pass
        try:
            self._ovs_vsctl(info["ns2"], "del-port", info["veth2"])
        except Exception:
            pass

        # 删除 veth pair (删一端即可)
        self._run_quiet(["ip", "link", "del", info["veth1"]], ns=info["ns1"])

        del self.links[key]
        print(f"  [LINK-] {name1} <-> {name2}")

    def update_link(self, name1: str, name2: str, delay_ms: float,
                    bw_gbps: str = None, loss_pct: str = None):
        """更新已有链路的延迟/带宽/丢包参数"""
        key = (min(name1, name2), max(name1, name2))
        info = self.links.get(key)
        if not info:
            return

        if bw_gbps is None:
            bw_gbps = self.isl_bw
        if loss_pct is None:
            loss_pct = self.isl_loss

        delay_str = f"{delay_ms:.2f}"
        for veth_key, ns_key in [("veth1", "ns1"), ("veth2", "ns2")]:
            self._run([
                "tc", "qdisc", "change", "dev", info[veth_key], "root",
                "netem", "delay", f"{delay_str}ms", "rate", f"{bw_gbps}Gbit",
                "loss", f"{loss_pct}%"
            ], ns=info[ns_key])

        info["delay"] = delay_ms
        print(f"  [LINK~] {name1} <-> {name2}  delay={delay_ms:.2f}ms")

    # ----------------------------------------------------------------
    #  OVS 流表操作 (可选, 用于自定义转发)
    # ----------------------------------------------------------------

    def add_flow(self, ns_name: str, match: str, actions: str, priority: int = 100):
        """向指定节点的 OVS 网桥添加流表规则"""
        info = self.ovs_pids.get(ns_name)
        br = self.namespaces[ns_name]["bridge"]
        self._run([
            "ovs-ofctl", "add-flow", br,
            f"priority={priority},{match},actions={actions}"
        ], ns=ns_name)

    def dump_flows(self, ns_name: str) -> str:
        """查看指定节点的流表"""
        br = self.namespaces[ns_name]["bridge"]
        return self._run(["ovs-ofctl", "dump-flows", br],
                         capture=True, ns=ns_name)

    # ----------------------------------------------------------------
    #  清理
    # ----------------------------------------------------------------

    def cleanup(self):
        """清理所有链路、OVS 进程、namespace"""
        print("[CLEANUP] 开始清理...")
        # 跳过逐条删除链路 — 删除 namespace 时, 其内所有 veth/OVS 自动清理

        # 停止各 namespace 的 OVS 并删除 namespace
        for name in list(self.namespaces.keys()):
            info = self.ovs_pids.get(name, {})
            run_dir = info.get("run_dir", f"/tmp/ovs-{name}")
            # 停 ovs-vswitchd
            pid_file = f"{run_dir}/ovs-vswitchd.pid"
            self._kill_pid_file(pid_file)
            # 停 ovsdb-server
            pid_file = f"{run_dir}/ovsdb-server.pid"
            self._kill_pid_file(pid_file)
            # 删除 namespace
            self._run_quiet(["ip", "netns", "del", name])
            # 清理临时目录
            self._run_quiet(["rm", "-rf", run_dir])

        self.namespaces.clear()
        self.links.clear()
        self.ovs_pids.clear()
        print("[CLEANUP] 完成")

    @staticmethod
    def _kill_pid_file(pid_file):
        """从 pid 文件读 PID 并 kill"""
        try:
            if os.path.exists(pid_file):
                with open(pid_file) as f:
                    pid = int(f.read().strip())
                os.kill(pid, signal.SIGTERM)
        except (OSError, ValueError):
            pass

    # ----------------------------------------------------------------
    #  状态查看
    # ----------------------------------------------------------------

    def print_status(self):
        """打印当前网络状态摘要"""
        sat_count = sum(1 for v in self.namespaces.values() if v["type"] == "sat")
        gs_count = sum(1 for v in self.namespaces.values() if v["type"] == "gs")
        print(f"\n===== 网络状态 =====")
        print(f"Namespaces: {len(self.namespaces)} (卫星: {sat_count}, 地面站: {gs_count})")
        print(f"Links: {len(self.links)}")
        print(f"====================\n")
