"""
卫星网络拓扑计算模块

从 TinyLEO 的数据文件中加载卫星参数和位置信息,
计算每个时间步的 ISL 拓扑 (哪些卫星互联、延迟多少)。
本模块纯计算, 不涉及任何网络操作。
"""

import numpy as np
import math
import os

from typing import Dict, List, Tuple, Optional

# 物理常数
R_EARTH = 6371          # 地球半径 (km)
ATMOSPHERE_HEIGHT = 80  # 大气层高度 (km)
R_ATMOSPHERE = R_EARTH + ATMOSPHERE_HEIGHT
SPEED_OF_LIGHT = 299792.458  # km/s


def geodetic_to_cartesian(lat_rad: float, lon_rad: float, height_km: float):
    """经纬度(弧度) + 高度 -> 笛卡尔坐标 (km)"""
    r = R_EARTH + height_km
    x = r * math.cos(lat_rad) * math.cos(lon_rad)
    y = r * math.cos(lat_rad) * math.sin(lon_rad)
    z = r * math.sin(lat_rad)
    return (x, y, z)


def delay_from_distance(distance_km: float) -> float:
    """距离(km) -> 单向传播延迟(ms)"""
    return distance_km / SPEED_OF_LIGHT * 1000


class SatelliteTopology:
    """
    从 TinyLEO 数据加载卫星参数, 每个时间步计算拓扑。

    核心输出:
        get_topology(timestamp) -> {
            "satellites": {sat_id: {"lat", "lon", "height", "cartesian", "grid"}},
            "isls": [(sat1_id, sat2_id, delay_ms), ...],
            "ground_links": [(gs_name, sat_id, delay_ms), ...]
        }
    """

    def __init__(self, topo_dir: str, satellite_file: str,
                 traffic_matrix_file: str, grid_satellites_file: str,
                 ground_stations: list, max_satellites: int = 0):
        self.topo_dir = topo_dir
        self.ground_stations = ground_stations
        self.max_satellites = max_satellites

        # 加载卫星参数
        sat_data_path = os.path.join(topo_dir, satellite_file)
        self.raw_sat_data = np.load(sat_data_path, allow_pickle=True)
        self.num_satellites = len(self.raw_sat_data)

        # 解析卫星参数, 保留原始位置数据的引用 (避免复制到 Python dict)
        self.sat_params = {}   # {sat_id: {"height", "inclination", "alpha0"}}
        self.sat_locations_raw = {}  # {sat_id: entry[3]} — 直接引用原始数据
        self._parse_satellite_data()

        # 预计算每种高度的 max_isl_distance (高度种类很少, 避免重复 sqrt)
        self._max_dist_cache = {}

        # 加载流量矩阵
        tm_path = os.path.join(topo_dir, traffic_matrix_file)
        self.traffic_matrix = np.load(tm_path, allow_pickle=True)

        # 加载网格-卫星映射
        gs_path = os.path.join(topo_dir, grid_satellites_file)
        self.grid_satellites_raw = np.load(gs_path, allow_pickle=True)

        # 处理 0-dim array (npy 保存 dict 时会包一层)
        if self.grid_satellites_raw.ndim == 0:
            self.grid_satellites_raw = self.grid_satellites_raw.item()

        # 确定时间步数
        if isinstance(self.grid_satellites_raw, dict):
            self.num_timestamps = len(self.grid_satellites_raw)
        else:
            self.num_timestamps = len(self.grid_satellites_raw[0]) if len(self.grid_satellites_raw) > 0 else 0

        # 选取活跃卫星子集
        self.active_sat_ids = self._select_active_satellites()

        # 每个时间步的位置缓存 (按需填充, 避免预计算全部 308 步)
        self._pos_cache = {}  # {timestamp: {sat_id: (x, y, z)}}

        print(f"[SatelliteTopology] 加载完成: {self.num_satellites} 颗卫星, "
              f"{self.num_timestamps} 个时间步, 活跃卫星: {len(self.active_sat_ids)} 颗")

    def _parse_satellite_data(self):
        """从 npy 文件解析卫星参数, 保留位置数据引用"""
        for sat_id, entry in enumerate(self.raw_sat_data):
            param = entry[0]
            self.sat_params[sat_id] = {
                "height": param[0],
                "inclination": param[1],
                "alpha0": param[2],
            }
            self.sat_locations_raw[sat_id] = entry[3]

    def _select_active_satellites(self) -> set:
        """选取出现在首个时间步网格映射中的卫星子集"""
        active = set()
        if isinstance(self.grid_satellites_raw, dict):
            # dict 格式: {timestamp: {grid_id: [sat_ids]}}
            ts0 = self.grid_satellites_raw.get(0, {})
            for grid_id, sat_list in ts0.items():
                for s in sat_list:
                    active.add(int(s) % self.num_satellites)
        else:
            for grid_id in range(len(self.grid_satellites_raw)):
                if self.num_timestamps > 0:
                    sats = self.grid_satellites_raw[grid_id][0]
                    if hasattr(sats, '__iter__'):
                        for s in sats:
                            active.add(int(s) % self.num_satellites)
        if self.max_satellites > 0 and len(active) > self.max_satellites:
            active = set(sorted(active)[:self.max_satellites])
        return active

    def _get_sat_lonlat(self, sat_id: int, timestamp: int):
        """从原始数据直接读取 (lon, lat), 不做额外包装"""
        locs = self.sat_locations_raw.get(sat_id)
        if locs is None:
            return None
        if isinstance(locs, dict):
            return locs.get(timestamp)
        elif isinstance(locs, (list, np.ndarray)) and timestamp < len(locs):
            loc = locs[timestamp]
            if loc is not None and len(loc) >= 2:
                return (loc[0], loc[1])
        return None

    def _build_pos_cache(self, timestamp: int) -> Dict[int, tuple]:
        """
        构建某时间步的位置缓存: {sat_id: (x, y, z)}
        每个时间步只计算一次, 后续直接查 cache。
        """
        if timestamp in self._pos_cache:
            return self._pos_cache[timestamp]
        cache = {}
        for sid in self.active_sat_ids:
            lonlat = self._get_sat_lonlat(sid, timestamp)
            if lonlat is None:
                continue
            lon, lat = lonlat
            h = self.sat_params[sid]["height"]
            cache[sid] = geodetic_to_cartesian(lat, lon, h)
        self._pos_cache[timestamp] = cache
        # 只保留最近 3 个时间步的缓存, 控制内存
        if len(self._pos_cache) > 3:
            oldest = min(self._pos_cache.keys())
            del self._pos_cache[oldest]
        return cache

    def _max_isl_distance(self, h1_km: float, h2_km: float) -> float:
        """两颗卫星间最大可视距离 (带缓存, 因为高度种类很少)"""
        key = (h1_km, h2_km)
        if key not in self._max_dist_cache:
            r1 = R_EARTH + h1_km
            r2 = R_EARTH + h2_km
            self._max_dist_cache[key] = (
                math.sqrt(r1 ** 2 - R_ATMOSPHERE ** 2) +
                math.sqrt(r2 ** 2 - R_ATMOSPHERE ** 2)
            )
        return self._max_dist_cache[key]

    @staticmethod
    def _cart_dist(p1: tuple, p2: tuple) -> float:
        """笛卡尔距离, 内联优化避免函数调用开销"""
        dx = p1[0] - p2[0]
        dy = p1[1] - p2[1]
        dz = p1[2] - p2[2]
        return math.sqrt(dx * dx + dy * dy + dz * dz)

    def get_grid_for_timestamp(self, timestamp: int) -> Dict[int, List[int]]:
        """获取某个时间步的网格->卫星映射, 只保留活跃卫星"""
        if isinstance(self.grid_satellites_raw, dict):
            ts_data = self.grid_satellites_raw.get(timestamp, {})
            grid_sats = {}
            for grid_id, sat_list in ts_data.items():
                filtered = [int(s) % self.num_satellites for s in sat_list
                            if (int(s) % self.num_satellites) in self.active_sat_ids]
                if filtered:
                    grid_sats[int(grid_id)] = filtered
            return grid_sats
        grid_sats = {}
        for grid_id in range(len(self.grid_satellites_raw)):
            if timestamp < len(self.grid_satellites_raw[grid_id]):
                sats = self.grid_satellites_raw[grid_id][timestamp]
                if hasattr(sats, '__iter__'):
                    filtered = [int(s) % self.num_satellites for s in sats
                                if (int(s) % self.num_satellites) in self.active_sat_ids]
                    if filtered:
                        grid_sats[grid_id] = filtered
        return grid_sats

    def compute_isls(self, timestamp: int, pos_cache: Dict[int, tuple] = None
                     ) -> List[Tuple[int, int, float]]:
        """
        计算某个时间步的 ISL 拓扑。

        简化版 TinyLEO 三阶段匹配:
        对每对相邻网格, 如果有流量需求, 选择距离最近的可见卫星对建立 ISL。
        同一网格内部卫星连成环 (intra-domain ring)。
        """
        if pos_cache is None:
            pos_cache = self._build_pos_cache(timestamp)
        grid_sats = self.get_grid_for_timestamp(timestamp)
        isls = []
        used_pairs = set()
        grid_rows, grid_cols = 11, 11

        # 1) Inter-domain ISLs: 相邻网格间按需求连接
        for grid_id, sat_list in grid_sats.items():
            row, col = grid_id // grid_cols, grid_id % grid_cols
            neighbors = []
            if row > 0:
                neighbors.append((row - 1) * grid_cols + col)
            if row < grid_rows - 1:
                neighbors.append((row + 1) * grid_cols + col)
            neighbors.append(row * grid_cols + ((col - 1) % grid_cols))
            neighbors.append(row * grid_cols + ((col + 1) % grid_cols))

            for nb_grid in neighbors:
                if nb_grid not in grid_sats:
                    continue
                if (grid_id < len(self.traffic_matrix) and
                        nb_grid < len(self.traffic_matrix[grid_id])):
                    demand = self.traffic_matrix[grid_id][nb_grid]
                    if isinstance(demand, (int, float, np.integer, np.floating)):
                        demand = int(demand)
                    else:
                        demand = 0
                    if demand <= 0:
                        continue
                else:
                    continue

                nb_sats = grid_sats[nb_grid]
                best = self._find_closest_pair(
                    sat_list, nb_sats, pos_cache, used_pairs,
                    max_links=min(demand, 3)
                )
                for s1, s2, delay in best:
                    pair = (min(s1, s2), max(s1, s2))
                    if pair not in used_pairs:
                        used_pairs.add(pair)
                        isls.append((s1, s2, delay))

        # 2) Intra-domain ring: 同一网格内卫星连环
        for grid_id, sat_list in grid_sats.items():
            if len(sat_list) < 2:
                continue
            for i in range(len(sat_list)):
                s1 = sat_list[i]
                s2 = sat_list[(i + 1) % len(sat_list)]
                pair = (min(s1, s2), max(s1, s2))
                if pair not in used_pairs:
                    p1 = pos_cache.get(s1)
                    p2 = pos_cache.get(s2)
                    if p1 and p2:
                        dist = self._cart_dist(p1, p2)
                        used_pairs.add(pair)
                        isls.append((s1, s2, delay_from_distance(dist)))

        return isls

    def _find_closest_pair(self, sats_a, sats_b, pos_cache, used_pairs, max_links=1):
        """从两组卫星中找距离最近的可见卫星对"""
        candidates = []
        for sa in sats_a:
            pa = pos_cache.get(sa)
            if not pa:
                continue
            ha = self.sat_params[sa]["height"]
            for sb in sats_b:
                if sa == sb:
                    continue
                pair = (min(sa, sb), max(sa, sb))
                if pair in used_pairs:
                    continue
                pb = pos_cache.get(sb)
                if not pb:
                    continue
                dist = self._cart_dist(pa, pb)
                hb = self.sat_params[sb]["height"]
                if dist <= self._max_isl_distance(ha, hb):
                    candidates.append((sa, sb, delay_from_distance(dist)))
        # 只需 min 时跳过排序
        if max_links == 1 and candidates:
            return [min(candidates, key=lambda x: x[2])]
        candidates.sort(key=lambda x: x[2])
        return candidates[:max_links]

    def compute_ground_links(self, timestamp: int, pos_cache: Dict[int, tuple] = None
                             ) -> List[Tuple[str, int, float]]:
        """为每个地面站找到最近的可见卫星"""
        if pos_cache is None:
            pos_cache = self._build_pos_cache(timestamp)
        links = []
        for gs in self.ground_stations:
            gs_lat = math.radians(gs["lat"])
            gs_lon = math.radians(gs["lon"])
            gs_cart = geodetic_to_cartesian(gs_lat, gs_lon, 0)
            best_sat = None
            best_dist = float('inf')
            for sat_id in self.active_sat_ids:
                p = pos_cache.get(sat_id)
                if not p:
                    continue
                dist = self._cart_dist(gs_cart, p)
                h = self.sat_params[sat_id]["height"]
                # 简化可视性: 仰角 > 25°
                max_gs_dist = (R_EARTH + h) * math.cos(math.radians(25))
                if dist < max_gs_dist and dist < best_dist:
                    best_dist = dist
                    best_sat = sat_id
            if best_sat is not None:
                links.append((gs["name"], best_sat, delay_from_distance(best_dist)))
        return links

    def get_topology(self, timestamp: int) -> dict:
        """
        获取某时间步的完整拓扑:
          satellites: {sat_id: position_info}
          isls: [(sat1, sat2, delay_ms)]
          ground_links: [(gs_name, sat_id, delay_ms)]
        """
        # 构建一次位置缓存, 所有子函数共享
        pos_cache = self._build_pos_cache(timestamp)

        satellites = {}
        for sid, cart in pos_cache.items():
            lonlat = self._get_sat_lonlat(sid, timestamp)
            if lonlat:
                lon, lat = lonlat
                h = self.sat_params[sid]["height"]
                satellites[sid] = {"lat": lat, "lon": lon, "height": h, "cartesian": cart}

        isls = self.compute_isls(timestamp, pos_cache)
        glinks = self.compute_ground_links(timestamp, pos_cache)

        return {
            "satellites": satellites,
            "isls": isls,
            "ground_links": glinks,
        }

    def compute_topology_diff(self, old_isls, new_isls):
        """
        计算两个时间步之间的 ISL 差异:
          add: 新增的链路
          remove: 删除的链路
          update: 保留但延迟变化的链路
        """
        old_map = {(min(a, b), max(a, b)): d for a, b, d in old_isls}
        new_map = {(min(a, b), max(a, b)): d for a, b, d in new_isls}

        old_keys = set(old_map.keys())
        new_keys = set(new_map.keys())

        add = [(k[0], k[1], new_map[k]) for k in new_keys - old_keys]
        remove = [(k[0], k[1]) for k in old_keys - new_keys]
        update = [(k[0], k[1], new_map[k]) for k in old_keys & new_keys
                  if abs(old_map[k] - new_map[k]) > 0.01]

        return {"add": add, "remove": remove, "update": update}
