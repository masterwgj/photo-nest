#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
照片拼版打印工具 PhotoNest
==========================
将导入的照片自动缩放到 4R/5R/6R 等常用冲印规格，拼接排布到 A4/A3 纸张上，
导出 PDF 后即可用打印机整页打印，沿裁切线剪切即得照片。

特性：
  * 常用冲印规格：1寸/2寸/3R/4R/5R/6R/8R/A6/A5，支持自定义毫米尺寸
  * 自动按照片长宽比识别规格，也可逐张指定
  * 排版方式：按规格分组（每页一种规格，整齐好裁）/ 混合满排（省纸）
  * 裁剪方式：充满裁剪（无白边）/ 留白适配（不裁剪内容）
  * 出血、页边距、照片间距、裁切角标/边框线，方便裁切
  * 色彩管理：基于 ICC 色彩配置文件的 CMYK 转换（ISO Coated v2 /
    PSO Coated v3 / JapanColor 等），支持渲染意图与黑点补偿
  * 导出标准 PDF（RGB 或 DeviceCMYK），72–1200 DPI
  * Windows 直接打印：纸盘 / 纸张类型 / 双面 / 黑白，最高 1200 DPI

用法：
  python3 photo_nest.py            # 启动图形界面
  python3 photo_nest.py --cli 添加文件夹路径 --out 拼版.pdf --size 4R --paper A3
  python3 photo_nest.py --selftest # 运行自检（生成示例并导出测试 PDF）

依赖：Python3 + Pillow（sudo apt install python3-pil python3-tk）
      CMYK 配置文件推荐：sudo apt install icc-profiles
"""

import argparse
import base64
import glob
import io
import json
import math
import os
import queue
import subprocess
import sys
import threading
import traceback
from datetime import datetime

from PIL import Image, ImageCms, ImageDraw, ImageOps

# Windows 控制台默认 GBK：无法编码的字符（如 ⚠）用 ? 代替，避免打印警告时崩溃
for _stream in (sys.stdout, sys.stderr):
    if _stream is not None:
        try:
            _stream.reconfigure(errors="replace")
        except Exception:
            pass

# ----------------------------------------------------------------------------
# 常量定义
# ----------------------------------------------------------------------------

APP_TITLE = "照片拼版打印工具 PhotoNest"
UI_FONT = (("Microsoft YaHei UI", 12) if sys.platform == "win32"
           else ("sans", 12))
CONFIG_PATH = os.path.expanduser("~/.config/photonest.json")

# 色彩管理：LittleCMS 的“黑点补偿”标志位（Pillow 7 无 Flags 枚举，直接传数值）
CMS_BLACKPOINTCOMPENSATION = 0x2000
# 渲染意图：0=感性(Perceptual) 1=相对比色(Relative Colorimetric)
#           2=饱和度(Saturation)  3=绝对比色(Absolute Colorimetric)
INTENT_NAMES = {0: "感性（整体协调，适合摄影照片）",
                1: "相对比色（色准优先，推荐）",
                2: "饱和度（鲜艳优先）",
                3: "绝对比色（打样比对用）"}

# 常用冲印规格（竖版 毫米）
PRINT_SPECS = [
    {"id": "1in",   "name": "1寸证件照",  "w": 25,  "h": 35},
    {"id": "2in",   "name": "2寸证件照",  "w": 35,  "h": 49},
    {"id": "s2in",  "name": "小2寸",      "w": 33,  "h": 48},
    {"id": "3R",    "name": "3R / 5寸",   "w": 89,  "h": 127},
    {"id": "4R",    "name": "4R / 6寸",   "w": 102, "h": 152},
    {"id": "5R",    "name": "5R / 7寸",   "w": 127, "h": 178},
    {"id": "6R",    "name": "6R / 8寸",   "w": 152, "h": 203},
    {"id": "8R",    "name": "8R / 10寸",  "w": 203, "h": 254},
    {"id": "A6",    "name": "A6",         "w": 105, "h": 148},
    {"id": "A5",    "name": "A5",         "w": 148, "h": 210},
]
SPEC_BY_ID = {s["id"]: s for s in PRINT_SPECS}
SPEC_IDS = [s["id"] for s in PRINT_SPECS]
# “自动”识别时若两种规格长宽比相同，优先更常用的那种
AUTO_PREFER = {"3R": "4R"}

# 常用纸张（竖版 毫米）
PAPERS = [
    {"id": "A4",      "name": "A4 (210×297mm)",       "w": 210, "h": 297},
    {"id": "A3",      "name": "A3 (297×420mm)",       "w": 297, "h": 420},
    {"id": "A3+",     "name": "A3+ (329×483mm)",      "w": 329, "h": 483},
    {"id": "Letter",  "name": "Letter (216×279mm)",   "w": 216, "h": 279},
]
PAPER_BY_ID = {p["id"]: p for p in PAPERS}

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".webp"}


def mm_to_pt(v):
    return v * 72.0 / 25.4


def mm_to_px(v, dpi):
    return int(round(v * dpi / 25.4))


# ----------------------------------------------------------------------------
# ICC 色彩配置文件查找
# ----------------------------------------------------------------------------

CMYK_HINTS = ("cmyk", "coated", "uncoated", "pso", "swop", "gracol",
              "japan", "xcmky", "web", "newspaper", "iso")


def _bundle_dir():
    """程序资源目录（兼容 PyInstaller 单文件打包）"""
    if getattr(sys, "frozen", False):
        return getattr(sys, "_MEIPASS",
                       os.path.dirname(os.path.abspath(sys.executable)))
    return os.path.dirname(os.path.abspath(__file__))


def open_path(path):
    """用系统默认程序打开文件（Windows / macOS / Linux）"""
    try:
        if sys.platform == "win32":
            os.startfile(path)  # noqa: 仅 Windows 提供
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception:
        pass


def find_icc_profiles():
    """搜索系统与软件目录下的 CMYK 输出配置文件，按推荐程度排序。
    返回 [(显示名, 路径)]"""
    roots = []
    roots.append(os.path.join(_bundle_dir(), "profiles"))
    if sys.platform == "win32":
        roots.append(os.path.join(os.environ.get("WINDIR", r"C:\Windows"),
                                  "System32", "spool", "drivers", "color"))
    for root in ("/usr/share/color/icc", "/usr/local/share/color/icc",
                 os.path.expanduser("~/.local/share/color/icc"),
                 os.path.expanduser("~/.color/icc")):
        if os.path.isdir(root):
            roots.append(root)
    found = {}
    for root in roots:
        for dirpath, _dirs, files in os.walk(root):
            for fn in files:
                if fn.lower().endswith((".icc", ".icm")):
                    stem = os.path.splitext(fn)[0]
                    if any(h in stem.lower() for h in CMYK_HINTS):
                        found.setdefault(stem, os.path.join(dirpath, fn))
    # 推荐顺序：国内印刷行业最常用的 ISO Coated v2 / PSO v3 / 日本 / 新闻纸
    priority = ["ISOcoated_v2_300_eci", "PSOcoated_v3", "ISOcoated_v2_eci",
                "JapanColor2011Coated", "ISOcoated", "SWOP2006_Coated5v2",
                "PSO_Uncoated_ISO12647_eci", "ISOuncoated", "default_cmyk"]
    ordered = []
    for want in priority:
        for stem, path in sorted(found.items()):
            if want.lower() in stem.lower() and (stem, path) not in ordered:
                ordered.append((stem, path))
    for stem, path in sorted(found.items()):
        if (stem, path) not in ordered:
            ordered.append((stem, path))
    return ordered


# ----------------------------------------------------------------------------
# 照片条目
# ----------------------------------------------------------------------------

class PhotoItem:
    """一张待打印照片：源文件 + 用户设置（规格/份数/旋转/裁剪方式）"""

    def __init__(self, path):
        self.path = path
        self.name = os.path.basename(path)
        self.spec_id = None       # None=自动识别；"orig"=原尺寸；否则为规格 id
        self.copies = 1
        self.rot = "auto"         # auto / 0 / 90
        self.fit = None           # None=跟随全局；"cover" / "contain"
        self.error = None
        self._src_size = None     # (宽, 高) 已按 EXIF 转正

    # ---- 图像载入 ----
    def source_size(self):
        if self._src_size is None:
            try:
                with Image.open(self.path) as im:
                    w, h = im.size
                    try:
                        o = im.getexif().get(274, 1)     # EXIF 方向
                    except Exception:
                        o = 1
                    if o in (5, 6, 7, 8):                # 需旋转 → 宽高互换
                        w, h = h, w
                    self._src_size = (w, h)
            except Exception as e:
                self.error = "无法打开：%s" % e
                self._src_size = (0, 0)
        return self._src_size

    def load_image(self):
        """完整解码并按 EXIF 转正，返回 RGB 图像"""
        im = Image.open(self.path)
        im = ImageOps.exif_transpose(im)
        return im.convert("RGB")

    def load_thumb(self, size=200):
        with Image.open(self.path) as im:
            im.draft("RGB", (size * 3, size * 3))
            im = ImageOps.exif_transpose(im)
            return ImageOps.fit(im.convert("RGB"), (size, size),
                                Image.LANCZOS)

    # ---- 规格识别 ----
    def resolve_spec(self):
        """返回 (spec_id, 宽mm, 高mm)，竖版"""
        sid = self.spec_id
        if sid is None:
            sid = self.auto_detect()
        if sid == "orig":
            pw, ph = self.source_size()
            w, h = pw * 25.4 / 300.0, ph * 25.4 / 300.0   # 名义 300DPI
            return "orig", max(w, h), min(w, h)
        s = SPEC_BY_ID.get(sid, SPEC_BY_ID["4R"])
        return s["id"], float(s["w"]), float(s["h"])

    def auto_detect(self):
        pw, ph = self.source_size()
        if pw <= 0 or ph <= 0:
            return "4R"
        a_src = max(pw, ph) / float(min(pw, ph))
        best, best_diff = "orig", None
        for s in PRINT_SPECS:
            a_spec = max(s["w"], s["h"]) / float(min(s["w"], s["h"]))
            diff = abs(a_spec - a_src) / a_src
            if best_diff is None or diff < best_diff - 1e-9:
                cand = AUTO_PREFER.get(s["id"], s["id"]) \
                    if abs(a_spec - 1.5) < 1e-6 else s["id"]
                best, best_diff = cand, diff
        if best_diff is not None and best_diff <= 0.12:
            return best
        return "orig"

    # ---- 质量评估 ----
    def quality_status(self, box_w, box_h):
        """估算有效 DPI：box 为竖版目标尺寸（毫米，不含出血）"""
        pw, ph = self.source_size()
        if pw <= 0:
            return "无法读取", True
        # 充满裁剪后，照片较长边对应盒子较长边
        src_long = max(pw, ph)
        box_long = max(box_w, box_h)
        eff = src_long / (box_long / 25.4)
        if eff >= 240:
            return "✓ 清晰 %.0fdpi" % eff, False
        if eff >= 150:
            return "△ 尚可 %.0fdpi" % eff, False
        return "⚠ 放大%.1fx" % (240.0 / max(eff, 1)), True

    def spec_label(self):
        sid = self.spec_id
        if sid is None:
            detected = self.auto_detect()
            return "自动→" + ("原尺寸" if detected == "orig"
                              else SPEC_BY_ID[detected]["name"])
        if sid == "orig":
            return "原尺寸"
        return SPEC_BY_ID[sid]["name"]


# ----------------------------------------------------------------------------
# 排版引擎（所有坐标均为毫米，y 向下）
# ----------------------------------------------------------------------------

class Placement:
    __slots__ = ("x", "y", "w", "h", "rot", "item", "trim_w", "trim_h", "bleed")

    def __init__(self, x, y, w, h, rot, item, trim_w, trim_h, bleed):
        self.x, self.y = x, y            # 左上角（含出血的渲染盒）
        self.w, self.h = w, h
        self.rot = rot                   # 照片是否旋转 90°
        self.item = item
        self.trim_w, self.trim_h = trim_w, trim_h   # 裁切成品尺寸
        self.bleed = bleed


def _box_for(item, fit, bleed):
    """单个条目的渲染盒（毫米）。cover 模式含出血；contain 模式不出血"""
    _sid, w, h = item.resolve_spec()
    if fit == "contain":
        return w, h                  # 留白模式不出血
    return w + 2 * bleed, h + 2 * bleed


def _trim_of(box_w, box_h, fit, bleed):
    """成品裁切尺寸：随盒子方向同步（修复旋转后裁切线错位）"""
    if fit == "contain":
        return box_w, box_h
    return box_w - 2 * bleed, box_h - 2 * bleed


def _needs_rot(item, box_w, box_h):
    pw, ph = item.source_size()
    if pw <= 0:
        return False
    if item.rot == "0":
        return False
    if item.rot == "90":
        return True
    return (pw > ph) != (box_w > box_h) and pw != ph


def layout_grouped(items, paper_w, paper_h, margin, gap, bleed, fit, warnings):
    """按规格分组：每种规格独立成页（网格居中），返回 [页][Placement]"""
    usable_w = paper_w - 2 * margin
    usable_h = paper_h - 2 * margin
    if usable_w <= 10 or usable_h <= 10:
        raise ValueError("页边距过大，可打印区域不足")

    groups = {}   # (spec_id, box_w, box_h) -> (box_w, box_h, [items])
    order = []
    for it in items:
        bw, bh = _box_for(it, fit, bleed)
        sid = it.spec_id if it.spec_id else it.auto_detect()
        key = (sid, round(bw, 1), round(bh, 1))
        if key not in groups:
            groups[key] = (bw, bh, [])
            order.append(key)
        groups[key][2].append(it)

    def area_of(key):
        bw, bh = groups[key][0], groups[key][1]
        return bw * bh

    pages = []
    for key in sorted(order, key=area_of, reverse=True):
        bw, bh, members = groups[key]
        # 该组总份数
        copies = []
        for it in members:
            copies.extend([it] * max(1, int(it.copies)))
        total = len(copies)

        # 两种摆放方向：横放需显著提高单页数量才切换（保持规格习惯方向）
        c1 = int((usable_w + gap) // (bw + gap)) * int((usable_h + gap) // (bh + gap))
        c2 = int((usable_w + gap) // (bh + gap)) * int((usable_h + gap) // (bw + gap))
        if c2 > c1 and c2 * 5 >= c1 * 6:      # 至少多 20% 才横放
            bw, bh = bh, bw                   # 盒子横放（照片随之旋转）
        per_sheet = int((usable_w + gap) // (bw + gap)) * \
                    int((usable_h + gap) // (bh + gap))
        cols = int((usable_w + gap) // (bw + gap))
        rows = int((usable_h + gap) // (bh + gap))

        if per_sheet <= 0:
            # 单个都放不下：整体缩小到可打印区域
            scale = min(usable_w / bw, usable_h / bh)
            bw, bh = bw * scale, bh * scale
            tw, th = _trim_of(bw, bh, fit, bleed)
            warnings.append("规格「%s mm×%s mm」超出可打印区域，已缩小到 %.0f%%"
                            % (round(tw), round(th), scale * 100))
            cols, rows = 1, 1
            per_sheet = 1
        else:
            tw, th = _trim_of(bw, bh, fit, bleed)

        idx = 0
        while idx < total:
            cnt = min(per_sheet, total - idx)
            used_rows = (cnt + cols - 1) // cols
            grid_w = cols * bw + (cols - 1) * gap
            grid_h = used_rows * bh + (used_rows - 1) * gap
            x0 = margin + (usable_w - grid_w) / 2.0
            y0 = margin + (usable_h - grid_h) / 2.0
            page = []
            for k in range(cnt):
                r, c = divmod(k, cols)
                it = copies[idx + k]
                rot = _needs_rot(it, bw, bh)
                page.append(Placement(x0 + c * (bw + gap), y0 + r * (bh + gap),
                                      bw, bh, rot, it, tw, th, bleed))
            idx += cnt
            pages.append(page)
    return pages


def layout_mixed(items, paper_w, paper_h, margin, gap, bleed, fit, warnings):
    """混合满排：所有照片统一货架式装箱，尽量节省纸张"""
    usable_w = paper_w - 2 * margin
    usable_h = paper_h - 2 * margin
    if usable_w <= 10 or usable_h <= 10:
        raise ValueError("页边距过大，可打印区域不足")

    entries = []
    for it in items:
        bw, bh = _box_for(it, fit, bleed)
        for _ in range(max(1, int(it.copies))):
            entries.append((it, bw, bh))
    # 大的先放
    entries.sort(key=lambda e: max(e[1], e[2]) * e[1] * e[2], reverse=True)

    pages = []   # 每页 = [shelf]，shelf = {"y", "h", "used", "items"}
    for it, bw, bh in entries:
        # 需要旋转的照片（横图放竖盒）
        rot = _needs_rot(it, bw, bh)
        ebw, ebh = (bh, bw) if rot else (bw, bh)

        placed = None
        # 1) 尝试塞进已有货架
        for pi, page in enumerate(pages):
            for shelf in page:
                rw = usable_w - shelf["used"] - (gap if shelf["used"] > 0 else 0)
                if rw <= 1e-6:
                    continue
                if ebh <= shelf["h"] + 1e-6 and ebw <= rw + 1e-6:
                    placed = (pi, shelf, False)
                    break
                if ebw <= shelf["h"] + 1e-6 and ebh <= rw + 1e-6:
                    placed = (pi, shelf, True)
                    break
            if placed:
                break
        # 2) 在已有页开新货架（选高度更小的方向）
        if not placed:
            for pi, page in enumerate(pages):
                used_h = sum(s["h"] + gap for s in page) - gap if page else 0
                for cand_w, cand_h, cand_rot in ((ebw, ebh, False),
                                                 (ebh, ebw, True)):
                    if cand_w <= usable_w + 1e-6 and \
                       cand_h <= usable_h - used_h - gap + 1e-6:
                        shelf = {"y": used_h + gap, "h": cand_h, "used": 0,
                                 "items": []}
                        page.append(shelf)
                        placed = (pi, shelf, cand_rot)
                        break
                if placed:
                    break
        # 3) 新页（必要时旋转；两个方向都放不下则跳过并警告）
        if not placed:
            if ebw <= usable_w + 1e-6 and ebh <= usable_h + 1e-6:
                cand = (ebw, ebh, False)
            elif ebh <= usable_w + 1e-6 and ebw <= usable_h + 1e-6:
                cand = (ebh, ebw, True)
            else:
                warnings.append("照片 %s（%d×%d mm）超过可打印区域，已跳过"
                                % (it.name, round(bw), round(bh)))
                continue
            page = []
            pages.append(page)
            shelf = {"y": 0, "h": cand[1], "used": 0, "items": []}
            page.append(shelf)
            placed = (len(pages) - 1, shelf, cand[2])

        pi, shelf, rot2 = placed
        if rot2:
            ebw, ebh = ebh, ebw
            rot = not rot
        x = shelf["used"] + (gap if shelf["used"] > 0 else 0)
        shelf["used"] = x + ebw
        tw, th = _trim_of(ebw, ebh, fit, bleed)   # 裁切尺寸随盒子方向同步
        shelf["items"].append((x, ebw, ebh, rot, it, tw, th))

    pages_out = []
    for page in pages:
        total_h = sum(s["h"] + gap for s in page) - gap if page else 0
        y_off = margin + (usable_h - total_h) / 2.0
        out = []
        for shelf in page:
            block_w = shelf["used"] - gap if shelf["used"] > 0 else 0
            x_off = margin + (usable_w - block_w) / 2.0
            for x, bw2, bh2, rot, it, tw, th in shelf["items"]:
                out.append(Placement(x_off + x, y_off + shelf["y"],
                                     bw2, bh2, rot, it, tw, th, bleed))
        pages_out.append(out)
    return pages_out


# ----------------------------------------------------------------------------
# 标记线（毫米坐标，y 向下）
# ----------------------------------------------------------------------------

def _segments_intersect(a, b):
    return not (a[2] < b[0] or b[2] < a[0] or a[3] < b[1] or b[3] < a[1])


def mark_segments(placements, paper_w, paper_h, mark_len=3.0, mark_gap=0.6):
    """裁切角标：从成品四角向外延伸的短线，避让相邻照片"""
    segs = []
    boxes = [(p.x, p.y, p.x + p.w, p.y + p.h) for p in placements]
    for p in placements:
        b = p.bleed
        x1, y1 = p.x + b, p.y + b                    # 裁切矩形（左上）
        x2, y2 = x1 + p.trim_w, y1 + p.trim_h
        off = b + mark_gap
        corners = [(x1, y1, -1, -1), (x2, y1, 1, -1),
                   (x1, y2, -1, 1), (x2, y2, 1, 1)]
        for cx, cy, dx, dy in corners:
            # 水平段
            sx1, sx2 = (cx - off - mark_len, cx - off) if dx < 0 \
                else (cx + off, cx + off + mark_len)
            seg = (sx1, cy, sx2, cy)
            hit = any(_segments_intersect(seg, ob) for ob in boxes
                      if ob != (p.x, p.y, p.x + p.w, p.y + p.h))
            if not hit and 0 <= seg[0] and seg[2] <= paper_w:
                segs.append(seg)
            # 垂直段
            sy1, sy2 = (cy - off - mark_len, cy - off) if dy < 0 \
                else (cy + off, cy + off + mark_len)
            seg = (cx, sy1, cx, sy2)
            hit = any(_segments_intersect(seg, ob) for ob in boxes
                      if ob != (p.x, p.y, p.x + p.w, p.y + p.h))
            if not hit and 0 <= seg[1] and seg[2] <= paper_h:
                segs.append(seg)
    return segs


def frame_rects(placements):
    """边框线：沿成品边缘的矩形描边"""
    rects = []
    for p in placements:
        b = p.bleed
        rects.append((p.x + b, p.y + b, p.trim_w, p.trim_h))
    return rects


# ----------------------------------------------------------------------------
# 页面渲染
# ----------------------------------------------------------------------------

def _prepare_photo(img, p, box_w_px, box_h_px, fit_mode):
    """旋转 + 裁剪/留白 + 缩放到目标像素尺寸"""
    if p.rot:
        img = img.transpose(Image.ROTATE_90)
    sw, sh = img.size
    if fit_mode == "contain":
        scale = min(box_w_px / sw, box_h_px / sh)
        nw, nh = max(1, int(round(sw * scale))), max(1, int(round(sh * scale)))
        small = img.resize((nw, nh), Image.LANCZOS)
        canvas = Image.new("RGB", (box_w_px, box_h_px), (255, 255, 255))
        canvas.paste(small, ((box_w_px - nw) // 2, (box_h_px - nh) // 2))
        return canvas
    # cover：充满裁剪
    tgt = box_w_px / float(box_h_px)
    src = sw / float(sh)
    if src > tgt:
        nw = int(round(sh * tgt))
        x0 = (sw - nw) // 2
        img = img.crop((x0, 0, x0 + nw, sh))
    elif src < tgt:
        nh = int(round(sw / tgt))
        y0 = (sh - nh) // 2
        img = img.crop((0, y0, sw, y0 + nh))
    return img.resize((box_w_px, box_h_px), Image.LANCZOS)


def render_page(page, paper_w, paper_h, dpi, fit_mode,
                marks_mode="none", cmyk_transform=None, progress=None):
    """渲染一页 → PIL 图像（RGB 或 CMYK）"""
    W_px = mm_to_px(paper_w, dpi)
    H_px = mm_to_px(paper_h, dpi)
    canvas = Image.new("RGB", (W_px, H_px), (255, 255, 255))

    # 按条目分组，同一张照片只解码一次
    by_item = {}
    for p in page:
        by_item.setdefault(id(p.item), (p.item, []))[1].append(p)

    done = 0
    for _key, (item, plist) in by_item.items():
        img = item.load_image()
        bufs = {}
        for p in plist:
            x0 = mm_to_px(p.x, dpi)
            y0 = mm_to_px(p.y, dpi)
            x1 = mm_to_px(p.x + p.w, dpi)
            y1 = mm_to_px(p.y + p.h, dpi)
            w_px, h_px = max(1, x1 - x0), max(1, y1 - y0)
            key = (p.rot, w_px, h_px)
            if key not in bufs:
                bufs[key] = _prepare_photo(img, p, w_px, h_px, fit_mode)
            canvas.paste(bufs[key], (x0, y0))
        done += len(plist)
        if progress:
            progress(done)
        img = bufs = None

    if cmyk_transform is not None:
        canvas = ImageCms.applyTransform(canvas, cmyk_transform)

    # 预览/打印时把标记线画进位图（导出 PDF 时用矢量线，不走这里）
    mark_px = max(1, int(round(dpi / 300.0)))
    if marks_mode == "corner":
        draw = ImageDraw.Draw(canvas)
        for (sx1, sy1, sx2, sy2) in mark_segments(page, paper_w, paper_h):
            draw.line([mm_to_px(sx1, dpi), mm_to_px(sy1, dpi),
                       mm_to_px(sx2, dpi), mm_to_px(sy2, dpi)],
                      fill=(120, 120, 120), width=mark_px)
    elif marks_mode == "frame":
        draw = ImageDraw.Draw(canvas)
        for (x, y, w, h) in frame_rects(page):
            draw.rectangle([mm_to_px(x, dpi), mm_to_px(y, dpi),
                            mm_to_px(x + w, dpi), mm_to_px(y + h, dpi)],
                           outline=(120, 120, 120), width=mark_px)
    return canvas


# ----------------------------------------------------------------------------
# PDF 写出（手工生成，不依赖第三方 PDF 库）
# ----------------------------------------------------------------------------

class PDFWriter:
    """生成每页一张 JPEG 的 PDF；支持 DeviceRGB / DeviceCMYK 与矢量裁切线"""

    def __init__(self):
        self.pages = []      # (page_dict, content_bytes, image_bytes)
        self.icc_path = None
        self.icc_name = ""
        self._buf = io.BytesIO()
        self._offsets = {}

    def set_output_intent(self, profile_path):
        """嵌入 ICC 输出意图（印刷厂/色彩管理软件按此配置渲染 CMYK）"""
        self.icc_path = profile_path
        self.icc_name = os.path.splitext(os.path.basename(profile_path))[0]

    def add_page(self, jpeg_bytes, px_w, px_h, colorspace,
                 paper_w_mm, paper_h_mm, segments_mm=(), rects_mm=()):
        pw_pt, ph_pt = mm_to_pt(paper_w_mm), mm_to_pt(paper_h_mm)
        # PDF 图像位于 1×1 单位空间，cm 矩阵直接缩放到整页尺寸
        a, d = pw_pt, ph_pt

        def Y(v_mm):   # 毫米 y 向下 → PDF pt y 向上
            return ph_pt - mm_to_pt(v_mm)

        cs = "/DeviceCMYK" if colorspace == "CMYK" else "/DeviceRGB"
        decode = ""
        if colorspace == "CMYK":
            # PIL 保存的 CMYK JPEG 为 Adobe 反转样本（APP14 transform=0），
            # PDF 中需用 Decode 数组还原，否则所有查看器都会显示反色
            decode = "/Decode [1 0 1 0 1 0 1 0] "
        ops = []
        ops.append("q %.3f 0 0 %.3f 0 0 cm /Im%d Do Q"
                   % (a, d, len(self.pages) + 1))
        if segments_mm or rects_mm:
            ops.append("q 0.22 w 0.25 G")     # 0.22pt 宽，25% 灰
            for (sx1, sy1, sx2, sy2) in segments_mm:
                ops.append("%.2f %.2f m %.2f %.2f l S"
                           % (mm_to_pt(sx1), Y(sy1), mm_to_pt(sx2), Y(sy2)))
            for (x, y, w, h) in rects_mm:
                ops.append("%.2f %.2f %.2f %.2f re S"
                           % (mm_to_pt(x), Y(y + h), mm_to_pt(w), mm_to_pt(h)))
            ops.append("Q")
        content = "\n".join(ops).encode("latin-1")
        self.pages.append((px_w, px_h, cs, jpeg_bytes, content,
                           paper_w_mm, paper_h_mm, decode))

    def _obj(self, num, body):
        self._offsets[num] = self._buf.tell()
        self._buf.write(("%d 0 obj\n" % num).encode("latin-1"))
        self._buf.write(body)
        self._buf.write(b"\nendobj\n")

    def _stream_obj(self, num, dict_extra, data):
        head = ("%d 0 obj\n<<%s/Length %d>>\nstream\n"
                % (num, dict_extra, len(data))).encode("latin-1")
        self._offsets[num] = self._buf.tell()
        self._buf.write(head)
        self._buf.write(data)
        self._buf.write(b"\nendstream\nendobj\n")

    def save(self, path):
        n_pages = len(self.pages)
        img_first = 3
        img_last = img_first + n_pages - 1
        cont_first = img_last + 1
        page_first = cont_first + n_pages
        total = page_first + n_pages - 1     # 最后一个页对象的编号

        self._buf.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        # 对象编号：1=Catalog 2=Pages 3..=图像/内容/页；ICC 输出意图放最后
        icc_obj = total + 1
        has_icc = self.icc_path and os.path.isfile(self.icc_path)
        catalog = b"<< /Type /Catalog /Pages 2 0 R >>"
        if has_icc:
            catalog = ("<< /Type /Catalog /Pages 2 0 R /OutputIntents "
                       "[<< /Type /OutputIntent /S /GTS_PDFX /RegistryName "
                       "(http://www.color.org) /OutputConditionIdentifier (%s) "
                       "/Info (%s) /DestOutputProfile %d 0 R >>] >>"
                       % (self.icc_name, self.icc_name, icc_obj)
                       ).encode("latin-1")
        self._obj(1, catalog)
        kids = " ".join("%d 0 R" % (page_first + i) for i in range(n_pages))
        self._obj(2, ("<< /Type /Pages /Kids [%s] /Count %d >>"
                      % (kids, n_pages)).encode("latin-1"))
        for i, (px_w, px_h, cs, jpeg, content, _pw, _ph, decode) \
                in enumerate(self.pages):
            self._stream_obj(img_first + i,
                             "/Type /XObject /Subtype /Image /Width %d "
                             "/Height %d /ColorSpace %s %s/BitsPerComponent 8 "
                             "/Filter /DCTDecode " % (px_w, px_h, cs, decode),
                             jpeg)
            self._stream_obj(cont_first + i, "", content)
            self._obj(page_first + i,
                      ("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %.2f %.2f] "
                       "/Resources << /XObject << /Im%d %d 0 R >> /ProcSet "
                       "[/PDF /ImageC] >> /Contents %d 0 R >>"
                       % (mm_to_pt(_pw), mm_to_pt(_ph), i + 1,
                          img_first + i, cont_first + i)).encode("latin-1"))
        if has_icc:
            with open(self.icc_path, "rb") as f:
                icc = f.read()
            self._stream_obj(icc_obj, "/N 4 ", icc)   # CMYK 输出设备 N=4
            total = icc_obj
        xref_pos = self._buf.tell()
        self._buf.write(("xref\n0 %d\n" % (total + 1)).encode("latin-1"))
        self._buf.write(b"0000000000 65535 f \n")
        for i in range(1, total + 1):
            self._buf.write(("%010d 00000 n \n" % self._offsets[i]).encode("latin-1"))
        self._buf.write(("trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n"
                         "%%%%EOF\n" % (total + 1, xref_pos)).encode("latin-1"))
        with open(path, "wb") as f:
            f.write(self._buf.getvalue())


# ----------------------------------------------------------------------------
# 导出任务
# ----------------------------------------------------------------------------

DEFAULTS = {
    "paper": "A4", "orientation": "portrait", "margin": 5.0, "gap": 3.0,
    "bleed": 0.0, "dpi": 300, "layout": "grouped", "fit": "cover",
    "marks": "corner", "color": "rgb", "profile": "", "intent": 1,
    "bpc": True, "quality": 92, "auto_open": True,
}


def build_transform(profile_path, intent=1, bpc=True):
    src = ImageCms.createProfile("sRGB")
    dst = ImageCms.getOpenProfile(profile_path)
    flags = CMS_BLACKPOINTCOMPENSATION if bpc else 0
    return ImageCms.buildTransform(src, dst, "RGB", "CMYK",
                                   renderingIntent=intent, flags=flags)


def prepare_layout(items, opts, progress_cb=None):
    """识别规格并排版。返回 (layout_items, pages, paper_w, paper_h, paper, warnings)"""
    warnings = []
    paper = PAPER_BY_ID[opts["paper"]]
    if opts["orientation"] == "landscape":
        paper_w, paper_h = paper["h"], paper["w"]
    else:
        paper_w, paper_h = paper["w"], paper["h"]

    layout_items = [it for it in items if it.source_size()[0] > 0]
    bad = [it for it in items if it.source_size()[0] == 0]
    if bad:
        warnings.append("跳过 %d 个无法读取的文件" % len(bad))
    if not layout_items:
        raise ValueError("没有可打印的照片")

    if progress_cb:
        progress_cb("analyze", 0, 1, "正在识别规格…")
    for it in layout_items:
        it.resolve_spec()

    if opts["layout"] == "mixed":
        pages = layout_mixed(layout_items, paper_w, paper_h, opts["margin"],
                             opts["gap"], opts["bleed"], opts["fit"], warnings)
    else:
        pages = layout_grouped(layout_items, paper_w, paper_h, opts["margin"],
                               opts["gap"], opts["bleed"], opts["fit"], warnings)

    # 放大检查
    for it in layout_items:
        for page in pages:
            for p in page:
                if p.item is it:
                    st, warn = it.quality_status(p.trim_w, p.trim_h)
                    if warn:
                        warnings.append("%s：打印质量不足（%s）" % (it.name, st))
                    break
            else:
                continue
            break

    return layout_items, pages, paper_w, paper_h, paper, warnings


def run_export(items, opts, progress_cb=None):
    """执行导出，返回 (输出路径, 统计信息)。线程安全（不碰任何 GUI）。"""
    (layout_items, pages, paper_w, paper_h,
     paper, warnings) = prepare_layout(items, opts, progress_cb)

    cmyk_xform = None
    profile_name = ""
    if opts["color"] == "cmyk":
        profile_path = opts.get("profile") or ""
        if not profile_path or not os.path.isfile(profile_path):
            profs = find_icc_profiles()
            if not profs:
                raise ValueError(
                    "未找到 CMYK 色彩配置文件（ICC）。\n"
                    "请安装：sudo apt install icc-profiles\n"
                    "或在界面中手动指定配置文件。")
            profile_path = profs[0][1]
        profile_name = os.path.splitext(os.path.basename(profile_path))[0]
        if progress_cb:
            progress_cb("icc", 0, 1, "构建 ICC 色彩转换（%s）…" % profile_name)
        cmyk_xform = build_transform(profile_path, opts["intent"], opts["bpc"])

    out_path = opts["out_path"]
    writer = PDFWriter()
    if cmyk_xform is not None and profile_path and os.path.isfile(profile_path):
        writer.set_output_intent(profile_path)   # 嵌入 ICC 输出意图
    n = len(pages)
    for i, page in enumerate(pages):
        if progress_cb:
            progress_cb("render", i, n, "渲染第 %d / %d 页…" % (i + 1, n))
        img = render_page(page, paper_w, paper_h, opts["dpi"], opts["fit"],
                          marks_mode="none", cmyk_transform=cmyk_xform)
        if progress_cb:
            progress_cb("render", i + 1, n, "编码第 %d / %d 页…" % (i + 1, n))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=opts["quality"], subsampling=0)
        writer.add_page(buf.getvalue(), img.size[0], img.size[1],
                        "CMYK" if cmyk_xform else "RGB",
                        paper_w, paper_h,
                        mark_segments(page, paper_w, paper_h)
                        if opts["marks"] == "corner" else (),
                        frame_rects(page)
                        if opts["marks"] == "frame" else ())
        img = buf = None

    if progress_cb:
        progress_cb("save", 0, 1, "写入 PDF…")
    writer.save(out_path)

    stats = {
        "pages": n, "paper": "%s %s" % (paper["name"],
                                        "横版" if opts["orientation"] == "landscape" else "竖版"),
        "dpi": opts["dpi"], "cmyk": profile_name,
        "photos": sum(max(1, int(it.copies)) for it in layout_items),
        "warnings": warnings,
        "placements": sum(len(p) for p in pages),
    }
    return out_path, stats


# ----------------------------------------------------------------------------
# Windows 直接打印（GDI，支持 150–1200 DPI）
# ----------------------------------------------------------------------------

_WIN32_API = {}
_PRINTER_OPTIONS = {}


def _aligned_print_dpi(paper_w_mm, dpi):
    """把渲染宽度对齐到 4 像素，24 位 DIB 行宽无需再补白。"""
    w = max(1, mm_to_px(paper_w_mm, dpi))
    aligned = (w + 3) // 4 * 4
    return dpi * aligned / float(w)


def _win32_api():
    """惰性构建 Windows 打印 API 与结构体。"""
    if _WIN32_API:
        return _WIN32_API
    import ctypes
    from ctypes import wintypes as wt

    class PRINTER_INFO_4W(ctypes.Structure):
        _fields_ = [("pPrinterName", wt.LPWSTR),
                    ("pServerName", wt.LPWSTR),
                    ("Attributes", wt.DWORD)]

    class _DMA(ctypes.Structure):
        _fields_ = [("dmOrientation", wt.SHORT), ("dmPaperSize", wt.SHORT),
                    ("dmPaperLength", wt.SHORT), ("dmPaperWidth", wt.SHORT),
                    ("dmScale", wt.SHORT), ("dmCopies", wt.SHORT),
                    ("dmDefaultSource", wt.SHORT), ("dmPrintQuality", wt.SHORT)]

    class _DMB(ctypes.Structure):
        _fields_ = [("dmPosition", wt.POINT),
                    ("dmDisplayOrientation", wt.DWORD),
                    ("dmDisplayFixedOutput", wt.DWORD)]

    class _DMU(ctypes.Union):
        _fields_ = [("a", _DMA), ("b", _DMB)]

    class DEVMODEW(ctypes.Structure):
        _fields_ = [
            ("dmDeviceName", wt.WCHAR * 32),
            ("dmSpecVersion", wt.WORD), ("dmDriverVersion", wt.WORD),
            ("dmSize", wt.WORD), ("dmDriverExtra", wt.WORD),
            ("dmFields", wt.DWORD), ("u", _DMU),
            ("dmColor", wt.SHORT), ("dmDuplex", wt.SHORT),
            ("dmYResolution", wt.SHORT), ("dmTTOption", wt.SHORT),
            ("dmCollate", wt.SHORT), ("dmFormName", wt.WCHAR * 32),
            ("dmLogPixels", wt.WORD), ("dmBitsPerPel", wt.DWORD),
            ("dmPelsWidth", wt.DWORD), ("dmPelsHeight", wt.DWORD),
            ("dmDisplayFlags", wt.DWORD), ("dmDisplayFrequency", wt.DWORD),
            ("dmICMMethod", wt.DWORD), ("dmICMIntent", wt.DWORD),
            ("dmMediaType", wt.DWORD), ("dmDitherType", wt.DWORD),
            ("dmReserved1", wt.DWORD), ("dmReserved2", wt.DWORD),
            ("dmPanningWidth", wt.DWORD), ("dmPanningHeight", wt.DWORD),
        ]

    class DOCINFOW(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_int), ("lpszDocName", wt.LPCWSTR),
                    ("lpszOutput", wt.LPCWSTR), ("lpszDatatype", wt.LPCWSTR),
                    ("fwType", wt.DWORD)]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG),
                    ("biHeight", wt.LONG), ("biPlanes", wt.WORD),
                    ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                    ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
                    ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                    ("biClrImportant", wt.DWORD)]

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]

    winspool = ctypes.WinDLL("winspool.drv", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

    winspool.OpenPrinterW.argtypes = [wt.LPCWSTR, ctypes.POINTER(wt.HANDLE),
                                      ctypes.c_void_p]
    winspool.OpenPrinterW.restype = wt.BOOL
    winspool.ClosePrinter.argtypes = [wt.HANDLE]
    winspool.ClosePrinter.restype = wt.BOOL
    winspool.DocumentPropertiesW.argtypes = [
        wt.HWND, wt.HANDLE, wt.LPCWSTR, ctypes.POINTER(DEVMODEW),
        ctypes.POINTER(DEVMODEW), wt.DWORD]
    winspool.DocumentPropertiesW.restype = wt.LONG
    winspool.EnumPrintersW.argtypes = [
        wt.DWORD, wt.LPWSTR, wt.DWORD, ctypes.c_void_p, wt.DWORD,
        ctypes.POINTER(wt.DWORD), ctypes.POINTER(wt.DWORD)]
    winspool.EnumPrintersW.restype = wt.BOOL
    winspool.GetDefaultPrinterW.argtypes = [wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
    winspool.GetDefaultPrinterW.restype = wt.BOOL
    winspool.DeviceCapabilitiesW.argtypes = [
        wt.LPCWSTR, wt.LPCWSTR, wt.WORD, ctypes.c_void_p,
        ctypes.POINTER(DEVMODEW)]
    winspool.DeviceCapabilitiesW.restype = ctypes.c_int

    gdi32.CreateDCW.argtypes = [wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR,
                                ctypes.POINTER(DEVMODEW)]
    gdi32.CreateDCW.restype = wt.HDC
    gdi32.DeleteDC.argtypes = [wt.HDC]
    gdi32.DeleteDC.restype = wt.BOOL
    gdi32.GetDeviceCaps.argtypes = [wt.HDC, ctypes.c_int]
    gdi32.GetDeviceCaps.restype = ctypes.c_int
    gdi32.StartDocW.argtypes = [wt.HDC, ctypes.POINTER(DOCINFOW)]
    gdi32.StartDocW.restype = ctypes.c_int
    gdi32.StartPage.argtypes = [wt.HDC]
    gdi32.StartPage.restype = ctypes.c_int
    gdi32.EndPage.argtypes = [wt.HDC]
    gdi32.EndPage.restype = ctypes.c_int
    gdi32.EndDoc.argtypes = [wt.HDC]
    gdi32.EndDoc.restype = ctypes.c_int
    gdi32.AbortDoc.argtypes = [wt.HDC]
    gdi32.AbortDoc.restype = ctypes.c_int
    gdi32.SetMapMode.argtypes = [wt.HDC, ctypes.c_int]
    gdi32.SetMapMode.restype = ctypes.c_int
    gdi32.SetStretchBltMode.argtypes = [wt.HDC, ctypes.c_int]
    gdi32.SetStretchBltMode.restype = ctypes.c_int
    gdi32.SetBrushOrgEx.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_void_p]
    gdi32.SetBrushOrgEx.restype = wt.BOOL
    gdi32.StretchDIBits.argtypes = [
        wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p, ctypes.POINTER(BITMAPINFO), wt.UINT, wt.DWORD]
    gdi32.StretchDIBits.restype = ctypes.c_int

    _WIN32_API.update({
        "ctypes": ctypes, "wt": wt,
        "PRINTER_INFO_4W": PRINTER_INFO_4W, "DEVMODEW": DEVMODEW,
        "DOCINFOW": DOCINFOW, "BITMAPINFO": BITMAPINFO,
        "BITMAPINFOHEADER": BITMAPINFOHEADER,
        "OpenPrinterW": winspool.OpenPrinterW,
        "ClosePrinter": winspool.ClosePrinter,
        "DocumentPropertiesW": winspool.DocumentPropertiesW,
        "EnumPrintersW": winspool.EnumPrintersW,
        "GetDefaultPrinterW": winspool.GetDefaultPrinterW,
        "DeviceCapabilitiesW": winspool.DeviceCapabilitiesW,
        "CreateDCW": gdi32.CreateDCW, "DeleteDC": gdi32.DeleteDC,
        "GetDeviceCaps": gdi32.GetDeviceCaps,
        "StartDocW": gdi32.StartDocW, "StartPage": gdi32.StartPage,
        "EndPage": gdi32.EndPage, "EndDoc": gdi32.EndDoc,
        "AbortDoc": gdi32.AbortDoc, "SetMapMode": gdi32.SetMapMode,
        "SetStretchBltMode": gdi32.SetStretchBltMode,
        "SetBrushOrgEx": gdi32.SetBrushOrgEx,
        "StretchDIBits": gdi32.StretchDIBits,
    })
    return _WIN32_API


def list_printers():
    """枚举本机打印机名称（Windows）；非 Windows 返回空列表。"""
    if sys.platform != "win32":
        return []
    try:
        api = _win32_api()
        ctypes = api["ctypes"]
        wt = api["wt"]
        flags = 0x00000002 | 0x00000004     # LOCAL | CONNECTIONS
        needed, returned = wt.DWORD(0), wt.DWORD(0)
        api["EnumPrintersW"](flags, None, 4, None, 0,
                             ctypes.byref(needed), ctypes.byref(returned))
        if not needed.value:
            return []
        buf = ctypes.create_string_buffer(needed.value)
        if not api["EnumPrintersW"](flags, None, 4, buf, needed.value,
                                    ctypes.byref(needed),
                                    ctypes.byref(returned)):
            return []
        arr = (api["PRINTER_INFO_4W"] * returned.value).from_buffer(buf)
        names = []
        for i in range(returned.value):
            name = arr[i].pPrinterName
            if name and name not in names:
                names.append(name)
        return names
    except Exception:
        return []


def default_printer():
    """系统默认打印机名称（Windows）；失败返回空字符串。"""
    if sys.platform != "win32":
        return ""
    try:
        api = _win32_api()
        ctypes = api["ctypes"]
        wt = api["wt"]
        size = wt.DWORD(0)
        api["GetDefaultPrinterW"](None, ctypes.byref(size))
        if not size.value:
            return ""
        buf = ctypes.create_unicode_buffer(size.value)
        if api["GetDefaultPrinterW"](buf, ctypes.byref(size)):
            return buf.value
    except Exception:
        pass
    return ""


def printer_options(printer):
    """枚举打印机的纸盘、纸张类型、双面/彩色能力（结果缓存）。"""
    if sys.platform != "win32":
        return {"bins": [], "media": [], "duplex": False, "color": False}
    if printer in _PRINTER_OPTIONS:
        return _PRINTER_OPTIONS[printer]
    opts = {"bins": [], "media": [], "duplex": False, "color": False}
    try:
        api = _win32_api()
        ctypes = api["ctypes"]
        wt = api["wt"]
        dcap = api["DeviceCapabilitiesW"]

        n = dcap(printer, None, 6, None, None)      # DC_BINS
        if n > 0:
            bins = (ctypes.c_short * n)()
            if dcap(printer, None, 6, ctypes.byref(bins), None) > 0:
                raw = ctypes.create_string_buffer(24 * 2 * n)
                dcap(printer, None, 12, raw, None)   # DC_BINNAMES
                for i in range(n):
                    name = raw.raw[24 * 2 * i:24 * 2 * (i + 1)] \
                        .decode("utf-16-le").split("\x00")[0]
                    if name:
                        opts["bins"].append((name, int(bins[i])))

        n = dcap(printer, None, 35, None, None)     # DC_MEDIATYPES
        if n > 0:
            ids = (wt.DWORD * n)()
            if dcap(printer, None, 35, ctypes.byref(ids), None) > 0:
                raw = ctypes.create_string_buffer(64 * 2 * n)
                dcap(printer, None, 34, raw, None)   # DC_MEDIATYPENAMES
                for i in range(n):
                    name = raw.raw[64 * 2 * i:64 * 2 * (i + 1)] \
                        .decode("utf-16-le").split("\x00")[0]
                    if name:
                        opts["media"].append((name, int(ids[i])))

        opts["duplex"] = dcap(printer, None, 7, None, None) > 0
        opts["color"] = dcap(printer, None, 32, None, None) > 0
    except Exception:
        pass
    _PRINTER_OPTIONS[printer] = opts
    return opts


def _make_devmode(api, hprinter, printer, paper, landscape, dpi, settings=None):
    """读取并修改打印机 DEVMODE：纸张、方向、分辨率、纸盘等。"""
    ctypes = api["ctypes"]
    dp = api["DocumentPropertiesW"]
    need = dp(None, hprinter, printer, None, None, 0)
    if need < 0:
        raise OSError("无法读取打印机「%s」的配置" % printer)
    buf = ctypes.create_string_buffer(need)
    dm = ctypes.cast(buf, ctypes.POINTER(api["DEVMODEW"]))
    if dp(None, hprinter, printer, dm, None, 0x00000002) < 0:   # DM_OUT_BUFFER
        raise OSError("无法获取打印机「%s」的 DEVMODE" % printer)

    d = dm.contents
    d.dmFields |= 0x00000001 | 0x00000002 | 0x00000100   # 方向 | 纸张 | 份数
    d.u.a.dmOrientation = 2 if landscape else 1          # LANDSCAPE / PORTRAIT
    d.u.a.dmCopies = 1                                   # 份数由程序控制，保证顺序
    paper_code = {"A4": 9, "A3": 8, "Letter": 1}.get(paper["id"])
    if paper_code is None:
        d.u.a.dmPaperSize = 256                          # DMPAPER_USER
        d.u.a.dmPaperWidth = int(round(paper["w"] * 10))
        d.u.a.dmPaperLength = int(round(paper["h"] * 10))
        d.dmFields |= 0x00000004 | 0x00000008            # 自定义宽高（0.1mm）
    else:
        d.u.a.dmPaperSize = paper_code
    d.u.a.dmPrintQuality = int(dpi)
    d.dmYResolution = int(dpi)
    d.dmFields |= 0x00000400 | 0x00002000                # 分辨率 X / Y

    s = settings or {}
    if s.get("bin"):
        d.u.a.dmDefaultSource = int(s["bin"])
        d.dmFields |= 0x00000200                         # DM_DEFAULTSOURCE
    if s.get("media"):
        d.dmMediaType = int(s["media"])
        d.dmFields |= 0x02000000                         # DM_MEDIATYPE
    if s.get("duplex"):
        d.dmDuplex = int(s["duplex"])
        d.dmFields |= 0x00001000                         # DM_DUPLEX
    if s.get("color"):
        d.dmColor = 2 if s["color"] == "color" else 1    # 2=彩色 1=黑白
        d.dmFields |= 0x00000800                         # DM_COLOR

    # 注意：这里不能再调用 DocumentProperties(DM_IN_BUFFER|DM_OUT_BUFFER)。
    # 部分驱动（PCL6/PS3）会依据 DEVMODE 私有区把纸张、方向、分辨率重置回
    # 驱动默认值；直接交给 CreateDC 才能让 1200 DPI 和 A3 纸张生效。
    return dm


def _blit_page(api, hdc, img, paper_w_mm, paper_h_mm,
               dpi_x, dpi_y, off_x, off_y):
    """把一页位图按 1:1 物理尺寸送到打印机。"""
    ctypes = api["ctypes"]
    if img.mode != "RGB":
        img = img.convert("RGB")
    w, h = img.size
    raw = img.tobytes("raw", "BGR")
    stride = w * 3
    if stride % 4:                       # 24 位 DIB 行宽按 4 字节对齐
        pad = b"\x00" * (4 - stride % 4)
        raw = b"".join(raw[i:i + stride] + pad
                       for i in range(0, len(raw), stride))

    bmi = api["BITMAPINFO"]()
    bmi.bmiHeader.biSize = ctypes.sizeof(api["BITMAPINFOHEADER"])
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = -h           # 负数 = 自上而下
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 24
    bmi.bmiHeader.biCompression = 0       # BI_RGB

    if api["StartPage"](hdc) <= 0:
        raise OSError("无法开始打印页（错误码 %d）" % ctypes.get_last_error())
    api["SetMapMode"](hdc, 1)             # MM_TEXT
    api["SetStretchBltMode"](hdc, 4)      # HALFTONE，缩放质量更好
    api["SetBrushOrgEx"](hdc, 0, 0, None)

    dw = max(1, int(round(paper_w_mm * dpi_x / 25.4)))
    dh = max(1, int(round(paper_h_mm * dpi_y / 25.4)))
    # 打印 DC 原点在可打印区左上角，用物理偏移把整页对齐到纸张边缘
    r = api["StretchDIBits"](
        hdc, -off_x, -off_y, dw, dh, 0, 0, w, h,
        ctypes.c_char_p(raw), ctypes.byref(bmi), 0, 0x00CC0020)
    if r <= 0:
        raise OSError("写入打印页失败（错误码 %d）" % ctypes.get_last_error())
    if api["EndPage"](hdc) <= 0:
        raise OSError("结束打印页失败（错误码 %d）" % ctypes.get_last_error())


def print_job(items, opts, printer, dpi=600, copies=1, progress_cb=None,
              output_path="", settings=None):
    """不生成 PDF，直接按当前排版打印（Windows）。返回统计信息。"""
    if sys.platform != "win32":
        raise ValueError("直接打印目前仅支持 Windows")
    dpi = int(dpi)
    if dpi < 150 or dpi > 1200:
        raise ValueError("打印分辨率需在 150–1200 DPI 之间")
    copies = max(1, int(copies))
    (layout_items, pages, paper_w, paper_h,
     paper, warnings) = prepare_layout(items, opts, progress_cb)

    api = _win32_api()
    ctypes = api["ctypes"]
    wt = api["wt"]
    hprinter = wt.HANDLE()
    if not api["OpenPrinterW"](printer, ctypes.byref(hprinter), None):
        raise OSError("无法打开打印机「%s」（错误码 %d）"
                      % (printer, ctypes.get_last_error()))
    hdc = None
    px_x = px_y = dpi
    try:
        devmode = _make_devmode(
            api, hprinter, printer, paper,
            opts["orientation"] == "landscape", dpi, settings)
        hdc = api["CreateDCW"]("WINSPOOL", printer, None, devmode)
        fallback = False
        if not hdc:                       # 驱动拒绝自定义配置 → 退回默认设置
            fallback = True
            hdc = api["CreateDCW"]("WINSPOOL", printer, None, None)
        if not hdc:
            raise OSError("无法创建打印机 DC（%s，错误码 %d）"
                          % (printer, ctypes.get_last_error()))
        px_x = api["GetDeviceCaps"](hdc, 88) or dpi      # LOGPIXELSX
        px_y = api["GetDeviceCaps"](hdc, 90) or dpi      # LOGPIXELSY
        off_x = api["GetDeviceCaps"](hdc, 112) or 0      # PHYSICALOFFSETX
        off_y = api["GetDeviceCaps"](hdc, 113) or 0      # PHYSICALOFFSETY
        phys_w = api["GetDeviceCaps"](hdc, 110) or 0     # PHYSICALWIDTH
        phys_h = api["GetDeviceCaps"](hdc, 111) or 0     # PHYSICALHEIGHT
        res_w = api["GetDeviceCaps"](hdc, 8) or 0        # HORZRES
        res_h = api["GetDeviceCaps"](hdc, 10) or 0       # VERTRES
        hw_margin = max(0.0, max(
            off_x * 25.4 / px_x, off_y * 25.4 / px_y,
            (phys_w - off_x - res_w) * 25.4 / px_x,
            (phys_h - off_y - res_h) * 25.4 / px_y))
        want_w = paper_w * px_x / 25.4
        want_h = paper_h * px_y / 25.4
        paper_checked = phys_w > 0 and phys_h > 0
        paper_ok = (not fallback and (
            not paper_checked or
            (abs(phys_w - want_w) <= max(30, want_w * 0.01) and
             abs(phys_h - want_h) <= max(30, want_h * 0.01))))
        dpi_ok = (not fallback and px_x >= dpi * 0.97
                  and px_y >= dpi * 0.97)
        # 纸张不匹配时提前终止，避免在错误尺寸的纸上浪费相纸
        if paper_checked and not paper_ok:
            hint = ("\n部分驱动不支持 A3+ 自定义尺寸，可改用 A3。"
                    if paper["id"] == "A3+" else "")
            raise ValueError(
                "打印机「%s」当前纸张为 %.0f×%.0f mm，与所选 %s 不一致。\n"
                "请在 Windows 打印机属性中把纸张设为相同尺寸后重试。%s"
                % (printer, phys_w * 25.4 / px_x, phys_h * 25.4 / px_y,
                   paper["name"], hint))

        doc = api["DOCINFOW"]()
        doc.cbSize = ctypes.sizeof(doc)
        doc.lpszDocName = "PhotoNest 拼版打印"
        doc.lpszOutput = output_path or None
        if api["StartDocW"](hdc, ctypes.byref(doc)) <= 0:
            raise OSError("无法启动打印任务（错误码 %d）"
                          % ctypes.get_last_error())

        total = len(pages) * copies
        done = 0
        render_dpi = _aligned_print_dpi(paper_w, dpi)
        try:
            for _c in range(copies):
                for page in pages:
                    if progress_cb:
                        progress_cb("render", done, total,
                                    "正在渲染第 %d / %d 张…" % (done + 1, total))
                    img = render_page(page, paper_w, paper_h, render_dpi,
                                      opts["fit"], marks_mode=opts["marks"])
                    if progress_cb:
                        progress_cb("print", done, total,
                                    "正在打印第 %d / %d 张…" % (done + 1, total))
                    _blit_page(api, hdc, img, paper_w, paper_h,
                               px_x, px_y, off_x, off_y)
                    img = None
                    done += 1
            if api["EndDoc"](hdc) <= 0:
                raise OSError("提交打印任务失败（错误码 %d）"
                              % ctypes.get_last_error())
        except Exception:
            try:
                api["AbortDoc"](hdc)
            except Exception:
                pass
            raise
    finally:
        if hdc:
            api["DeleteDC"](hdc)
        api["ClosePrinter"](hprinter)

    if fallback:
        warnings.append("打印机驱动拒绝了自定义打印设置，已按驱动默认配置打印")
    if not paper_checked:
        warnings.append("无法读取纸张尺寸，请确认打印机纸型为 %s" % paper["name"])
    if not dpi_ok:
        warnings.append("驱动实际分辨率为 %d×%d DPI（请求 %d DPI）"
                        % (px_x, px_y, dpi))
    if opts["marks"] != "none" and hw_margin > 0 \
            and opts["margin"] < hw_margin + 4:
        warnings.append(
            "打印机不可打印边距约 %.1f mm，当前页边距 %g mm，靠边的裁切线"
            "可能被裁掉（建议页边距 ≥ %.0f mm）"
            % (hw_margin, opts["margin"], hw_margin + 4))

    return {
        "pages": len(pages), "paper": "%s %s" % (
            paper["name"],
            "横版" if opts["orientation"] == "landscape" else "竖版"),
        "dpi": dpi, "dpi_actual": px_x, "printer": printer,
        "photos": sum(max(1, int(it.copies)) for it in layout_items),
        "copies": copies, "warnings": warnings,
        "placements": sum(len(p) for p in pages),
    }


# ----------------------------------------------------------------------------
# 自检与命令行
# ----------------------------------------------------------------------------

def make_test_photo(path, w, h, label, exif_rot=False):
    """生成带渐变、色条和文字的合成测试图（用梯度拉伸，速度快）"""
    # 水平/垂直渐变各建一行/一列，再拉伸铺满
    row = Image.new("RGB", (w, 1))
    row.putdata([(int(255 * x / max(w - 1, 1)),
                  int(180 * (1 - x / max(w - 1, 1))),
                  int(120 + 80 * x / max(w - 1, 1))) for x in range(w)])
    col = Image.new("RGB", (1, h))
    col.putdata([(int(120 * (1 - y / max(h - 1, 1))),
                  int(200 * y / max(h - 1, 1)), 60) for y in range(h)])
    img = Image.blend(row.resize((w, h)), col.resize((w, h)), 0.45)
    d = ImageDraw.Draw(img)
    for i in range(6):   # 灰阶/彩色色条
        d.rectangle([w - 210 + i * 26, h - 70, w - 190 + i * 26, h - 40],
                    fill=[(255, 0, 0), (0, 255, 0), (0, 0, 255),
                          (255, 255, 0), (255, 255, 255), (0, 0, 0)][i])
    d.rectangle([w // 2 - 90, h // 2 - 34, w // 2 + 90, h // 2 + 34],
                outline=(255, 255, 255), width=3)
    d.rectangle([10, 10, 14, h - 10], fill=(255, 255, 255))
    d.text((24, 24), label, fill=(255, 255, 0))
    d.text((24, 44), "%dx%d" % (w, h), fill=(255, 255, 255))
    if exif_rot:
        img = img.transpose(Image.ROTATE_90)   # 内容已转正，再写入 EXIF 标记
        exif = img.getexif()
        exif[274] = 6                          # Orientation: 需要 90° 旋转
        img.save(path, exif=exif.tobytes())
    else:
        img.save(path)
    return path


def selftest(outdir):
    os.makedirs(outdir, exist_ok=True)
    src = os.path.join(outdir, "test_photos")
    os.makedirs(src, exist_ok=True)

    specs = [
        ("a_land.jpg", 4000, 2667, "A-LAND-3:2", False),
        ("b_port.jpg", 2667, 4000, "B-PORT-3:2", False),
        ("c_sq.jpg", 2000, 2000, "C-SQUARE", False),
        ("d_phone.jpg", 1080, 1920, "D-PHONE-9:16", False),
        ("e_small.jpg", 640, 480, "E-SMALL", False),
        ("f_exif.jpg", 1000, 1600, "F-EXIF", True),
    ]
    items = []
    for fn, w, h, label, exif in specs:
        p = make_test_photo(os.path.join(src, fn), w, h, label, exif)
        it = PhotoItem(p)
        it.source_size()
        items.append(it)
    items[0].copies = 3
    items[2].copies = 8

    results = []
    # ① A4 分组排布 + RGB + 角标
    out1 = os.path.join(outdir, "selftest_A4_rgb.pdf")
    _, s1 = run_export(items, dict(DEFAULTS, out_path=out1, paper="A4",
                                   layout="grouped", fit="cover",
                                   marks="corner", color="rgb"))
    results.append(("① A4 分组/充满裁剪/RGB/角标", out1, s1))
    # ② A3 混合排布 + CMYK(ISO Coated v2) + 边框线
    out2 = os.path.join(outdir, "selftest_A3_cmyk.pdf")
    _, s2 = run_export(items, dict(DEFAULTS, out_path=out2, paper="A3",
                                   layout="mixed", fit="contain",
                                   marks="frame", color="cmyk", dpi=200,
                                   quality=90))
    results.append(("② A3 混排/留白/CMYK/边框线", out2, s2))
    # ③ 自定义尺寸 + 证件照小图拼版
    custom = os.path.join(outdir, "selftest_A4_cmyk_psc.pdf")
    psc = PhotoItem(os.path.join(src, "a_land.jpg"))
    psc.spec_id = "1in"
    psc.copies = 30
    _, s3 = run_export([psc], dict(DEFAULTS, out_path=custom, paper="A4",
                                   layout="grouped", fit="cover",
                                   marks="frame", color="cmyk", dpi=300))
    results.append(("③ A4 1寸证件照×30/CMYK", custom, s3))

    print("=" * 62)
    for label, path, s in results:
        print("%s\n  -> %s" % (label, path))
        print("   页数 %d | 照片 %d 张 | %s | %ddpi | %s"
              % (s["pages"], s["photos"], s["paper"], s["dpi"],
                 s["cmyk"] or "RGB"))
        for w in s["warnings"]:
            print("   警告: %s" % w)
    print("=" * 62)
    print("自检完成。请用 PDF 阅读器打开检查排版与颜色。")
    return results


def cli_main(args):
    paths = []
    for src in args.cli:
        if os.path.isdir(src):
            for dp, _dn, fns in os.walk(src):
                paths.extend(os.path.join(dp, f) for f in sorted(fns)
                             if os.path.splitext(f)[1].lower() in IMAGE_EXTS)
        else:
            paths.append(src)
    if not paths:
        sys.exit("未找到图片文件")
    items = [PhotoItem(p) for p in paths]
    if args.size != "auto":
        for it in items:
            it.spec_id = args.size
    if args.copies > 1:
        for it in items:
            it.copies = args.copies
    opts = dict(DEFAULTS, out_path=args.out, paper=args.paper,
                orientation=args.orientation, margin=args.margin,
                gap=args.gap, bleed=args.bleed, dpi=args.dpi,
                layout=args.layout, fit=args.fit, marks=args.marks,
                color=args.color, profile=args.profile or "",
                intent=args.intent, quality=args.quality)
    if getattr(args, "do_print", False):
        printer = args.printer or default_printer()
        if not printer:
            sys.exit("未找到打印机，请用 --printer 指定打印机名称")
        settings = {}
        popts = printer_options(printer)
        if args.tray:
            match = [bid for name, bid in popts["bins"]
                     if args.tray == name or args.tray == str(bid)]
            if not match:
                sys.exit("打印机「%s」没有纸盘「%s」（可用：%s）" % (
                    printer, args.tray,
                    "、".join(n for n, _ in popts["bins"]) or "无"))
            settings["bin"] = match[0]
        if args.media:
            match = [mid for name, mid in popts["media"]
                     if args.media == name or args.media == str(mid)]
            if not match:
                sys.exit("打印机「%s」没有纸张类型「%s」（可用：%s）" % (
                    printer, args.media,
                    "、".join(n for n, _ in popts["media"]) or "无"))
            settings["media"] = match[0]
        if args.duplex:
            settings["duplex"] = {"simplex": 1, "long": 2, "short": 3}[
                args.duplex]
        if args.mono:
            settings["color"] = "mono"
        try:
            stats = print_job(
                items, opts, printer, args.print_dpi,
                max(1, args.print_copies),
                progress_cb=lambda ph, c, t, m: print(m, end="\r"),
                output_path=args.print_out, settings=settings)
        except Exception as e:
            sys.exit("打印失败：%s" % e)
        print("\n已发送到打印机：%s" % printer)
        print("页数 %d | 照片 %d 张 | %s | 请求 %d DPI（实际 %d DPI）"
              % (stats["pages"], stats["photos"], stats["paper"],
                 stats["dpi"], stats["dpi_actual"]))
        for w in stats["warnings"]:
            print("警告: %s" % w)
        return

    out, stats = run_export(items, opts,
                            progress_cb=lambda ph, c, t, m: print(m, end="\r"))
    print("\n完成：%s" % out)
    print("页数 %d | 照片 %d 张 | %s | %ddpi | %s"
          % (stats["pages"], stats["photos"], stats["paper"],
             stats["dpi"], stats["cmyk"] or "RGB"))
    for w in stats["warnings"]:
        print("警告: %s" % w)
    if args.open:
        open_path(out)


# ----------------------------------------------------------------------------
# 图形界面
# ----------------------------------------------------------------------------

def pil_to_photo(img):
    """PIL 图像 → tkinter PhotoImage（不依赖 ImageTk，兼容系统自带 Pillow；
    Tk 8.6 内置 PNG 支持）"""
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG")
    return tk.PhotoImage(data=base64.b64encode(buf.getvalue()).decode("ascii"))


def gui_main(smoke_dir=None):
    global tk
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    class ScrollFrame(ttk.Frame):
        """带垂直滚动条的设置面板"""
        def __init__(self, master, **kw):
            super().__init__(master, **kw)
            self.canvas = tk.Canvas(self, highlightthickness=0)
            vs = ttk.Scrollbar(self, orient="vertical",
                               command=self.canvas.yview)
            self.canvas.configure(yscrollcommand=vs.set)
            self.canvas.pack(side="left", fill="both", expand=True)
            vs.pack(side="right", fill="y")
            self.inner = ttk.Frame(self.canvas)
            self._win = self.canvas.create_window((0, 0), window=self.inner,
                                                  anchor="nw")
            self.inner.bind("<Configure>", lambda e: self.canvas.configure(
                scrollregion=self.canvas.bbox("all")))
            self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(
                self._win, width=e.width))
            self.canvas.bind("<Enter>", self._bind_wheel)
            self.canvas.bind("<Leave>", self._unbind_wheel)

        def _bind_wheel(self, _e):
            self.canvas.bind_all("<Button-4>",
                                 lambda e: self.canvas.yview_scroll(-2, "units"))
            self.canvas.bind_all("<Button-5>",
                                 lambda e: self.canvas.yview_scroll(2, "units"))

        def _unbind_wheel(self, _e):
            self.canvas.unbind_all("<Button-4>")
            self.canvas.unbind_all("<Button-5>")

    class App:
        def __init__(self, root):
            self.root = root
            root.title(APP_TITLE)
            # 按屏幕可用区域自适应，避免小屏幕（1280×720）下窗口超出屏幕
            sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
            win_w, win_h = min(1280, sw - 40), min(860, sh - 100)
            root.geometry("%dx%d+%d+%d" % (
                win_w, win_h, max(0, (sw - win_w) // 2), max(0, (sh - win_h) // 2)))
            root.minsize(min(1080, win_w), min(680, win_h))
            self._screen_h = sh

            self.items = []
            self.item_keys = {}
            self._iid_seq = 0
            self.photos = {}          # iid -> PhotoImage（防 GC）
            self.thumb_q = queue.Queue()
            self.preview_pages = None
            self.preview_page_no = 0
            self.preview_img = None
            self.exporting = False
            self._print_printer = ""
            self._print_dpi = 600
            self.profiles = find_icc_profiles()
            self.status_var = tk.StringVar(value="就绪。请先添加照片。")

            self._build_ui()
            self._load_config()
            self.root.after(80, self._pump_thumbs)
            self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        # ---------------- 界面搭建 ----------------
        def _build_ui(self):
            style = ttk.Style(self.root)
            try:
                style.theme_use("clam")
            except Exception:
                pass
            style.configure("Treeview", rowheight=46)

            main = ttk.Frame(self.root, padding=6)
            main.pack(fill="both", expand=True)

            # ---- 左侧：照片列表 ----
            left = ttk.Frame(main)
            left.pack(side="left", fill="both", expand=True, padx=(0, 6))

            btns = ttk.Frame(left)
            btns.pack(fill="x")
            ttk.Button(btns, text="＋ 添加照片", command=self.add_files).pack(side="left")
            ttk.Button(btns, text="＋ 添加文件夹", command=self.add_dir).pack(side="left", padx=4)
            ttk.Button(btns, text="统一规格…", command=self.set_uniform_spec).pack(side="left", padx=4)
            ttk.Button(btns, text="移除选中", command=self.remove_selected).pack(side="left", padx=4)
            ttk.Button(btns, text="清空", command=self.clear_all).pack(side="left")

            cols = ("spec", "copies", "status")
            treebox = ttk.Frame(left)
            self.tree = ttk.Treeview(treebox, columns=cols, selectmode="extended")
            self.tree.heading("#0", text="文件")
            self.tree.heading("spec", text="打印规格")
            self.tree.heading("copies", text="份数")
            self.tree.heading("status", text="质量")
            self.tree.column("#0", width=300)
            self.tree.column("spec", width=110, anchor="center")
            self.tree.column("copies", width=50, anchor="center")
            self.tree.column("status", width=130, anchor="center")
            vs = ttk.Scrollbar(treebox, orient="vertical", command=self.tree.yview)
            self.tree.configure(yscrollcommand=vs.set)
            self.tree.pack(side="left", fill="both", expand=True)
            vs.pack(side="left", fill="y")
            treebox.pack(fill="both", expand=True, pady=(6, 0))
            self.tree.bind("<Double-Button-1>", lambda e: self.edit_copies())
            self.tree.bind("<Button-3>", self._popup_menu)

            # ---- 左下：预览区 ----
            f_prev = ttk.Labelframe(left, text="预览", padding=6)
            f_prev.pack(side="bottom", fill="x", pady=(6, 0))
            nav = ttk.Frame(f_prev)
            nav.pack(fill="x")
            ttk.Button(nav, text="◀", width=3,
                       command=lambda: self.nav_page(-1)).pack(side="left")
            self.page_var = tk.StringVar(value="— / —")
            ttk.Label(nav, textvariable=self.page_var).pack(side="left", padx=8)
            ttk.Button(nav, text="▶", width=3,
                       command=lambda: self.nav_page(1)).pack(side="left")
            ttk.Label(nav, text="（改动设置后点「刷新预览」）").pack(side="left", padx=8)
            self.canvas = tk.Canvas(f_prev, bg="#888",
                                    height=max(160, min(300, self._screen_h // 4)))
            self.canvas.pack(fill="x", pady=(4, 0))

            self.menu = tk.Menu(self.tree, tearoff=0)
            spec_menu = tk.Menu(self.menu, tearoff=0)
            spec_menu.add_command(label="自动识别", command=lambda: self.set_spec(None))
            spec_menu.add_command(label="原尺寸(300dpi)", command=lambda: self.set_spec("orig"))
            for s in PRINT_SPECS:
                spec_menu.add_command(label=s["name"],
                                      command=lambda i=s["id"]: self.set_spec(i))
            self.menu.add_cascade(label="设为规格", menu=spec_menu)
            self.menu.add_command(label="设置份数…", command=self.edit_copies)
            rot_menu = tk.Menu(self.menu, tearoff=0)
            rot_menu.add_command(label="自动", command=lambda: self.set_rot("auto"))
            rot_menu.add_command(label="不旋转", command=lambda: self.set_rot("0"))
            rot_menu.add_command(label="旋转90°", command=lambda: self.set_rot("90"))
            self.menu.add_cascade(label="旋转", menu=rot_menu)
            self.menu.add_command(label="移除选中", command=self.remove_selected)

            # ---- 右侧：设置面板（内容多时可滚动）----
            sf = ScrollFrame(main, width=545)
            sf.pack(side="left", fill="y")
            right = sf.inner
            self.sf = sf

            f_paper = ttk.Labelframe(right, text="纸张与间距", padding=6)
            f_paper.pack(fill="x")
            row1 = ttk.Frame(f_paper); row1.pack(fill="x")
            ttk.Label(row1, text="纸张").pack(side="left")
            self.paper_var = tk.StringVar(value="A4 (210×297mm)")
            self.paper_cb = ttk.Combobox(row1, textvariable=self.paper_var,
                                         state="readonly", width=16,
                                         values=[p["name"] for p in PAPERS])
            self.paper_cb.pack(side="left", padx=4)
            ttk.Label(row1, text="方向").pack(side="left", padx=(8, 0))
            self.orient_var = tk.StringVar(value="竖版")
            ttk.Combobox(row1, textvariable=self.orient_var, state="readonly",
                         width=5, values=["竖版", "横版"]).pack(side="left", padx=4)

            row2 = ttk.Frame(f_paper); row2.pack(fill="x", pady=(6, 0))
            ttk.Label(row2, text="边距mm").pack(side="left")
            self.margin_var = tk.StringVar(value="5")
            ttk.Spinbox(row2, from_=0, to=30, increment=1, width=5,
                        textvariable=self.margin_var).pack(side="left", padx=4)
            ttk.Label(row2, text="间距mm").pack(side="left", padx=(8, 0))
            self.gap_var = tk.StringVar(value="3")
            ttk.Spinbox(row2, from_=0, to=30, increment=1, width=5,
                        textvariable=self.gap_var).pack(side="left", padx=4)
            ttk.Label(row2, text="出血mm").pack(side="left", padx=(8, 0))
            self.bleed_var = tk.StringVar(value="0")
            ttk.Spinbox(row2, from_=0, to=6, increment=0.5, width=5,
                        textvariable=self.bleed_var).pack(side="left", padx=4)

            f_layout = ttk.Labelframe(right, text="排版", padding=6)
            f_layout.pack(fill="x", pady=(6, 0))
            self.layout_var = tk.StringVar(value="grouped")
            ttk.Radiobutton(f_layout, text="按规格分组（每页一种规格，整齐好裁）",
                            variable=self.layout_var, value="grouped").pack(anchor="w")
            ttk.Radiobutton(f_layout, text="混合满排（不同规格混排，更省纸）",
                            variable=self.layout_var, value="mixed").pack(anchor="w")
            self.fit_var = tk.StringVar(value="cover")
            ttk.Radiobutton(f_layout, text="充满裁剪（照片铺满规格，居中裁掉多余）",
                            variable=self.fit_var, value="cover").pack(anchor="w", pady=(4, 0))
            ttk.Radiobutton(f_layout, text="留白适配（完整显示照片，白边补齐）",
                            variable=self.fit_var, value="contain").pack(anchor="w")
            rowm = ttk.Frame(f_layout); rowm.pack(fill="x", pady=(4, 0))
            ttk.Label(rowm, text="裁切线").pack(side="left")
            self.marks_var = tk.StringVar(value="角标")
            ttk.Combobox(rowm, textvariable=self.marks_var, state="readonly",
                         width=10, values=["无", "角标", "边框"]
                         ).pack(side="left", padx=4)
            self._marks_map = {"无": "none", "角标": "corner", "边框": "frame"}
            self._marks_rev = {v: k for k, v in self._marks_map.items()}
            ttk.Label(rowm, text="精度DPI").pack(side="left", padx=(10, 0))
            self.dpi_var = tk.StringVar(value="300")
            ttk.Combobox(rowm, textvariable=self.dpi_var, state="readonly",
                         width=6, values=["150", "254", "300", "600", "900", "1200"]
                         ).pack(side="left", padx=4)

            f_color = ttk.Labelframe(right, text="色彩管理", padding=6)
            f_color.pack(fill="x", pady=(6, 0))
            self.color_var = tk.StringVar(value="rgb")
            ttk.Radiobutton(f_color, text="保持 sRGB（家用打印机推荐）",
                            variable=self.color_var, value="rgb",
                            command=self._color_changed).pack(anchor="w")
            ttk.Radiobutton(f_color, text="转换为 CMYK（冲印/印刷，按 ICC 转换）",
                            variable=self.color_var, value="cmyk",
                            command=self._color_changed).pack(anchor="w")
            crow = ttk.Frame(f_color); crow.pack(fill="x", pady=(2, 0))
            self.profile_var = tk.StringVar()
            self.profile_cb = ttk.Combobox(crow, textvariable=self.profile_var,
                                           state="readonly", width=30)
            self.profile_cb.pack(side="left", fill="x", expand=True)
            ttk.Button(crow, text="浏览…", width=6,
                       command=self.pick_profile).pack(side="left", padx=(4, 0))
            irow = ttk.Frame(f_color); irow.pack(fill="x", pady=(2, 0))
            ttk.Label(irow, text="渲染意图").pack(side="left")
            self.intent_var = tk.StringVar(value=INTENT_NAMES[1])
            ttk.Combobox(irow, textvariable=self.intent_var, state="readonly",
                         width=24, values=[INTENT_NAMES[i] for i in range(4)]
                         ).pack(side="left", padx=4)
            self._intent_rev = {v: k for k, v in INTENT_NAMES.items()}
            self.bpc_var = tk.BooleanVar(value=True)
            ttk.Checkbutton(irow, text="黑点补偿", variable=self.bpc_var).pack(side="left", padx=4)
            self._fill_profiles()

            f_out = ttk.Labelframe(right, text="导出", padding=6)
            f_out.pack(fill="x", pady=(6, 0))
            qrow = ttk.Frame(f_out); qrow.pack(fill="x")
            ttk.Label(qrow, text="JPEG质量").pack(side="left")
            self.quality_var = tk.StringVar(value="92")
            ttk.Spinbox(qrow, from_=70, to=100, increment=1, width=5,
                        textvariable=self.quality_var).pack(side="left", padx=4)
            self.open_var = tk.BooleanVar(value=True)
            ttk.Checkbutton(qrow, text="导出后打开", variable=self.open_var).pack(side="left", padx=8)

            prow = ttk.Frame(f_out); prow.pack(fill="x", pady=(6, 0))
            self.export_btn = ttk.Button(prow, text="导出 PDF",
                                         command=self.do_export)
            self.export_btn.pack(side="left")
            self.print_btn = ttk.Button(prow, text="打印…",
                                        command=self.do_print)
            self.print_btn.pack(side="left", padx=6)
            self.preview_btn = ttk.Button(prow, text="刷新预览",
                                          command=self.render_preview)
            self.preview_btn.pack(side="left")
            self.progress = ttk.Progressbar(f_out, mode="determinate")
            self.progress.pack(fill="x", pady=(6, 0))

            self.statusbar = ttk.Label(self.root, textvariable=self.status_var,
                                       anchor="w", padding=(8, 2))
            self.statusbar.pack(side="bottom", fill="x")

        # ---------------- 配置存取 ----------------
        def _load_config(self):
            try:
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
            except Exception:
                return
            try:
                self.paper_cb.current([p["name"] for p in PAPERS]
                                      .index(cfg.get("paper", self.paper_cb.get())))
                self.orient_var.set(cfg.get("orientation", "竖版"))
                self.margin_var.set(str(cfg.get("margin", 5)))
                self.gap_var.set(str(cfg.get("gap", 3)))
                self.bleed_var.set(str(cfg.get("bleed", 0)))
                self.dpi_var.set(str(cfg.get("dpi", 300)))
                self.layout_var.set(cfg.get("layout", "grouped"))
                self.fit_var.set(cfg.get("fit", "cover"))
                self.marks_var.set(self._marks_rev.get(cfg.get("marks", "corner"), "角标"))
                self.color_var.set(cfg.get("color", "rgb"))
                self.intent_var.set(INTENT_NAMES.get(cfg.get("intent", 1),
                                                     INTENT_NAMES[1]))
                self.bpc_var.set(cfg.get("bpc", True))
                self.quality_var.set(str(cfg.get("quality", 92)))
                self._print_printer = cfg.get("print_printer", "")
                self._print_dpi = int(cfg.get("print_dpi", 600))
                prof = cfg.get("profile")
                if prof:
                    labels = [p[0] for p in self.profiles]
                    if prof in labels:
                        self.profile_cb.current(labels.index(prof))
            except Exception:
                pass

        def _save_config(self):
            cfg = {
                "paper": self.paper_cb.get(), "orientation": self.orient_var.get(),
                "margin": self.margin_var.get(), "gap": self.gap_var.get(),
                "bleed": self.bleed_var.get(), "dpi": self.dpi_var.get(),
                "layout": self.layout_var.get(), "fit": self.fit_var.get(),
                "marks": self._marks_map.get(self.marks_var.get(), "corner"),
                "color": self.color_var.get(),
                "intent": self._intent_rev.get(self.intent_var.get(), 1),
                "bpc": self.bpc_var.get(), "quality": self.quality_var.get(),
                "profile": self.profile_var.get(),
                "print_printer": self._print_printer,
                "print_dpi": self._print_dpi,
            }
            try:
                os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
                with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                    json.dump(cfg, f, ensure_ascii=False, indent=1)
            except Exception:
                pass

        # ---------------- 照片列表 ----------------
        def add_files(self):
            paths = filedialog.askopenfilenames(title="选择照片", filetypes=[
                ("图片文件", "*.jpg *.jpeg *.png *.tif *.tiff *.bmp *.webp"),
                ("所有文件", "*.*")])
            self._add_paths(paths)

        def add_dir(self):
            d = filedialog.askdirectory(title="选择文件夹（自动扫描子文件夹）")
            if not d:
                return
            found = []
            for dp, _dn, fns in os.walk(d):
                found.extend(os.path.join(dp, f) for f in sorted(fns)
                             if os.path.splitext(f)[1].lower() in IMAGE_EXTS)
            self._add_paths(found)

        def _add_paths(self, paths):
            added = 0
            for p in paths:
                p = os.path.abspath(p)
                if os.path.splitext(p)[1].lower() not in IMAGE_EXTS:
                    continue
                if p in self.item_keys:
                    continue
                it = PhotoItem(p)
                self.items.append(it)
                self._iid_seq += 1
                iid = "i%d" % self._iid_seq
                self.item_keys[p] = (it, iid)
                self.tree.insert("", "end", iid=iid,
                                 text=it.name, values=("…", it.copies, "读取中"))
                self.thumb_q.put((it, iid))
                added += 1
            if added:
                self.status_var.set("已添加 %d 张照片" % added)
                self.render_preview()

        def _pump_thumbs(self):
            try:
                while True:
                    it, iid = self.thumb_q.get_nowait()
                    try:
                        th = it.load_thumb(38)
                        photo = pil_to_photo(th)
                        self.photos[iid] = photo
                        vals = list(self.tree.item(iid, "values"))
                        vals[0] = it.spec_label()
                        vals[2] = it.quality_status(*it.resolve_spec()[1:])[0] \
                            if it.source_size()[0] > 0 else it.error or "无法读取"
                        self.tree.item(iid, image=photo, values=vals)
                    except Exception as e:
                        self.tree.item(iid, values=("错误", 0, str(e)[:20]))
            except queue.Empty:
                pass
            self.root.after(120, self._pump_thumbs)

        def _find_by_iid(self, iid):
            for it, i in self.item_keys.values():
                if i == iid:
                    return it
            return None

        def _selected(self):
            return [self._find_by_iid(i) for i in self.tree.selection()
                    if self._find_by_iid(i)]

        def _refresh_row(self, it):
            for k, (o, iid) in self.item_keys.items():
                if o is it:
                    st = it.quality_status(*it.resolve_spec()[1:])[0] \
                        if it.source_size()[0] > 0 else "无法读取"
                    self.tree.item(iid, values=(it.spec_label(), it.copies, st))
                    break

        def set_spec(self, sid):
            for it in self._selected():
                it.spec_id = sid
                self._refresh_row(it)
            self.render_preview()

        def set_rot(self, r):
            for it in self._selected():
                it.rot = r
            self.render_preview()

        def edit_copies(self):
            sel = self._selected()
            if not sel:
                return
            win = tk.Toplevel(self.root)
            win.title("设置份数")
            win.transient(self.root)
            win.resizable(False, False)
            ttk.Label(win, text="份数（选中 %d 张）" % len(sel)).pack(padx=12, pady=(12, 4))
            v = tk.StringVar(value=str(sel[0].copies))
            sp = ttk.Spinbox(win, from_=1, to=999, width=8, textvariable=v)
            sp.pack(padx=12); sp.focus_set()

            def ok(event=None):
                try:
                    n = max(1, int(v.get()))
                except ValueError:
                    return
                for it in sel:
                    it.copies = n
                    self._refresh_row(it)
                win.destroy()
                self.render_preview()
            ttk.Button(win, text="确定", command=ok).pack(pady=8)
            win.bind("<Return>", ok)
            win.grab_set()

        def set_uniform_spec(self):
            win = tk.Toplevel(self.root)
            win.title("统一设置规格")
            win.transient(self.root)
            win.resizable(False, False)
            ttk.Label(win, text="将所有照片设为同一规格：").pack(padx=14, pady=(12, 6))
            var = tk.StringVar()
            for s in PRINT_SPECS:
                ttk.Radiobutton(win, text=s["name"], value=s["id"],
                                variable=var).pack(anchor="w", padx=18)
            ttk.Radiobutton(win, text="恢复自动识别", value="auto",
                            variable=var).pack(anchor="w", padx=18)
            ttk.Radiobutton(win, text="原尺寸(按300dpi)", value="orig",
                            variable=var).pack(anchor="w", padx=18)
            var.set("4R")

            def ok():
                sid = None if var.get() == "auto" else var.get()
                for it in self.items:
                    it.spec_id = sid
                    self._refresh_row(it)
                win.destroy()
                self.render_preview()
            ttk.Button(win, text="应用", command=ok).pack(pady=10)
            win.grab_set()

        def remove_selected(self):
            for iid in self.tree.selection():
                for k, (it, i) in list(self.item_keys.items()):
                    if i == iid:
                        del self.item_keys[k]
                        self.items.remove(it)
                self.tree.delete(iid)
            self.render_preview()

        def clear_all(self):
            self.items.clear()
            self.item_keys.clear()
            self.photos.clear()
            self.tree.delete(*self.tree.get_children())
            self.render_preview()

        def _popup_menu(self, event):
            iid = self.tree.identify_row(event.y)
            if iid and iid not in self.tree.selection():
                self.tree.selection_set(iid)
            if self.tree.selection():
                self.menu.tk_popup(event.x_root, event.y_root)

        # ---------------- 色彩配置 ----------------
        def _fill_profiles(self):
            labels = [p[0] for p in self.profiles]
            self.profile_cb["values"] = labels
            if labels:
                self.profile_cb.current(0)

        def _color_changed(self):
            if self.color_var.get() == "cmyk" and not self.profiles:
                self.status_var.set(
                    "未找到 ICC 配置文件：请安装 sudo apt install icc-profiles，或点「浏览…」选择")

        def pick_profile(self):
            p = filedialog.askopenfilename(title="选择 ICC/ICM 配置文件",
                                           filetypes=[("ICC 配置文件", "*.icc *.icm"),
                                                      ("所有文件", "*.*")])
            if not p:
                return
            label = "自定义: " + os.path.basename(p)
            self.profiles.append((label, p))
            self.profile_cb["values"] = [x[0] for x in self.profiles]
            self.profile_cb.current(len(self.profiles) - 1)

        # ---------------- 预览 ----------------
        def _current_opts(self, out_path="预览"):
            paper = PAPER_BY_ID[self._paper_id()]
            if self.orient_var.get() == "横版":
                pw, ph = paper["h"], paper["w"]
            else:
                pw, ph = paper["w"], paper["h"]
            try:
                dpi = int(self.dpi_var.get())
            except ValueError:
                dpi = 300
            return {
                "paper": self._paper_id(), "orientation":
                    "landscape" if self.orient_var.get() == "横版" else "portrait",
                "margin": float(self.margin_var.get() or 0),
                "gap": float(self.gap_var.get() or 0),
                "bleed": float(self.bleed_var.get() or 0),
                "dpi": dpi, "layout": self.layout_var.get(),
                "fit": self.fit_var.get(),
                "marks": self._marks_map.get(self.marks_var.get(), "corner"),
                "color": self.color_var.get(), "profile": self._profile_path(),
                "intent": self._intent_rev.get(self.intent_var.get(), 1),
                "bpc": self.bpc_var.get(),
                "quality": int(self.quality_var.get() or 92),
                "out_path": out_path,
            }, pw, ph

        def _paper_id(self):
            name = self.paper_var.get()
            for p in PAPERS:
                if p["name"] == name or p["id"] == name:
                    return p["id"]
            return "A4"

        def _profile_path(self):
            label = self.profile_var.get()
            for lab, path in self.profiles:
                if lab == label:
                    return path
            return ""

        def _layout_now(self):
            if not self.items:
                return None, None
            opts, pw, ph = self._current_opts()
            warnings = []
            good = [it for it in self.items if it.source_size()[0] > 0]
            for it in good:
                it.resolve_spec()
            if opts["layout"] == "mixed":
                pages = layout_mixed(good, pw, ph, opts["margin"], opts["gap"],
                                     opts["bleed"], opts["fit"], warnings)
            else:
                pages = layout_grouped(good, pw, ph, opts["margin"], opts["gap"],
                                       opts["bleed"], opts["fit"], warnings)
            self.preview_pages = pages
            return pages, opts

        def render_preview(self):
            pages, _ = self._layout_now()
            if pages is None:
                self.canvas.delete("all")
                self.canvas.update_idletasks()
                cw = max(self.canvas.winfo_width(), 300)
                self.canvas.create_text(cw // 2, 110, text="添加照片后自动预览",
                                        fill="#eee", font=UI_FONT)
                self.page_var.set("— / —")
                return
            n = len(pages)
            self.preview_page_no = min(self.preview_page_no, n - 1)
            self.page_var.set("%d / %d" % (self.preview_page_no + 1, n))
            page = pages[self.preview_page_no]
            opts, pw, ph = self._current_opts()
            # 预览精度按画布大小自适应（整页完整显示）
            self.canvas.update_idletasks()
            cw = max(self.canvas.winfo_width(), 300)
            ch = max(self.canvas.winfo_height(), 200)
            dpi = min(96.0, cw * 25.4 / max(pw, ph) * 0.97,
                      ch * 25.4 / max(pw, ph) * 0.97)
            try:
                img = render_page(page, pw, ph, dpi, opts["fit"],
                                  marks_mode=opts["marks"])
            except Exception as e:
                self.status_var.set("预览失败：%s" % e)
                return
            self.preview_img = pil_to_photo(img)
            self.canvas.delete("all")
            cw = max(self.canvas.winfo_width(), 300)
            self.canvas.create_image(max(10, (cw - img.size[0]) // 2), 10,
                                     image=self.preview_img, anchor="nw")
            total_copies = sum(len(p) for p in pages)
            self.status_var.set("共 %d 页 · 本次 %d 张（含份数）· 预览第 %d 页"
                                % (n, total_copies, self.preview_page_no + 1))

        def nav_page(self, delta):
            if self.preview_pages:
                n = len(self.preview_pages)
                self.preview_page_no = max(0, min(n - 1, self.preview_page_no + delta))
                self.render_preview()

        # ---------------- 打印 ----------------
        def _set_busy(self, busy):
            state = "disabled" if busy else "normal"
            for btn in (self.export_btn, self.print_btn):
                btn.config(state=state)

        def do_print(self):
            if self.exporting:
                return
            if not self.items:
                messagebox.showinfo(APP_TITLE, "请先添加照片")
                return
            if sys.platform != "win32":
                messagebox.showerror(APP_TITLE, "直接打印目前仅支持 Windows 系统")
                return
            printers = list_printers()
            if not printers:
                messagebox.showerror(APP_TITLE,
                                     "未找到打印机，请先在系统中添加打印机")
                return
            opts, _pw, _ph = self._current_opts(out_path="")
            try:
                pages = self._layout_now()[0]
                page_count = len(pages) if pages else 0
            except Exception:
                page_count = 0

            win = tk.Toplevel(self.root)
            win.title("打印设置")
            win.transient(self.root)
            win.resizable(False, False)
            body = ttk.Frame(win, padding=12)
            body.pack(fill="both", expand=True)

            def add_row(label):
                row = ttk.Frame(body)
                row.pack(fill="x", pady=3)
                ttk.Label(row, text=label, width=10).pack(side="left")
                return row

            row = add_row("打印机")
            pv = tk.StringVar()
            last = self._print_printer
            pv.set(last if last in printers else (default_printer() or printers[0]))
            printer_cb = ttk.Combobox(row, textvariable=pv, values=printers,
                                      state="readonly")
            printer_cb.pack(side="left", fill="x", expand=True)

            row_bin = add_row("纸盘")
            bin_var = tk.StringVar(value="驱动默认")
            bin_cb = ttk.Combobox(row_bin, textvariable=bin_var,
                                  state="readonly")
            bin_cb.pack(side="left", fill="x", expand=True)

            row_med = add_row("纸张类型")
            media_var = tk.StringVar(value="驱动默认")
            media_cb = ttk.Combobox(row_med, textvariable=media_var,
                                    state="readonly")
            media_cb.pack(side="left", fill="x", expand=True)

            row2 = add_row("分辨率")
            try:
                _cur = int(self.dpi_var.get())
            except ValueError:
                _cur = 0
            _pdpi = _cur if _cur in (300, 600, 900, 1200) else self._print_dpi
            dv = tk.StringVar(value=str(_pdpi))
            ttk.Combobox(row2, textvariable=dv,
                         values=["300", "600", "900", "1200"],
                         state="readonly", width=7).pack(side="left")
            ttk.Label(row2, text="DPI").pack(side="left", padx=(4, 20))
            ttk.Label(row2, text="份数").pack(side="left")
            copies_var = tk.StringVar(value="1")
            ttk.Spinbox(row2, from_=1, to=99, width=5,
                        textvariable=copies_var).pack(side="left", padx=4)

            row3 = add_row("双面")
            duplex_var = tk.StringVar(value="单面")
            duplex_cb = ttk.Combobox(row3, textvariable=duplex_var,
                                     state="readonly", width=16)
            duplex_cb.pack(side="left")
            ttk.Label(row3, text="颜色").pack(side="left", padx=(20, 4))
            color_var = tk.StringVar(value="彩色")
            color_cb = ttk.Combobox(row3, textvariable=color_var,
                                    state="readonly", width=8)
            color_cb.pack(side="left")

            def refresh_options(_e=None):
                o = printer_options(pv.get())
                bin_cb["values"] = ["驱动默认"] + [n for n, _i in o["bins"]]
                if bin_var.get() not in bin_cb["values"]:
                    bin_var.set("驱动默认")
                bin_cb.configure(state="readonly" if o["bins"] else "disabled")

                media_names = [n for n, _i in o["media"]]
                media_cb["values"] = ["驱动默认"] + media_names
                if media_var.get() not in media_cb["values"]:
                    media_var.set("驱动默认")
                media_cb.configure(
                    state="readonly" if media_names else "disabled")

                dup_values = (["单面", "双面：长边翻转", "双面：短边翻转"]
                              if o["duplex"] else ["单面"])
                duplex_cb["values"] = dup_values
                if duplex_var.get() not in dup_values:
                    duplex_var.set("单面")
                duplex_cb.configure(
                    state="readonly" if o["duplex"] else "disabled")

                color_values = ["彩色", "黑白"] if o["color"] else ["黑白"]
                color_cb["values"] = color_values
                if color_var.get() not in color_values:
                    color_var.set(color_values[0])
                color_cb.configure(
                    state="readonly" if o["color"] else "disabled")

            printer_cb.bind("<<ComboboxSelected>>", refresh_options)
            refresh_options()

            info = ("按当前排版设置直接打印，共 %d 页；纸张与方向由主界面决定。\n"
                    "打印会按上方分辨率重新渲染整页，不受导出 DPI 限制。\n"
                    "请确认打印机中装入 %s 纸张；裁切线靠近纸边时可能落在"
                    "不可打印区，建议页边距 ≥ 8mm。\n"
                    "1200 DPI 渲染较慢，A3 单页约占用 0.8 GB 内存。"
                    % (page_count, opts["paper"]))
            ttk.Label(body, text=info, foreground="#555",
                      justify="left").pack(fill="x", pady=(8, 10))

            btns = ttk.Frame(body); btns.pack(fill="x")
            ttk.Button(btns, text="取消",
                       command=win.destroy).pack(side="right")

            def start():
                try:
                    copies = max(1, int(copies_var.get()))
                except ValueError:
                    copies = 1
                try:
                    pdpi = int(dv.get())
                except ValueError:
                    pdpi = 600
                printer = pv.get()
                if not printer:
                    messagebox.showwarning(APP_TITLE, "请选择打印机", parent=win)
                    return
                self._print_printer = printer
                self._print_dpi = pdpi
                o = printer_options(printer)
                settings = {}
                bin_map = {n: i for n, i in o["bins"]}
                if bin_var.get() in bin_map:
                    settings["bin"] = bin_map[bin_var.get()]
                media_map = {n: i for n, i in o["media"]}
                if media_var.get() in media_map:
                    settings["media"] = media_map[media_var.get()]
                dup_map = {"单面": 1, "双面：长边翻转": 2,
                           "双面：短边翻转": 3}
                settings["duplex"] = dup_map.get(duplex_var.get(), 1)
                settings["color"] = ("color" if color_var.get() == "彩色"
                                     else "mono")
                win.destroy()
                self._start_print(opts, printer, pdpi, copies, settings)

            ttk.Button(btns, text="打印", command=start).pack(side="right", padx=6)
            win.bind("<Return>", lambda _e: start())
            win.bind("<Escape>", lambda _e: win.destroy())
            win.update_idletasks()
            x = self.root.winfo_rootx() + \
                (self.root.winfo_width() - win.winfo_width()) // 2
            y = self.root.winfo_rooty() + \
                (self.root.winfo_height() - win.winfo_height()) // 3
            win.geometry("+%d+%d" % (max(0, x), max(0, y)))
            win.grab_set()
            win.focus_set()

        def _start_print(self, opts, printer, print_dpi, copies, settings=None):
            if self.exporting:
                return
            self.exporting = True
            self._set_busy(True)
            self.progress.config(maximum=1, value=0)
            q = queue.Queue()

            def work():
                try:
                    stats = print_job(
                        self.items, opts, printer, print_dpi, copies,
                        progress_cb=lambda ph, c, t, m: q.put((ph, c, t, m)),
                        settings=settings)
                    q.put(("done", 0, 0, printer, stats))
                except Exception as e:
                    q.put(("error", 0, 0, str(e), traceback.format_exc()))

            threading.Thread(target=work, daemon=True).start()

            def poll():
                try:
                    msg = q.get_nowait()
                except queue.Empty:
                    self.root.after(100, poll)
                    return
                if msg[0] == "done":
                    self.progress.config(value=1)
                    self.exporting = False
                    self._set_busy(False)
                    stats = msg[4]
                    txt = ("已发送到打印机：%s\n\n页数：%d · 份数：%d\n"
                           "照片：%d 张\n纸张：%s\n"
                           "分辨率：%d DPI（驱动实际 %d DPI）"
                           % (stats["printer"], stats["pages"], stats["copies"],
                              stats["photos"], stats["paper"],
                              stats["dpi"], stats["dpi_actual"]))
                    if stats["warnings"]:
                        txt += "\n\n警告：\n· " + \
                               "\n· ".join(stats["warnings"][:8])
                    self.status_var.set("已发送打印任务：%s" % stats["printer"])
                    messagebox.showinfo("打印", txt)
                elif msg[0] == "error":
                    self.exporting = False
                    self._set_busy(False)
                    messagebox.showerror("打印失败",
                                         "%s\n\n详细：%s" % (msg[3], msg[4][-600:]))
                else:
                    phase, cur, total, text = msg
                    if total:
                        self.progress.config(maximum=total, value=cur)
                    self.status_var.set(text)
                    self.root.after(100, poll)

            poll()

        # ---------------- 导出 ----------------
        def do_export(self):
            if self.exporting:
                return
            if not self.items:
                messagebox.showinfo(APP_TITLE, "请先添加照片")
                return
            opts, _, _ = self._current_opts(out_path="")

            default_name = "照片拼版_%s_%s.pdf" % (
                opts["paper"], datetime.now().strftime("%m%d_%H%M"))
            out = filedialog.asksaveasfilename(
                title="保存拼版 PDF", defaultextension=".pdf",
                initialfile=default_name,
                filetypes=[("PDF 文件", "*.pdf")])
            if not out:
                return
            opts["out_path"] = out
            self.exporting = True
            self._set_busy(True)
            self.progress.config(maximum=1, value=0)
            q = queue.Queue()

            def work():
                try:
                    def cb(phase, cur, total, msg):
                        q.put((phase, cur, total, msg))
                    out_path, stats = run_export(self.items, opts, cb)
                    q.put(("done", 0, 0, out_path, stats))
                except Exception as e:
                    q.put(("error", 0, 0, str(e),
                           traceback.format_exc()))

            threading.Thread(target=work, daemon=True).start()

            def poll():
                try:
                    msg = q.get_nowait()
                except queue.Empty:
                    self.root.after(100, poll)
                    return
                if msg[0] == "done":
                    self.progress.config(value=1)
                    self.exporting = False
                    self._set_busy(False)
                    out_path, stats = msg[3], msg[4]
                    txt = ("导出成功！\n\n%s\n\n页数：%d\n照片：%d 张\n"
                           "纸张：%s · %d DPI\n色彩：%s"
                           % (out_path, stats["pages"], stats["photos"],
                              stats["paper"], stats["dpi"],
                              stats["cmyk"] or "sRGB (RGB)"))
                    if stats["warnings"]:
                        txt += "\n\n警告：\n· " + "\n· ".join(stats["warnings"][:8])
                    self.status_var.set("已导出 %s" % out_path)
                    messagebox.showinfo("导出成功", txt)
                    if self.open_var.get():
                        open_path(out_path)
                elif msg[0] == "error":
                    self.exporting = False
                    self._set_busy(False)
                    messagebox.showerror("导出失败",
                                         "%s\n\n详细：%s" % (msg[3], msg[4][-600:]))
                else:
                    phase, cur, total, text = msg
                    if phase == "render" and total:
                        self.progress.config(maximum=total, value=cur)
                    self.status_var.set(text)
                    self.root.after(100, poll)

            poll()

        def _on_close(self):
            self._save_config()
            self.root.destroy()

    root = tk.Tk()
    try:
        _icon = os.path.join(_bundle_dir(), "assets", "app.ico")
        if sys.platform == "win32" and os.path.exists(_icon):
            root.iconbitmap(default=_icon)
    except Exception:
        pass
    app = App(root)
    if smoke_dir:
        # 自检模式：载入照片→刷新预览→截屏→退出（不进入主循环）
        import time as _time
        root.deiconify()
        root.lift()
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        root.focus_force()
        paths = []
        for dp, _dn, fns in os.walk(smoke_dir):
            paths.extend(os.path.join(dp, f) for f in sorted(fns)
                         if os.path.splitext(f)[1].lower() in IMAGE_EXTS)
        app._add_paths(paths[:8])
        for _ in range(30):
            root.update_idletasks()
            root.update()
            _time.sleep(0.05)
        app.render_preview()
        for _ in range(10):
            root.update_idletasks()
            root.update()
            _time.sleep(0.05)
        shot = os.path.join(os.getcwd(), "gui_smoke.png")

        def _max_right(w, ox=0):
            ox += w.winfo_x()
            r = ox + w.winfo_width()
            for c in w.winfo_children():
                r = max(r, _max_right(c, ox))
            return r

        print("GUI 自检：窗口 %dx%d，设置面板内容 %d/%d px，预览 %s 页" % (
            root.winfo_width(), root.winfo_height(),
            _max_right(app.sf.inner), app.sf.canvas.winfo_width(),
            len(app.preview_pages) if app.preview_pages else 0))
        if os.environ.get("PHOTONEST_SMOKE_PRINT"):
            app.do_print()
            for _ in range(20):
                root.update_idletasks()
                root.update()
                _time.sleep(0.05)
            dialogs = [w for w in root.winfo_children()
                       if isinstance(w, tk.Toplevel)]
            if dialogs:
                dlg = dialogs[0]
                print("打印对话框：%s，%dx%d px，内容宽 %d，需求 %dx%d" % (
                    dlg.title(), dlg.winfo_width(), dlg.winfo_height(),
                    _max_right(dlg), dlg.winfo_reqwidth(), dlg.winfo_reqheight()))
                combos = []

                def _walk(w):
                    for c in w.winfo_children():
                        if isinstance(c, ttk.Combobox):
                            combos.append(c)
                        _walk(c)

                _walk(dlg)
                print("打印设置项：%s" % [len(c["values"]) for c in combos])
                dlg.grab_release()
                dlg.destroy()
            else:
                print("打印对话框：未打开")
            root.destroy()
            return
        try:
            root.lift()
            root.update_idletasks()
            root.update()
            if sys.platform == "win32":
                from PIL import ImageGrab
                x, y = root.winfo_rootx(), root.winfo_rooty()
                w, h = root.winfo_width(), root.winfo_height()
                ImageGrab.grab(bbox=(x, y, x + w, y + h)).save(shot)
            else:
                shot = "/tmp/gui_smoke.png"
                subprocess.run(["import", "-window", "root", shot], timeout=15)
        except Exception:
            pass
        root.destroy()
        print("GUI 自检完成，截图见 %s" % shot)
        return
    root.mainloop()


# ----------------------------------------------------------------------------
# 入口
# ----------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description=APP_TITLE)
    parser.add_argument("--cli", nargs="+", metavar="来源", default=None,
                        help="命令行模式：图片文件/文件夹列表")
    parser.add_argument("--out", default="照片拼版.pdf", help="输出 PDF 路径")
    parser.add_argument("--paper", default="A4", choices=list(PAPER_BY_ID))
    parser.add_argument("--orientation", default="portrait",
                        choices=["portrait", "landscape"])
    parser.add_argument("--size", default="auto",
                        help="规格 id，如 4R/5R/6R/1in/auto")
    parser.add_argument("--copies", type=int, default=1)
    parser.add_argument("--layout", default="grouped",
                        choices=["grouped", "mixed"])
    parser.add_argument("--fit", default="cover", choices=["cover", "contain"])
    parser.add_argument("--margin", type=float, default=5)
    parser.add_argument("--gap", type=float, default=3)
    parser.add_argument("--bleed", type=float, default=0)
    parser.add_argument("--dpi", type=int, default=300,
                        help="PDF 导出分辨率（72–1200）")
    parser.add_argument("--marks", default="corner",
                        choices=["none", "corner", "frame"])
    parser.add_argument("--color", default="rgb", choices=["rgb", "cmyk"])
    parser.add_argument("--profile", default="", help="ICC 配置文件路径")
    parser.add_argument("--intent", type=int, default=1, choices=[0, 1, 2, 3])
    parser.add_argument("--quality", type=int, default=92)
    parser.add_argument("--open", action="store_true", help="完成后打开")
    parser.add_argument("--print", dest="do_print", action="store_true",
                        help="直接打印（Windows，配合 --cli 使用）")
    parser.add_argument("--printer", default="",
                        help="打印机名称（默认系统默认打印机）")
    parser.add_argument("--print-dpi", type=int, default=600,
                        choices=[300, 600, 900, 1200],
                        help="打印分辨率 DPI（最高 1200）")
    parser.add_argument("--print-copies", type=int, default=1,
                        help="打印份数")
    parser.add_argument("--print-out", default="",
                        help="输出到文件（虚拟打印机，如 Microsoft Print to PDF）")
    parser.add_argument("--tray", default="",
                        help="纸盘名称或编号（如 纸盘2 / 3）")
    parser.add_argument("--media", default="",
                        help="纸张类型名称或编号（如 光面纸 / 273）")
    parser.add_argument("--duplex", default="",
                        choices=["", "simplex", "long", "short"],
                        help="双面打印：simplex 单面 / long 长边 / short 短边")
    parser.add_argument("--mono", action="store_true", help="黑白打印")
    parser.add_argument("--selftest", action="store_true", help="运行自检")
    parser.add_argument("--smoke", metavar="目录", default=None,
                        help="GUI 自检：载入该目录照片并截屏后退出")
    args = parser.parse_args()

    if not 72 <= args.dpi <= 1200:
        sys.exit("--dpi 需在 72–1200 之间")

    if args.selftest:
        selftest("selftest_output")
        return
    if args.smoke:
        gui_main(smoke_dir=args.smoke)
        return
    if args.cli:
        if args.size != "auto" and args.size != "orig" \
                and args.size not in SPEC_BY_ID:
            sys.exit("未知规格：%s（可用：%s 或 orig）"
                     % (args.size, ",".join(SPEC_IDS)))
        cli_main(args)
        return
    gui_main()


if __name__ == "__main__":
    main()
