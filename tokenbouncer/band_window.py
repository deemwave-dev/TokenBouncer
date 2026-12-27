"""
TokenBouncer — Desktop Floating Band (band_window.py)
===================================================
An always-on-top, frameless desktop status bar that floats above
Antigravity, VS Code, Cursor, or any software.

Features:
- Always on top (pinned to top of screen or draggable anywhere)
- Modern rounded corners (Windows 11 DWM & GDI Region clipped)
- Minimize to floating pill button: Shrinks to a sleek capsule badge
- Click mini badge to re-expand at any time
- Complete removal: [✕] button to exit entirely
- Live sync with .tokenbouncer/hud_state.json and .tokenbouncer/disabled
- Interactive [ON] / [OFF] toggle
- 1-click links for Star on GitHub and Feedback
"""

import os
import sys
import json
import logging
import webbrowser
from pathlib import Path
from tokenbouncer.config import get_tokenbouncer_dir

logger = logging.getLogger(__name__)

try:
    import tkinter as tk
except ImportError:
    tk = None

class TokenBouncerBand:
    def __init__(self, root: "tk.Tk", dock_top: bool = False):
        self.root = root
        self.tb_dir = Path(get_tokenbouncer_dir())
        self.state_file = self.tb_dir / "hud_state.json"
        self.disabled_file = self.tb_dir / "disabled"
        self.root.title("TokenBouncer Band")
        self.root.overrideredirect(True)  # Frameless
        self.root.attributes("-topmost", True)  # Always on top

        # Colors matching modern developer dark themes
        self.bg_color = "#0c1017"
        self.border_color = "#232c3d"
        self.text_main = "#f1f5f9"
        self.text_muted = "#94a3b8"
        self.green_color = "#10b981"
        self.cyan_color = "#22d3ee"
        self.rose_color = "#f43f5e"
        self.amber_color = "#f59e0b"

        self.root.configure(bg=self.border_color)

        self.is_minimized = False
        self.expanded_w, self.expanded_h = 560, 68
        self.mini_w, self.mini_h = 160, 32

        screen_w = self.root.winfo_screenwidth()
        if dock_top:
            x = (screen_w - self.expanded_w) // 2
            y = 8
        else:
            x = (screen_w - self.expanded_w) // 2
            y = 40

        self.root.geometry(f"{self.expanded_w}x{self.expanded_h}+{x}+{y}")

        # Dragging support
        self._drag_data = {"x": 0, "y": 0}
        self.root.bind("<ButtonPress-1>", self._start_drag)
        self.root.bind("<B1-Motion>", self._do_drag)
        self.root.bind("<Double-Button-1>", lambda e: self.toggle_minimize())

        # Container Frames
        self.expanded_frame = tk.Frame(self.root, bg=self.bg_color, padx=8, pady=6)
        self.mini_frame = tk.Frame(self.root, bg=self.bg_color, padx=6, pady=4)

        # Build expanded UI
        self._build_expanded_row1()
        self._build_expanded_row2()

        # Build minimized pill UI
        self._build_minimized_pill()

        # Show expanded by default
        self.expanded_frame.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)

        # Apply native Windows rounded corners
        self._apply_round_corners(self.expanded_w, self.expanded_h, radius=20)

        # Initial refresh and polling
        self.refresh_state()
        self.root.after(1000, self._periodic_poll)

    def _apply_round_corners(self, w: int, h: int, radius: int = 20):
        """Applies native Windows rounded corners via GDI region and DWM."""
        try:
            import ctypes
            from ctypes import c_int, byref
            self.root.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id()) or self.root.winfo_id()

            # 1. Native Windows GDI Region clipping (Works on Windows 10 & 11)
            rgn = ctypes.windll.gdi32.CreateRoundRectRgn(0, 0, w + 1, h + 1, radius, radius)
            ctypes.windll.user32.SetWindowRgn(hwnd, rgn, True)

            # 2. Windows 11 DWM Corner Preference (DWMWA_WINDOW_CORNER_PREFERENCE = 33)
            DWMWA_WINDOW_CORNER_PREFERENCE = 33
            DWMWCP_ROUND = 2
            corner_pref = c_int(DWMWCP_ROUND)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd,
                DWMWA_WINDOW_CORNER_PREFERENCE,
                byref(corner_pref),
                ctypes.sizeof(corner_pref)
            )
        except Exception as exc:
            logger.debug("Failed to apply Windows rounded corners: %s", exc)

    def _start_drag(self, event):
        self._drag_data["x"] = event.x
        self._drag_data["y"] = event.y

    def _do_drag(self, event):
        x = self.root.winfo_x() + (event.x - self._drag_data["x"])
        y = self.root.winfo_y() + (event.y - self._drag_data["y"])
        self.root.geometry(f"+{x}+{y}")

    def toggle_minimize(self):
        curr_x = self.root.winfo_x()
        curr_y = self.root.winfo_y()

        if self.is_minimized:
            # Expand
            self.mini_frame.pack_forget()
            self.expanded_frame.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)
            self.root.geometry(f"{self.expanded_w}x{self.expanded_h}+{curr_x}+{curr_y}")
            self.is_minimized = False
            self._apply_round_corners(self.expanded_w, self.expanded_h, radius=20)
        else:
            # Minimize to floating pill button
            self.expanded_frame.pack_forget()
            self.mini_frame.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)
            self.root.geometry(f"{self.mini_w}x{self.mini_h}+{curr_x}+{curr_y}")
            self.is_minimized = True
            self._apply_round_corners(self.mini_w, self.mini_h, radius=32)

        self.refresh_state()

    def _build_minimized_pill(self):
        """Constructs the ultra-compact floating button when minimized."""
        # Left: Shield + Dot
        f_left = tk.Frame(self.mini_frame, bg=self.bg_color)
        f_left.pack(side=tk.LEFT, fill=tk.Y)
        f_left.bind("<ButtonPress-1>", self._start_drag)
        f_left.bind("<B1-Motion>", self._do_drag)
        f_left.bind("<Double-Button-1>", lambda e: self.toggle_minimize())

        lbl_s = tk.Label(f_left, text="🛡️", bg=self.bg_color, font=("Segoe UI", 9))
        lbl_s.pack(side=tk.LEFT, padx=(0, 2))
        lbl_s.bind("<ButtonPress-1>", self._start_drag)
        lbl_s.bind("<B1-Motion>", self._do_drag)
        lbl_s.bind("<Double-Button-1>", lambda e: self.toggle_minimize())

        self.dot_mini = tk.Label(f_left, text="●", bg=self.bg_color, fg=self.green_color, font=("Segoe UI", 7))
        self.dot_mini.pack(side=tk.LEFT, padx=(0, 4))

        # Center: Live Savings
        self.lbl_mini_usd = tk.Label(
            self.mini_frame, text="$0.00", bg=self.bg_color, fg=self.green_color,
            font=("Consolas", 9, "bold"), cursor="hand2"
        )
        self.lbl_mini_usd.pack(side=tk.LEFT, padx=(0, 4))
        self.lbl_mini_usd.bind("<Button-1>", lambda e: self.toggle_minimize())

        # Right: Expand + Close buttons
        f_right = tk.Frame(self.mini_frame, bg=self.bg_color)
        f_right.pack(side=tk.RIGHT)

        btn_expand = tk.Button(
            f_right, text="⤢", font=("Segoe UI", 8, "bold"), bg="#17202f", fg=self.cyan_color,
            relief=tk.FLAT, bd=0, padx=4, pady=0, cursor="hand2",
            command=self.toggle_minimize
        )
        btn_expand.pack(side=tk.LEFT, padx=(0, 2))

        btn_close = tk.Button(
            f_right, text="✕", font=("Segoe UI", 8), bg=self.bg_color, fg=self.text_muted,
            relief=tk.FLAT, bd=0, padx=3, pady=0, cursor="hand2",
            command=self.root.destroy
        )
        btn_close.pack(side=tk.LEFT)

    def _build_expanded_row1(self):
        row1 = tk.Frame(self.expanded_frame, bg=self.bg_color)
        row1.pack(fill=tk.X, expand=False, pady=(0, 4))

        # Brand
        brand_frame = tk.Frame(row1, bg=self.bg_color)
        brand_frame.pack(side=tk.LEFT)

        lbl_shield = tk.Label(brand_frame, text="🛡️", bg=self.bg_color, font=("Segoe UI", 10))
        lbl_shield.pack(side=tk.LEFT, padx=(0, 4))

        lbl_title = tk.Label(brand_frame, text="TokenBouncer", bg=self.bg_color, fg=self.text_main, font=("Segoe UI", 10, "bold"))
        lbl_title.pack(side=tk.LEFT, padx=(0, 4))

        self.dot_label = tk.Label(brand_frame, text="●", bg=self.bg_color, fg=self.green_color, font=("Segoe UI", 8))
        self.dot_label.pack(side=tk.LEFT, padx=(0, 6))

        # Power switch
        switch_frame = tk.Frame(brand_frame, bg="#070a0f", padx=2, pady=2, highlightbackground="#202838", highlightthickness=1)
        switch_frame.pack(side=tk.LEFT)

        self.btn_on = tk.Button(
            switch_frame, text="ON", font=("Segoe UI", 8, "bold"), bg=self.green_color, fg="#020617",
            relief=tk.FLAT, bd=0, padx=6, pady=1, cursor="hand2", command=lambda: self.set_power(True)
        )
        self.btn_on.pack(side=tk.LEFT)

        self.btn_off = tk.Button(
            switch_frame, text="OFF", font=("Segoe UI", 8, "bold"), bg="#070a0f", fg=self.text_muted,
            relief=tk.FLAT, bd=0, padx=6, pady=1, cursor="hand2", command=lambda: self.set_power(False)
        )
        self.btn_off.pack(side=tk.LEFT)

        # Right-side buttons
        btn_frame = tk.Frame(row1, bg=self.bg_color)
        btn_frame.pack(side=tk.RIGHT)

        btn_copy = tk.Button(
            btn_frame, text="[no-bouncer]", font=("Consolas", 8, "bold"), bg="#141b29", fg=self.cyan_color,
            relief=tk.FLAT, bd=0, padx=6, pady=1, cursor="hand2", command=self.copy_prefix
        )
        btn_copy.pack(side=tk.LEFT, padx=2)

        btn_star = tk.Button(
            btn_frame, text="⭐ Star", font=("Segoe UI", 8, "bold"), bg="#17202f", fg=self.amber_color,
            relief=tk.FLAT, bd=0, padx=6, pady=1, cursor="hand2",
            command=lambda: webbrowser.open("https://github.com/deemwave-dev/TokenBouncer")
        )
        btn_star.pack(side=tk.LEFT, padx=2)

        btn_fb = tk.Button(
            btn_frame, text="💬 Feedback", font=("Segoe UI", 8), bg="#17202f", fg=self.text_muted,
            relief=tk.FLAT, bd=0, padx=6, pady=1, cursor="hand2",
            command=lambda: webbrowser.open("https://github.com/deemwave-dev/TokenBouncer/issues/new")
        )
        btn_fb.pack(side=tk.LEFT, padx=2)

        # Minimize to button (−)
        btn_min = tk.Button(
            btn_frame, text="−", font=("Segoe UI", 9, "bold"), bg="#17202f", fg=self.text_muted,
            relief=tk.FLAT, bd=0, padx=5, pady=0, cursor="hand2", command=self.toggle_minimize
        )
        btn_min.pack(side=tk.LEFT, padx=(4, 2))

        # Close / Remove (✕)
        btn_close = tk.Button(
            btn_frame, text="✕", font=("Segoe UI", 8), bg=self.bg_color, fg=self.text_muted,
            relief=tk.FLAT, bd=0, padx=4, pady=1, cursor="hand2", command=self.root.destroy
        )
        btn_close.pack(side=tk.LEFT, padx=(2, 0))

    def _build_expanded_row2(self):
        row2 = tk.Frame(self.expanded_frame, bg="#080c13", padx=8, pady=3, highlightbackground="#182130", highlightthickness=1)
        row2.pack(fill=tk.X, expand=True)

        # Saved
        f_saved = tk.Frame(row2, bg="#080c13")
        f_saved.pack(side=tk.LEFT, expand=True)
        tk.Label(f_saved, text="Saved:", bg="#080c13", fg=self.text_muted, font=("Segoe UI", 8)).pack(side=tk.LEFT, padx=(0, 3))
        self.lbl_saved = tk.Label(f_saved, text="$0.00", bg="#080c13", fg=self.green_color, font=("Consolas", 8, "bold"))
        self.lbl_saved.pack(side=tk.LEFT)

        tk.Label(row2, text="·", bg="#080c13", fg="#334155").pack(side=tk.LEFT, padx=6)

        # Blocked
        f_blocked = tk.Frame(row2, bg="#080c13")
        f_blocked.pack(side=tk.LEFT, expand=True)
        tk.Label(f_blocked, text="Blocked:", bg="#080c13", fg=self.text_muted, font=("Segoe UI", 8)).pack(side=tk.LEFT, padx=(0, 3))
        self.lbl_blocked = tk.Label(f_blocked, text="0.0M tok", bg="#080c13", fg=self.cyan_color, font=("Consolas", 8, "bold"))
        self.lbl_blocked.pack(side=tk.LEFT)

        tk.Label(row2, text="·", bg="#080c13", fg="#334155").pack(side=tk.LEFT, padx=6)

        # Breaker
        f_breaker = tk.Frame(row2, bg="#080c13")
        f_breaker.pack(side=tk.LEFT, expand=True)
        tk.Label(f_breaker, text="Breaker:", bg="#080c13", fg=self.text_muted, font=("Segoe UI", 8)).pack(side=tk.LEFT, padx=(0, 3))
        self.lbl_breaker = tk.Label(f_breaker, text="0/3 SAFE", bg="#080c13", fg=self.green_color, font=("Consolas", 8, "bold"))
        self.lbl_breaker.pack(side=tk.LEFT)

    def set_power(self, enabled: bool):
        disabled_file = Path(get_tokenbouncer_dir()) / "disabled"
        try:
            if enabled:
                if disabled_file.exists():
                    disabled_file.unlink()
            else:
                disabled_file.parent.mkdir(parents=True, exist_ok=True)
                disabled_file.touch()
        except Exception as exc:
            logger.debug("Failed to toggle TokenBouncer power state at %s: %s", disabled_file, exc)
        self.refresh_state()

    def copy_prefix(self):
        self.root.clipboard_clear()
        self.root.clipboard_append("[no-bouncer] ")
        self.root.update()

    def refresh_state(self):
        tb_dir = Path(get_tokenbouncer_dir())
        state_file = tb_dir / "hud_state.json"
        disabled_file = tb_dir / "disabled"
        is_disabled = disabled_file.exists()
        active_color = self.rose_color if is_disabled else self.green_color

        self.dot_label.config(fg=active_color)
        self.dot_mini.config(fg=active_color)

        if is_disabled:
            self.btn_off.config(bg=self.rose_color, fg="#ffffff")
            self.btn_on.config(bg="#070a0f", fg=self.text_muted)
        else:
            self.btn_on.config(bg=self.green_color, fg="#020617")
            self.btn_off.config(bg="#070a0f", fg=self.text_muted)

        if state_file.exists():
            try:
                with open(state_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                usd = data.get("estimated_usd_saved", 0.0)
                tokens = data.get("lifetime_saved_tokens", 0)
                self.lbl_saved.config(text=f"${usd:,.2f}")
                self.lbl_mini_usd.config(text=f"${usd:,.2f}")
                self.lbl_blocked.config(text=f"{tokens/1_000_000:.1f}M tok")
            except Exception as exc:
                logger.debug("Failed to read HUD state from %s: %s", state_file, exc)

    def _periodic_poll(self):
        self.refresh_state()
        self.root.after(1000, self._periodic_poll)

def launch_band(dock_top: bool = False, start_minimized: bool = False) -> int:
    if tk is None:
        print("⚠️ [TokenBouncer Band]: tkinter is not installed in this Python environment.")
        return 1
    try:
        root = tk.Tk()
        app = TokenBouncerBand(root, dock_top=dock_top)
        if start_minimized:
            app.toggle_minimize()
        root.mainloop()
        return 0
    except Exception as e:
        print(f"⚠️ [TokenBouncer Band]: Unable to launch desktop window ({e}).")
        return 1

if __name__ == "__main__":
    dock = "--dock-top" in sys.argv or "--top" in sys.argv
    mini = "--mini" in sys.argv or "--minimized" in sys.argv
    launch_band(dock_top=dock, start_minimized=mini)
