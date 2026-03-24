#!/bin/bash
# ============================================================
# TinyLEO 用户态 OVS 卫星网络仿真 — 环境安装脚本
#
# 在 Ubuntu 20.04+ 上安装:
#   - Open vSwitch (用户态, 从源码编译)
#   - iproute2, iperf3, traceroute 等网络工具
#   - Python 依赖
#
# 使用方法:
#   chmod +x setup_ovs.sh
#   sudo ./setup_ovs.sh
# ============================================================

set -e

OVS_VERSION="3.3.0"

echo "========================================"
echo " 安装系统依赖"
echo "========================================"
apt-get update
apt-get install -y \
    build-essential \
    automake \
    autoconf \
    libtool \
    libssl-dev \
    python3 \
    python3-pip \
    python3-venv \
    iproute2 \
    iperf3 \
    traceroute \
    iputils-ping \
    net-tools \
    tcpdump \
    wget \
    unzip

echo "========================================"
echo " 检查 OVS 是否已安装"
echo "========================================"
if command -v ovs-vsctl &> /dev/null; then
    INSTALLED=$(ovs-vsctl --version | head -1 | awk '{print $NF}')
    echo "OVS 已安装, 版本: $INSTALLED"
    echo "如需重新编译请删除 /usr/local/share/openvswitch/ 后重新运行"
else
    echo "========================================"
    echo " 从源码编译 Open vSwitch $OVS_VERSION"
    echo "========================================"
    cd /tmp
    wget -q https://www.openvswitch.org/releases/openvswitch-${OVS_VERSION}.tar.gz
    tar xzf openvswitch-${OVS_VERSION}.tar.gz
    cd openvswitch-${OVS_VERSION}
    ./configure --prefix=/usr/local --enable-shared
    make -j$(nproc)
    make install
    ldconfig
    echo "OVS $OVS_VERSION 编译安装完成"
    # 清理
    cd /tmp && rm -rf openvswitch-${OVS_VERSION} openvswitch-${OVS_VERSION}.tar.gz
fi

echo "========================================"
echo " 验证 OVS"
echo "========================================"
ovs-vsctl --version
echo "OVS schema 路径:"
ls -la /usr/local/share/openvswitch/vswitch.ovsschema 2>/dev/null || \
ls -la /usr/share/openvswitch/vswitch.ovsschema 2>/dev/null || \
echo "  [警告] 未找到 vswitch.ovsschema, 请确认 OVS 安装正确"

echo "========================================"
echo " 安装 Python 依赖"
echo "========================================"
pip3 install numpy tqdm

echo "========================================"
echo " 内核参数优化"
echo "========================================"
sysctl -w net.ipv4.neigh.default.gc_thresh1=4096
sysctl -w net.ipv4.neigh.default.gc_thresh2=8192
sysctl -w net.ipv4.neigh.default.gc_thresh3=16384
sysctl -w net.ipv6.neigh.default.gc_thresh1=4096
sysctl -w net.ipv6.neigh.default.gc_thresh2=8192
sysctl -w net.ipv6.neigh.default.gc_thresh3=16384
sysctl -w fs.inotify.max_user_instances=65535
sysctl -w fs.inotify.max_user_watches=65535
sysctl -w net.ipv6.conf.all.forwarding=1
sysctl -w net.ipv4.conf.all.forwarding=1

echo ""
echo "========================================"
echo " 安装完成!"
echo "========================================"
echo ""
echo "运行模拟器:"
echo "  cd sat_network_ovs/"
echo "  sudo python3 main.py --config config.json"
echo ""
echo "调试模式 (不创建真实网络):"
echo "  python3 main.py --config config.json --dry-run"
echo ""
echo "网络测试:"
echo "  sudo python3 test_tools.py list"
echo "  sudo python3 test_tools.py ping SAT100 SAT200"
echo "  sudo python3 test_tools.py iperf GS1 GS2"
