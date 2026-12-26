"""迷津（坠入深渊）色点检测层 —— 从 kdg 的 color_points.json + color_matcher.cpp 移植。

数据来源：kdg 的 color_points.json（70 个目标，
基准分辨率 1280x720）。每个目标 = 锚点颜色 + 若干 (dx, dy, 颜色) 偏移点；
在 ROI 内先找锚点候选，再逐偏移过滤；容差 = (1 - threshold) * 255。

与 kdg 的差异（分辨率由任务层强制 1280x720，缩放系数恒为 1，坐标即 kdg 原值；
保留缩放代码仅为兜底，正常路径行为与 kdg 完全一致）：
1. 通道顺序：dnaga/ok 帧为 BGR（ok.util.color.color_range_to_bound 同款），
   JSON 的 #RRGGBB 在此转成 (B, G, R)。
2. 实现：锚点与偏移点均用 cv2.inRange 单阈值掩码（SIMD，等价于逐通道
   |p-c| ≤ tol），偏移过滤用掩码位移 AND（kdg 的候选压缩语义：偏移点越界
   或不匹配 → 该候选被丢弃）；偏移掩码只在单次 find/find_any 调用内缓存
   （跨帧复用是错的——帧内容变了掩码必须重算）。
"""
import json
import os

import cv2
import numpy as np

BASE_W = 1280
BASE_H = 720

DEFAULT_JSON = os.path.normpath(os.path.join(
    os.path.dirname(__file__), '..', '..', 'mod', 'abyss', 'color_points.json'))

# 全屏 ROI（kdg kDefaultRegion）
FULL_ROI = (0, 0, BASE_W, BASE_H)


def _hex_to_bgr(value):
    v = value.strip().lstrip('#')
    if len(v) != 6:
        raise ValueError(f'颜色必须是 6 位十六进制 RGB: {value}')
    r = int(v[0:2], 16)
    g = int(v[2:4], 16)
    b = int(v[4:6], 16)
    return (b, g, r)


def _parse_offsets(value):
    """解析 "dx|dy|#RRGGBB, ..." → [(dx, dy, (b,g,r)), ...]"""
    out = []
    if not value:
        return out
    for item in value.split(','):
        item = item.strip()
        if not item:
            continue
        xs, ys, color = item.split('|')
        out.append((int(xs), int(ys), _hex_to_bgr(color)))
    return out


def _color_mask(img, bgr, tol):
    """逐通道 |p-c| ≤ tol 的掩码（cv2.inRange，边界裁剪等价）。uint8 输出 0/255。"""
    h, w = img.shape[:2]
    lower = np.array([max(0, c - tol) for c in bgr], dtype=np.uint8)
    upper = np.array([min(255, c + tol) for c in bgr], dtype=np.uint8)
    return cv2.inRange(img, lower, upper)


def _shift_and(base, mask, dy, dx):
    """base[y,x] &= mask[y+dy, x+dx]（越界处置 False，对应 kdg 的丢弃语义）。

    base/mask 均为 uint8 0/255；原地更新 base。
    """
    h, w = base.shape[:2]
    # 目标行范围（base 侧）
    y0d, y1d = max(0, -dy), min(h, h - dy)
    x0d, x1d = max(0, -dx), min(w, w - dx)
    if y0d >= y1d or x0d >= x1d:
        base[:] = 0
        return
    y0s, y1s = y0d + dy, y1d + dy
    x0s, x1s = x0d + dx, x1d + dx
    region = base[y0d:y1d, x0d:x1d]
    np.bitwise_and(region, mask[y0s:y1s, x0s:x1s], out=region)
    # 越界行/列清零（候选丢弃）
    base[:y0d, :] = 0
    base[y1d:, :] = 0
    base[:, :x0d] = 0
    base[:, x1d:] = 0


class AbyssPoints:
    """色点目标表 + 帧内批量匹配。"""

    def __init__(self, json_path=None):
        path = json_path or DEFAULT_JSON
        with open(path, 'r', encoding='utf-8') as f:
            raw = json.load(f).get('targets', {})
        self.targets = {}
        for name, cfg in raw.items():
            threshold = float(cfg.get('threshold', 0.7))
            offsets = _parse_offsets(cfg.get('offset_colors', ''))
            oxs = [o[0] for o in offsets] or [0]
            oys = [o[1] for o in offsets] or [0]
            self.targets[name] = {
                'anchor': _hex_to_bgr(cfg.get('anchor_color', '#000000')),
                'tolerance': int((1.0 - threshold) * 255),
                'offsets': offsets,
                'center': ((min(oxs) + max(oxs)) / 2.0, (min(oys) + max(oys)) / 2.0),
            }

    # ------------------------------------------------------------------
    # 缩放
    # ------------------------------------------------------------------
    def scale_of(self, frame):
        return frame.shape[1] / BASE_W, frame.shape[0] / BASE_H

    def scale_roi(self, frame, roi):
        """1280x720 基准 ROI (x,y,w,h) → 帧坐标 (x0,y0,x1,y1)，裁到帧边界内。"""
        sx, sy = self.scale_of(frame)
        x0 = max(0, int(round(roi[0] * sx)))
        y0 = max(0, int(round(roi[1] * sy)))
        x1 = min(frame.shape[1], int(round((roi[0] + roi[2]) * sx)))
        y1 = min(frame.shape[0], int(round((roi[1] + roi[3]) * sy)))
        return x0, y0, x1, y1

    def scale_point(self, frame, x, y):
        sx, sy = self.scale_of(frame)
        return int(round(x * sx)), int(round(y * sy))

    # ------------------------------------------------------------------
    # 匹配
    # ------------------------------------------------------------------
    def _match_one(self, frame, td, roi, reverse, mask_cache):
        """单目标匹配（kdg match_one 语义）。返回帧坐标 (x, y) 或 None。

        x, y = 锚点命中位置 + 偏移中心（kdg: res = anchor + center）。
        mask_cache: (颜色, tol) → 掩码，仅在单次 find/find_any 内有效。
        """
        x0, y0, x1, y1 = roi
        if x1 <= x0 or y1 <= y0:
            return None
        sx, sy = self.scale_of(frame)

        img = frame[y0:y1, x0:x1, :3]
        if img.shape[0] <= 0 or img.shape[1] <= 0:
            return None
        tol = td['tolerance']

        # 1. 锚点掩码
        base = _color_mask(img, td['anchor'], tol)
        if not base.any():
            return None

        # 2. 逐偏移位移 AND
        for dx, dy, color in td['offsets']:
            if not base.any():
                return None
            dxi = int(round(dx * sx))
            dyi = int(round(dy * sy))
            key = (color, tol)
            omask = mask_cache.get(key)
            if omask is None or omask.shape[:2] != base.shape[:2]:
                omask = _color_mask(img, color, tol)
                mask_cache[key] = omask
            _shift_and(base, omask, dyi, dxi)

        ys, xs = np.nonzero(base)
        if ys.size == 0:
            return None
        idx = ys.size - 1 if reverse else 0
        ax = int(xs[idx]) + x0
        ay = int(ys[idx]) + y0
        cx, cy = td['center']
        return ax + int(round(cx * sx)), ay + int(round(cy * sy))

    def find(self, frame, name, roi=None, reverse=False):
        """找单个目标。roi 为 1280x720 基准 (x,y,w,h)；None = 全屏。
        返回 (matched, x, y)。"""
        td = self.targets.get(name)
        if td is None or frame is None or frame.size == 0:
            return False, -1, -1
        if roi is None:
            roi = FULL_ROI
        r = self._match_one(frame, td, self.scale_roi(frame, roi), reverse, {})
        if r is None:
            return False, -1, -1
        return True, r[0], r[1]

    def find_any(self, frame, names, roi=None, reverse=False):
        """批量找多个目标（kdg find_colors 语义，共享一次 ROI 裁剪与颜色掩码缓存）。
        返回 {name: (matched, x, y)}。"""
        if frame is None or frame.size == 0:
            return {n: (False, -1, -1) for n in names}
        if roi is None:
            roi = FULL_ROI
        scaled_roi = self.scale_roi(frame, roi)
        mask_cache = {}
        out = {}
        for n in names:
            td = self.targets.get(n)
            if td is None:
                out[n] = (False, -1, -1)
                continue
            r = self._match_one(frame, td, scaled_roi, reverse, mask_cache)
            out[n] = (False, -1, -1) if r is None else (True, r[0], r[1])
        return out

    def find_first(self, frame, names, roi=None, reverse=False):
        """按 names 顺序找第一个命中的目标。返回 (name, x, y) 或 (None, -1, -1)。"""
        results = self.find_any(frame, names, roi=roi, reverse=reverse)
        for n in names:
            m, x, y = results.get(n, (False, -1, -1))
            if m:
                return n, x, y
        return None, -1, -1
