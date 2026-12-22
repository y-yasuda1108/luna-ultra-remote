#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ダブルクリック起動用ランチャー（コンソール窓なし）。

Windows では .pyw をダブルクリックすると pythonw.exe で起動し、
PowerShell／コマンドプロンプトの窓が出ません。
中身は luna_gui.py と同じです。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from luna_gui import main

if __name__ == "__main__":
    main()
