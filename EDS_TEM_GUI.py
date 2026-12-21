#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import sys
import os
from pathlib import Path

# Add the current directory to sys.path to locate the package.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from gui.main_window import App

if __name__ == "__main__":
    app = App()
    app.mainloop()