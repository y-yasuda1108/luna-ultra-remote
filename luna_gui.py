#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Luna Ultra 管理ツール GUI版（tkinter、標準ライブラリのみ）

プロトコル実装は luna_tool.py / luna_control.py / luna_files.py /
luna_preview.py（LunaBridge Apache-2.0 からの移植）を再利用します。
プレビュー表示には外部 ffmpeg が必要です（無い場合は生保存のみ）。
実行: py luna_gui.py
"""
import asyncio
import json
import math
import os
import queue
import threading
import tkinter as tk
from tkinter import filedialog, font as tkfont, messagebox, ttk

import luna_ai as lai
import luna_paths
import luna_control as lc
import luna_extras as le
import luna_stream as ls
import luna_tracking as ltr
import luna_files as lf
import luna_ideas as lid
import luna_remote as lrm
import luna_preview as lp
import luna_process
import luna_tool as lt
import luna_transfer as ltf
import luna_update as lup

HOST, PORT = "192.168.42.1", 6666

# ============================================================
# フォント描画（滑らかさ対策）
# - 日本語UI向けの滑らかなフォントを優先順に選択する
#   （Windows: Yu Gothic UI → Meiryo UI → Segoe UI。通常ウェイトのみ、
#    Light/Semilightは細くて読みづらいため使わない v20261222-2230）
# - WindowsではTk生成前にDPI認識を有効化し、拡大表示でも
#   ビットマップ拡大でぼやけず、ClearTypeで描画させる
# - tk scaling を実DPIに合わせ、ポイント指定が実寸になるようにする
# ============================================================
_FONT_CANDIDATES = ("Yu Gothic UI", "Yu Gothic", "Meiryo UI", "Meiryo",
                    "Segoe UI", "Noto Sans CJK JP", "Noto Sans JP",
                    "Hiragino Sans", "sans-serif")
_MONO_CANDIDATES = ("Cascadia Mono", "Consolas", "Yu Gothic UI",
                    "Meiryo UI", "monospace")


def pick_font_family(available, candidates=_FONT_CANDIDATES):
    """利用可能フォント集合から候補順に最初に見つかったものを返す。"""
    avail = {str(a).lower(): a for a in (available or ())}
    for cand in candidates:
        if cand.lower() in avail:
            return avail[cand.lower()]
    return candidates[-1]


def dpi_scaling(dpi):
    """実DPIからtk scaling（ポイント→ピクセル係数）を求める。"""
    try:
        dpi = float(dpi)
    except (TypeError, ValueError):
        return 1.0
    if dpi <= 0:
        return 1.0
    return max(0.75, min(3.0, dpi / 72.0))


def enable_dpi_awareness():
    """WindowsでDPI認識を有効化する（Tk生成前に呼ぶこと）。

    Per-Monitor V2 → Per-Monitor → System の順に試す。
    Windows以外・失敗時はFalseを返し、通常描画にフォールバックする。
    """
    if os.name != "nt":
        return False
    try:
        import ctypes
        try:  # Per-Monitor V2 (Windows 10 1703+)
            ctypes.windll.user32.SetProcessDpiAwarenessContext(
                ctypes.c_void_p(-4))  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
            return True
        except Exception:
            pass
        try:  # Per-Monitor (Windows 8.1+)
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
            return True
        except Exception:
            pass
        ctypes.windll.user32.SetProcessDPIAware()  # System DPI aware
        return True
    except Exception:
        return False


def setup_fonts(root):
    """滑らかな日本語フォントを選び、名前付きフォントとscalingを設定。

    戻り値: (通常フォント名, 等幅フォント名)
    """
    try:
        available = tkfont.families(root)
    except Exception:
        available = ()
    family = pick_font_family(available)
    mono = pick_font_family(available, _MONO_CANDIDATES)
    # 実DPIに合わせてポイント指定を実寸化（ぼやけ・にじみ防止）
    try:
        dpi = root.winfo_fpixels("1i")
        root.tk.call("tk", "scaling", dpi_scaling(dpi))
    except Exception:
        pass
    # 名前付きフォントを一括で置き換え（Combobox一覧等の既定も含む）
    named = {"TkDefaultFont": (family, 10), "TkTextFont": (family, 10),
             "TkMenuFont": (family, 10), "TkHeadingFont": (family, 10, "bold"),
             "TkCaptionFont": (family, 10), "TkSmallCaptionFont": (family, 9),
             "TkIconFont": (family, 10), "TkTooltipFont": (family, 9),
             "TkFixedFont": (mono, 9)}
    for name, spec in named.items():
        try:
            f = tkfont.nametofont(name, root=root)
            f.configure(family=spec[0], size=spec[1],
                        weight=spec[2] if len(spec) > 2 else "normal")
        except Exception:
            pass
    # Comboboxのドロップダウン一覧・Entry等の既定フォント
    try:
        root.option_add("*TCombobox*Listbox.font", (family, 10))
        root.option_add("*Font", (family, 10))
    except Exception:
        pass
    return family, mono


# ============================================================
# ダークUI配色とプルダウン（Combobox）の統一
# ============================================================
# 基本は白黒グレー（v20261222-2310 安田さん指示）。
# 色を使うのは REC表示の赤と、警告など必要な箇所のオレンジだけ。
# 青などのアクセント色は使わない。選択状態は白地＋黒文字で示す。
UI_BG, UI_PANEL, UI_CARD = "#000000", "#101010", "#1c1c1c"
UI_SURFACE, UI_CARD_HI = "#161616", "#2a2a2a"
UI_FG, UI_MUTED, UI_ACCENT, UI_RED = "#f5f5f5", "#c9c9c9", "#ffffff", "#ff2d2d"
UI_ORANGE, UI_FAINT = "#ff9500", "#aeaeae"
UI_TEAL = "#d4d4d4"  # 旧名互換（色は使わない）
UI_BORDER, UI_ACTIVE = "#2c2c2c", "#2a2a2a"


# ============================================================
# UIスケーリング（v20261222-2120）
# 1280px幅を基準に、ウィンドウ拡大／全画面へ比例して
# ボタン・ピル・フォント・余白を大きくする。
# ============================================================
UI_BASE_WIDTH = 1280
UI_BASE_HEIGHT = 880
UI_SCALE_MIN = 0.90
UI_SCALE_MAX = 1.60


def ui_scale_for_width(width):
    """ウィンドウ幅からUI倍率を求める（1280pxで1.0、0.90〜1.60）。"""
    try:
        width = float(width)
    except (TypeError, ValueError):
        return 1.0
    if width <= 0:
        return 1.0
    return max(UI_SCALE_MIN, min(UI_SCALE_MAX, width / UI_BASE_WIDTH))


def ui_scale_for_size(width, height):
    """ウィンドウの幅・高さ両方に収まるUI倍率を求める。

    幅だけで決めると 1920x1080 最大化で 1.5 倍になり、基準高さ
    880px のレイアウトが 1320px 相当へ膨らんで、右パネルが
    ピル行・下段へ重なる。高さ側の倍率も上限にして防ぐ。
    """
    try:
        width = float(width)
        height = float(height)
    except (TypeError, ValueError):
        return ui_scale_for_width(width)
    if width <= 0:
        return 1.0
    if height <= 0:
        return ui_scale_for_width(width)
    scale = min(width / UI_BASE_WIDTH, height / UI_BASE_HEIGHT)
    return max(UI_SCALE_MIN, min(UI_SCALE_MAX, scale))


def scaled_px(value, scale, minimum=0):
    """基準ピクセル値をUI倍率で拡縮する。"""
    return max(int(minimum), int(round(float(value) * float(scale))))


def scaled_font_spec(spec, scale):
    """(family, size[, weight...]) のサイズだけをUI倍率で拡縮する。"""
    if not spec:
        return spec
    spec = tuple(spec)
    if len(spec) < 2:
        return spec
    try:
        size = float(spec[1])
    except (TypeError, ValueError):
        return spec
    # Tkの負サイズはピクセル指定なので符号を保つ
    scaled = scaled_px(abs(size), scale, minimum=1)
    return (spec[0], -scaled if size < 0 else scaled) + spec[2:]


def scaled_padding(padding, scale):
    """padding / padx / pady（数値・タプル・リスト）をUI倍率で拡縮する。"""
    if isinstance(padding, (tuple, list)):
        return tuple(scaled_px(v, scale) for v in padding)
    return scaled_px(padding, scale)


def dark_combobox_options(family, scale=1.0):
    """プルダウン一覧（popdown Listbox）のダーク配色 option_add 用辞書。

    ttk の TCombobox 本体は style.configure / style.map で塗るが、
    開いた一覧は通常の Listbox なので option database で塗らないと
    白地に黒文字のままになる（2026-12-22 安田さん指摘）。
    """
    return {
        "*TCombobox*Listbox.background": UI_CARD,
        "*TCombobox*Listbox.foreground": UI_FG,
        "*TCombobox*Listbox.selectBackground": UI_ACCENT,
        "*TCombobox*Listbox.selectForeground": "#000000",
        "*TCombobox*Listbox.font": scaled_font_spec((family, 10), scale),
        "*TCombobox*Listbox.borderWidth": scaled_px(1, scale, minimum=1),
        "*TCombobox*Listbox.highlightThickness": 0,
        "*TCombobox*Listbox.relief": "flat",
    }


def style_dark_combobox(root, style, family, scale=1.0):
    """全 Combobox（Dark.TCombobox / 既定 TCombobox）と Entry をダーク化。"""
    for name in ("Dark.TCombobox", "TCombobox"):
        style.configure(name, font=scaled_font_spec((family, 10), scale),
                        padding=scaled_padding((10, 6), scale),
                        background=PILL_FILL, fieldbackground=PILL_FILL,
                        foreground=UI_FG, arrowcolor=UI_FG,
                        bordercolor=PILL_FILL, lightcolor=PILL_FILL,
                        darkcolor=PILL_FILL, insertcolor=UI_FG,
                        selectbackground=UI_ACCENT,
                        selectforeground="#000000", relief="flat")
        style.map(name,
                  background=[("readonly", PILL_FILL), ("active", PILL_HOVER),
                              ("disabled", "#141414")],
                  fieldbackground=[("readonly", PILL_FILL),
                                   ("disabled", "#141414")],
                  foreground=[("readonly", UI_FG), ("disabled", "#989898")],
                  arrowcolor=[("disabled", "#989898")],
                  selectbackground=[("readonly", UI_ACCENT)],
                  selectforeground=[("readonly", "#000000")],
                  bordercolor=[("focus", FEEDBACK_COLORS["focus_border"]),
                               ("active", FEEDBACK_COLORS["focus_border"]),
                               ("pressed", UI_ACCENT)])
    style.configure("TEntry", font=scaled_font_spec((family, 10), scale),
                    padding=scaled_padding((10, 6), scale),
                    fieldbackground=UI_CARD, background=UI_CARD,
                    foreground=UI_FG, insertcolor=UI_FG,
                    bordercolor=UI_CARD, lightcolor=UI_CARD,
                    darkcolor=UI_CARD, selectbackground=UI_ACCENT,
                    selectforeground="#000000", relief="flat")
    style.map("TEntry",
              fieldbackground=[("disabled", "#141414")],
              foreground=[("disabled", "#989898")])
    for pattern, value in dark_combobox_options(family, scale).items():
        try:
            root.option_add(pattern, value)
        except Exception:
            pass



def apply_modern_flat_layouts(style):
    """clam のベベル（立体枠）を外し、フラットな現代UIのレイアウトにする。

    ttk はテーマ要素で描くため、色だけ変えると一昔前の立体ボタンになる。
    レイアウトから border/focus 要素を外し、背景＋ラベルだけにすることで
    カード／ピル型の見た目にする（角丸は tkinter の制約で近似）。
    """
    layouts = {
        "Dark.TButton": [("Button.background", {"sticky": "nswe", "children": [
            ("Button.padding", {"sticky": "nswe", "children": [
                ("Button.label", {"sticky": "nswe"})]})]})],
        "Accent.TButton": [("Button.background", {"sticky": "nswe", "children": [
            ("Button.padding", {"sticky": "nswe", "children": [
                ("Button.label", {"sticky": "nswe"})]})]})],
        "Rec.TButton": [("Button.background", {"sticky": "nswe", "children": [
            ("Button.padding", {"sticky": "nswe", "children": [
                ("Button.label", {"sticky": "nswe"})]})]})],
        # トグルはチェック四角を隠し、選択色で示すチップ型
        "Toggle.TCheckbutton": [("Checkbutton.background", {"sticky": "nswe", "children": [
            ("Checkbutton.padding", {"sticky": "nswe", "children": [
                ("Checkbutton.label", {"sticky": "nswe"})]})]})],
        # レンズ切替はセグメント型（丸印を隠し選択背景で示す）
        "Dark.TRadiobutton": [("Radiobutton.background", {"sticky": "nswe", "children": [
            ("Radiobutton.padding", {"sticky": "nswe", "children": [
                ("Radiobutton.label", {"sticky": "nswe"})]})]})],
        "Pill.TButton": [("Button.background", {"sticky": "nswe", "children": [
            ("Button.padding", {"sticky": "nswe", "children": [
                ("Button.label", {"sticky": "nswe"})]})]})],
        "Seg.TButton": [("Button.background", {"sticky": "nswe", "children": [
            ("Button.padding", {"sticky": "nswe", "children": [
                ("Button.label", {"sticky": "nswe"})]})]})],
        "SegSmall.TButton": [("Button.background", {"sticky": "nswe", "children": [
            ("Button.padding", {"sticky": "nswe", "children": [
                ("Button.label", {"sticky": "nswe"})]})]})],
        "SegSmallOn.TButton": [("Button.background", {"sticky": "nswe", "children": [
            ("Button.padding", {"sticky": "nswe", "children": [
                ("Button.label", {"sticky": "nswe"})]})]})],
        "SegOn.TButton": [("Button.background", {"sticky": "nswe", "children": [
            ("Button.padding", {"sticky": "nswe", "children": [
                ("Button.label", {"sticky": "nswe"})]})]})],
        "Pill.TCheckbutton": [("Checkbutton.background", {"sticky": "nswe", "children": [
            ("Checkbutton.padding", {"sticky": "nswe", "children": [
                ("Checkbutton.label", {"sticky": "nswe"})]})]})],
        "Dark.TNotebook.Tab": [("Notebook.tab", {"sticky": "nswe", "children": [
            ("Notebook.padding", {"side": "top", "sticky": "nswe", "children": [
                ("Notebook.label", {"side": "top", "sticky": ""})]})]})],
        # スクロールバーは矢印なしの細いサムだけ
        "Dark.Vertical.TScrollbar": [
            ("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
                ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})],
        "Horizontal.TScale": [("Horizontal.Scale.trough", {"sticky": "we", "children": [
            ("Horizontal.Scale.slider", {"side": "left", "sticky": ""})]})],
    }
    for name, layout in layouts.items():
        try:
            style.layout(name, layout)
        except Exception:
            pass


def rounded_rect_points(x1, y1, x2, y2, r=10):
    """角丸矩形の頂点列を返す（再描画時のcoords更新にも使う）。"""
    r = max(0, min(r, (x2 - x1) // 2, (y2 - y1) // 2))
    return [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r,
            x2, y2, x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r,
            x1, y1 + r, x1, y1]


def rounded_rect(canvas, x1, y1, x2, y2, r=10, **kw):
    """Canvas に角丸矩形を描く（ジョイスティック／RECピル等）。"""
    return canvas.create_polygon(
        rounded_rect_points(x1, y1, x2, y2, r), smooth=True, **kw)


# DK Camera Deck参照: 完全な丸ピル（両端が半円）のボタン配色
PILL_FILL = "#2c2c2c"
PILL_HOVER = "#3a3a3a"
PILL_SELECTED = "#ffffff"  # 選択中は白地
PILL_DISABLED = "#1c1c1c"
PILL_TEXT = "#f5f5f5"
PILL_DISABLED_TEXT = "#989898"
PILL_SELECTED_TEXT = "#000000"  # 白地の上は黒文字
SEGMENT_FILL = "#232323"
SEGMENT_SELECTED = "#3a3a3a"


def pill_fill(selected=False, hover=False, pressed=False, disabled=False,
              selected_fill=PILL_SELECTED):
    """ピルの状態から塗り色を返す（通常#2c2c2c/選択は白地）。"""
    if disabled:
        return PILL_DISABLED
    if selected:
        return selected_fill
    if pressed:
        return "#484848"
    if hover:
        return PILL_HOVER
    return PILL_FILL


def pill_width(text_width, padding=26, min_width=44):
    """文字幅からピル幅を求める（左右に十分な余白を取る）。"""
    return max(int(min_width), int(text_width) + int(padding))


def segment_positions(widths, gap=2, pad=3):
    """セグメント内の各ピルx座標と全体幅を返す。"""
    xs, x = [], pad
    for w in widths:
        xs.append(x)
        x += int(w) + gap
    return xs, (x - gap + pad if widths else pad * 2)


class RoundedPill(tk.Canvas):
    """Canvas描画の丸ピルボタン／トグル（両端が半円）。

    ttkボタンは角丸にできないため、参照デザイン（DK Camera Deck）の
    ピル型はCanvasで描く。variableを渡すとトグルとして働く。
    """

    def __init__(self, parent, text="", font=None, command=None,
                 variable=None, textvariable=None, disabled=False,
                 selected=False, bg=UI_BG, height=28, min_width=44,
                 selected_fill=PILL_SELECTED, selected_text=PILL_SELECTED_TEXT,
                 interactive=True):
        self._text = text
        self._base_font = tuple(font or ("sans-serif", 9))
        self._font = self._base_font
        self._scale = 1.0
        self._command = command
        self._variable = variable
        self._textvariable = textvariable
        self._disabled = bool(disabled)
        self._selected = bool(selected)
        self._selected_fill = selected_fill
        self._selected_text = selected_text
        self._interactive = interactive and not disabled
        self._hover = self._pressed = False
        self._base_height = int(height)
        self._base_min_width = int(min_width)
        self._height = self._base_height
        self._min_width = self._base_min_width
        super().__init__(parent, bg=bg, highlightthickness=0,
                         borderwidth=0,
                         cursor="hand2" if self._interactive else "")
        self._resize()
        self._draw()
        if variable is not None:
            variable.trace_add("write", lambda *_a: self._draw())
        if textvariable is not None:
            textvariable.trace_add("write", lambda *_a: self._relayout())
        if self._interactive:
            self.bind("<Enter>", self._on_enter)
            self.bind("<Leave>", self._on_leave)
            self.bind("<ButtonPress-1>", self._on_press)
            self.bind("<ButtonRelease-1>", self._on_release)

    def _label(self):
        if self._textvariable is not None:
            return str(self._textvariable.get())
        return self._text

    def _measure(self):
        f = tkfont.Font(family=self._font[0], size=self._font[1],
                        weight=self._font[2] if len(self._font) > 2 else "normal")
        return f.measure(self._label())

    def _resize(self):
        self._width = pill_width(
            self._measure(), padding=scaled_px(26, self._scale),
            min_width=self._min_width)
        super().configure(width=self._width, height=self._height)

    def _relayout(self):
        self._resize()
        self._draw()

    def set_scale(self, scale):
        """UI倍率に合わせてフォント・高さ・余白を拡縮して再描画する。"""
        scale = float(scale)
        if abs(scale - self._scale) < 0.001:
            return
        self._scale = scale
        self._font = scaled_font_spec(self._base_font, scale)
        self._height = scaled_px(self._base_height, scale, minimum=18)
        self._min_width = scaled_px(self._base_min_width, scale, minimum=30)
        self._relayout()

    def _is_selected(self):
        if self._variable is not None:
            return bool(self._variable.get())
        return self._selected

    def set_selected(self, value):
        self._selected = bool(value)
        self._draw()

    def configure(self, **kw):  # state指定だけ受け付け、他はCanvasへ
        if "state" in kw:
            self._disabled = kw.pop("state") == "disabled"
            self._interactive = not self._disabled
            super().configure(cursor="hand2" if self._interactive else "")
            self._draw()
        if kw:
            super().configure(**kw)

    config = configure

    def _draw(self):
        self.delete("all")
        sel = self._is_selected()
        fill = pill_fill(sel, self._hover, self._pressed, self._disabled,
                         selected_fill=self._selected_fill)
        rounded_rect(self, 1, 1, self._width - 1, self._height - 1,
                     r=(self._height - 2) // 2, fill=fill, outline="")
        fg = (PILL_DISABLED_TEXT if self._disabled else
              self._selected_text if sel else PILL_TEXT)
        self.create_text(self._width // 2, self._height // 2,
                         text=self._label(), fill=fg, font=self._font)

    def _on_enter(self, _e):
        self._hover = True
        self._draw()

    def _on_leave(self, _e):
        self._hover = self._pressed = False
        self._draw()

    def _on_press(self, _e):
        self._pressed = True
        self._draw()

    def _on_release(self, e):
        was = self._pressed
        self._pressed = False
        inside = 0 <= e.x < self._width and 0 <= e.y < self._height
        if was and inside and not self._disabled:
            if self._variable is not None:
                self._variable.set(not bool(self._variable.get()))
            self._draw()
            if self._command:
                self._command()
        else:
            self._draw()


class RoundedSegment(tk.Canvas):
    """丸いコンテナ＋丸ピルのセグメントコントロール。"""

    def __init__(self, parent, labels, font, command=None, selected=None,
                 disabled=(), bg=UI_BG, selected_text="#ffffff"):
        self._command = command
        self._labels = tuple(labels)
        self._base_font = tuple(font)
        self._scale = 1.0
        self._pills = {}
        self._window_ids = {}
        super().__init__(parent, bg=bg, highlightthickness=0,
                         borderwidth=0, width=10, height=34)
        for label in self._labels:
            pill = RoundedPill(
                self, text=label, font=font, bg=SEGMENT_FILL, height=28,
                disabled=label in disabled, selected=(label == selected),
                selected_fill=SEGMENT_SELECTED,
                selected_text=selected_text,
                command=(lambda n=label: self._choose(n)) if command else None)
            self._pills[label] = pill
        self._bg_id = rounded_rect(
            self, 1, 1, 9, 33, r=16,
            fill=SEGMENT_FILL, outline=UI_BORDER, width=1)
        for label in self._labels:
            self._window_ids[label] = self.create_window(
                3, 3, window=self._pills[label], anchor="nw")
        self._layout()

    def _layout(self):
        scale = self._scale
        gap = scaled_px(2, scale, minimum=1)
        pad = scaled_px(3, scale, minimum=2)
        widths = [self._pills[label]._width for label in self._labels]
        xs, total = segment_positions(widths, gap=gap, pad=pad)
        height = scaled_px(34, scale, minimum=24)
        super().configure(width=total, height=height)
        self.coords(self._bg_id, *rounded_rect_points(
            1, 1, total - 1, height - 1, r=height // 2))
        y = max(1, (height - scaled_px(28, scale, minimum=18)) // 2)
        for label, x in zip(self._labels, xs):
            self.coords(self._window_ids[label], x, y)
        self._width = total
        self._height = height

    def set_scale(self, scale):
        """UI倍率に合わせて内部ピルとコンテナを拡縮する。"""
        scale = float(scale)
        if abs(scale - self._scale) < 0.001:
            return
        self._scale = scale
        for pill in self._pills.values():
            pill.set_scale(scale)
        self._layout()

    def _choose(self, name):
        self.set_selected(name)
        if self._command:
            self._command(name)

    def set_selected(self, name):
        for label, pill in self._pills.items():
            pill.set_selected(label == name)


class ExposurePill(tk.Canvas):
    """露出ピル: 角丸矩形にラベル（上・小）と値（下）を表示。"""

    def __init__(self, parent, label, value="-", font=None, mono=None,
                 bg=UI_BG):
        self._label = label
        self._value = value
        self._base_font = tuple(font or ("sans-serif", 8))
        self._base_mono = tuple(mono or self._base_font)
        self._font = self._base_font
        self._mono = self._base_mono
        self._scale = 1.0
        super().__init__(parent, bg=bg, highlightthickness=0,
                         borderwidth=0, width=66, height=44)
        self._layout()

    def _layout(self):
        scale = self._scale
        f = tkfont.Font(family=self._font[0], size=self._font[1],
                        weight=self._font[2] if len(self._font) > 2 else "normal")
        width = max(scaled_px(66, scale, minimum=48),
                    f.measure(self._label) + scaled_px(20, scale))
        height = scaled_px(44, scale, minimum=32)
        super().configure(width=width, height=height)
        self.delete("all")
        rounded_rect(self, 1, 1, width - 1, height - 1,
                     r=scaled_px(10, scale, minimum=6),
                     fill=PILL_FILL, outline="")
        x = scaled_px(10, scale, minimum=6)
        self.create_text(x, scaled_px(13, scale), text=self._label,
                         fill="#d1d1d1", font=self._font, anchor="w")
        value_font = scaled_font_spec((self._base_mono[0], 11), scale)
        self.create_text(x, scaled_px(31, scale), text=self._value,
                         fill=PILL_TEXT, font=value_font, anchor="w")
        self._width = width
        self._height = height

    def set_scale(self, scale):
        """UI倍率に合わせてフォント・幅・高さを拡縮する。"""
        scale = float(scale)
        if abs(scale - self._scale) < 0.001:
            return
        self._scale = scale
        self._font = scaled_font_spec(self._base_font, scale)
        self._mono = scaled_font_spec(self._base_mono, scale)
        self._layout()


# ============================================================
# ズームレバー（v20261222-2300）
# ttk.Scale の素っ気ないスライダーを、目盛り・グリップ付きノブ・
# 倍率表示を持つ Canvas 描画のカメラ風レバーへ置き換える。
# 位置↔倍率は対数マッピング（1x付近を細かく、望遠側を粗く）。
# ============================================================
ZOOM_LEVER_TICKS_WIDE = (1.0, 2.0, 5.0, 10.0, 15.0)
ZOOM_LEVER_TICKS_TELE = (4.5, 9.0, 13.5, 18.0, 22.5)
ZOOM_LEVER_BASE_W = 176
ZOOM_LEVER_BASE_H = 74
ZOOM_LEVER_KNOB_D = 18  # 塗りつぶし白丸ノブの直径（基準px、UI倍率で拡縮）


def zoom_lever_fraction(value, lo, hi):
    """倍率→レバー位置（0〜1、対数）。範囲外はクランプ。"""
    lo, hi = float(lo), float(hi)
    if lo <= 0 or hi <= lo:
        return 0.0
    try:
        value = float(value)
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(value):
        return 0.0
    value = max(lo, min(hi, value))
    return math.log(value / lo) / math.log(hi / lo)


def zoom_lever_value(fraction, lo, hi):
    """レバー位置（0〜1）→倍率（対数の逆変換）。"""
    lo, hi = float(lo), float(hi)
    if lo <= 0 or hi <= lo:
        return lo
    fraction = max(0.0, min(1.0, float(fraction)))
    return lo * (hi / lo) ** fraction


def zoom_tick_label(value):
    """目盛りラベル（1 / 2 / 5 / 10 / 15、テレは 4.5 等）。"""
    value = float(value)
    return f"{value:g}"


class ZoomLever(tk.Canvas):
    """Canvas描画のズームレバー（ドラッグ／ホイール／矢印キー）。

    - 溝（トラック）は塗り分け: ノブまで白、残りはダーク
    - 目盛り（広角 1/2/5/10/15x、望遠 4.5/9/13.5/18/22.5x）と
      その間の副目盛り、両端に W / T
    - ノブは小さな塗りつぶしの白丸（同心円・中心ドットなし）
    - 上段にレンズ表示（広角／望遠＋範囲）と倍率の大表示
    値の変更は variable へ書き、command を呼ぶ（送信の間引きは
    呼び出し側 ZoomLiveCoordinator が従来通り行う）。
    """

    def __init__(self, parent, variable, font=None, mono=None,
                 command=None, release_command=None, bg=UI_PANEL):
        self._variable = variable
        self._command = command
        self._release_command = release_command
        self._base_font = tuple(font or ("sans-serif", 9, "bold"))
        self._base_mono = tuple(mono or ("monospace", 10))
        self._scale = 1.0
        self._min, self._max = 1.0, 15.0
        self._ticks = ZOOM_LEVER_TICKS_WIDE
        self._lens_label = "広角"
        self._hover = self._dragging = False
        self._wheel_timer = None
        self._width = ZOOM_LEVER_BASE_W
        self._height = ZOOM_LEVER_BASE_H
        super().__init__(parent, bg=bg, highlightthickness=0,
                         borderwidth=0, width=self._width,
                         height=self._height, cursor="hand2",
                         takefocus=1)
        self._draw()
        variable.trace_add("write", lambda *_a: self._draw())
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<MouseWheel>", self._on_wheel)
        self.bind("<Button-4>", lambda _e: self._wheel_step(1))
        self.bind("<Button-5>", lambda _e: self._wheel_step(-1))
        self.bind("<Left>", lambda _e: self._wheel_step(-1, final=False))
        self.bind("<Right>", lambda _e: self._wheel_step(1, final=False))
        self.bind("<KeyRelease-Left>", lambda _e: self._finish())
        self.bind("<KeyRelease-Right>", lambda _e: self._finish())

    # -- 設定 ------------------------------------------------------
    def set_window(self, lo, hi, ticks=None, lens_label=None):
        """レンズ窓（範囲・目盛り・表示名）を切り替えて再描画する。"""
        self._min, self._max = float(lo), float(hi)
        if ticks:
            self._ticks = tuple(float(t) for t in ticks)
        if lens_label:
            self._lens_label = str(lens_label)
        self._draw()

    def set_scale(self, scale):
        """UI倍率に合わせて寸法・フォントを拡縮して再描画する。"""
        scale = float(scale)
        if abs(scale - self._scale) < 0.001:
            return
        self._scale = scale
        self._width = scaled_px(ZOOM_LEVER_BASE_W, scale, minimum=140)
        self._height = scaled_px(ZOOM_LEVER_BASE_H, scale, minimum=62)
        super().configure(width=self._width, height=self._height)
        self._draw()

    # -- 座標 ------------------------------------------------------
    def _track(self):
        s = self._scale
        margin = scaled_px(16, s, minimum=12)
        return margin, self._width - margin, scaled_px(40, s)

    def _value(self):
        try:
            return float(self._variable.get())
        except Exception:
            return self._min

    # -- 描画 ------------------------------------------------------
    def _draw(self):
        s = self._scale
        w, h = self._width, self._height
        self.delete("all")
        font = scaled_font_spec(self._base_font, s)
        small = scaled_font_spec((self._base_font[0], 8, "bold"), s)
        mono_big = scaled_font_spec((self._base_mono[0], 15, "bold"), s)
        mono_tick = scaled_font_spec((self._base_mono[0], 8), s)
        value = max(self._min, min(self._max, self._value()))
        # 上段: レンズ表示チップ（左）と倍率（右・大表示）
        chip = f"{self._lens_label}  {zoom_tick_label(self._min)}–" \
               f"{zoom_tick_label(self._max)}x"
        f = tkfont.Font(family=small[0], size=small[1],
                        weight=small[2] if len(small) > 2 else "normal")
        chip_w = f.measure(chip) + scaled_px(16, s)
        chip_h = scaled_px(18, s, minimum=14)
        rounded_rect(self, 1, 1, chip_w, chip_h, r=chip_h // 2,
                     fill=PILL_FILL, outline="")
        self.create_text(chip_w // 2, chip_h // 2 + 1, text=chip,
                         fill=UI_FG, font=small)
        self.create_text(w - 2, scaled_px(10, s), anchor="e",
                         text=f"{value:.2f}x", fill=UI_FG, font=mono_big)
        # トラック（溝）: 全体を暗く、ノブまで白で塗る
        x1, x2, cy = self._track()
        frac = zoom_lever_fraction(value, self._min, self._max)
        knob_x = x1 + frac * (x2 - x1)
        track_h = scaled_px(8, s, minimum=6)
        rounded_rect(self, x1, cy - track_h // 2, x2, cy + track_h // 2,
                     r=track_h // 2, fill="#262626", outline="#3a3a3a",
                     width=1)
        if knob_x > x1 + 2:
            rounded_rect(self, x1, cy - track_h // 2, knob_x,
                         cy + track_h // 2, r=track_h // 2,
                         fill=UI_ACCENT, outline="")
        # 両端 W / T
        self.create_text(scaled_px(7, s), cy, text="W", fill=UI_MUTED,
                         font=font)
        self.create_text(w - scaled_px(7, s), cy, text="T",
                         fill=UI_MUTED, font=font)
        # 目盛り: 主目盛り＋ラベル、間に対数位置の副目盛り
        tick_top = cy + scaled_px(14, s)
        for tick in self._ticks:
            tx = x1 + zoom_lever_fraction(tick, self._min, self._max) \
                * (x2 - x1)
            active = abs(tick - value) <= 0.05
            self.create_line(tx, tick_top, tx,
                             tick_top + scaled_px(6, s),
                             fill=UI_ACCENT if active else UI_FAINT,
                             width=scaled_px(2, s, minimum=1))
            self.create_text(tx, h - scaled_px(7, s),
                             text=zoom_tick_label(tick),
                             fill=UI_ACCENT if active else UI_MUTED,
                             font=mono_tick)
        minor = []
        base = self._min
        while base < self._max:
            for mult in (1.5, 2.0, 3.0, 5.0, 7.0):
                v = base * mult
                if self._min < v < self._max and all(
                        abs(v - t) > 0.01 for t in self._ticks):
                    minor.append(v)
            base *= 10.0
        for v in minor:
            tx = x1 + zoom_lever_fraction(v, self._min, self._max) \
                * (x2 - x1)
            self.create_line(tx, tick_top + scaled_px(2, s), tx,
                             tick_top + scaled_px(5, s), fill="#484848",
                             width=1)
        # ノブ: 小さな塗りつぶしの白丸（影のみ、同心円・ドットなし）
        kd = scaled_px(ZOOM_LEVER_KNOB_D, s, minimum=14)
        kr = kd / 2
        shadow_dy = scaled_px(2, s, minimum=1)
        self.create_oval(knob_x - kr, cy - kr + shadow_dy,
                         knob_x + kr, cy + kr + shadow_dy,
                         fill="#000000", outline="")
        self.create_oval(knob_x - kr, cy - kr, knob_x + kr, cy + kr,
                         fill="#ffffff", outline="")

    # -- 操作 ------------------------------------------------------
    def _set_from_x(self, x):
        x1, x2, _cy = self._track()
        frac = (float(x) - x1) / max(1.0, x2 - x1)
        value = zoom_lever_value(frac, self._min, self._max)
        self._variable.set(round(value, 2))
        if self._command:
            self._command()

    def _on_enter(self, _e):
        self._hover = True
        self._draw()

    def _on_leave(self, _e):
        self._hover = False
        if not self._dragging:
            self._draw()

    def _on_press(self, event):
        self.focus_set()
        self._dragging = True
        self._set_from_x(event.x)
        self._draw()

    def _on_drag(self, event):
        if self._dragging:
            self._set_from_x(event.x)

    def _on_release(self, _event):
        if not self._dragging:
            return
        self._dragging = False
        self._draw()
        self._finish()

    def _finish(self):
        if self._release_command:
            self._release_command()

    def _on_wheel(self, event):
        delta = getattr(event, "delta", 0)
        if delta:
            self._wheel_step(1 if delta > 0 else -1)

    def _wheel_step(self, direction, final=True):
        """ホイール／矢印キー: 対数刻みで増減し、止まったら確定送信。"""
        value = self._value() * (1.08 ** direction)
        value = max(self._min, min(self._max, value))
        self._variable.set(round(value, 2))
        if self._command:
            self._command()
        if final:
            if self._wheel_timer is not None:
                self.after_cancel(self._wheel_timer)
            self._wheel_timer = self.after(350, self._wheel_finish)

    def _wheel_finish(self):
        self._wheel_timer = None
        self._finish()


# ============================================================
# 仮想ジョイスティック
# ============================================================
JOYSTICK_DEADZONE = 0.12  # 中心付近の不感帯（半径比）


def joystick_vector(dx, dy, radius, max_speed,
                    deadzone=JOYSTICK_DEADZONE):
    """中心からのずれ (dx, dy) をスティック命令とノブ位置へ変換する。

    dx は右が正、dy は画面座標で下が正。戻り値は
    (up_down, left_right, knob_dx, knob_dy)。
    - ノブは半径 radius の円内にクランプ（斜めでも円周まで）
    - 倒し量（半径比）がそのまま速度比になる。移動速度スライダーの
      値が全倒し時の最大速度で、斜めでは両軸に配分され合成速度は
      最大速度を超えない
    - deadzone 以内は命令ゼロ（誤操作防止）。不感帯の外側は
      0〜1 に再スケールし、小さく倒せばゆっくり動く
    """
    if radius <= 0:
        return 0, 0, 0.0, 0.0
    dist = math.hypot(dx, dy)
    if dist > radius:
        scale = radius / dist
        dx, dy, dist = dx * scale, dy * scale, radius
    mag = dist / radius
    if mag <= deadzone or dist == 0:
        return 0, 0, float(dx), float(dy)
    effective = (mag - deadzone) / (1.0 - deadzone)
    unit_x, unit_y = dx / dist, dy / dist
    left_right = int(round(unit_x * effective * max_speed))
    up_down = int(round(-unit_y * effective * max_speed))
    return up_down, left_right, float(dx), float(dy)


# ============================================================
# レスポンシブ表示・クリックフィードバック（v20261222-1900）
# ============================================================
def fit_preview_size(canvas_w, canvas_h, src_w=854, src_h=480):
    """キャンバス内にアスペクト比を保って収まる表示矩形を返す。

    戻り値 (表示幅, 表示高さ, 左上x, 左上y)。ウィンドウが小さくても
    大きくても映像が潰れず、中央にレターボックス表示される。
    """
    cw, ch = max(int(canvas_w), 1), max(int(canvas_h), 1)
    scale = min(cw / src_w, ch / src_h)
    iw = max(1, int(round(src_w * scale)))
    ih = max(1, int(round(src_h * scale)))
    return iw, ih, (cw - iw) // 2, (ch - ih) // 2


def resize_rgb_nearest(data, width, height, target_w, target_h):
    """RGB24を最近傍でリサイズする（プレビューの拡縮用）。"""
    if (width, height) == (target_w, target_h):
        return bytes(data)
    try:
        import numpy as np
        img = np.frombuffer(data, dtype=np.uint8).reshape(height, width, 3)
        ys = (np.arange(target_h) * height // target_h)
        xs = (np.arange(target_w) * width // target_w)
        return img[ys][:, xs].tobytes()
    except Exception:
        out = bytearray(target_w * target_h * 3)
        for ty in range(target_h):
            sy = ty * height // target_h
            src_row = sy * width * 3
            dst_row = ty * target_w * 3
            for tx in range(target_w):
                sx = tx * width // target_w
                si, di = src_row + sx * 3, dst_row + tx * 3
                out[di:di + 3] = data[si:si + 3]
        return bytes(out)


# 押下・ホバー・選択が一目で分かる配色（テストで固定）
FEEDBACK_COLORS = {
    # 白黒グレー基調。赤はREC系、オレンジは警告系だけ。
    "button_hover": "#2e2e2e", "button_pressed": "#484848",
    "accent_hover": "#e5e5e5", "accent_pressed": "#c8c8c8",
    "rec_hover": "#ff5566", "rec_pressed": "#c81e33",
    "toggle_selected": "#ffffff", "toggle_pressed": "#d4d4d4",
    "focus_border": "#ffffff",
    "warning": UI_ORANGE,
}


# DK Camera Deck参照レイアウト（v20261222-2100）: ピル行と露出ピルの並び
DK_PILL_ROW1 = (("peaking", "◎ ピーキング"), ("false", "◐ フォルスカラー"),
                ("zebra", "〰 ゼブラ"), ("hist", "▥ ヒストグラム"),
                ("wave", "∿ 波形"), ("spot", "◎ スポット"),
                ("thirds", "＃ 三分割"), ("center", "＋ センター"),
                ("af", "⌖ AF枠"), ("safe", "▭ セーフ"),
                ("frame", "▣ 枠"), ("zoomview", "⊕ ズーム"), ("lut", "◧ LUT"))
DK_EXPOSURE_PILLS = ("◷ シャッター", "◎ 絞り", "ISO", "± 露補正",
                     "WB", "色温度", "◎ フォーカス",
                     "◉ 測光", "▦ ドライブ", "⌗ クロップ")


# ============================================================
# 状態取得（バッテリー／ストレージ／撮影状態）
# ============================================================
def merge_battery(old, new):
    """バッテリー辞書をマージ（モニター/カメラの片方だけ更新されても保持）。"""
    if not new:
        return old
    if not old:
        return dict(new)
    merged = dict(old)
    merged.update({k: v for k, v in new.items() if v is not None})
    return merged


def version_display_text(version=None):
    """メイン画面上部バーに常時表示する現在バージョン（SemVer、小さく）。"""
    return f"v{lup.format_version(version)}"


def window_title_text(version=None):
    """ウィンドウタイトルにもバージョンを入れる。"""
    return f"Luna Ultra リモート — {version_display_text(version)}"


def top_battery_text(battery):
    """上部バーのバッテリーピル表示（カメラ残量のみ。詳細は設定タブ）。"""
    pct = (battery or {}).get("camera_percent")
    return f"▭  {pct:.0f}%" if pct is not None else "▭  -%"


def top_storage_text(storage):
    """上部バーのストレージピル表示（空き容量のみ。詳細は設定タブ）。"""
    free = (storage or {}).get("free_bytes")
    if free is None or free < 0:
        return "空き容量  -"
    return f"空き容量  {free / 1e9:.1f}GB"


async def fetch_gui_status(session):
    """接続済みセッションで撮影状態とGetOptionsテレメトリを取得する。

    CLI status で実機確認済みの経路（初期化A/BのGetOptions走査）を
    そのまま使う。失敗した手順は errors に理由を残し、取れた分は返す。
    戻り値: {"capture":..., "battery":..., "storage":..., "errors":[...]}
    """
    result = {"capture": None, "storage": None, "battery": None, "errors": []}
    try:
        resp = await session.send_command(lt.CMD_CAPTURE_STATUS, b"",
                                          allow_timeout=True)
        if resp is None:
            result["errors"].append("撮影状態: 応答なし（タイムアウト）")
        elif resp.code != 200:
            result["errors"].append(f"撮影状態: 応答code={resp.code}")
        else:
            result["capture"] = lt.parse_capture_status(resp.payload)
    except Exception as e:
        result["errors"].append(
            f"撮影状態: {type(e).__name__}: {e}")
    found_ids = []
    for label, options in (("A", lt.INITIAL_OPTIONS_A),
                           ("B", lt.INITIAL_OPTIONS_B)):
        try:
            resp = await session.send_command(
                lt.CMD_GET_OPTIONS, lt.build_get_options_request(options),
                allow_timeout=True)
        except Exception as e:
            result["errors"].append(
                f"GetOptions({label}): {type(e).__name__}: {e}")
            continue
        if resp is None:
            result["errors"].append(
                f"GetOptions({label}): 応答なし（タイムアウト）")
            continue
        if resp.code != 200:
            result["errors"].append(
                f"GetOptions({label}): 応答code={resp.code}")
            continue
        # scan_options_for_telemetry は (battery, storage, found) のタプル
        battery, storage, found = lt.scan_options_for_telemetry(resp.payload)
        found_ids.extend(found)
        result["battery"] = merge_battery(result["battery"], battery)
        if storage is not None:
            result["storage"] = storage
    if result["battery"] is None:
        result["errors"].append(
            "バッテリー: GetOptionsに該当オプションなし"
            f"（取得できたoption: {sorted(set(found_ids))}）")
    if result["storage"] is None:
        result["errors"].append(
            "ストレージ: GetOptionsに該当オプションなし"
            f"（取得できたoption: {sorted(set(found_ids))}）")
    return result


class LunaGui:
    """常駐asyncioループ＋TCPセッション1本で全操作を行う。

    プレビュー中もジンバル/ズーム/録画を同じセッションで送れる。
    """

    def __init__(self, root):
        self.root = root
        root.title(window_title_text())
        self.font_family, self.mono_family = setup_fonts(root)
        F, MONO = self.font_family, self.mono_family
        try:  # ウィンドウアイコン（無くても動作に影響なし）
            _ico = luna_paths.asset_path("luna.ico")
            if os.path.isfile(_ico):
                root.iconbitmap(_ico)
        except Exception:
            pass
        self.events = queue.Queue()
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self._loop_thread, daemon=True).start()
        self.session = None
        self.decoder = None
        self.preview_on = False
        self.recordings = []
        self._lib_mode = 'camera'
        self._lib_selected = None
        self._lib_thumbs = []
        self._lib_local_files = []
        self._player = None
        self._photo = None
        self._hist_photo = None
        self._wave_photo = None
        self._last_seq = -1
        self._stick_stop = None
        self._stick_current = (0, 0)   # 送信タスクが読む最新ベクトル
        self._stick_gen = 0            # 再送タスクの世代（解放の二重送信防止）
        self._stick_active_gen = None
        self._joy_active = False
        self._last_frame = None
        self._display_rect = (0, 0, 854, 480)
        self._resize_timer = None
        self._ui_scale = 1.0
        self._ui_scale_timer = None
        self._style = None
        self._scale_widgets = []
        self._base_pack_info = {}
        self._base_font_specs = {}
        self._base_padding_specs = {}
        self._base_wraplengths = {}
        self._rec_btn_size = 64
        self._joy_scale = 1.0
        self._joy_offset = (0.0, 0.0)
        self._feedback_timer = None
        self._scroll_canvases = {}
        self._status_busy = False
        self._status_timer = None
        self._last_battery = None
        self._last_storage = None
        self._last_status_errors = ()
        self._zoom_coord = lc.ZoomLiveCoordinator()
        self._zoom_timer = None
        self._zoom_suppress = False
        self.recording = False
        self._rec_started = None
        self._fps_count = 0
        self._fps_time = None
        self._clean = False
        self._reference = None
        self._advice_time = 0
        self._track_click_mode = tk.BooleanVar(value=False)
        self._auto_comp = tk.BooleanVar(value=False)
        self._auto_comp_time = 0
        self._presets = ltr.PresetSet()
        try:
            self._presets = ltr.load_presets(luna_paths.data_path("luna_presets.json"))
        except Exception:
            pass
        self._patrol_cancel = None
        self._tl_scheduler = None
        self._tl_dir = None
        self._tl_index = 0
        self._motion_cancel = None
        self._stream_server = None
        self._stream_decoder = None
        self._registry = ls.CameraRegistry()
        self._ai_detector = lai.AiDetector()
        self._ai_detections = []
        self._ai_detect_time = 0
        self._ai_busy = False
        self._ai_config = lai.load_ai_config()
        # --- ツール機能10件 (v20261222-2200) ---
        self._onetap = lid.OneTapStateMachine()
        self._connect_failures = 0
        self._ac_connected = None
        self._shotlist = lid.ShotList()
        try:
            self._shotlist = lid.ShotList.load(luna_paths.data_path("luna_shotlist.json"))
        except Exception:
            pass
        self._shooting_log = lid.ShootingLog(luna_paths.data_path("luna_shooting_log.jsonl"))
        self._battery_predictor = lid.BatteryPredictor()
        self._keyframe_cancel = None
        self._subject_zoom_on = tk.BooleanVar(value=False)
        self._face_zoom_on = self._subject_zoom_on  # 旧名互換
        self._subject_zoom_time = 0
        self._remote_server = None
        self._transfer_queue = ltf.TransferQueue()
        self._transfer_busy = False

        # ============================================================
        # UI: DK Camera Deck（Leica Q3リモート風）参考のダークUI。
        # 上部バー＋中央大プレビュー＋右パネル（常用操作＋タブ）。
        # 常用操作だけを常時表示し、高度な機能はタブへ収める。
        # ============================================================
        BG, PANEL, CARD = UI_BG, UI_PANEL, UI_CARD
        FG, MUTED, ACCENT, RED = UI_FG, UI_MUTED, UI_ACCENT, UI_RED
        root.geometry("1280x880")
        root.minsize(1240, 720)  # DK参照レイアウトのピル行が収まる幅
        root.configure(bg=BG)

        style = ttk.Style()
        self._style = style
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Dark.TFrame", background=BG)
        style.configure("Panel.TFrame", background=PANEL)
        style.configure("Card.TFrame", background=CARD)
        style.configure("Dark.TLabel", background=BG, foreground=FG,
                        font=(F, 10))
        style.configure("Panel.TLabel", background=PANEL, foreground=FG,
                        font=(F, 9))
        style.configure("Muted.TLabel", background=BG, foreground=MUTED,
                        font=(F, 9))
        style.configure("PanelMuted.TLabel", background=PANEL, foreground=MUTED,
                        font=(F, 9))
        style.configure("Title.TLabel", background=BG, foreground=FG,
                        font=(F, 16, "bold"))
        style.configure("Subtitle.TLabel", background=BG, foreground=UI_FAINT,
                        font=(F, 9, "bold"))
        # 現在バージョンは上部バー左に小さく常時表示（SemVer: v1.1.1）
        style.configure("Version.TLabel", background=BG, foreground=UI_MUTED,
                        font=(F, 8))
        style.configure("Section.TLabel", background=PANEL, foreground=FG,
                        font=(F, 9, "bold"))
        style.configure("Value.TLabel", background=PANEL, foreground=FG,
                        font=(F, 11, "bold"))
        fc = FEEDBACK_COLORS
        apply_modern_flat_layouts(style)
        style.configure("Dark.TButton", background=CARD, foreground=FG,
                        borderwidth=0, relief="flat", anchor="center",
                        focuscolor=fc["focus_border"], padding=(12, 6),
                        font=(F, 9, "bold"))
        style.map("Dark.TButton",
                  background=[("pressed", fc["button_pressed"]),
                              ("active", fc["button_hover"]),
                              ("disabled", "#141414")],
                  foreground=[("pressed", "#ffffff"),
                              ("disabled", "#989898")],
                  bordercolor=[("focus", fc["focus_border"]),
                               ("active", fc["focus_border"])])
        style.configure("Accent.TButton", background=ACCENT, foreground="#000000",
                        borderwidth=0, relief="flat", anchor="center",
                        focuscolor="#000000", padding=(12, 6),
                        font=(F, 9, "bold"))
        style.map("Accent.TButton",
                  background=[("pressed", fc["accent_pressed"]),
                              ("active", fc["accent_hover"])])
        style.configure("Rec.TButton", background=RED, foreground="#ffffff",
                        borderwidth=0, relief="flat", anchor="center",
                        focuscolor="#ffffff", padding=(14, 6),
                        font=(F, 9, "bold"))
        style.map("Rec.TButton",
                  background=[("pressed", fc["rec_pressed"]),
                              ("active", fc["rec_hover"])])
        style.configure("Toggle.TCheckbutton", background=CARD, foreground="#f5f5f5",
                        indicatorrelief="flat", indicatormargin=0,
                        indicatorsize=0, padding=(10, 6), anchor="center",
                        font=(F, 9, "bold"))
        style.map("Toggle.TCheckbutton",
                  background=[("pressed", fc["toggle_pressed"]),
                              ("selected", fc["toggle_selected"]),
                              ("active", fc["button_hover"])],
                  foreground=[("selected", "#000000"),
                              ("pressed", "#000000")])
        style.configure("Pill.TCheckbutton", background=CARD, foreground="#f5f5f5",
                        indicatormargin=0, indicatorsize=0, anchor="center",
                        padding=(9, 6), font=(F, 9, "bold"))
        style.map("Pill.TCheckbutton",
                  background=[("pressed", fc["toggle_pressed"]),
                              ("selected", fc["toggle_selected"]),
                              ("active", fc["button_hover"]),
                              ("disabled", "#141414")],
                  foreground=[("selected", "#000000"),
                              ("pressed", "#000000"),
                              ("disabled", "#989898")])
        style.configure("Pill.TButton", background=CARD, foreground="#f5f5f5",
                        borderwidth=0, relief="flat", anchor="center",
                        padding=(9, 6), font=(F, 9, "bold"))
        style.map("Pill.TButton",
                  background=[("pressed", fc["button_pressed"]),
                              ("active", fc["button_hover"]),
                              ("disabled", "#141414")],
                  foreground=[("pressed", "#ffffff"),
                              ("disabled", "#989898")])
        style.configure("Pill.TLabel", background=CARD, foreground=FG,
                        anchor="center", justify="center",
                        padding=(8, 5), font=(MONO, 9))
        style.configure("Seg.TButton", background="#232323", foreground=MUTED,
                        borderwidth=0, relief="flat", anchor="center",
                        padding=(18, 6), font=(F, 9, "bold"))
        style.map("Seg.TButton",
                  background=[("pressed", "#3a3a3a"), ("active", "#2e2e2e")],
                  foreground=[("active", FG)])
        style.configure("Exp.TLabel", background=CARD, foreground=MUTED,
                        anchor="center", justify="center",
                        padding=(7, 4), font=(MONO, 8))
        style.configure("SegSmall.TButton", background="#232323", foreground=MUTED,
                        borderwidth=0, relief="flat", anchor="center",
                        padding=(14, 6), font=(F, 9, "bold"))
        style.map("SegSmall.TButton",
                  background=[("pressed", "#3a3a3a"), ("active", "#2e2e2e")],
                  foreground=[("disabled", "#989898")])
        style.configure("SegSmallOn.TButton", background="#3a3a3a",
                        foreground="#ffffff", borderwidth=0, relief="flat",
                        anchor="center", padding=(14, 6), font=(F, 9, "bold"))
        style.configure("SegOn.TButton", background="#3a3a3a", foreground="#ffffff",
                        borderwidth=0, relief="flat", anchor="center",
                        padding=(18, 6), font=(F, 9, "bold"))
        style.map("SegOn.TButton",
                  background=[("pressed", "#4a4a4a"), ("active", "#444444")])
        style.configure("Dark.TRadiobutton", background=CARD, foreground="#e8e8e8",
                        indicatormargin=0, indicatorsize=0, anchor="center",
                        padding=(10, 6), font=(F, 9, "bold"))
        style.map("Dark.TRadiobutton",
                  foreground=[("selected", "#000000"), ("active", FG)],
                  background=[("selected", ACCENT), ("active", UI_ACTIVE)])
        style.configure("Feedback.TLabel", background="#f5f5f5",
                        foreground="#000000", font=(F, 9, "bold"),
                        padding=(12, 7))
        # 警告だけオレンジ（色が必要な箇所）
        style.configure("Warning.TLabel", background=PANEL,
                        foreground=UI_ORANGE, font=(F, 9, "bold"))
        style.configure("Dark.Vertical.TScrollbar", background="#3a3a3a",
                        troughcolor=PANEL, bordercolor=PANEL, borderwidth=0,
                        arrowcolor=PANEL, width=8)
        style.map("Dark.Vertical.TScrollbar",
                  background=[("active", fc["button_hover"]),
                              ("pressed", ACCENT)])
        style.configure("Dark.TCheckbutton", background=PANEL, foreground=FG)
        style.configure("Horizontal.TScale", background="#4a4a4a",
                        troughcolor="#262626", bordercolor=PANEL,
                        lightcolor="#4a4a4a", darkcolor="#4a4a4a",
                        sliderlength=18, sliderthickness=14, borderwidth=0,
                        sliderrelief="flat")
        style.map("Horizontal.TScale",
                  background=[("active", ACCENT), ("pressed", ACCENT)])
        style.configure("Dark.TNotebook", background=PANEL, borderwidth=0,
                        bordercolor=PANEL, lightcolor=PANEL, darkcolor=PANEL)
        style.configure("Dark.TNotebook.Tab", background=PANEL, foreground=MUTED,
                        padding=(8, 7), font=(F, 9, "bold"), borderwidth=0,
                        bordercolor=PANEL, lightcolor=PANEL, darkcolor=PANEL)
        style.map("Dark.TNotebook.Tab",
                  background=[("selected", CARD), ("active", UI_SURFACE)],
                  foreground=[("selected", FG), ("active", FG)],
                  bordercolor=[("selected", CARD), ("active", UI_SURFACE)],
                  lightcolor=[("selected", CARD), ("active", UI_SURFACE)],
                  darkcolor=[("selected", CARD), ("active", UI_SURFACE)])
        # プルダウン本体＋開いた一覧・Entry をダークUIに統一
        style_dark_combobox(root, style, F)
        style.configure("Dark.TCheckbutton", font=(F, 9))

        frame = ttk.Frame(root, padding=(12, 12), style="Dark.TFrame")
        frame.pack(fill="both", expand=True)

        # --- 上部バー（DK Camera Deck参照） ---------------------------
        # 左: 機種名＋SSID / 中央: リモート・ギャラリー・設定セグメント /
        # 右: 露出・バッテリーのピル＋接続／切断
        top = ttk.Frame(frame, style="Dark.TFrame")
        top.pack(fill="x", pady=(0, 10))
        title_box = ttk.Frame(top, style="Dark.TFrame")
        title_box.pack(side="left")
        title_row = ttk.Frame(title_box, style="Dark.TFrame")
        title_row.pack(anchor="w")
        self._title_label = ttk.Label(
            title_row, text="LUNA ULTRA", style="Title.TLabel",
            font=(F, 12, "bold"))
        self._title_label.pack(side="left")
        self._version_label = ttk.Label(
            title_row, text=version_display_text(),
            style="Version.TLabel")
        self._version_label.pack(side="left", padx=(10, 0), pady=(3, 0))
        self.ssid_var = tk.StringVar(value="未ペアリング")
        ttk.Label(title_box, textvariable=self.ssid_var,
                  style="Muted.TLabel").pack(anchor="w")
        self._load_config_label()
        # 中央セグメント（placeで中央固定し、左右の幅に引きずられない）
        self._view_segment = RoundedSegment(
            top, ("リモート", "ギャラリー", "設定"), font=(F, 9, "bold"),
            command=self._switch_view, selected="リモート",
            selected_text="#ffffff")
        self._view_segment.place(relx=0.5, rely=0.5, anchor="center")
        right = ttk.Frame(top, style="Dark.TFrame")
        right.pack(side="right")
        self.top_status_var = tk.StringVar(value="バッテリー -　ストレージ -　- fps")
        for text in ("◷  -", "ƒ  -"):
            RoundedPill(right, text=text, font=(MONO, 9),
                        interactive=False).pack(side="left", padx=3)
        # バッテリー／ストレージは上部バー右のピルに集約する
        # （常時表示パネル側の重複表示は置かない。詳細は設定タブ）。
        self.top_storage_var = tk.StringVar(value=top_storage_text(None))
        RoundedPill(right, textvariable=self.top_storage_var,
                    font=(MONO, 9), interactive=False).pack(
                        side="left", padx=3)
        self.top_battery_var = tk.StringVar(value=top_battery_text(None))
        RoundedPill(right, textvariable=self.top_battery_var,
                    font=(MONO, 9), interactive=False).pack(
                        side="left", padx=3)
        RoundedPill(right, text="接続", font=(F, 9, "bold"),
                    command=self.on_connect).pack(side="left", padx=3)
        RoundedPill(right, text="⊗ 切断", font=(F, 9, "bold"),
                    command=self.on_disconnect).pack(side="left", padx=3)

        mid = ttk.Frame(frame, style="Dark.TFrame")
        mid.pack(fill="both", expand=True)
        self._mid = mid

        # --- 中央プレビュー（リモート画面） ---------------------------
        prev = ttk.Frame(mid, style="Dark.TFrame")
        prev.pack(side="left", fill="both", expand=True)
        self._preview_frame = prev
        self.preview_canvas = tk.Canvas(prev, width=560, height=300, bg="#000000",
                                        highlightthickness=1,
                                        highlightbackground=UI_BORDER)
        self.preview_canvas.pack(fill="both", expand=True)
        self._preview_img_id = self.preview_canvas.create_image(320, 180, anchor="center")
        self._preview_text_id = self.preview_canvas.create_text(
            320, 180, text="◉\n未開始\n接続 → ▶ プレビュー", fill=MUTED,
            font=(F, 14), justify="center")
        # RECピル（上中央・2行: ● REC mm:ss / TC）
        self._rec_pill_id = rounded_rect(
            self.preview_canvas, 230, 14, 410, 70, r=14,
            fill="#000000", outline=UI_RED, width=1, state="hidden")
        self._rec_id = self.preview_canvas.create_text(
            328, 34, text="", fill="#ffffff", font=(MONO, 22, "bold"))
        self._rec_dot_id = self.preview_canvas.create_oval(
            248, 26, 264, 42, fill=UI_RED, outline="", state="hidden")
        self._tc_id = self.preview_canvas.create_text(
            328, 58, text="", fill="#e8e8e8", font=(MONO, 9))
        self._fps_id = self.preview_canvas.create_text(
            620, 22, text="", fill="#f5f5f5", font=(MONO, 10), anchor="ne")
        self.preview_canvas.bind("<Configure>", self._preview_resized)

        # オーバーレイ変数（ピル行と監視タブで共有）
        self.ov = {key: tk.BooleanVar(value=False) for key, _ in DK_PILL_ROW1
                   if key not in ("frame", "lut")}
        self.lut_var = tk.BooleanVar(value=False)
        self.reference_var = tk.BooleanVar(value=False)
        self.clean_var = tk.BooleanVar(value=False)
        self.advice_on_var = tk.BooleanVar(value=False)

        # ピル行1: 監視トグル
        pill1 = ttk.Frame(prev, style="Dark.TFrame")
        pill1.pack(fill="x", pady=(10, 0))
        self._pill_row1 = pill1
        for key, label in DK_PILL_ROW1:
            if key == "frame":
                RoundedPill(pill1, text=label, font=(F, 9, "bold"), variable=self.ov["safe"],
                                command=self._overlay_changed).pack(
                                    side="left", padx=2)
            elif key == "lut":
                RoundedPill(pill1, text=label, font=(F, 9, "bold"), variable=self.lut_var,
                                command=self._overlay_changed).pack(
                                    side="left", padx=2)
            else:
                RoundedPill(pill1, text=label, font=(F, 9, "bold"), variable=self.ov[key],
                                command=self._overlay_changed).pack(
                                    side="left", padx=2)
        # ピル行2: 参照・クリーン・AF・インターバル・提案・表示設定＋プレビュー操作
        pill2 = ttk.Frame(prev, style="Dark.TFrame")
        pill2.pack(fill="x", pady=(6, 0))
        self._pill_row2 = pill2
        RoundedPill(pill2, text="▣ 参照", font=(F, 9, "bold"), variable=self.reference_var,
                        command=self._overlay_changed).pack(side="left", padx=2)
        RoundedPill(pill2, text="▭ クリーン", font=(F, 9, "bold"), variable=self.clean_var,
                        command=self._overlay_changed).pack(side="left", padx=2)
        RoundedPill(pill2, text="◎ AF", font=(F, 9, "bold"), disabled=True).pack(side="left", padx=2)
        RoundedPill(pill2, text="◷ インターバル", font=(F, 9, "bold"), disabled=True).pack(side="left", padx=2)
        RoundedPill(pill2, text="✦ 提案", font=(F, 9, "bold"), variable=self.advice_on_var,
                        command=self._advice_toggled).pack(side="left", padx=2)
        RoundedPill(pill2, text="▦ 表示設定", font=(F, 9, "bold"), command=self._toggle_drawer).pack(side="left", padx=2)
        RoundedPill(pill2, text="◎ スナップ", font=(F, 9, "bold"), command=self.on_snapshot).pack(side="right", padx=2)
        RoundedPill(pill2, text="■ プレビュー停止", font=(F, 9, "bold"), command=self.on_preview_stop).pack(side="right", padx=2)
        RoundedPill(pill2, text="▶ プレビュー", font=(F, 9, "bold"), command=self.on_preview_start).pack(side="right", padx=2)

        # 撮影アドバイス（提案ONのときだけ表示）
        self.advice_var = tk.StringVar(value="プレビュー開始後に表示")
        self._advice_label = ttk.Label(
            prev, textvariable=self.advice_var, style="Dark.TLabel",
            wraplength=900, justify="left")
        # 直近の操作・結果（細い1行）
        self.feedback_var = tk.StringVar(value="")
        self._feedback_label = ttk.Label(
            prev, textvariable=self.feedback_var, style="Feedback.TLabel",
            font=(F, 9, "bold"), padding=(10, 4))
        # フィードバックは表示中だけ場所を取る（参照レイアウト優先）
        self.capture_var = tk.StringVar(value="撮影状態: -")

        # 下段: 写真/動画セグメント＋モード＋露出ピル＋円形録画ボタン
        bottom = ttk.Frame(prev, style="Dark.TFrame")
        bottom.pack(fill="x", pady=(8, 0))
        self._bottom_row = bottom
        RoundedSegment(bottom, ("写真", "動画"), font=(F, 9, "bold"),
                       selected="動画", disabled=("写真",)).pack(side="left")
        self.mode_var = tk.StringVar(value="通常動画")
        self._modes = {"通常動画": 1, "HDR": 3, "タイムシフト": 4,
                       "スーパービデオ": 5, "ループ録画": 6, "FPV": 7,
                       "ムービー": 8, "スローモーション": 9, "セルフィー": 10,
                       "PureVideo": 11, "PTZ": 13, "コンサート": 15}
        ttk.Combobox(bottom, style="Dark.TCombobox", textvariable=self.mode_var,
                     width=9, state="readonly",
                     values=list(self._modes)).pack(side="left", padx=(8, 4))
        for label in DK_EXPOSURE_PILLS:
            ExposurePill(bottom, label, font=(F, 8, "bold"),
                         mono=(MONO, 10)).pack(side="left", padx=2)
        self._rec_btn = tk.Canvas(bottom, width=64, height=64, bg=BG,
                                  highlightthickness=0, cursor="hand2")
        self._rec_btn.pack(side="right", padx=(8, 0))
        self._draw_rec_button(False)
        self._rec_btn.bind("<Button-1>", lambda _e: self._record_toggle())

        # --- 常時表示パネル（ジョイスティック＋ズーム） -------------
        # DKレイアウトを崩さないようプレビュー右側へ重ねて常時表示する。
        side = ttk.Frame(prev, padding=(10, 10), style="Panel.TFrame", width=196)
        self._always_panel = side
        side.place(relx=1.0, x=-8, y=8, anchor="ne", width=196, height=545)
        side.lift()
        # --- 右ドロワー（タブ類。表示は _switch_view / 表示設定 で切替） ---
        ctrl = ttk.Frame(mid, padding=(14, 12), style="Panel.TFrame", width=300)
        self._drawer = ctrl
        self._drawer_visible = False
        ctrl.pack_propagate(False)

        # ジンバル（常用・常時表示）: 仮想ジョイスティック
        ttk.Label(side, text="◎  ジンバル",
                  style="Section.TLabel").pack(anchor="w")
        self._build_joystick(side)
        grow = ttk.Frame(side, style="Panel.TFrame")
        grow.pack(fill="x", pady=(4, 0))
        # 角度ボタンは置かない（安田さん指示 2026-12-22）。
        # ジョイスティック＋中央のみ。角度取得の内部機能
        # （on_angle / プリセット・キーフレーム）は維持する。
        ttk.Button(grow, text="中央", style="Dark.TButton",
                   command=self.on_center).pack(side="left", expand=True,
                                                fill="x")
        self.angle_var = tk.StringVar(value="ジンバル: -")
        srow = ttk.Frame(side, style="Panel.TFrame")
        srow.pack(fill="x", pady=(6, 0))
        ttk.Label(srow, text="移動速度", style="PanelMuted.TLabel").pack(side="left")
        self.gimbal_speed_var = tk.DoubleVar(value=60.0)
        ttk.Scale(srow, from_=10.0, to=99.0,
                  variable=self.gimbal_speed_var).pack(
                      side="left", fill="x", expand=True, padx=(8, 0))

        # ズーム（常用・常時表示）
        ttk.Label(side, text="＋  ズーム",
                  style="Section.TLabel").pack(anchor="w", pady=(6, 0))
        zrow = ttk.Frame(side, style="Panel.TFrame")
        zrow.pack(fill="x")
        self.lens_var = tk.StringVar(value="wide")
        ttk.Radiobutton(zrow, text="広角", variable=self.lens_var,
                        value="wide", style="Dark.TRadiobutton",
                        command=self._lens_changed).pack(side="left")
        ttk.Radiobutton(zrow, text="望遠", variable=self.lens_var,
                        value="tele", style="Dark.TRadiobutton",
                        command=self._lens_changed).pack(side="left", padx=(10, 0))
        self.zoom_label_var = tk.StringVar(value="1.00x")
        self.zoom_var = tk.DoubleVar(value=1.0)
        # ズームレバー（Canvas描画・目盛り／倍率表示／ドラッグ／ホイール）
        self.zoom_lever = ZoomLever(
            side, self.zoom_var, font=(F, 9, "bold"), mono=(MONO, 10),
            command=self._zoom_changed,
            release_command=self._zoom_release, bg=UI_PANEL)
        self.zoom_lever.pack(fill="x", pady=(6, 0))
        # 旧名互換（他所から zoom_scale を参照しても壊れないように）
        self.zoom_scale = self.zoom_lever
        ttk.Checkbutton(side, text="被写体追跡ズーム",
                        variable=self._subject_zoom_on,
                        style="Toggle.TCheckbutton").pack(fill="x", pady=(6, 0))
        ttk.Label(side, text="AI検出ON時、顔・人物・物体の最大被写体に追従",
                  style="PanelMuted.TLabel", wraplength=176,
                  justify="left").pack(anchor="w")

        # 状態詳細（バッテリー／ストレージ）は設定タブに表示し、
        # 上部バー右ピルには空き容量とカメラ残量を出す。
        # パネルには警告だけを区切り線の下に置く。
        self.battery_var = tk.StringVar(value="バッテリー: -")
        self.storage_var = tk.StringVar(value="ストレージ: -")
        self.warn_var = tk.StringVar(value="")
        self.estimate_var = tk.StringVar(value="")
        tk.Frame(side, height=1, bg=UI_BORDER).pack(
            fill="x", pady=(12, 8))
        # 警告はオレンジ、録画可能目安は白黒（通常表示）
        ttk.Label(side, textvariable=self.warn_var, style="Warning.TLabel",
                  wraplength=176, justify="left").pack(anchor="w")
        ttk.Label(side, textvariable=self.estimate_var,
                  style="Panel.TLabel",
                  wraplength=176, justify="left").pack(anchor="w")

        # --- タブ ------------------------------------------------------
        nb = ttk.Notebook(ctrl, style="Dark.TNotebook")
        self.notebook = nb
        nb.pack(fill="both", expand=True, pady=(8, 0))

        def tab(title):
            # タブ内はスクロール可能にし、小さい高さでも下部が潰れない
            outer = ttk.Frame(nb, style="Panel.TFrame")
            nb.add(outer, text=title)
            canvas = tk.Canvas(outer, bg=PANEL, highlightthickness=0,
                               borderwidth=0, width=260, height=160)
            scrollbar = ttk.Scrollbar(
                outer, orient="vertical", command=canvas.yview,
                style="Dark.Vertical.TScrollbar")
            canvas.configure(yscrollcommand=scrollbar.set)
            canvas.pack(side="left", fill="both", expand=True)
            scrollbar.pack(side="right", fill="y")
            page = ttk.Frame(canvas, padding=(12, 12), style="Panel.TFrame")
            win = canvas.create_window((0, 0), window=page, anchor="nw")
            page.bind("<Configure>", lambda _e: canvas.configure(
                scrollregion=canvas.bbox("all")))
            canvas.bind("<Configure>", lambda e: canvas.itemconfigure(
                win, width=e.width))
            self._scroll_canvases[str(page)] = canvas
            return page

        def section(page, title, first=False):
            ttk.Label(page, text="▍" + title, style="Section.TLabel").pack(
                anchor="w", pady=(0 if first else 16, 8))

        # 撮影タブ: カラープロファイル・追跡・プリセット・タイムラプス・配信
        page = tab("撮影")
        section(page, "カラープロファイル（カメラ設定）", first=True)
        self.profile_var = tk.StringVar(value="スタンダード")
        self._profiles = {label: value for value, label in lc.COLOR_PROFILES}
        self.profile_combo = ttk.Combobox(
            page, style="Dark.TCombobox", textvariable=self.profile_var,
            state="readonly", values=list(self._profiles))
        self.profile_combo.pack(fill="x")
        self.profile_combo.bind("<<ComboboxSelected>>",
                                self._color_profile_changed)
        self.color_mode_var = tk.StringVar(value="スタンダード")
        self._color_modes = {label: value for value, label in lc.COLOR_MODES}
        self.color_mode_combo = ttk.Combobox(
            page, style="Dark.TCombobox", textvariable=self.color_mode_var,
            state="readonly", values=list(self._color_modes))
        self.color_mode_combo.pack(fill="x", pady=(4, 0))
        self.color_mode_combo.bind("<<ComboboxSelected>>",
                                   self._color_profile_changed)
        self.profile_status_var = tk.StringVar(
            value="カメラ現在値: 未取得（接続時に取得）")
        ttk.Label(page, textvariable=self.profile_status_var,
                  style="PanelMuted.TLabel", wraplength=260,
                  justify="left").pack(anchor="w", pady=(4, 0))
        self.profile_approx_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            page, text="プレビューに近似LUTを重ねる（表示のみ）",
            variable=self.profile_approx_var,
            style="Toggle.TCheckbutton").pack(fill="x", pady=2)
        ttk.Label(page, text="※カメラ適用済み映像に重ねると二重にかかります。"
                             "モノクロは近似LUTのみ（カメラ側に該当なし）",
                  style="PanelMuted.TLabel", wraplength=260,
                  justify="left").pack(anchor="w")
        section(page, "プレビューフィルター（表示のみ）")
        self.filter_var = tk.StringVar(value="なし")
        ttk.Combobox(page, style="Dark.TCombobox", textvariable=self.filter_var, state="readonly",
                     values=list(lp.PREVIEW_FILTERS)).pack(fill="x")
        section(page, "被写体追跡")
        ttk.Checkbutton(page, text="クリックで追跡", variable=self._track_click_mode,
                        style="Toggle.TCheckbutton").pack(fill="x", pady=2)
        trow = ttk.Frame(page, style="Panel.TFrame")
        trow.pack(fill="x", pady=2)
        ttk.Button(trow, text="自動検出追跡", style="Dark.TButton",
                   command=self.on_track_auto).pack(side="left", expand=True,
                                                    fill="x", padx=(0, 3))
        ttk.Button(trow, text="追跡停止", style="Dark.TButton",
                   command=self.on_track_stop).pack(side="left", expand=True,
                                                    fill="x", padx=(3, 0))
        ttk.Checkbutton(page, text="自動構図（AI/簡易）", variable=self._auto_comp,
                        style="Toggle.TCheckbutton").pack(fill="x", pady=2)
        section(page, "プリセット／パトロール")
        prow2 = ttk.Frame(page, style="Panel.TFrame")
        prow2.pack(fill="x")
        self.preset_var = tk.StringVar(value="1")
        ttk.Combobox(prow2, style="Dark.TCombobox", textvariable=self.preset_var, width=4,
                     state="readonly",
                     values=[str(i) for i in range(1, 7)]).pack(side="left")
        ttk.Button(prow2, text="保存", style="Dark.TButton",
                   command=self.on_preset_save).pack(side="left", expand=True,
                                                     fill="x", padx=3)
        ttk.Button(prow2, text="呼出", style="Dark.TButton",
                   command=self.on_preset_recall).pack(side="left", expand=True,
                                                       fill="x")
        prow3 = ttk.Frame(page, style="Panel.TFrame")
        prow3.pack(fill="x", pady=(4, 0))
        ttk.Button(prow3, text="パトロール開始", style="Dark.TButton",
                   command=self.on_patrol_start).pack(side="left", expand=True,
                                                      fill="x", padx=(0, 3))
        ttk.Button(prow3, text="停止", style="Dark.TButton",
                   command=self.on_patrol_stop).pack(side="left", expand=True,
                                                     fill="x", padx=(3, 0))
        section(page, "タイムラプス／配信")
        tlrow = ttk.Frame(page, style="Panel.TFrame")
        tlrow.pack(fill="x")
        ttk.Label(tlrow, text="間隔(秒)", style="PanelMuted.TLabel").pack(side="left")
        self.tl_interval_var = tk.StringVar(value="5")
        ttk.Entry(tlrow, textvariable=self.tl_interval_var, width=5).pack(
            side="left", padx=4)
        ttk.Button(tlrow, text="TL開始", style="Dark.TButton",
                   command=self.on_timelapse_start).pack(side="left", expand=True,
                                                         fill="x", padx=3)
        ttk.Button(tlrow, text="停止＋動画化", style="Dark.TButton",
                   command=self.on_timelapse_stop).pack(side="left", expand=True,
                                                        fill="x")
        ttk.Button(page, text="モーションTL（60秒で右へ30°）", style="Dark.TButton",
                   command=self.on_motion_timelapse).pack(fill="x", pady=(4, 0))
        srow2 = ttk.Frame(page, style="Panel.TFrame")
        srow2.pack(fill="x", pady=(4, 0))
        ttk.Button(srow2, text="MJPEG配信開始", style="Dark.TButton",
                   command=self.on_stream_start).pack(side="left", expand=True,
                                                      fill="x", padx=(0, 3))
        ttk.Button(srow2, text="配信停止", style="Dark.TButton",
                   command=self.on_stream_stop).pack(side="left", expand=True,
                                                     fill="x", padx=(3, 0))

        # 監視タブ: ピーキング/LUT/参照の詳細設定（切替はピル行）
        page = tab("監視")
        section(page, "オーバーレイ切替はプレビュー下のピル行", first=True)
        section(page, "ピーキング設定")
        pkrow = ttk.Frame(page, style="Panel.TFrame")
        pkrow.pack(fill="x")
        ttk.Label(pkrow, text="色", style="PanelMuted.TLabel").pack(side="left")
        self.peaking_color_var = tk.StringVar(value="orange")
        ttk.Combobox(pkrow, style="Dark.TCombobox", textvariable=self.peaking_color_var, width=8,
                     state="readonly",
                     values=("white", "orange")).pack(side="left", padx=4)
        ttk.Label(pkrow, text="感度", style="PanelMuted.TLabel").pack(
            side="left", padx=(8, 0))
        self.peaking_sens_var = tk.DoubleVar(value=40.0)
        ttk.Scale(pkrow, from_=10.0, to=120.0,
                  variable=self.peaking_sens_var).pack(
                      side="left", fill="x", expand=True, padx=(4, 0))
        section(page, "LUT（プレビューのみ）")
        lutrow = ttk.Frame(page, style="Panel.TFrame")
        lutrow.pack(fill="x")
        ttk.Checkbutton(lutrow, text="LUT", style="Toggle.TCheckbutton",
                        variable=self.lut_var,
                        command=self._overlay_changed).pack(side="left")
        self.lut_name_var = tk.StringVar(value="ウォーム")
        ttk.Combobox(lutrow, style="Dark.TCombobox", textvariable=self.lut_name_var, state="readonly",
                     values=[n for n in lp.LUT_NAMES if n != "なし"]).pack(
                         side="left", fill="x", expand=True, padx=(6, 0))
        section(page, "参照表示")
        rrow = ttk.Frame(page, style="Panel.TFrame")
        rrow.pack(fill="x")
        ttk.Checkbutton(rrow, text="参照", style="Toggle.TCheckbutton",
                        variable=self.reference_var,
                        command=self._overlay_changed).pack(side="left")
        ttk.Button(rrow, text="記録", style="Dark.TButton",
                   command=self.on_reference_capture).pack(
                       side="left", expand=True, fill="x", padx=4)
        ttk.Button(rrow, text="クリア", style="Dark.TButton",
                   command=self.on_reference_clear).pack(
                       side="left", expand=True, fill="x")
        section(page, "スコープ")
        self.hist_label = ttk.Label(page, text="ヒストグラム",
                                    style="PanelMuted.TLabel")
        self.hist_label.pack()
        self.wave_label = ttk.Label(page, text="波形",
                                    style="PanelMuted.TLabel")
        self.wave_label.pack()

        # AIタブ
        page = tab("AI")
        section(page, "AI検出（顔・人物）", first=True)
        self._ai_detect = tk.BooleanVar(value=False)
        ttk.Checkbutton(page, text="AI検出をON", variable=self._ai_detect,
                        style="Toggle.TCheckbutton").pack(fill="x", pady=2)
        ttk.Button(page, text="AIモデルDL（約4MB）", style="Dark.TButton",
                   command=self.on_ai_download).pack(fill="x", pady=2)
        self.ai_status_var = tk.StringVar(value=self._ai_detector.status_text())
        ttk.Label(page, textvariable=self.ai_status_var,
                  style="PanelMuted.TLabel", wraplength=260,
                  justify="left").pack(anchor="w", pady=(2, 0))
        section(page, "VLMアドバイス（ローカル）")
        ttk.Label(page, text="エンドポイント", style="PanelMuted.TLabel").pack(anchor="w")
        self.ai_endpoint_var = tk.StringVar(value=self._ai_config["endpoint"])
        ttk.Entry(page, textvariable=self.ai_endpoint_var).pack(fill="x", pady=(2, 6))
        ttk.Label(page, text="モデル", style="PanelMuted.TLabel").pack(anchor="w")
        self.ai_model_var = tk.StringVar(value=self._ai_config["model"])
        ttk.Entry(page, textvariable=self.ai_model_var).pack(fill="x", pady=(2, 6))
        arow = ttk.Frame(page, style="Panel.TFrame")
        arow.pack(fill="x")
        ttk.Button(arow, text="接続確認", style="Dark.TButton",
                   command=self.on_ai_probe).pack(side="left", expand=True,
                                                  fill="x", padx=(0, 3))
        ttk.Button(arow, text="AIアドバイス", style="Accent.TButton",
                   command=self.on_ai_advice).pack(side="left", expand=True,
                                                   fill="x", padx=(3, 0))
        self.ai_advice_var = tk.StringVar(
            value="LM Studio/Ollamaで画像対応モデルを読み込み、"
                  "「AIアドバイス」を押してください")
        ttk.Label(page, textvariable=self.ai_advice_var, style="Panel.TLabel",
                  wraplength=260, justify="left").pack(anchor="w", pady=(8, 0))

        # ライブラリタブ: カメラ内／ローカルのサムネイル一覧・再生・削除
        page = tab("ライブラリ")
        section(page, "ライブラリ", first=True)
        librow = ttk.Frame(page, style="Panel.TFrame")
        librow.pack(fill="x")
        self._lib_camera_btn = ttk.Button(
            librow, text="カメラ内", style="Accent.TButton",
            command=lambda: self._lib_switch("camera"))
        self._lib_camera_btn.pack(side="left", expand=True, fill="x", padx=(0, 3))
        self._lib_local_btn = ttk.Button(
            librow, text="ローカル", style="Dark.TButton",
            command=lambda: self._lib_switch("local"))
        self._lib_local_btn.pack(side="left", expand=True, fill="x", padx=(3, 0))
        self.lib_folder_var = tk.StringVar(
            value=os.path.join(os.path.expanduser("~"), "Downloads"))
        ttk.Entry(page, textvariable=self.lib_folder_var).pack(
            fill="x", pady=(6, 0))
        frow = ttk.Frame(page, style="Panel.TFrame")
        frow.pack(fill="x", pady=(6, 0))
        ttk.Button(frow, text="一覧を取得", style="Dark.TButton",
                   command=self.on_files).pack(side="left", expand=True,
                                               fill="x", padx=(0, 3))
        ttk.Button(frow, text="フォルダ参照", style="Dark.TButton",
                   command=self._lib_browse).pack(side="left", expand=True,
                                                  fill="x", padx=(3, 0))
        self.lib_grid = ttk.Frame(page, style="Panel.TFrame")
        self.lib_grid.pack(fill="both", expand=True, pady=(8, 0))
        self.lib_status_var = tk.StringVar(
            value="「一覧を取得」でカメラ内ファイルを表示します")
        ttk.Label(page, textvariable=self.lib_status_var,
                  style="PanelMuted.TLabel", wraplength=260,
                  justify="left").pack(anchor="w", pady=(6, 0))
        prow_lib = ttk.Frame(page, style="Panel.TFrame")
        prow_lib.pack(fill="x", pady=(6, 0))
        ttk.Button(prow_lib, text="▶ 再生", style="Accent.TButton",
                   command=self._lib_play).pack(side="left", expand=True,
                                                fill="x", padx=(0, 3))
        ttk.Button(prow_lib, text="■ 再生停止", style="Dark.TButton",
                   command=self._lib_stop).pack(side="left", expand=True,
                                                fill="x", padx=(3, 0))
        drow = ttk.Frame(page, style="Panel.TFrame")
        drow.pack(fill="x", pady=(4, 0))
        ttk.Button(drow, text="ダウンロード", style="Dark.TButton",
                   command=self.on_download).pack(side="left", expand=True,
                                                  fill="x", padx=(0, 3))
        ttk.Button(drow, text="削除", style="Rec.TButton",
                   command=self._lib_delete).pack(side="left", expand=True,
                                                  fill="x", padx=(3, 0))
        ttk.Label(page, text="サムネイルはLRVプレビューから自動生成します。"
                             "カメラ内削除は確認付き（cmd 12・実機未検証）。"
                             "ローカル削除は同フォルダの「_ゴミ箱」へ移動します。",
                  style="PanelMuted.TLabel", wraplength=260,
                  justify="left").pack(anchor="w", pady=(6, 0))

        # ツールタブ: ワンタップ接続ほか10機能 (v20261222-2200)
        page = tab("ツール")
        section(page, "ワンタップ接続", first=True)
        ttk.Button(page, text="ワンタップ接続（確認→接続→プレビュー）",
                   style="Accent.TButton",
                   command=self.on_onetap).pack(fill="x")
        self.onetap_var = tk.StringVar(value="未開始")
        ttk.Label(page, textvariable=self.onetap_var, style="PanelMuted.TLabel",
                  wraplength=260, justify="left").pack(anchor="w", pady=(4, 0))
        section(page, "ショットリスト")
        self.shot_memo_var = tk.StringVar(value="")
        ttk.Entry(page, textvariable=self.shot_memo_var).pack(fill="x")
        srow = ttk.Frame(page, style="Panel.TFrame"); srow.pack(fill="x", pady=(4, 0))
        ttk.Button(srow, text="追加（現プリセット/モード）", style="Dark.TButton",
                   command=self.on_shot_add).pack(side="left", expand=True, fill="x", padx=(0, 3))
        ttk.Button(srow, text="次へ（呼出）", style="Dark.TButton",
                   command=self.on_shot_next).pack(side="left", expand=True, fill="x", padx=(3, 0))
        srow2 = ttk.Frame(page, style="Panel.TFrame"); srow2.pack(fill="x", pady=(4, 0))
        ttk.Button(srow2, text="完了にする", style="Dark.TButton",
                   command=self.on_shot_done).pack(side="left", expand=True, fill="x", padx=(0, 3))
        ttk.Button(srow2, text="削除", style="Dark.TButton",
                   command=self.on_shot_remove).pack(side="left", expand=True, fill="x", padx=(3, 0))
        self.shotlist_var = tk.StringVar(value="")
        ttk.Label(page, textvariable=self.shotlist_var, style="PanelMuted.TLabel",
                  wraplength=260, justify="left").pack(anchor="w", pady=(4, 0))
        self._refresh_shotlist_label()
        section(page, "音声コマンド")
        self.voice_var = tk.StringVar(value="")
        ttk.Entry(page, textvariable=self.voice_var).pack(fill="x")
        vrow = ttk.Frame(page, style="Panel.TFrame"); vrow.pack(fill="x", pady=(4, 0))
        ttk.Button(vrow, text="テキストで実行", style="Dark.TButton",
                   command=self.on_voice_text).pack(side="left", expand=True, fill="x", padx=(0, 3))
        ttk.Button(vrow, text="🎙 音声で実行", style="Dark.TButton",
                   command=self.on_voice_mic).pack(side="left", expand=True, fill="x", padx=(3, 0))
        _vs = lrm.voice_backend_status()
        ttk.Label(page, text=("音声認識: 利用可" if _vs.get("available") else
                              "音声認識: 未導入（テキスト入力で代替可）"),
                  style="PanelMuted.TLabel", wraplength=260,
                  justify="left").pack(anchor="w", pady=(4, 0))
        section(page, "自動バックアップ整理")
        ttk.Button(page, text="保存フォルダを日付別に整理（重複スキップ）",
                   style="Dark.TButton",
                   command=self.on_organize_downloads).pack(fill="x")
        section(page, "動画受け渡し（Syncthing）")
        self.transfer_status_var = tk.StringVar(
            value=self._transfer_queue.summary_text())
        ttk.Label(page, textvariable=self.transfer_status_var,
                  style="PanelMuted.TLabel", wraplength=260,
                  justify="left").pack(anchor="w")
        trow = ttk.Frame(page, style="Panel.TFrame")
        trow.pack(fill="x", pady=(4, 0))
        ttk.Button(trow, text="動画を取り込む", style="Dark.TButton",
                   command=self.on_transfer_ingest).pack(
                       side="left", expand=True, fill="x", padx=(0, 3))
        ttk.Button(trow, text="共有フォルダへ配置", style="Accent.TButton",
                   command=self.on_transfer_queue).pack(
                       side="left", expand=True, fill="x", padx=(3, 0))
        ttk.Button(page, text="Syncthing共有フォルダを設定",
                   style="Dark.TButton",
                   command=self.on_transfer_configure).pack(
                       fill="x", pady=(4, 0))
        ttk.Label(page, text="元動画は削除しません。デスクトップ受信確認と"
                             "Google DriveのファイルID・サイズ・MD5確認が"
                             "終わるまでは、ローカル削除不可として記録します。",
                  style="PanelMuted.TLabel", wraplength=260,
                  justify="left").pack(anchor="w", pady=(4, 0))
        section(page, "撮影ログ／バッテリー予測")
        self.battery_pred_var = tk.StringVar(value="バッテリー残り: 推定待ち")
        ttk.Label(page, textvariable=self.battery_pred_var,
                  style="Panel.TLabel", wraplength=260,
                  justify="left").pack(anchor="w")
        ttk.Button(page, text="撮影ログ集計を表示", style="Dark.TButton",
                   command=self.on_shooting_log_summary).pack(fill="x", pady=(4, 0))
        section(page, "キーフレーム移動")
        krow = ttk.Frame(page, style="Panel.TFrame"); krow.pack(fill="x")
        ttk.Button(krow, text="プリセット間をなめらか移動（10秒）",
                   style="Dark.TButton",
                   command=self.on_keyframe_move).pack(side="left", expand=True, fill="x", padx=(0, 3))
        ttk.Button(krow, text="停止", style="Dark.TButton",
                   command=self.on_keyframe_stop).pack(side="left", expand=True, fill="x", padx=(3, 0))
        section(page, "スマホリモコン（LAN）")
        rrow = ttk.Frame(page, style="Panel.TFrame"); rrow.pack(fill="x")
        ttk.Button(rrow, text="開始", style="Dark.TButton",
                   command=self.on_remote_start).pack(side="left", expand=True, fill="x", padx=(0, 3))
        ttk.Button(rrow, text="停止", style="Dark.TButton",
                   command=self.on_remote_stop).pack(side="left", expand=True, fill="x", padx=(3, 0))
        self.remote_var = tk.StringVar(value="未開始（同じWi-Fiのスマホから操作）")
        ttk.Label(page, textvariable=self.remote_var, style="PanelMuted.TLabel",
                  wraplength=260, justify="left").pack(anchor="w", pady=(4, 0))

        # 設定タブ: カメラ登録＋未確認項目（メイン画面から退避）
        page = tab("設定")
        section(page, "接続", first=True)
        crow0 = ttk.Frame(page, style="Panel.TFrame")
        crow0.pack(fill="x")
        ttk.Button(crow0, text="ペアリング", style="Dark.TButton",
                   command=self.on_pair).pack(side="left", expand=True,
                                              fill="x", padx=(0, 3))
        ttk.Button(crow0, text="状態更新", style="Dark.TButton",
                   command=self.on_status).pack(side="left", expand=True,
                                                fill="x", padx=(3, 0))
        section(page, "状態")
        for _var in (self.capture_var, self.battery_var, self.storage_var):
            ttk.Label(page, textvariable=_var, style="PanelMuted.TLabel",
                      wraplength=260, justify="left").pack(anchor="w")
        section(page, "カメラ登録（切替式）")
        self.camera_var = tk.StringVar(value="")
        self.camera_combo = ttk.Combobox(page, style="Dark.TCombobox", textvariable=self.camera_var,
                                         values=self._registry.names())
        self.camera_combo.pack(fill="x")
        crow = ttk.Frame(page, style="Panel.TFrame")
        crow.pack(fill="x", pady=(4, 0))
        ttk.Button(crow, text="現在を登録", style="Dark.TButton",
                   command=self.on_camera_register).pack(side="left", expand=True,
                                                         fill="x", padx=(0, 3))
        ttk.Button(crow, text="切替", style="Dark.TButton",
                   command=self.on_camera_switch).pack(side="left", expand=True,
                                                       fill="x", padx=(3, 0))
        section(page, "未実装・未確認（無効）")
        ttk.Label(page, text="写真モード／カメラND／インターバルは対応コマンド"
                             "未確認のため無効です。露出・AF・測光等は"
                             "画質設定ページに含まれますが本ツールでは未実装です。"
                             "値は表示しません。",
                  style="PanelMuted.TLabel", wraplength=260,
                  justify="left").pack(anchor="w")
        for label in ("写真（未確認）", "カメラND（未確認）",
                      "AF切替（未実装）", "インターバル（未確認）"):
            ttk.Button(page, text=label, style="Dark.TButton",
                       state="disabled").pack(fill="x", pady=2)
        section(page, "アップデート")
        self._update_cfg = lup.load_config()
        self.update_var = tk.StringVar(
            value=f"現在 {version_display_text()}")
        ttk.Label(page, textvariable=self.update_var,
                  style="PanelMuted.TLabel", wraplength=260,
                  justify="left").pack(anchor="w")
        self.update_url_var = tk.StringVar(
            value=self._update_cfg.get("update_url", ""))
        ttk.Entry(page, style="Dark.TEntry",
                  textvariable=self.update_url_var).pack(fill="x", pady=(4, 0))
        ttk.Label(page, text="更新元URLは初期設定済みです。別のURLに"
                             "変更できます。空欄で更新確認すると初期URLに"
                             "戻ります。",
                  style="PanelMuted.TLabel", wraplength=260,
                  justify="left").pack(anchor="w")
        urow = ttk.Frame(page, style="Panel.TFrame")
        urow.pack(fill="x", pady=(4, 0))
        ttk.Button(urow, text="更新確認", style="Dark.TButton",
                   command=lambda: self.on_update_check(manual=True)
                   ).pack(side="left", expand=True, fill="x", padx=(0, 3))
        self.update_apply_btn = ttk.Button(
            urow, text="ダウンロードして更新", style="Dark.TButton",
            state="disabled", command=self.on_update_apply)
        self.update_apply_btn.pack(side="left", expand=True, fill="x",
                                   padx=(3, 0))
        self._update_info = None
        section(page, "その他")
        ttk.Label(page, text="音声メーター: 取得不可（ライブビューは映像のみ）\n"
                             "ショートカット: Space=録画、矢印=ジンバル（2キーで斜め）、"
                             "+/-=ズーム、C=中央、P/F/Z/H=表示切替、"
                             "S=スナップショット、1〜6=プリセット",
                  style="PanelMuted.TLabel", wraplength=260,
                  justify="left").pack(anchor="w")

        self.preview_canvas.bind("<Button-1>", self._preview_click)
        self._bind_shortcuts()

        # --- ログ（ドロワー下部。リモート画面は参照レイアウト優先） --
        logf = ttk.Frame(ctrl, style="Panel.TFrame")
        logf.pack(fill="x", pady=(8, 0))
        self.log_text = tk.Text(logf, height=3, state="disabled", bg=PANEL,
                                fg=MUTED, borderwidth=0, padx=12, pady=8,
                                highlightthickness=1,
                                highlightbackground=UI_BORDER,
                                font=(MONO, 9))
        self.log_text.pack(fill="x")

        # ウィンドウ幅に応じたUIスケーリング（1280px基準）。
        # 構築直後の基準サイズ・余白・フォントを記録してから監視する。
        self._register_scalable_widgets()
        root.bind("<Configure>", self._root_resized, add="+")
        self._switch_view("リモート")
        self._install_click_feedback()
        self.log("準備完了。ペアリング→WindowsのWi-FiをカメラSSIDへ→「接続」の順です。")
        # 設定は固定フォルダ保存（新zip展開でも引き継がれる）。移行時はパスだけ表示
        for _msg in luna_paths.migration_messages:
            self.log(_msg)
        self.log(f"設定フォルダ: {luna_paths.user_data_dir()}")
        if lp.find_ffmpeg() is None:
            self.log("注意: ffmpeg が見つかりません。プレビュー表示には "
                     "winget install Gyan.FFmpeg で入れてください（生保存は可能）。")
        self.root.after(100, self._poll_events)
        if self._update_cfg.get("auto_check") and \
                self._update_cfg.get("update_url"):
            self.root.after(3000, lambda: self.on_update_check(manual=False))
        self.root.after(66, self._poll_preview)
        self.root.after(500, self._poll_rec)

    # ------------------------------------------------ UIスケーリング
    def _walk_widgets(self, widget=None):
        widget = self.root if widget is None else widget
        yield widget
        for child in widget.winfo_children():
            yield from self._walk_widgets(child)

    def _register_scalable_widgets(self):
        """基準幅1280px時点のフォント・余白・ピル類を記録する。"""
        self._scale_widgets = []
        self._base_pack_info = {}
        self._base_font_specs = {}
        self._base_padding_specs = {}
        self._base_wraplengths = {}
        for widget in self._walk_widgets():
            if isinstance(widget, (RoundedPill, RoundedSegment, ExposurePill,
                                    ZoomLever)):
                self._scale_widgets.append(widget)
            try:
                if widget.winfo_manager() == "pack":
                    info = widget.pack_info()
                    self._base_pack_info[str(widget)] = {
                        key: info[key]
                        for key in ("padx", "pady", "ipadx", "ipady")
                        if key in info}
            except Exception:
                pass
            try:
                keys = widget.keys()
            except Exception:
                keys = ()
            # ttkはcget("font")が既定値を返しスタイル階層を壊すため除外。
            # ttk側は _apply_ttk_style_scale、明示指定の題字等は個別に拡縮する。
            if ("font" in keys
                    and widget.winfo_class() not in (
                        "TLabel", "TButton", "TCheckbutton", "TRadiobutton",
                        "TCombobox", "TEntry", "TFrame", "TNotebook",
                        "TScale", "TScrollbar")
                    and not isinstance(
                        widget, (RoundedPill, RoundedSegment, ExposurePill,
                                    ZoomLever))):
                try:
                    raw = widget.cget("font")
                    if raw:
                        actual = tkfont.Font(root=self.root, font=raw).actual()
                        spec = (actual["family"], actual["size"])
                        if actual.get("weight") == "bold":
                            spec += ("bold",)
                        if actual.get("slant") == "italic":
                            spec += ("italic",)
                        self._base_font_specs[str(widget)] = (widget, spec)
                except Exception:
                    pass
            if "padding" in keys:
                try:
                    raw = widget.cget("padding")
                    values = tuple(int(float(v)) for v in
                                   self.root.tk.splitlist(raw))
                    if values and any(values):
                        self._base_padding_specs[str(widget)] = (widget, values)
                except Exception:
                    pass
            if "wraplength" in keys:
                try:
                    wrap = int(float(widget.cget("wraplength")))
                    if wrap > 0:
                        self._base_wraplengths[str(widget)] = (widget, wrap)
                except Exception:
                    pass

    def _root_resized(self, event):
        """ルート幅の変化をデバウンスしてUI倍率へ反映する。"""
        if event.widget is not self.root:
            return
        scale = ui_scale_for_size(event.width, event.height)
        if abs(scale - self._ui_scale) < 0.01:
            return
        if self._ui_scale_timer is not None:
            self.root.after_cancel(self._ui_scale_timer)
        self._ui_scale_timer = self.root.after(
            120, lambda s=scale: self._apply_ui_scale(s))

    def _apply_ttk_style_scale(self, scale):
        """ttkスタイルのフォント・padding・スライダー等を拡縮する。"""
        style = self._style
        if style is None:
            return
        F, MONO = self.font_family, self.mono_family
        specs = (
            ("Dark.TLabel", (F, 10), None),
            ("Panel.TLabel", (F, 9), None),
            ("Muted.TLabel", (F, 9), None),
            ("PanelMuted.TLabel", (F, 9), None),
            ("Title.TLabel", (F, 16, "bold"), None),
            ("Subtitle.TLabel", (F, 9, "bold"), None),
            ("Version.TLabel", (F, 8), None),
            ("Section.TLabel", (F, 9, "bold"), None),
            ("Value.TLabel", (F, 11, "bold"), None),
            ("Dark.TButton", (F, 9, "bold"), (12, 6)),
            ("Accent.TButton", (F, 9, "bold"), (12, 6)),
            ("Rec.TButton", (F, 9, "bold"), (14, 6)),
            ("Toggle.TCheckbutton", (F, 9, "bold"), (10, 6)),
            ("Pill.TCheckbutton", (F, 9, "bold"), (9, 6)),
            ("Pill.TButton", (F, 9, "bold"), (9, 6)),
            ("Pill.TLabel", (MONO, 9), (8, 5)),
            ("Seg.TButton", (F, 9, "bold"), (18, 6)),
            ("Exp.TLabel", (MONO, 8), (7, 4)),
            ("SegSmall.TButton", (F, 9, "bold"), (14, 6)),
            ("SegSmallOn.TButton", (F, 9, "bold"), (14, 6)),
            ("SegOn.TButton", (F, 9, "bold"), (18, 6)),
            ("Dark.TRadiobutton", (F, 9, "bold"), (10, 6)),
            ("Feedback.TLabel", (F, 9, "bold"), (12, 7)),
            ("Dark.TCheckbutton", (F, 9), None),
            ("Dark.TNotebook.Tab", (F, 9, "bold"), (8, 7)),
        )
        for name, font, padding in specs:
            options = {"font": scaled_font_spec(font, scale)}
            if padding is not None:
                options["padding"] = scaled_padding(padding, scale)
            try:
                style.configure(name, **options)
            except Exception:
                pass
        try:
            style.configure(
                "Dark.Vertical.TScrollbar",
                width=scaled_px(8, scale, minimum=6))
            style.configure(
                "Horizontal.TScale",
                sliderlength=scaled_px(18, scale, minimum=12),
                sliderthickness=scaled_px(14, scale, minimum=10))
        except Exception:
            pass
        style_dark_combobox(self.root, style, F, scale=scale)
        named = {"TkDefaultFont": (F, 10), "TkTextFont": (F, 10),
                 "TkMenuFont": (F, 10), "TkHeadingFont": (F, 10, "bold"),
                 "TkCaptionFont": (F, 10), "TkSmallCaptionFont": (F, 9),
                 "TkIconFont": (F, 10), "TkTooltipFont": (F, 9),
                 "TkFixedFont": (MONO, 9)}
        for name, spec in named.items():
            try:
                scaled = scaled_font_spec(spec, scale)
                tkfont.nametofont(name, root=self.root).configure(
                    family=scaled[0], size=scaled[1],
                    weight=scaled[2] if len(scaled) > 2 else "normal")
            except Exception:
                pass
        try:
            self.root.option_add(
                "*Font", scaled_font_spec((F, 10), scale))
        except Exception:
            pass

    def _apply_ui_scale(self, scale):
        """ボタン・ピル・フォント・余白・ドロワー等をまとめて拡縮する。"""
        self._ui_scale_timer = None
        scale = float(scale)
        if abs(scale - self._ui_scale) < 0.001:
            return
        self._ui_scale = scale
        self._apply_ttk_style_scale(scale)
        for widget in list(self._scale_widgets):
            try:
                if widget.winfo_exists():
                    widget.set_scale(scale)
            except Exception:
                pass
        for widget, spec in list(self._base_font_specs.values()):
            try:
                if widget.winfo_exists():
                    widget.configure(font=scaled_font_spec(spec, scale))
            except Exception:
                pass
        # スタイルより小さい明示フォント（題字・フィードバック）
        try:
            self._title_label.configure(font=scaled_font_spec(
                (self.font_family, 12, "bold"), scale))
            self._feedback_label.configure(font=scaled_font_spec(
                (self.font_family, 9, "bold"), scale))
            self.log_text.configure(
                padx=scaled_px(12, scale), pady=scaled_px(8, scale))
        except Exception:
            pass
        for widget, padding in list(self._base_padding_specs.values()):
            try:
                if widget.winfo_exists():
                    widget.configure(padding=scaled_padding(padding, scale))
            except Exception:
                pass
        for widget, wrap in list(self._base_wraplengths.values()):
            try:
                if widget.winfo_exists():
                    widget.configure(wraplength=scaled_px(wrap, scale))
            except Exception:
                pass
        # pack余白も基準値から拡縮する（現在pack中のものだけ。再表示を防ぐ）
        for widget in self._walk_widgets():
            info = self._base_pack_info.get(str(widget))
            if not info:
                continue
            try:
                if widget.winfo_manager() == "pack":
                    widget.pack_configure(**{
                        key: scaled_padding(value, scale)
                        for key, value in info.items()})
            except Exception:
                pass
        # 円形録画ボタンとジョイスティックはCanvas描画なので個別に拡縮
        self._rec_btn_size = scaled_px(64, scale, minimum=44)
        try:
            self._rec_btn.configure(width=self._rec_btn_size,
                                    height=self._rec_btn_size)
            self._draw_rec_button(self.recording)
        except Exception:
            pass
        try:
            self._resize_joystick(scale)
        except Exception:
            pass
        try:
            panel_w = scaled_px(196, scale, minimum=176)
            panel_h = scaled_px(545, scale, minimum=470)
            parent_h = self.preview_canvas.winfo_height()
            if parent_h > 32:
                # プレビュー枠からはみ出してピル行へ重ならない高さに制限
                panel_h = min(panel_h, parent_h - scaled_px(16, scale))
            self._always_panel.place_configure(
                width=panel_w, height=max(320, panel_h))
            self._always_panel.lift()
        except Exception:
            pass
        if getattr(self, "_drawer_visible", False):
            self._show_drawer()
        try:
            if self._lib_items():
                self._lib_render()
                self._lib_load_thumbs()
        except Exception:
            pass
        try:
            width = self.preview_canvas.winfo_width()
            height = self.preview_canvas.winfo_height()
            if width > 1 and height > 1:
                y0 = self._display_rect[1] if self._last_frame is not None else 0
                self._layout_preview_overlays(width, height, y0)
        except Exception:
            pass
        self.root.update_idletasks()

    def _overlay_changed(self):
        self._clean = bool(self.clean_var.get())
        self._last_seq = -1  # 次フレームで再描画

    def _switch_view(self, name):
        """上部セグメント: リモート=ドロワー非表示、ギャラリー/設定=表示。"""
        self._view = name
        self._view_segment.set_selected(name)
        if name == "リモート":
            self._drawer.place_forget()
            self._drawer_visible = False
        else:
            if not self._drawer_visible:
                self._show_drawer()
            self.notebook.select(3 if name == "ギャラリー" else 5)
        self._feedback(f"{name}画面")

    def _show_drawer(self):
        # 右から重なるドロワー（プレビュー幅を潰さない）
        self._drawer.place(
            in_=self._mid, relx=1.0, rely=0, anchor="ne",
            width=scaled_px(300, self._ui_scale, minimum=260),
            relheight=1.0)
        self._drawer.lift()
        self._drawer_visible = True

    def _toggle_drawer(self):
        """表示設定: ジンバル/ズーム等のドロワーを開閉する。"""
        if self._drawer_visible:
            self._switch_view("リモート")
        else:
            self._show_drawer()
            self.notebook.select(0)
            self._feedback("表示設定（ドロワー）を開きました")

    def _advice_toggled(self):
        if self.advice_on_var.get():
            self._advice_label.pack(
                fill="x", pady=(scaled_px(6, self._ui_scale), 0),
                before=self._bottom_row)
        else:
            self._advice_label.pack_forget()
        self._overlay_changed()

    def _draw_rec_button(self, recording):
        c = self._rec_btn
        size = getattr(self, "_rec_btn_size", 64)
        scale = size / 64.0
        c.delete("all")
        margin = scaled_px(3, scale, minimum=2)
        c.create_oval(margin, margin, size - margin, size - margin,
                      outline="#e8e8e8",
                      width=scaled_px(3, scale, minimum=2))
        if recording:
            inset = scaled_px(20, scale)
            rounded_rect(c, inset, inset, size - inset, size - inset,
                         r=scaled_px(5, scale, minimum=3),
                         fill=UI_RED, outline="")
        else:
            inset = scaled_px(17, scale)
            c.create_oval(inset, inset, size - inset, size - inset,
                          fill=UI_RED, outline="")

    def _record_toggle(self):
        if self.recording:
            self.on_record_stop()
        else:
            self.on_record_start()

    def _poll_rec(self):
        if self.recording and self._rec_started is not None:
            import time as _time
            elapsed = _time.monotonic() - self._rec_started
            sec = int(elapsed)
            self.preview_canvas.itemconfigure(
                self._rec_id, text=f"REC {sec // 60:02d}:{sec % 60:02d}",
                fill="#ffffff")
            frames = int((elapsed - sec) * 24)
            self.preview_canvas.itemconfigure(
                self._tc_id,
                text=f"TC {sec // 3600:02d}:{(sec // 60) % 60:02d}:"
                     f"{sec % 60:02d}:{frames:02d}")
            self.preview_canvas.itemconfigure(self._rec_pill_id, state="normal")
            self.preview_canvas.itemconfigure(self._rec_dot_id, state="normal")
            self.preview_canvas.configure(highlightbackground=UI_RED,
                                          highlightthickness=3)
            self._draw_rec_button(True)
        else:
            self.preview_canvas.itemconfigure(self._rec_id, text="")
            self.preview_canvas.itemconfigure(self._tc_id, text="")
            self.preview_canvas.itemconfigure(self._rec_pill_id, state="hidden")
            self.preview_canvas.itemconfigure(self._rec_dot_id, state="hidden")
            self.preview_canvas.configure(highlightbackground=UI_BORDER,
                                          highlightthickness=1)
            self._draw_rec_button(False)
        self.root.after(200, self._poll_rec)

    # ------------------------------------------------------------ 基盤
    def _loop_thread(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def _submit(self, coro, on_success=None, on_error=None):
        async def wrapped():
            try:
                result = await coro
                if on_success is not None:
                    on_success(result)
            except BaseException as e:
                self.events.put(("log", f"エラー: {lt.format_exception(e)}"))
                if on_error is not None:
                    on_error(e)
        asyncio.run_coroutine_threadsafe(wrapped(), self.loop)

    def _need_session(self):
        if self.session is None:
            self.log("先に「接続」を押してください（WindowsのWi-FiがカメラSSIDであること）。")
            return False
        return True

    def _load_config_label(self):
        config = lt.load_config()
        if config.get("ssid"):
            self.ssid_var.set(config["ssid"])

    def _feedback(self, message):
        """直近の操作・結果をフィードバックバーに大きく表示する。"""
        if not hasattr(self, "feedback_var"):
            return
        text = str(message).splitlines()[0][:90] if str(message) else ""
        self.feedback_var.set("▶ " + text if text else "")
        if text and not self._feedback_label.winfo_ismapped():
            self._feedback_label.pack(
                fill="x", pady=(scaled_px(6, self._ui_scale), 0),
                before=self._bottom_row)
        if self._feedback_timer is not None:
            self.root.after_cancel(self._feedback_timer)
        def _hide():
            self.feedback_var.set("")
            self._feedback_label.pack_forget()
        self._feedback_timer = self.root.after(2500, _hide)

    def _install_click_feedback(self):
        """全ボタン/トグル/プルダウンにホバー・押下・選択の見える反応を付ける。"""
        def walk(widget):
            yield widget
            for child in widget.winfo_children():
                yield from walk(child)
        for w in walk(self.root):
            cls = w.winfo_class()
            try:
                if cls in ("TButton", "TCheckbutton", "TRadiobutton",
                           "TCombobox"):
                    w.configure(cursor="hand2")
                if cls == "TButton":
                    w.bind("<ButtonPress-1>",
                           lambda _e, t=w.cget("text"):
                           self._feedback(f"{t} を押しました"), add="+")
                elif cls == "TCheckbutton":
                    def toggle_feedback(_e, widget=w):
                        def show():
                            try:
                                on = bool(self.root.getvar(
                                    widget.cget("variable")))
                            except Exception:
                                on = False
                            self._feedback(
                                f"{widget.cget('text')}: "
                                f"{'ON' if on else 'OFF'}")
                        self.root.after_idle(show)
                    w.bind("<ButtonRelease-1>", toggle_feedback, add="+")
                elif cls == "TRadiobutton":
                    w.bind("<ButtonRelease-1>",
                           lambda _e, t=w.cget("text"):
                           self._feedback(f"{t} を選択"), add="+")
                elif cls == "TCombobox":
                    w.bind("<<ComboboxSelected>>",
                           lambda _e, widget=w: self._feedback(
                               f"{widget.get()} を選択しました"), add="+")
                elif cls == "Listbox":
                    w.bind("<<ListboxSelect>>",
                           lambda _e, widget=w: self._feedback(
                               "選択: " + (widget.get(widget.curselection()[0])
                                           if widget.curselection() else "")),
                           add="+")
                # タブ内スクロール: 子ウィジェット上でもホイールが効くように
                parent = str(w)
                while parent:
                    canvas = self._scroll_canvases.get(parent)
                    if canvas is not None:
                        w.bind("<MouseWheel>",
                               lambda e, c=canvas: c.yview_scroll(
                                   -1 if e.delta > 0 else 1, "units"),
                               add="+")
                        w.bind("<Button-4>",
                               lambda _e, c=canvas: c.yview_scroll(-1, "units"),
                               add="+")
                        w.bind("<Button-5>",
                               lambda _e, c=canvas: c.yview_scroll(1, "units"),
                               add="+")
                        break
                    parent = w.nametowidget(parent).winfo_parent() \
                        if parent != "." else ""
            except Exception:
                pass

    def _layout_preview_overlays(self, width, height, y0=0):
        """RECピル・fps・案内文字をUI倍率で拡縮して配置する。"""
        c = self.preview_canvas
        scale = self._ui_scale
        F, MONO = self.font_family, self.mono_family
        c.coords(self._preview_text_id, width // 2, height // 2)
        c.itemconfigure(self._preview_text_id,
                        font=scaled_font_spec((F, 14), scale))
        pill_w = scaled_px(196, scale)
        pill_h = scaled_px(56, scale)
        pill_x = width // 2 - pill_w // 2
        pill_y = y0 + scaled_px(14, scale)
        c.coords(self._rec_pill_id, *rounded_rect_points(
            pill_x, pill_y, pill_x + pill_w, pill_y + pill_h,
            r=scaled_px(14, scale, minimum=8)))
        c.itemconfigure(self._rec_pill_id,
                        width=scaled_px(1, scale, minimum=1))
        dot_r = scaled_px(8, scale, minimum=5)
        dot_cx = pill_x + scaled_px(18, scale)
        dot_cy = pill_y + scaled_px(20, scale)
        c.coords(self._rec_dot_id, dot_cx - dot_r, dot_cy - dot_r,
                 dot_cx + dot_r, dot_cy + dot_r)
        c.coords(self._rec_id, width // 2 + scaled_px(14, scale),
                 pill_y + scaled_px(20, scale))
        c.itemconfigure(self._rec_id,
                        font=scaled_font_spec((MONO, 22, "bold"), scale))
        c.coords(self._tc_id, width // 2 + scaled_px(14, scale),
                 pill_y + scaled_px(44, scale))
        c.itemconfigure(self._tc_id,
                        font=scaled_font_spec((MONO, 9), scale))
        c.coords(self._fps_id, width - scaled_px(14, scale),
                 y0 + scaled_px(22, scale))
        c.itemconfigure(self._fps_id,
                        font=scaled_font_spec((MONO, 10), scale))

    def _preview_resized(self, event):
        self._layout_preview_overlays(event.width, event.height)
        if self._last_frame is not None:
            if self._resize_timer is not None:
                self.root.after_cancel(self._resize_timer)
            self._resize_timer = self.root.after(
                80, lambda: self._last_frame is not None
                and self._draw_preview(self._last_frame))


    # --- 自動アップデート -------------------------------------------
    def on_update_check(self, manual=False):
        url = lup.effective_update_url(self.update_url_var.get())
        self.update_url_var.set(url)
        self._update_cfg["update_url"] = url
        try:
            lup.save_config(self._update_cfg)
        except OSError as e:
            self.log(f"更新設定の保存に失敗: {e}")
        self.update_var.set("更新を確認中…")

        def work():
            info = lup.check_update(url)
            info["manual"] = manual
            self.events.put(("update_result", info))
        threading.Thread(target=work, daemon=True).start()

    def _update_result(self, info):
        self._update_info = info if info.get("available") else None
        if info.get("available"):
            self.update_var.set(
                f"新しいバージョン {version_display_text(info['version'])} があります"
                f"（現在 {version_display_text()}）")
            self.update_apply_btn.configure(state="normal")
            self.log(self.update_var.get())
            if info.get("notes"):
                self.log(info["notes"])
        elif info.get("error"):
            self.update_var.set(f"現在 {version_display_text()}")
            if info.get("manual"):
                self.log(info["error"])
        else:
            self.update_var.set(f"最新です（{version_display_text()}）")
            if info.get("manual"):
                self.log(self.update_var.get())

    def on_update_apply(self):
        info = self._update_info
        if not info:
            return
        if not messagebox.askyesno(
                "アップデート",
                f"v{info['version']} をダウンロードして置き換え、"
                "再起動しますか？"):
            return
        self.update_apply_btn.configure(state="disabled")
        self.update_var.set("ダウンロード中…")

        def work():
            try:
                dest_dir = luna_paths.app_dir()
                dest = os.path.join(dest_dir, "LunaTool_new.exe")
                lup.download(info["url"], dest, info.get("sha256", ""))
                if luna_paths.is_frozen():
                    lup.apply_update_and_restart(dest)
                    self.events.put(("update_restart", None))
                else:
                    self.events.put(("log",
                                     f"ダウンロード完了: {dest}"
                                     "（ソース実行のため置き換えはしません）"))
            except Exception as e:
                self.events.put(("log", f"アップデート失敗: {e}"))
        threading.Thread(target=work, daemon=True).start()

    def log(self, message):
        self.log_text.configure(state="normal")
        self._feedback(message)
        self.log_text.insert("end", str(message) + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _log_from_thread(self, message):
        self.events.put(("log", message))

    def _poll_events(self):
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "log":
                    self.log(payload)
                elif kind == "status":
                    self._show_status(payload)
                elif kind == "status_refresh":
                    self._start_status_periodic()
                    self._refresh_color_profile()
                elif kind == "color_profile":
                    self._color_profile_done(payload)
                elif kind == "color_profile_current":
                    self._show_color_profile(payload)
                elif kind == "angle":
                    self.angle_var.set(
                        f"ジンバル: pitch {payload.pitch:.1f}° yaw {payload.yaw:.1f}°")
                    self._feedback(self.angle_var.get())
                elif kind == "files":
                    self._show_files(payload)
                elif kind == "lib_thumb":
                    self._lib_thumb_done(payload)
                elif kind == "lib_refresh":
                    self.on_files()
                elif kind == "lib_frame":
                    self._draw_preview(payload)
                elif kind == "paired":
                    self._load_config_label()
                elif kind == "zoom_done":
                    self._zoom_done(payload)
                elif kind == "ai_detections":
                    self._ai_detections = payload
                    self._ai_busy = False
                elif kind == "ai_status":
                    self.ai_status_var.set(payload)
                elif kind == "ai_advice":
                    self.ai_advice_var.set(payload)
                elif kind == "update_restart":
                    self.log("更新を適用して再起動します。")
                    self.root.after(500, self.root.destroy)
                elif kind == "update_result":
                    self._update_result(payload)
                elif kind == "voice_text":
                    self.voice_var.set(payload or "")
                    self._run_voice_action(lrm.parse_voice_command(payload or ""))
                elif kind == "transfer_status":
                    self._transfer_busy = False
                    self.transfer_status_var.set(payload)
        except queue.Empty:
            pass
        self.root.after(100, self._poll_events)

    def _poll_preview(self):
        if self.decoder is not None:
            frame = self.decoder.latest_frame()
            if frame is not None and frame.sequence != self._last_seq:
                self._last_seq = frame.sequence
                try:
                    self._draw_preview(frame)
                except tk.TclError as e:
                    self.log(f"プレビュー表示エラー: {e}")
        self.root.after(66, self._poll_preview)

    def _draw_preview(self, frame):
        self._last_frame = frame
        import time as _time
        now = _time.monotonic()
        self._fps_count += 1
        if self._fps_time is None:
            self._fps_time = now
        elif now - self._fps_time >= 1.0:
            fps = self._fps_count / (now - self._fps_time)
            self._fps_count = 0
            self._fps_time = now
            base = self.top_status_var.get().rsplit("  ", 1)[0]
            self.top_status_var.set(f"{base}  {fps:.0f} fps")
            self.preview_canvas.itemconfigure(
                self._fps_id, text=f"{fps:.0f} fps")
        data, w, h = frame.data, frame.width, frame.height
        if self.profile_approx_var.get():
            data = lp.apply_color_profile_lut(
                data, w, h, self.profile_var.get())
        data = lp.apply_preview_filter(data, w, h, self.filter_var.get())
        if self.lut_var.get():
            data = lp.apply_lut(data, w, h, self.lut_name_var.get())
        if self.reference_var.get() and self._reference is not None \
                and len(self._reference) == len(data):
            data = lp.blend_reference(data, self._reference, w, h, alpha=0.5)
        if now - self._advice_time >= 2.0:
            self._advice_time = now
            self.advice_var.set(" / ".join(lp.shooting_advice(frame.data, w, h)))
        if self._ai_detect.get() and now - self._ai_detect_time >= 0.5 \
                and not self._ai_busy:
            self._ai_detect_time = now
            self._run_ai_detection(frame)
        if self._auto_comp.get() and self.session is not None and now - self._auto_comp_time >= 0.5:
            self._auto_comp_time = now
            # AI検出があれば顔/人物中心を優先、無ければ従来の簡易検出
            subject = lai.choose_subject(self._ai_detections) \
                if self._ai_detect.get() else None
            if subject is not None:
                cmd = ltr.composition_stick((subject.cx, subject.cy))
            else:
                subj = ltr.detect_subject(frame.data, w, h)
                cmd = ltr.composition_stick(subj) if subj is not None else None
            if cmd is not None and (cmd.up_down or cmd.left_right):
                self._submit(lc.gimbal_stick(self.session, cmd.up_down, cmd.left_right))
        if self._subject_zoom_on.get() and self.session is not None \
                and self._ai_detect.get() and now - self._subject_zoom_time >= 1.0:
            self._subject_zoom_time = now
            subject = lai.choose_subject(self._ai_detections)
            if subject is not None:
                fraction = {"face": 0.25, "person": 0.35}.get(subject.label, 0.40)
                try:
                    target = lid.subject_zoom_target(
                        max(subject.x2 - subject.x1, 0.001), 1.0,
                        float(self.zoom_var.get()), target_fraction=fraction,
                        min_zoom=1.0, max_zoom=15.0)
                except Exception:
                    target = None
                if target is not None and abs(target - float(self.zoom_var.get())) > 0.05:
                    self.zoom_var.set(round(target, 2))
                    self._zoom_changed()
        clean = getattr(self, "_clean", False)
        if not clean:
            if self.ov["false"].get():
                data = lp.false_color(data, w, h)
            if self.ov["zebra"].get():
                data = lp.zebra(data, w, h)
            if self.ov["peaking"].get():
                data = lp.focus_peaking(data, w, h,
                                        threshold=int(self.peaking_sens_var.get()),
                                        color=self.peaking_color_var.get())
            if self.ov["hist"].get():
                _sw = scaled_px(192, self._ui_scale)
                _sh = scaled_px(72, self._ui_scale)
                self._hist_photo = tk.PhotoImage(
                    data=lp.ppm_bytes(
                        lp.histogram_image(frame.data, w, h, _sw, _sh),
                        _sw, _sh))
                self.hist_label.configure(image=self._hist_photo, text="")
            if self.ov["wave"].get():
                _sw = scaled_px(192, self._ui_scale)
                _sh = scaled_px(72, self._ui_scale)
                self._wave_photo = tk.PhotoImage(
                    data=lp.ppm_bytes(
                        lp.waveform_image(frame.data, w, h, _sw, _sh),
                        _sw, _sh))
                self.wave_label.configure(image=self._wave_photo, text="")
        if not clean and self.ov["zoomview"].get():
            # ズーム表示（中央2倍。中央半分を切り出して表示矩形へ拡縮）
            cw, ch = w // 2, h // 2
            x0, y0 = (w - cw) // 2, (h - ch) // 2
            rows = [data[((y0 + y) * w + x0) * 3:((y0 + y) * w + x0 + cw) * 3]
                    for y in range(ch)]
            data, w, h = b"".join(rows), cw, ch
        c = self.preview_canvas
        cw_px = c.winfo_width() if c.winfo_width() > 1 else 854
        ch_px = c.winfo_height() if c.winfo_height() > 1 else 480
        # アスペクト維持でキャンバスいっぱいに拡縮（潰れない）
        iw, ih, x0, y0 = fit_preview_size(cw_px, ch_px, w, h)
        self._display_rect = (x0, y0, iw, ih)
        data = resize_rgb_nearest(data, w, h, iw, ih)
        self._photo = tk.PhotoImage(data=lp.ppm_bytes(data, iw, ih))
        c.coords(self._preview_img_id, cw_px // 2, ch_px // 2)
        c.itemconfigure(self._preview_img_id, image=self._photo)
        c.itemconfigure(self._preview_text_id, text="")
        self._layout_preview_overlays(cw_px, ch_px, y0)
        c.tag_raise(self._rec_pill_id); c.tag_raise(self._rec_id)
        c.tag_raise(self._tc_id); c.tag_raise(self._fps_id)
        c.tag_raise(self._rec_dot_id)
        c.delete("overlay")
        if clean:
            return
        if self.ov["thirds"].get():
            for i in (1, 2):
                c.create_line(x0 + iw * i // 3, y0, x0 + iw * i // 3, y0 + ih,
                              fill="#ffffff", tags="overlay")
                c.create_line(x0, y0 + ih * i // 3, x0 + iw, y0 + ih * i // 3,
                              fill="#ffffff", tags="overlay")
        if self.ov["center"].get():
            cx, cy = x0 + iw // 2, y0 + ih // 2
            c.create_line(cx - 24, cy, cx + 24, cy, fill="#ffffff", tags="overlay")
            c.create_line(cx, cy - 24, cx, cy + 24, fill="#ffffff", tags="overlay")
        if self.ov["safe"].get():
            mx, my = iw // 20, ih // 20
            c.create_rectangle(x0 + mx, y0 + my, x0 + iw - mx, y0 + ih - my,
                               outline="#ffffff", tags="overlay")
        if self.ov["af"].get():
            cx, cy, s = x0 + iw // 2, y0 + ih // 2, 60
            c.create_rectangle(cx - s, cy - s * 2 // 3, cx + s, cy + s * 2 // 3,
                               outline="#ffffff", width=scaled_px(2, self._ui_scale, minimum=1), tags="overlay")
        if self.ov["spot"].get():
            cx, cy, r = x0 + iw // 2, y0 + ih // 2, 36
            c.create_oval(cx - r, cy - r, cx + r, cy + r,
                          outline="#d4d4d4", width=scaled_px(2, self._ui_scale, minimum=1), tags="overlay")
        if self._ai_detect.get():
            subject = lai.choose_subject(self._ai_detections)
            for det in self._ai_detections:
                color = "#ffffff" if det is subject else "#a3a3a3"
                bx1, by1 = x0 + det.x1 * iw, y0 + det.y1 * ih
                bx2, by2 = x0 + det.x2 * iw, y0 + det.y2 * ih
                c.create_rectangle(
                    bx1, by1, bx2, by2, outline=color,
                    width=scaled_px(2, self._ui_scale, minimum=1),
                    tags="overlay")
                c.create_text(bx1 + 2, by1 - 2, anchor="sw", fill=color,
                              text=f"{det.label} {det.score:.2f}",
                              font=scaled_font_spec((self.font_family, 9), self._ui_scale),
                              tags="overlay")

    def _show_status(self, result):
        capture = result.get("capture")
        if capture is None:
            self.capture_var.set("撮影状態: 取得できませんでした")
        elif capture["state"] == 0:
            self.capture_var.set("撮影状態: 待機中")
        else:
            self.capture_var.set(f"撮影状態: 撮影中（{capture['capture_time_seconds']}秒）")
        # 取得失敗時は前回値を残し、理由をログに出す（同じ失敗の繰り返しは抑制）
        errors = tuple(result.get("errors") or ())
        if errors and errors != self._last_status_errors:
            for err in errors:
                self.log(f"状態取得: {err}")
        self._last_status_errors = errors
        if result.get("battery") is not None:
            self._last_battery = merge_battery(self._last_battery,
                                               result["battery"])
        if result.get("storage") is not None:
            self._last_storage = result["storage"]
        battery = self._last_battery
        storage = self._last_storage
        self.battery_var.set(lt.format_battery(battery))
        self.top_battery_var.set(top_battery_text(battery))
        self.top_storage_var.set(top_storage_text(storage))
        self.storage_var.set(lt.format_storage(storage))
        fps_suffix = self.top_status_var.get().rsplit("  ", 1)[-1]
        if not fps_suffix.endswith("fps"):
            fps_suffix = "- fps"
        self.top_status_var.set(
            f"{lt.format_battery(battery)}  "
            f"{lt.format_storage(storage)}  {fps_suffix}")
        bat = battery or {}
        sto = storage or {}
        self._ac_connected = bat.get("on_adapter")
        _cam_pct = bat.get("camera_percent")
        if _cam_pct is not None:
            import time as _time
            try:
                self._battery_predictor.add_sample(_time.time(), float(_cam_pct))
                self.battery_pred_var.set(
                    "バッテリー予測: " + self._battery_predictor.format_jp())
            except Exception:
                pass
        warns = le.check_warnings(camera_percent=bat.get("camera_percent"),
                                  monitor_percent=bat.get("monitor_percent"),
                                  free_bytes=sto.get("free_bytes"))
        est = ""
        if sto.get("free_bytes"):
            secs = le.estimate_recordable_seconds(
                sto["free_bytes"], resolution="4K30")
            est = (f"録画可能目安 {le.format_duration_hms(secs)}"
                   "（4K30推定）")
        warn_text = ("⚠ " + " / ".join(w.message for w in warns)
                     if warns else "")
        self.warn_var.set(warn_text)
        self.estimate_var.set(est)

    # ------------------------------------------------------------ ライブラリ
    def _lib_switch(self, mode):
        self._lib_mode = mode
        self._lib_selected = None
        self._lib_camera_btn.configure(
            style="Accent.TButton" if mode == "camera" else "Dark.TButton")
        self._lib_local_btn.configure(
            style="Accent.TButton" if mode == "local" else "Dark.TButton")
        self._feedback("ライブラリ: " + ("カメラ内" if mode == "camera" else "ローカル"))
        if mode == "local":
            self._lib_refresh_local()
        else:
            self._lib_render()

    def _lib_browse(self):
        folder = filedialog.askdirectory(title="ローカル保存先フォルダ")
        if folder:
            self.lib_folder_var.set(folder)
            self._lib_switch("local")

    def _lib_refresh_local(self):
        self._lib_local_files = lf.list_local_media(self.lib_folder_var.get())
        self.lib_status_var.set(
            f"ローカル {len(self._lib_local_files)} 件: {self.lib_folder_var.get()}")
        self._lib_render()
        self._lib_load_thumbs()

    def _show_files(self, recordings):
        self.recordings = recordings
        self._lib_mode = "camera"
        self.lib_status_var.set(f"カメラ内 {len(recordings)} 件")
        self.log(f"ファイル {len(recordings)} 件")
        self._lib_render()
        self._lib_load_thumbs()

    def _lib_items(self):
        if self._lib_mode == "local":
            return [(p.name, "", p) for p in self._lib_local_files]
        items = []
        for rec in self.recordings:
            created = rec.created.strftime("%m/%d %H:%M") if rec.created else ""
            items.append((rec.name,
                          f"{created} {lf.format_duration(rec.duration)}"
                          + (" +LRV" if rec.has_proxy else ""), rec))
        return items

    def _lib_render(self):
        for child in self.lib_grid.winfo_children():
            child.destroy()
        self._lib_thumbs = []
        self._lib_cards = []
        self._lib_photos = {}
        items = self._lib_items()
        if not items:
            ttk.Label(self.lib_grid, text="（ファイルなし）",
                      style="PanelMuted.TLabel").pack(anchor="w")
            return
        for i, (name, meta, _obj) in enumerate(items):
            card = tk.Frame(self.lib_grid, bg=UI_CARD, bd=0,
                            highlightthickness=1,
                            highlightbackground=UI_ACCENT
                            if i == self._lib_selected else UI_CARD,
                            cursor="hand2")
            _gap = scaled_px(3, self._ui_scale, minimum=2)
            card.grid(row=i // 2, column=i % 2, sticky="ew",
                      padx=_gap, pady=_gap)
            self.lib_grid.columnconfigure(i % 2, weight=1)
            thumb = tk.Label(
                card, text="▶", bg="#050505", fg=UI_MUTED,
                width=scaled_px(18, self._ui_scale, minimum=12),
                height=scaled_px(5, self._ui_scale, minimum=3),
                font=scaled_font_spec((self.font_family, 10), self._ui_scale),
                cursor="hand2")
            thumb.pack(fill="x")
            tk.Label(card, text=name, bg=UI_CARD, fg=UI_FG,
                     font=scaled_font_spec((self.font_family, 8),
                                           self._ui_scale),
                     wraplength=scaled_px(124, self._ui_scale),
                     justify="left", cursor="hand2").pack(anchor="w")
            if meta:
                tk.Label(card, text=meta, bg=UI_CARD, fg=UI_MUTED,
                         font=scaled_font_spec((self.font_family, 8),
                                               self._ui_scale),
                         cursor="hand2").pack(anchor="w")
            for w in (card, thumb) + tuple(card.winfo_children()):
                w.bind("<Button-1>", lambda _e, idx=i: self._lib_select(idx))
                w.bind("<Double-Button-1>",
                       lambda _e, idx=i: (self._lib_select(idx), self._lib_play()))
            self._lib_cards.append(card)
            self._lib_thumbs.append(thumb)

    def _lib_select(self, index):
        self._lib_selected = index
        for i, card in enumerate(getattr(self, "_lib_cards", [])):
            card.configure(highlightbackground=UI_ACCENT
                           if i == index else UI_CARD)
        items = self._lib_items()
        if 0 <= index < len(items):
            self.lib_status_var.set(f"選択中: {items[index][0]}")
            self._feedback(f"選択: {items[index][0]}")

    def _lib_selected_obj(self):
        items = self._lib_items()
        if self._lib_selected is None or not (0 <= self._lib_selected < len(items)):
            self.log("ライブラリでファイルを選択してください。")
            return None
        return items[self._lib_selected][2]

    def _lib_thumb_source(self, obj):
        if self._lib_mode == "local":
            return str(obj)
        return lf.http_url_for(obj.proxy_uri or obj.uri, HOST)

    def _lib_load_thumbs(self):
        items = self._lib_items()
        if not items:
            return
        mode = self._lib_mode
        thumb_w = scaled_px(160, self._ui_scale)
        thumb_h = scaled_px(90, self._ui_scale)
        thumb_filter = (
            f"scale={thumb_w}:{thumb_h}:force_original_aspect_ratio=decrease,"
            f"pad={thumb_w}:{thumb_h}:(ow-iw)/2:(oh-ih)/2")
        sources = [(i, self._lib_thumb_source(obj))
                   for i, (_n, _m, obj) in enumerate(items)]

        def worker():
            import subprocess
            ffmpeg = lp.find_ffmpeg()
            if not ffmpeg:
                return
            for i, src in sources:
                if mode != self._lib_mode:
                    return
                try:
                    r = luna_process.run_hidden(
                        [ffmpeg, "-v", "error", "-ss", "1", "-i", src,
                         "-frames:v", "1", "-vf", thumb_filter,
                         "-f", "image2pipe", "-vcodec", "ppm", "-"],
                        capture_output=True, timeout=20)
                    if not r.stdout:  # 写真など -ss が効かない入力用
                        r = luna_process.run_hidden(
                            [ffmpeg, "-v", "error", "-i", src,
                             "-frames:v", "1", "-vf", thumb_filter,
                             "-f", "image2pipe", "-vcodec", "ppm", "-"],
                            capture_output=True, timeout=20)
                    if r.returncode == 0 and r.stdout:
                        self.events.put(("lib_thumb", (i, r.stdout)))
                except Exception:
                    pass
        threading.Thread(target=worker, daemon=True).start()

    def _lib_thumb_done(self, payload):
        index, ppm = payload
        if index >= len(getattr(self, "_lib_thumbs", [])):
            return
        try:
            photo = tk.PhotoImage(data=ppm)
        except tk.TclError:
            return
        if not hasattr(self, "_lib_photos"):
            self._lib_photos = {}
        self._lib_photos[index] = photo
        self._lib_thumbs[index].configure(
            image=photo, text="", width=photo.width(), height=photo.height())

    def _lib_play(self):
        obj = self._lib_selected_obj()
        if obj is None:
            return
        src = self._lib_thumb_source(obj)
        name = obj.name if self._lib_mode == "camera" else obj.name
        self._lib_stop()
        ffmpeg = lp.find_ffmpeg()
        if not ffmpeg:
            self.log("再生には ffmpeg が必要です（winget install Gyan.FFmpeg）。")
            return
        player = {"stop": threading.Event(), "proc": None}
        self._player = player
        self.log(f"プレビュー再生: {name}")

        def worker():
            import subprocess, time as _time
            from types import SimpleNamespace
            w, h, seq = 854, 480, 0
            try:
                proc = luna_process.popen_hidden(
                    [ffmpeg, "-v", "error", "-i", src,
                     "-vf", f"scale={w}:{h}", "-f", "rawvideo",
                     "-pix_fmt", "rgb24", "-r", "30", "-"],
                    stdout=subprocess.PIPE)
                player["proc"] = proc
                frame_size = w * h * 3
                while not player["stop"].is_set():
                    data = proc.stdout.read(frame_size)
                    if len(data) < frame_size:
                        break
                    seq += 1
                    self.events.put(("lib_frame", SimpleNamespace(
                        data=data, width=w, height=h, sequence=1000000 + seq)))
                    _time.sleep(1 / 30)
            except Exception as e:
                self._log_from_thread(f"再生失敗: {e}")
            finally:
                self._log_from_thread("プレビュー再生終了")
        threading.Thread(target=worker, daemon=True).start()

    def _lib_stop(self):
        player = getattr(self, "_player", None)
        if player is not None:
            player["stop"].set()
            proc = player.get("proc")
            if proc is not None:
                try:
                    proc.terminate()
                except Exception:
                    pass
            self._player = None
            self._feedback("再生停止")

    def _lib_delete(self):
        obj = self._lib_selected_obj()
        if obj is None:
            return
        if self._lib_mode == "local":
            if not messagebox.askokcancel(
                    "ローカル削除の確認",
                    f"{obj.name} を「_ゴミ箱」へ移動しますか？\n（復旧できます）"):
                return
            try:
                target = lf.move_to_trash(obj)
                self.log(f"ゴミ箱へ移動: {target}")
            except Exception as e:
                self.log(f"削除失敗: {e}")
            self._lib_selected = None
            self._lib_refresh_local()
            return
        if not self._need_session():
            return
        if not messagebox.askokcancel(
                "カメラ内削除の確認",
                f"{obj.name} をカメラから削除しますか？\n"
                "この操作は取り消せません。（cmd 12・実機未検証）"):
            self._feedback("削除をキャンセルしました")
            return
        uris = [obj.uri] + ([obj.proxy_uri] if obj.proxy_uri else [])
        session = self.session

        def success(resp):
            self._log_from_thread(
                f"削除応答 code={resp.code if resp else 'なし'}。"
                "一覧を再取得して確認します。")
            self.events.put(("lib_refresh", None))
        self._submit(lf.delete_files(session, uris), success)

    # ------------------------------------------------------------ 操作
    def on_pair(self):
        self.log("BLEでペアリング中...（カメラ画面に承認表示が出たら承認してください）")

        def success(result):
            os.makedirs(os.path.dirname(os.path.abspath(lt.CONFIG_PATH)),
                        exist_ok=True)
            with open(lt.CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(result, f, ensure_ascii=False, indent=2)
            self._log_from_thread(f"ペアリング成功。SSID: {result['ssid']}")
            self.events.put(("paired", None))

        self._submit(lt.ble_pair(), success)

    def on_connect(self):
        async def connect():
            if self.session is not None:
                return "接続済みです"
            session = lt.TcpSession(HOST, PORT, log=self._log_from_thread)
            await session.connect()
            await lc.gimbal_wake(session)
            await session.send_only(lt.CMD_START_LIVE, lt.live_start_body())
            self.session = session
            return "接続しました（ライブ開始済み）"

        def connected(msg):
            self._log_from_thread(msg)
            if self.session is not None:
                # 接続直後に状態を取得し、以後30秒ごとに自動更新する
                self.events.put(("status_refresh", None))
        def connect_failed(_e):
            self._connect_failures += 1
            advice = lid.cloud_sync_advice(self._ac_connected,
                                           self._connect_failures, None)
            if advice:
                self._log_from_thread(advice)
        self._submit(connect(), connected, connect_failed)

    def on_disconnect(self):
        self._joy_release()
        self._stick_release()
        if self._status_timer is not None:
            self.root.after_cancel(self._status_timer)
            self._status_timer = None
        self._zoom_cancel_timer()
        self._zoom_coord.reset()
        async def disconnect():
            if self.session is None:
                return "未接続です"
            self.on_preview_stop()
            try:
                await self.session.send_only(lt.CMD_STOP_LIVE, b"")
            except Exception:
                pass
            await self.session.close()
            self.session = None
            return "切断しました"
        self._submit(disconnect(), lambda msg: self._log_from_thread(msg))

    # --- カラープロファイル -----------------------------------------
    def _color_profile_changed(self, _event=None):
        profile = self._profiles.get(self.profile_var.get(), 0)
        color_mode = self._color_modes.get(self.color_mode_var.get(), 1)
        if self.session is None:
            self.log("未接続のためカメラへは未適用です"
                     "（近似LUTをONにするとプレビュー表示のみ反映）。")
            return
        session = self.session
        self.profile_status_var.set("カメラへ適用中...")

        def success(result):
            self.events.put(("color_profile", result))
        self._submit(
            lc.set_color_profile(session, profile, color_mode), success)

    def _refresh_color_profile(self):
        if self.session is None:
            return
        session = self.session

        def success(settings):
            self.events.put(("color_profile_current", settings))
        self._submit(lc.get_image_settings(session), success)

    def _show_color_profile(self, settings):
        if settings is None:
            self.profile_status_var.set(
                "カメラ現在値: 取得できませんでした（ログ参照）")
            self.log("カラープロファイル現在値の取得に失敗しました。")
            return
        label = lc.color_profile_label(settings.filter)
        mode_label = dict((v, k) for k, v in self._color_modes.items()).get(
            settings.color_mode, f"不明（{settings.color_mode}）")
        if label in self._profiles:
            self.profile_var.set(label)
        if mode_label in self._color_modes:
            self.color_mode_var.set(mode_label)
        masked = "（Dolby Vision中はマスク表示）" \
            if settings.color_mode == 5 else ""
        self.profile_status_var.set(
            f"カメラ現在値: {label} / {mode_label}{masked}")

    def _color_profile_done(self, result):
        if result.get("after") is not None:
            self._show_color_profile(result["after"])
        if result.get("ok"):
            self.log(
                "カラープロファイル適用: "
                f"{lc.color_profile_label(result['requested_filter'])}"
                "（読み戻し確認済み）")
        else:
            self.profile_status_var.set(
                f"適用未確認: {result.get('error')}")
            self.log(f"カラープロファイル適用失敗: {result.get('error')}")

    _STATUS_INTERVAL_MS = 30000  # バッテリー/ストレージの自動更新間隔

    def _start_status_periodic(self):
        if self._status_timer is not None:
            self.root.after_cancel(self._status_timer)
            self._status_timer = None
        self.on_status(auto=True)
        self._status_timer = self.root.after(
            self._STATUS_INTERVAL_MS, self._status_tick)

    def _status_tick(self):
        self._status_timer = None
        if self.session is None:
            return
        self.on_status(auto=True)
        self._status_timer = self.root.after(
            self._STATUS_INTERVAL_MS, self._status_tick)

    def on_status(self, auto=False):
        if self.session is None:
            if not auto:
                self._need_session()
            return
        if not auto:
            self._refresh_color_profile()
        if self._status_busy:
            return
        self._status_busy = True
        session = self.session

        def success(result):
            self._status_busy = False
            self.events.put(("status", result))

        def failure(_e):
            self._status_busy = False
        # 接続済みセッションではライブ開始済みのため、別接続のfetch_statusは
        # 使わず GetOptions走査だけ行う（CLI status と同じ経路）
        self._submit(fetch_gui_status(session), success, failure)

    def on_record_start(self):
        if not self._need_session():
            return
        body = bytearray()
        lt.proto_write_varint_field(body, 1, self._modes.get(self.mode_var.get(), 1))
        def started(r):
            import time as _time
            self.recording = True
            self._rec_started = _time.monotonic()
            self._log_from_thread(f"録画開始（応答code={r.code}）"); self._log_shooting("record_start")
        self._submit(self.session.send_command(lt.CMD_START_CAPTURE, bytes(body)), started)

    def on_record_stop(self):
        if not self._need_session():
            return
        body = bytearray()
        lt.proto_write_varint_field(body, 2, self._modes.get(self.mode_var.get(), 1))

        def success(resp):
            self.recording = False
            self._rec_started = None
            path = lt.parse_stopped_file(resp.payload)
            self._log_from_thread(f"録画停止。保存ファイル: {path}" if path
                                  else f"録画停止（応答code={resp.code}）")
            self._log_shooting("record_stop", note=str(path) if path else None)
        self._submit(self.session.send_command(lt.CMD_STOP_CAPTURE, bytes(body),
                                               timeout=10.0), success)

    def on_preview_start(self):
        if not self._need_session() or self.preview_on:
            return
        try:
            self.decoder = lp.PreviewDecoder(width=854, height=480)
            self.decoder.start()
        except lp.FfmpegNotFoundError as e:
            self.log(str(e))
            self.decoder = None
            return
        self.session.on_media = self._fanout_media
        self.preview_on = True
        self.log("プレビュー開始")

    def on_preview_stop(self):
        if self.session is not None:
            self.session.on_media = None
        if self.decoder is not None:
            self.decoder.stop()
            self.decoder = None
        self.preview_on = False

    def on_reference_capture(self):
        if self.decoder is None or self.decoder.latest_frame() is None:
            self.log("プレビュー開始後に参照を記録してください。")
            return
        self._reference = bytes(self.decoder.latest_frame().data)
        self.reference_var.set(True)
        self._overlay_changed()
        self.log("参照フレームを記録しました（半透明で重ねて表示）。")

    def on_reference_clear(self):
        self._reference = None
        self.reference_var.set(False)
        self._overlay_changed()

    def on_snapshot(self):
        if self.decoder is None:
            self.log("プレビューを開始してからスナップショットしてください。")
            return
        path = filedialog.asksaveasfilename(
            defaultextension=".png", filetypes=[("PNG", "*.png"), ("PPM", "*.ppm")])
        if path:
            try:
                self.decoder.snapshot(path)
                self.log(f"スナップショット保存: {path}")
            except Exception as e:
                self.log(f"スナップショット失敗: {e}")

    # --- 仮想ジョイスティック ---------------------------------------
    _JOY_SIZE = 88       # キャンバス一辺（px）
    _JOY_RADIUS = 34      # ノブ中心が動ける半径（px）
    _JOY_KNOB_R = 14      # ノブ半径（px）

    def _build_joystick(self, parent):
        canvas = tk.Canvas(parent, width=self._JOY_SIZE,
                           height=self._JOY_SIZE, bg=UI_PANEL,
                           highlightthickness=0, cursor="hand2")
        canvas.pack(pady=(6, 0))
        self._joy_canvas = canvas
        self._draw_joystick()
        canvas.bind("<Enter>", lambda _e: not self._joy_active and
                    canvas.itemconfigure(self._joy_knob,
                                         outline=FEEDBACK_COLORS["focus_border"],
                                         fill="#333333"))
        canvas.bind("<Leave>", lambda _e: not self._joy_active and
                    canvas.itemconfigure(self._joy_knob, outline="#4a4a4a",
                                         fill=UI_CARD_HI))
        canvas.bind("<ButtonPress-1>", self._joy_press)
        canvas.bind("<B1-Motion>", self._joy_drag)
        canvas.bind("<ButtonRelease-1>", self._joy_release)

    def _joy_dimensions(self):
        scale = getattr(self, "_joy_scale", 1.0)
        return (scaled_px(self._JOY_SIZE, scale, minimum=64),
                scaled_px(self._JOY_RADIUS, scale, minimum=24),
                scaled_px(self._JOY_KNOB_R, scale, minimum=10))

    def _draw_joystick(self):
        """仮想ジョイスティックを現在のUI倍率で描き直す。"""
        canvas = self._joy_canvas
        scale = getattr(self, "_joy_scale", 1.0)
        size, radius, kr = self._joy_dimensions()
        c = size / 2
        self._joy_center = c
        self._joy_radius_px = radius
        self._joy_knob_r_px = kr
        canvas.configure(width=size, height=size)
        canvas.delete("all")
        # 外周・ガイド円・十字・方向ティック
        for i, col in enumerate(("#141414", "#1a1a1a", "#202020")):
            rr = radius + scaled_px(14 - i * 3, scale)
            canvas.create_oval(c - rr, c - rr, c + rr, c + rr,
                               fill=col, outline=UI_BORDER if i == 0 else col,
                               width=1)
        for r in (radius, radius * 2 / 3, radius / 3):
            canvas.create_oval(c - r, c - r, c + r, c + r,
                               outline="#2e2e2e", width=1)
        canvas.create_line(c - radius, c, c + radius, c, fill="#2e2e2e")
        canvas.create_line(c, c - radius, c, c + radius, fill="#2e2e2e")
        for ang in range(0, 360, 45):
            rad = math.radians(ang)
            x1 = c + math.cos(rad) * (radius + scaled_px(6, scale))
            y1 = c + math.sin(rad) * (radius + scaled_px(6, scale))
            x2 = c + math.cos(rad) * (radius + scaled_px(12, scale))
            y2 = c + math.sin(rad) * (radius + scaled_px(12, scale))
            canvas.create_line(
                x1, y1, x2, y2, fill=UI_FAINT,
                width=scaled_px(2, scale, minimum=1), capstyle="round")
        # ノブ（ドラッグで動く）
        self._joy_knob_shadow = canvas.create_oval(
            c - kr, c - kr + scaled_px(3, scale), c + kr,
            c + kr + scaled_px(3, scale), fill="#0b0b0b", outline="")
        self._joy_knob = canvas.create_oval(
            c - kr, c - kr, c + kr, c + kr,
            fill=UI_CARD_HI, outline="#4a4a4a", width=1)
        dot = scaled_px(5, scale, minimum=3)
        self._joy_knob_dot = canvas.create_oval(
            c - dot, c - dot, c + dot, c + dot, fill=UI_MUTED, outline="")
        self._joy_line = canvas.create_line(
            c, c, c, c, fill=UI_ACCENT,
            width=scaled_px(3, scale, minimum=2))
        canvas.tag_lower(self._joy_line, self._joy_knob)
        ox, oy = getattr(self, "_joy_offset", (0.0, 0.0))
        self._joy_move_knob(ox * radius, oy * radius, remember=False)

    def _resize_joystick(self, scale):
        if not hasattr(self, "_joy_canvas"):
            return
        self._joy_scale = float(scale)
        self._draw_joystick()

    def _joy_move_knob(self, dx, dy, remember=True):
        c = self._joy_center
        kr = getattr(self, "_joy_knob_r_px", self._JOY_KNOB_R)
        radius = getattr(self, "_joy_radius_px", self._JOY_RADIUS)
        if remember and radius:
            self._joy_offset = (dx / radius, dy / radius)
        scale = getattr(self, "_joy_scale", 1.0)
        shadow = scaled_px(3, scale)
        dot = scaled_px(5, scale, minimum=3)
        self._joy_canvas.coords(self._joy_knob,
                                c + dx - kr, c + dy - kr,
                                c + dx + kr, c + dy + kr)
        if hasattr(self, "_joy_knob_shadow"):
            self._joy_canvas.coords(self._joy_knob_shadow,
                                    c + dx - kr, c + dy - kr + shadow,
                                    c + dx + kr, c + dy + kr + shadow)
        self._joy_canvas.coords(self._joy_knob_dot,
                                c + dx - dot, c + dy - dot,
                                c + dx + dot, c + dy + dot)
        if hasattr(self, "_joy_line"):
            self._joy_canvas.coords(self._joy_line, c, c, c + dx, c + dy)

    def _joy_apply(self, event):
        dx = event.x - self._joy_center
        dy = event.y - self._joy_center
        speed = int(self.gimbal_speed_var.get())
        up, lr, knob_dx, knob_dy = joystick_vector(
            dx, dy, getattr(self, "_joy_radius_px", self._JOY_RADIUS), speed)
        self._joy_move_knob(knob_dx, knob_dy)
        active = (up, lr) != (0, 0)
        self._joy_canvas.itemconfigure(
            self._joy_knob,
            outline=UI_ACCENT if active else FEEDBACK_COLORS["focus_border"],
            fill="#4a4a4a" if active else "#333333", width=2)
        self._joy_canvas.itemconfigure(
            self._joy_knob_dot, fill="#ffffff" if active else UI_MUTED)
        # ドラッグ中は最新ベクトルを更新するだけ。再送タスクが40ms間隔で
        # 読み取り、方向・倒し量の変化をそのまま反映する
        self._stick_held_vector(up, lr)

    def _joy_press(self, event):
        if not self._need_session():
            return
        self._joy_active = True
        self._joy_apply(event)

    def _joy_drag(self, event):
        if self._joy_active:
            self._joy_apply(event)

    def _joy_release(self, _event=None):
        if not self._joy_active:
            return
        self._joy_active = False
        self._joy_move_knob(0, 0)
        self._joy_canvas.itemconfigure(self._joy_knob, outline="#4a4a4a",
                                       fill=UI_CARD_HI, width=1)
        self._joy_canvas.itemconfigure(self._joy_knob_dot, fill=UI_MUTED)
        self._feedback("ジンバル停止")
        self._stick_release()

    def _stick_held_vector(self, up, lr):
        # 倒している間、40ms間隔でスティック命令を再送し続ける。
        # 1回だけだと一定角度で止まる（公式アプリは連続送信）。
        # ベクトルは共有変数で渡し、ドラッグ中の変化はタスクを
        # 作り直さず次の送信から反映する（解放命令の競合も避ける）。
        self._stick_current = (int(up), int(lr))
        if (self._stick_active_gen is not None
                and self._stick_stop is not None
                and not self._stick_stop.is_set()):
            return  # 既存タスクが最新ベクトルを送り続ける
        self._stick_gen += 1
        gen = self._stick_gen
        self._stick_active_gen = gen
        self._stick_stop = threading.Event()
        stop = self._stick_stop
        session = self.session

        async def held():
            try:
                await lc.gimbal_stick_held_dynamic(
                    session, lambda: self._stick_current, stop,
                    send_release=lambda: gen == self._stick_gen)
            finally:
                if gen == self._stick_active_gen:
                    self._stick_active_gen = None
        self._submit(held())

    def _stick_release(self, send=True):
        self._stick_current = (0, 0)
        stop = getattr(self, "_stick_stop", None)
        if stop is not None:
            stop.set()  # 再送タスクが解放命令を送って終了する
            self._stick_stop = None
        elif send and self.session is not None:
            self._submit(lc.gimbal_release(self.session))

    def on_center(self):
        if self._need_session():
            self._submit(lc.gimbal_center(self.session),
                         lambda a: a and self.events.put(("angle", a)))

    def on_angle(self):
        if self._need_session():
            self._submit(lc.gimbal_get_angle(self.session),
                         lambda a: a and self.events.put(("angle", a)))

    def _lens_changed(self):
        window = lc.zoom_for(self.lens_var.get())
        self._zoom_cancel_timer()
        self._zoom_coord.reset()
        self.zoom_lever.set_window(
            window.min, window.max,
            ticks=(ZOOM_LEVER_TICKS_TELE if window.id == "tele"
                   else ZOOM_LEVER_TICKS_WIDE),
            lens_label="望遠" if window.id == "tele" else "広角")
        self._zoom_suppress = True
        try:
            self.zoom_var.set(window.min)
        finally:
            self._zoom_suppress = False
        self._zoom_label()
        # レンズ切替は実機側の切替でもあるので、新しい窓の開始値を送る
        # （未接続なら表示だけ。接続後にスライダーを動かせば反映される）
        if self.session is not None:
            self._zoom_submit(final=True)

    def _zoom_label(self, _value=None):
        self.zoom_label_var.set(f"{self.zoom_var.get():.2f}x")

    def _zoom_changed(self, _value=None):
        """スライダー変化: 表示を追従し、接続中ならリアルタイム送信（間引き付き）。"""
        self._zoom_label()
        if self._zoom_suppress or self.session is None:
            return
        self._zoom_submit(final=False)

    def _zoom_release(self):
        """離したとき: 近いアンカー点へ寄せ、最終値を読み戻し付きで確定送信。"""
        if self.session is None:
            return
        step = lc.nearest_zoom_step(self.zoom_var.get(), self.lens_var.get())
        if step is not None:
            self._zoom_suppress = True
            try:
                self.zoom_var.set(step)
            finally:
                self._zoom_suppress = False
            self._zoom_label()
        self._zoom_submit(final=True)

    def _zoom_submit(self, final):
        decision = self._zoom_coord.submit(
            self.zoom_var.get(), lens=self.lens_var.get(), final=final)
        self._zoom_handle(decision)

    def _zoom_handle(self, decision):
        if decision is None:
            return
        if decision.action == "wait":
            if self._zoom_timer is None:
                self._zoom_timer = self.root.after(decision.delay_ms,
                                                   self._zoom_flush)
            return
        # send: ドラッグ中（final=False）は読み戻しなし、確定時は読み戻し付き
        value, lens, final = decision.value, decision.lens, decision.final
        self._submit(
            lc.zoom_set(self.session, value, lens=lens, readback=final),
            on_success=lambda result: self.events.put(
                ("zoom_done", (result, lens, final))),
            on_error=lambda _e: self.events.put(("zoom_done", (None, lens, final))))

    def _zoom_flush(self):
        self._zoom_timer = None
        if self.session is None:
            self._zoom_coord.reset()
            return
        self._zoom_handle(self._zoom_coord.flush())

    def _zoom_cancel_timer(self):
        if self._zoom_timer is not None:
            self.root.after_cancel(self._zoom_timer)
            self._zoom_timer = None

    def _zoom_done(self, payload):
        result, lens, final = payload
        if result is not None and (final or not result["accepted"]):
            # ドラッグ中の成功はログを流さない。確定時と不受理だけ知らせる
            readback = result.get("readback_display")
            self.log(
                f"ズーム {result['clamped_display']:.2f}x（{lens}）"
                f"受理={'はい' if result['accepted'] else 'いいえ'}"
                + (f" 読み戻し {readback:.2f}x" if readback is not None else ""))
        self._zoom_handle(self._zoom_coord.complete())

    def on_files(self):
        if self._lib_mode == "local":
            self._lib_refresh_local()
            return
        if not self._need_session():
            return

        async def run():
            entries = await lf.fetch_file_list(self.session)
            metadata = await lf.fetch_file_info_list(self.session)
            return lf.group_recordings(entries, metadata)
        self._submit(run(), lambda recs: self.events.put(("files", recs)))

    def on_download(self):
        if self._lib_mode == "local":
            self.log("ローカルファイルはダウンロード不要です。"
                     "フォルダ: " + self.lib_folder_var.get())
            return
        rec = self._lib_selected_obj()
        if rec is None:
            return
        folder = self.lib_folder_var.get().strip()
        if not folder or not os.path.isdir(folder):
            folder = filedialog.askdirectory(title="保存先フォルダ")
            if not folder:
                return
            self.lib_folder_var.set(folder)
        self.log(f"ダウンロード中: {rec.name} → {folder}")

        def worker():
            result = lf.download_file(rec.uri, folder, camera_ip=HOST)
            if result.ok:
                self._log_from_thread(
                    f"ダウンロード完了: {result.path} ({lf.format_size(result.bytes_written)})")
            else:
                self._log_from_thread(f"ダウンロード失敗: {result.error}")
        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------ 追加機能
    def _fanout_media(self, body):
        if self.decoder is not None:
            self.decoder.feed_media_body(body)
        if self._stream_decoder is not None:
            self._stream_decoder.feed_media_body(body)

    def _preview_click(self, event):
        # クリック位置にマーカーを出して、押した場所が分かるようにする
        c = self.preview_canvas
        c.delete("clickmarker")
        r = scaled_px(16, self._ui_scale, minimum=10)
        c.create_oval(event.x - r, event.y - r, event.x + r, event.y + r,
                      outline="#ffffff",
                      width=scaled_px(3, self._ui_scale, minimum=2),
                      tags="clickmarker")
        c.create_line(event.x - r, event.y, event.x + r, event.y,
                      fill="#ffffff",
                      width=scaled_px(2, self._ui_scale, minimum=1),
                      tags="clickmarker")
        c.create_line(event.x, event.y - r, event.x, event.y + r,
                      fill="#ffffff",
                      width=scaled_px(2, self._ui_scale, minimum=1),
                      tags="clickmarker")
        self.root.after(900, lambda: c.delete("clickmarker"))
        if not self._track_click_mode.get():
            self._feedback("クリック追跡はOFFです（撮影タブでONにしてください）")
            return
        if not self._need_session():
            return
        x0, y0, iw, ih = self._display_rect
        x = (event.x - x0) / iw if iw else -1
        y = (event.y - y0) / ih if ih else -1
        if 0 <= x <= 1 and 0 <= y <= 1:
            self.log(f"クリック追跡開始 ({x:.2f},{y:.2f})")
            self._submit(ltr.tracking_start_at_click(self.session, x, y))
        else:
            self._feedback("映像の外です。映像内をクリックしてください")

    def on_track_auto(self):
        if self._need_session():
            self._submit(ltr.tracking_start_auto(self.session),
                         lambda _r: self._log_from_thread("自動検出追跡を開始しました"))

    def on_track_stop(self):
        if self._need_session():
            self._submit(ltr.tracking_stop(self.session),
                         lambda _r: self._log_from_thread("追跡を停止しました"))

    def on_preset_save(self):
        if not self._need_session():
            return
        slot = int(self.preset_var.get())
        def success(angle):
            if angle is None:
                self._log_from_thread("角度取得失敗のため保存できません")
                return
            self._presets.set(slot, ltr.PtzPreset(
                name=f"プリセット{slot}", pitch=angle.pitch, yaw=angle.yaw,
                zoom=self.zoom_var.get()))
            ltr.save_presets(self._presets, luna_paths.data_path("luna_presets.json"))
            self._log_from_thread(f"プリセット{slot}を保存しました")
        self._submit(lc.gimbal_get_angle(self.session), success)

    def on_preset_recall(self, slot=None):
        if not self._need_session():
            return
        slot = slot or int(self.preset_var.get())
        preset = self._presets.get(slot)
        if preset is None:
            self.log(f"プリセット{slot}は未保存です")
            return
        async def run():
            await lc.gimbal_set_angle(self.session, 0.0, preset.pitch, preset.yaw)
            if preset.zoom:
                await lc.zoom_set(self.session, preset.zoom, lens=self.lens_var.get())
        self._submit(run(), lambda _r: self._log_from_thread(f"プリセット{slot}へ移動"))

    def on_patrol_start(self):
        if not self._need_session():
            return
        filled = [preset for _slot, preset in self._presets.filled()]
        if len(filled) < 2:
            self.log("パトロールにはプリセットを2つ以上保存してください")
            return
        self._patrol_cancel = threading.Event()
        cancel = self._patrol_cancel
        session = self.session
        async def set_angle(pitch, yaw):
            await lc.gimbal_set_angle(session, 0.0, pitch, yaw)
        async def run():
            await ltr.run_patrol_async(filled, set_angle,
                                       should_cancel=cancel.is_set)
        self._submit(run(), lambda _r: self._log_from_thread("パトロール終了"))
        self.log("パトロール開始")

    def on_patrol_stop(self):
        if self._patrol_cancel is not None:
            self._patrol_cancel.set()

    def on_timelapse_start(self):
        if self.decoder is None:
            self.log("プレビュー開始後にタイムラプスを開始してください")
            return
        import time as _time
        folder = filedialog.askdirectory(title="タイムラプス保存フォルダ")
        if not folder:
            return
        self._tl_dir = folder
        self._tl_index = 0
        self._tl_scheduler = le.TimelapseScheduler(float(self.tl_interval_var.get()))
        self._tl_scheduler.start(_time.monotonic())
        self.log(f"タイムラプス開始（{self.tl_interval_var.get()}秒間隔）→ {folder}")
        self._poll_timelapse()

    def _poll_timelapse(self):
        if self._tl_scheduler is None:
            return
        import time as _time
        due = self._tl_scheduler.poll(_time.monotonic())
        if due and self.decoder is not None:
            for _ in range(len(due) if hasattr(due, "__len__") else 1):
                self._tl_index += 1
                path = os.path.join(self._tl_dir, le.frame_filename(self._tl_index))
                try:
                    self.decoder.snapshot(path)
                except Exception as e:
                    self.log(f"TL撮影失敗: {e}")
        self.root.after(500, self._poll_timelapse)

    def on_timelapse_stop(self):
        sched, self._tl_scheduler = self._tl_scheduler, None
        if sched is None or not self._tl_dir:
            return
        sched.cancel()
        import subprocess
        pattern = os.path.join(self._tl_dir, le.frame_pattern())
        output = os.path.join(self._tl_dir, "timelapse.mp4")
        cmd = le.build_ffmpeg_command(pattern, output)
        self.log(f"動画化中: {self._tl_index}枚 → {output}")
        def worker():
            r = luna_process.run_hidden(cmd, capture_output=True, text=True)
            self._log_from_thread("動画化完了: " + output if r.returncode == 0
                                  else f"動画化失敗: {r.stderr[-300:]}")
        threading.Thread(target=worker, daemon=True).start()

    def on_motion_timelapse(self):
        if not self._need_session():
            return
        def success(angle):
            if angle is None:
                self._log_from_thread("角度取得失敗")
                return
            schedule = le.motion_schedule(angle.yaw, angle.pitch,
                                          angle.yaw + 30.0, angle.pitch,
                                          steps=max(2,int(60.0/float(self.tl_interval_var.get()))), interval_s=float(self.tl_interval_var.get()))
            self._motion_cancel = threading.Event()
            cancel = self._motion_cancel
            session = self.session
            async def run():
                import asyncio as _a
                for step in schedule:
                    if cancel.is_set():
                        break
                    await lc.gimbal_set_angle(session, 0.0, step.tilt_deg, step.pan_deg)
                    await _a.sleep(float(self.tl_interval_var.get()))
            self._submit(run(), lambda _r: self._log_from_thread("モーションTL移動終了"))
            self._log_from_thread("モーションTL開始（60秒で右へ30°）。TL開始と併用してください")
        self._submit(lc.gimbal_get_angle(self.session), success)

    def on_stream_start(self):
        if not self._need_session():
            return
        if self._stream_server is not None:
            self.log("配信中です")
            return
        try:
            self._stream_server = ls.MjpegStreamServer(port=8765)
            url = self._stream_server.start()
            self._stream_decoder = lp.PreviewDecoder(
                width=854, height=480, output_format="mjpeg",
                on_frame=self._stream_server.feed_frame)
            self._stream_decoder.start()
            if self.session is not None:
                self.session.on_media = self._fanout_media
            self.log(f"MJPEG配信開始: {url}")
            self.log(ls.obs_source_instructions(url))
            self.log(ls.VIRTUAL_CAMERA_LIMITATIONS)
        except Exception as e:
            self.log(f"配信開始失敗: {e}")
            self.on_stream_stop()

    def on_stream_stop(self):
        if self._stream_decoder is not None:
            self._stream_decoder.stop()
            self._stream_decoder = None
        if self._stream_server is not None:
            self._stream_server.stop()
            self._stream_server = None
            self.log("配信停止")

    def on_camera_register(self):
        config = lt.load_config()
        name = self.camera_var.get().strip() or config.get("ssid", "Luna")
        try:
            entry = ls.entry_from_config_file(name, lt.CONFIG_PATH)
            self._registry.add(entry, overwrite=True, make_active=True)
            self.camera_combo.configure(values=self._registry.names())
            self.camera_var.set(name)
            self.log(f"カメラ登録: {name}（同時接続は不可、切替式）")
        except Exception as e:
            self.log(f"登録失敗: {e}")

    def on_camera_switch(self):
        name = self.camera_var.get().strip()
        if not name:
            return
        switcher = ls.CameraSwitcher(self._registry)
        result = switcher.switch(name)
        self.log(result.instructions or f"{name}へ切替")
        self.on_disconnect()

    # ------------------------------------------------------------ AI機能
    def _run_ai_detection(self, frame):
        if not self._ai_detector.available():
            self._ai_detect.set(False)
            self.ai_status_var.set(self._ai_detector.status_text())
            self.log("AI検出にはモデルDLと onnxruntime が必要です。"
                     "「AIモデルDL」を押してください（自動構図は簡易検出で継続）。")
            return
        self._ai_busy = True
        data, w, h = bytes(frame.data), frame.width, frame.height

        def worker():
            try:
                detections = self._ai_detector.detect(data, w, h)
            except Exception as e:
                self._log_from_thread(f"AI検出エラー: {e}")
                detections = []
            self.events.put(("ai_detections", detections))
        threading.Thread(target=worker, daemon=True).start()

    def on_ai_download(self):
        self.log("AIモデルをダウンロード中（YOLOX-Nano 約3.7MB Apache-2.0 / "
                 "YuNet 約0.23MB MIT、公式配布元から）...")

        def worker():
            try:
                def progress(spec, done, total):
                    if total:
                        self.events.put(("ai_status",
                                         f"DL中 {spec.filename} {done*100//total}%"))
                lai.download_all_models(progress=progress)
                self.events.put(("ai_status", self._ai_detector.status_text()))
                self._log_from_thread("AIモデルDL完了。「AI検出」をONにしてください。")
            except Exception as e:
                self.events.put(("ai_status", self._ai_detector.status_text()))
                self._log_from_thread(f"AIモデルDL失敗: {e}")
        threading.Thread(target=worker, daemon=True).start()

    def _save_ai_config(self):
        lai.save_ai_config({"endpoint": self.ai_endpoint_var.get().strip(),
                            "model": self.ai_model_var.get().strip()})

    def on_ai_probe(self):
        endpoint = self.ai_endpoint_var.get().strip()
        self._save_ai_config()
        self.log(f"VLM接続確認中: {endpoint}")

        def worker():
            try:
                models = lai.probe_models(endpoint)
                if models:
                    self._log_from_thread("VLMモデル: " + ", ".join(models))
                    if not self.ai_model_var.get().strip():
                        self.events.put(("ai_advice",
                                         f"モデル候補: {models[0]}（モデル欄に入力してください）"))
                else:
                    self._log_from_thread("接続できましたがモデルが読み込まれていません。"
                                          "LM Studio/Ollamaで画像対応モデルを読み込んでください。")
            except Exception as e:
                self._log_from_thread(str(e))
                self.events.put(("ai_advice", "VLM未接続（ログの案内を確認）"))
        threading.Thread(target=worker, daemon=True).start()

    def on_ai_advice(self):
        if self.decoder is None or self.decoder.latest_frame() is None:
            self.log("プレビュー開始後に「AIアドバイス」を押してください。")
            return
        frame = self.decoder.latest_frame()
        endpoint = self.ai_endpoint_var.get().strip()
        model = self.ai_model_var.get().strip()
        self._save_ai_config()
        self.ai_advice_var.set("VLMへ送信中...")
        data, w, h = bytes(frame.data), frame.width, frame.height

        def worker():
            try:
                text = lai.request_advice(endpoint, model, data, w, h)
                self.events.put(("ai_advice", text))
            except Exception as e:
                self.events.put(("ai_advice", "取得できませんでした（ログの案内を確認）"))
                self._log_from_thread(str(e))
        threading.Thread(target=worker, daemon=True).start()


    # ------------------------------------------------ ツール機能10件
    def _log_shooting(self, event, note=None):
        try:
            self._shooting_log.append(event, mode=self.mode_var.get(),
                                      profile=self.profile_var.get(),
                                      zoom=float(self.zoom_var.get()), note=note)
        except Exception:
            pass

    def on_onetap(self):
        self._onetap.reset()
        config = lt.load_config()
        if not config.get("ssid"):
            _st, guide = self._onetap.advance("not_paired")
            self.onetap_var.set(guide + " 先に「ペアリング」を行ってください。")
            self.log(self.onetap_var.get())
            return
        _st, guide = self._onetap.advance("paired")
        self.onetap_var.set(f"ペアリング済み（{config['ssid']}）。"
                            "WindowsのWi-FiをカメラSSIDにして接続します…")
        self._onetap.advance("wifi_ready")
        if self.session is not None:
            self._onetap_done()
            return
        # 接続を試み、成功したらプレビュー開始まで自動で進める
        orig = self.on_connect
        self._onetap_pending = True
        orig()
        self.root.after(4000, self._onetap_check, 0)

    def _onetap_check(self, tries):
        if self.session is not None:
            self._onetap_done()
            return
        if tries < 5:
            self.root.after(2000, self._onetap_check, tries + 1)
            return
        self._connect_failures += 1
        try:
            self._onetap.advance("fail")
        except Exception:
            pass
        advice = lid.cloud_sync_advice(self._ac_connected,
                                       max(self._connect_failures, 2), None)
        msg = "接続できませんでした。WindowsのWi-FiがカメラSSIDか確認してください。"
        if advice:
            msg += " " + advice
        self.onetap_var.set(msg)
        self.log(msg)

    def _onetap_done(self):
        self._connect_failures = 0
        try:
            self._onetap.advance("connected")
            self._onetap.advance("preview_ok")
        except Exception:
            pass
        if not self.preview_on:
            self.on_preview_start()
        self.onetap_var.set("接続完了。プレビューを開始しました。")
        self._feedback("ワンタップ接続完了")

    def _refresh_shotlist_label(self):
        if not len(self._shotlist):
            self.shotlist_var.set("（空）メモを入れて追加してください")
            return
        lines = []
        for i, it in enumerate(self._shotlist.items):
            mark = "✓" if it.done else "・"
            lines.append(f"{mark}{i+1}. {it.memo}"
                         + (f" [P{it.preset}]" if it.preset else "")
                         + (f" [{it.mode}]" if it.mode else ""))
        self.shotlist_var.set("\n".join(lines))

    def _save_shotlist(self):
        try:
            self._shotlist.save(luna_paths.data_path("luna_shotlist.json"))
        except Exception as e:
            self.log(f"ショットリスト保存失敗: {e}")
        self._refresh_shotlist_label()

    def on_shot_add(self):
        memo = self.shot_memo_var.get().strip() or f"カット{len(self._shotlist)+1}"
        try:
            preset = int(self.preset_var.get())
        except Exception:
            preset = None
        self._shotlist.add(memo, preset=preset, mode=self.mode_var.get())
        self.shot_memo_var.set("")
        self._save_shotlist()

    def on_shot_next(self):
        item = self._shotlist.next_pending()
        if item is None:
            self.log("ショットリスト: 未完了のカットはありません")
            return
        self.log(f"次のカット: {item.memo}")
        self._feedback(f"次のカット: {item.memo}")
        if item.mode:
            self.mode_var.set(item.mode)
        if item.preset:
            self.on_preset_recall(item.preset)

    def on_shot_done(self):
        item = self._shotlist.mark_done()
        if item is not None:
            self._log_shooting("shot_done", note=item.memo)
        self._save_shotlist()

    def on_shot_remove(self):
        if len(self._shotlist):
            self._shotlist.remove(len(self._shotlist) - 1)
            self._save_shotlist()

    def _run_voice_action(self, action):
        if action is None:
            self.log("音声コマンドを認識できませんでした"
                     "（例: 録画開始／ズームイン／右を向いて／中央／写真）")
            return
        self.log(f"音声コマンド: {action}")
        if action == "record_start":
            self.on_record_start()
        elif action == "record_stop":
            self.on_record_stop()
        elif action == "zoom_in":
            self._zoom_key(1.0)
        elif action == "zoom_out":
            self._zoom_key(-1.0)
        elif action == "gimbal_center":
            self.on_center()
        elif action == "snapshot":
            self.on_snapshot()
        elif action == "connect":
            self.on_onetap()
        elif action == "status":
            self.on_status()
        elif action.startswith("gimbal_"):
            vec = {"gimbal_right": (0, 40), "gimbal_left": (0, -40),
                   "gimbal_up": (40, 0), "gimbal_down": (-40, 0)}.get(action)
            if vec and self._need_session():
                self._stick_held_vector(*vec)
                self.root.after(600, self._stick_release)

    def on_voice_text(self):
        self._run_voice_action(lrm.parse_voice_command(self.voice_var.get()))

    def on_voice_mic(self):
        status = lrm.voice_backend_status()
        if not status.get("available"):
            self.log("音声認識は未導入です。" + str(status.get("guidance", ""))
                     + " 代替: 上の欄にテキスト入力して「テキストで実行」。")
            return
        def worker():
            try:
                text = lrm.recognize_once()
                self.events.put(("voice_text", text))
            except Exception as e:
                self._log_from_thread(f"音声認識失敗: {e}")
        threading.Thread(target=worker, daemon=True).start()
        self.log("聞き取り中…（例: 録画開始）")

    def on_organize_downloads(self):
        folder = self.lib_folder_var.get().strip()
        if not folder or not os.path.isdir(folder):
            folder = filedialog.askdirectory(title="整理するフォルダ")
            if not folder:
                return
            self.lib_folder_var.set(folder)
        if not messagebox.askyesno(
                "自動バックアップ整理",
                f"{folder} 直下のメディアを日付別フォルダへ移動します。\n"
                "重複ファイルは移動せず残します。実行しますか？"):
            return
        def worker():
            report = lid.organize_downloads(folder, folder)
            self._log_from_thread(
                f"整理完了: 移動{len(report['moved'])}件 / "
                f"重複スキップ{len(report['skipped_duplicates'])}件 / "
                f"エラー{len(report['errors'])}件")
            for err in report["errors"][:5]:
                self._log_from_thread(f"  {err}")
        threading.Thread(target=worker, daemon=True).start()

    def _transfer_refresh(self):
        self.transfer_status_var.set(self._transfer_queue.summary_text())

    def on_transfer_configure(self):
        folder = filedialog.askdirectory(
            title="Syncthing共有フォルダ",
            initialdir=str(self._transfer_queue.syncthing_dir or
                           os.path.expanduser("~")))
        if not folder:
            return
        self._transfer_queue.configure(syncthing_dir=folder)
        self._transfer_refresh()
        self.log(f"動画受け渡し: Syncthing共有フォルダを設定しました: {folder}")

    def on_transfer_ingest(self):
        if self._transfer_busy:
            self.log("動画受け渡し: 処理中です。完了までお待ちください。")
            return
        paths = filedialog.askopenfilenames(
            title="取り込む元動画",
            filetypes=[("動画", "*.mp4 *.mov *.lrv *.insv *.m4v"),
                       ("すべて", "*.*")])
        if not paths:
            return
        self._transfer_busy = True
        self.transfer_status_var.set("動画受け渡し: 取り込み中…")

        def worker():
            added = duplicates = failed = 0
            for path in paths:
                try:
                    item = self._transfer_queue.ingest_file(path)
                    if item.duplicate:
                        duplicates += 1
                    else:
                        added += 1
                except Exception as e:
                    failed += 1
                    self._log_from_thread(f"動画取り込み失敗: {path} ({e})")
            self._log_from_thread(
                f"動画取り込み完了: 追加{added}件 / 重複{duplicates}件 / "
                f"失敗{failed}件（元動画は削除していません）")
            self.events.put(("transfer_status",
                             self._transfer_queue.summary_text()))
        threading.Thread(target=worker, daemon=True).start()

    def on_transfer_queue(self):
        if self._transfer_busy:
            self.log("動画受け渡し: 処理中です。完了までお待ちください。")
            return
        if self._transfer_queue.syncthing_dir is None:
            self.on_transfer_configure()
            if self._transfer_queue.syncthing_dir is None:
                return
        self._transfer_busy = True
        self.transfer_status_var.set("動画受け渡し: 共有フォルダへ配置中…")

        def worker():
            queued, failed = self._transfer_queue.queue_pending()
            for item, error in failed:
                self._log_from_thread(
                    f"動画受け渡し失敗: {item.name} ({error})")
            self._log_from_thread(
                f"動画受け渡し: {len(queued)}件をSyncthing共有フォルダへ"
                f"配置しました（同期待ち） / 失敗{len(failed)}件")
            self.events.put(("transfer_status",
                             self._transfer_queue.summary_text()))
        threading.Thread(target=worker, daemon=True).start()

    def on_shooting_log_summary(self):
        summary = self._shooting_log.summary()
        self.log(f"撮影ログ: 合計{summary['total']}件 "
                 f"イベント別{summary['by_event']} モード別{summary['by_mode']}")

    def on_keyframe_move(self):
        if not self._need_session():
            return
        filled = [p for _slot, p in self._presets.filled()]
        if len(filled) < 2:
            self.log("キーフレーム移動にはプリセットを2つ以上保存してください")
            return
        points = [{"pan": p.yaw, "tilt": p.pitch,
                   "zoom": float(p.zoom or self.zoom_var.get())} for p in filled]
        frames = lid.keyframe_path(points, duration_s=10.0, fps=10.0)
        self._keyframe_cancel = threading.Event()
        cancel = self._keyframe_cancel
        session = self.session
        lens = self.lens_var.get()
        async def run():
            import asyncio as _a
            last_zoom = None
            for fr in frames:
                if cancel.is_set():
                    break
                await lc.gimbal_set_angle(session, 0.0, fr["tilt"], fr["pan"],
                                          readback=False)
                if last_zoom is None or abs(fr["zoom"] - last_zoom) >= 0.2:
                    await lc.zoom_set(session, fr["zoom"], lens=lens,
                                      readback=False)
                    last_zoom = fr["zoom"]
                await _a.sleep(0.1)
        self._submit(run(), lambda _r: self._log_from_thread("キーフレーム移動終了"))
        self.log("キーフレーム移動開始（プリセット間を10秒でなめらかに移動）")

    def on_keyframe_stop(self):
        if self._keyframe_cancel is not None:
            self._keyframe_cancel.set()

    def on_remote_start(self):
        if self._remote_server is not None and self._remote_server.is_running:
            self.remote_var.set(self._remote_server.url)
            return
        def via_gui(fn):
            return lambda: self.root.after(0, fn)
        callbacks = {
            "connect": via_gui(self.on_onetap),
            "record_start": via_gui(self.on_record_start),
            "record_stop": via_gui(self.on_record_stop),
            "zoom_in": via_gui(lambda: self._zoom_key(1.0)),
            "zoom_out": via_gui(lambda: self._zoom_key(-1.0)),
            "gimbal_up": via_gui(lambda: self._run_voice_action("gimbal_up")),
            "gimbal_down": via_gui(lambda: self._run_voice_action("gimbal_down")),
            "gimbal_left": via_gui(lambda: self._run_voice_action("gimbal_left")),
            "gimbal_right": via_gui(lambda: self._run_voice_action("gimbal_right")),
            "gimbal_center": via_gui(self.on_center),
            "snapshot": via_gui(self.on_snapshot),
            "status": via_gui(self.on_status),
        }
        try:
            self._remote_server = lrm.LunaRemoteServer(callbacks, port=8766)
            self._remote_server.start()
        except Exception as e:
            self.log(f"スマホリモコン開始失敗: {e}")
            self._remote_server = None
            return
        self.remote_var.set("スマホで開く: " + self._remote_server.url)
        self.log("スマホリモコン開始: " + self._remote_server.url
                 + "（同じWi-Fi内のみ・トークン付き）")

    def on_remote_stop(self):
        if self._remote_server is not None:
            self._remote_server.stop()
            self._remote_server = None
        self.remote_var.set("停止しました")

    def _bind_shortcuts(self):
        callbacks = {
            "record_toggle": lambda: self.on_record_stop() if self.recording else self.on_record_start(),
            "gimbal_center": self.on_center,
            "zoom_in": lambda: self._zoom_key(0.5),
            "zoom_out": lambda: self._zoom_key(-0.5),
            "toggle_peaking": lambda: self._toggle_ov("peaking"),
            "toggle_false_color": lambda: self._toggle_ov("false"),
            "toggle_zebra": lambda: self._toggle_ov("zebra"),
            "toggle_histogram": lambda: self._toggle_ov("hist"),
            "snapshot": self.on_snapshot,
            "gimbal_stick": lambda up, lr: self._stick_vector(up, lr),
        }
        callbacks["preset"] = lambda n: self.on_preset_recall(n) if n <= 6 else None
        self._shortcuts = le.ShortcutHandler(callbacks)
        self.root.bind_all("<KeyPress>", self._key_press)
        self.root.bind_all("<KeyRelease>", self._key_release)
        # ウィンドウがフォーカスを失ったら押しっぱなし扱いを解除して止める
        self.root.bind("<FocusOut>",
                       lambda e: self._shortcuts.release_all()
                       if e.widget is self.root else None)

    def _toggle_ov(self, key):
        self.ov[key].set(not self.ov[key].get())
        self._overlay_changed()

    def _zoom_key(self, delta):
        window = lc.zoom_for(self.lens_var.get())
        self.zoom_var.set(max(window.min, min(
            window.max, self.zoom_var.get() + delta)))
        self._zoom_changed()
        self._zoom_release()

    def _stick_vector(self, up, lr):
        # 矢印キー: 2キー同時押しで斜め。単発送信ではなく長押し連続送信し、
        # 全て離す（0,0）と解放して止める。
        if up == 0 and lr == 0:
            self._stick_release()
            return
        if self.session is None:
            return
        self._stick_held_vector(up, lr)

    def _sync_shortcut_speed(self):
        # 矢印キーの速さも移動速度スライダーに合わせる
        self._shortcuts.gimbal_speed = int(self.gimbal_speed_var.get())

    def _key_press(self, event):
        if event.widget.winfo_class() in ("Entry", "TEntry", "TCombobox", "Text"):
            return
        self._sync_shortcut_speed()
        self._shortcuts.press(event.keysym, event.char)

    def _key_release(self, event):
        if event.widget.winfo_class() in ("Entry", "TEntry", "TCombobox", "Text"):
            return
        self._sync_shortcut_speed()
        self._shortcuts.release(event.keysym, event.char)



def main():
    enable_dpi_awareness()  # Tk生成前（拡大表示でぼやけさせない）
    root = tk.Tk()
    LunaGui(root)
    root.mainloop()


if __name__ == "__main__":
    main()
