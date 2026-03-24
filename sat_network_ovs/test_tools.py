#!/usr/bin/env python3
"""
卫星网络测试工具

在仿真运行后, 提供 ping / traceroute / iperf3 等测试功能。
可独立执行, 也可被主程序导入。

使用方法 (需要 root 权限):
    sudo python3 test_tools.py ping SAT100 SAT200
    sudo python3 test_tools.py traceroute SAT100 SAT200
    sudo python3 test_tools.py iperf SAT100 SAT200
"""

import subprocess
import argparse
import sys
import time


def run_in_ns(ns: str, cmd: list, timeout: int = 30) -> str:
    """在指定 namespace 中执行命令"""
    full_cmd = ["ip", "netns", "exec", ns] + cmd
    try:
        r = subprocess.run(full_cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout + r.stderr
    except subprocess.TimeoutExpired:
        return f"[超时] 命令在 {timeout}s 内未完成"
    except Exception as e:
        return f"[错误] {e}"


def get_ipv6_of_ns(ns: str) -> str:
    """获取 namespace 的第一个全局 IPv6 地址"""
    output = run_in_ns(ns, ["ip", "-6", "addr", "show", "scope", "global"])
    for line in output.split("\n"):
        line = line.strip()
        if line.startswith("inet6 "):
            addr = line.split()[1].split("/")[0]
            if not addr.startswith("fe80"):
                return addr
    return None


def _resolve_dst(dst_ns: str):
    """获取目标 namespace 的 IPv6 地址, 失败时打印错误并返回 None"""
    dst_ip = get_ipv6_of_ns(dst_ns)
    if not dst_ip:
        print(f"[错误] 无法获取 {dst_ns} 的 IPv6 地址")
    return dst_ip


def ping_test(src_ns: str, dst_ns: str, count: int = 5):
    """从 src namespace ping dst namespace"""
    dst_ip = _resolve_dst(dst_ns)
    if not dst_ip:
        return
    print(f"[PING] {src_ns} -> {dst_ns} ({dst_ip})")
    print(f"  cmd: ip netns exec {src_ns} ping6 -c {count} {dst_ip}")
    output = run_in_ns(src_ns, ["ping6", "-c", str(count), dst_ip], timeout=count * 5)
    print(output)


def traceroute_test(src_ns: str, dst_ns: str):
    """从 src namespace traceroute 到 dst namespace"""
    dst_ip = _resolve_dst(dst_ns)
    if not dst_ip:
        return
    print(f"[TRACEROUTE] {src_ns} -> {dst_ns} ({dst_ip})")
    output = run_in_ns(src_ns, ["traceroute6", "-n", dst_ip], timeout=60)
    print(output)


def iperf_test(src_ns: str, dst_ns: str, duration: int = 10):
    """
    在 dst 启动 iperf3 服务器, 从 src 发起测试。
    需要 iperf3 已安装。
    """
    dst_ip = _resolve_dst(dst_ns)
    if not dst_ip:
        return

    # 启动 iperf3 服务器 (后台)
    print(f"[IPERF] 在 {dst_ns} 启动 iperf3 服务器...")
    srv = subprocess.Popen(
        ["ip", "netns", "exec", dst_ns, "iperf3", "-s", "-1", "-D"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    time.sleep(1)

    # 客户端测试
    print(f"[IPERF] {src_ns} -> {dst_ns} ({dst_ip}), 持续 {duration}s")
    output = run_in_ns(src_ns, [
        "iperf3", "-c", dst_ip, "-6", "-t", str(duration)
    ], timeout=duration + 10)
    print(output)
    srv.terminate()


def list_namespaces():
    """列出所有 SAT/GS 开头的 namespace"""
    r = subprocess.run(["ip", "netns", "list"], capture_output=True, text=True)
    ns_list = []
    for line in r.stdout.strip().split("\n"):
        name = line.split()[0] if line.strip() else ""
        if name.startswith("SAT") or name.startswith("GS"):
            ns_list.append(name)
    ns_list.sort()
    print(f"活跃的卫星/地面站 namespace ({len(ns_list)}):")
    for ns in ns_list:
        ip = get_ipv6_of_ns(ns) or "(无全局IPv6)"
        print(f"  {ns:15s}  {ip}")


def main():
    parser = argparse.ArgumentParser(description="卫星网络测试工具")
    sub = parser.add_subparsers(dest="action")

    p_ping = sub.add_parser("ping", help="Ping 测试")
    p_ping.add_argument("src", help="源节点 (如 SAT100 或 GS1)")
    p_ping.add_argument("dst", help="目标节点")
    p_ping.add_argument("-c", "--count", type=int, default=5)

    p_trace = sub.add_parser("traceroute", help="Traceroute 测试")
    p_trace.add_argument("src")
    p_trace.add_argument("dst")

    p_iperf = sub.add_parser("iperf", help="iPerf3 测试")
    p_iperf.add_argument("src")
    p_iperf.add_argument("dst")
    p_iperf.add_argument("-t", "--time", type=int, default=10)

    p_list = sub.add_parser("list", help="列出所有活跃 namespace")

    args = parser.parse_args()
    if args.action == "ping":
        ping_test(args.src, args.dst, args.count)
    elif args.action == "traceroute":
        traceroute_test(args.src, args.dst)
    elif args.action == "iperf":
        iperf_test(args.src, args.dst, args.time)
    elif args.action == "list":
        list_namespaces()
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
