"""XZN's own title bar: built per system, moving and resizing the
window, minimize, switching back to the system title bar."""
import os, sys, json
from unittest import mock
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import xzn

ok = True
def check(c, m):
    global ok; ok &= bool(c); print(("PASS " if c else "FAIL ") + m)

class Ev:
    def __init__(self, x, y): self.x_root, self.y_root, self.x, self.y = x, y, 1, 1

for name in ("minimize", "close"):
    a = np.asarray(xzn.draw_icon(name, 12, "#ffffff"))
    check(a.shape == (12, 12, 4) and a[..., 3].max() > 200, f"'{name}' icon is drawn")

xzn.ensure_sample_track = lambda: None
with mock.patch.object(xzn.Player, "start"):
    app = xzn.App()
check(app._custom_frame and app._ui_tbar is not None and app._frameless,
      "Linux: own title bar, system frame switched off")
app._ui_hdr.pack_forget.reset_mock()
with mock.patch.object(app, "_place_grips"):
    app._set_mini(True, resize=False)
    check(app._ui_hdr.pack_forget.called and app._ui_tbar is not None, "mini player keeps the title row, drops INFO / BG")
    app._ui_hdr.pack.reset_mock()
    app._set_mini(False, resize=False)
    check(app._ui_hdr.pack.called, "full player shows INFO / BG again")

# move by dragging the bar
r = app.root
r.winfo_x.return_value, r.winfo_y.return_value = 300, 200
app._tbar_press(Ev(350, 210))
app._tbar_drag(Ev(450, 260))
check(r.geometry.call_args.args == ("+400+250",), f"dragging the bar moves the window {r.geometry.call_args}")

# resize at the edges
r.winfo_width.return_value, r.winfo_height.return_value = 600, 800
r.minsize.return_value = (540, 700)
app._mini = False; app._pl_hidden = False
app._grip_press(Ev(900, 500), "e"); app._grip_drag(Ev(950, 500))
check(r.geometry.call_args.args == ("650x800+300+200",), f"right edge: wider {r.geometry.call_args}")
app._grip_press(Ev(300, 500), "w"); app._grip_drag(Ev(340, 500))
check(r.geometry.call_args.args == ("560x800+340+200",), f"left edge: narrower, window moves {r.geometry.call_args}")
app._grip_press(Ev(300, 500), "w"); app._grip_drag(Ev(500, 500))
check(r.geometry.call_args.args == ("540x800+360+200",), f"never below the minimum width {r.geometry.call_args}")
app._grip_press(Ev(600, 1000), "se"); app._grip_drag(Ev(620, 1100))
check(r.geometry.call_args.args == ("620x900+300+200",), f"corner: width and height {r.geometry.call_args}")
app._pl_hidden = True
app._grip_press(Ev(600, 1000), "se"); app._grip_drag(Ev(620, 1100))
check(r.geometry.call_args.args == ("620x800+300+200",), "playlist hidden: height stays")
app._pl_hidden = False

# minimize
with mock.patch.object(xzn, "_win_minimize") as wm:
    r.iconify.reset_mock()
    app.minimize_window()
    check(r.iconify.called and not wm.called, "Linux: minimize through the window manager")
    with mock.patch.object(xzn, "IS_WINDOWS", True):
        app.minimize_window()
        check(wm.called, "Windows: minimize the frameless window directly")

# Windows: frameless window
with mock.patch.object(xzn, "IS_WINDOWS", True):
    r.overrideredirect.reset_mock()
    r.overrideredirect.return_value = False
    app._apply_frame()
    check(r.overrideredirect.call_args.args == (True,) and app._frameless,
          "Windows: system frame off, taskbar fix scheduled")
    check(any(c.args and c.args[1] == app._win_app_window for c in r.after.call_args_list),
          "Windows: window turned back into a normal taskbar window")

# macOS: native bar in the theme color, no own bar
with mock.patch.object(xzn, "IS_MAC", True), mock.patch.object(xzn, "_mac_fullsize", return_value=True) as mf, \
     mock.patch.object(app, "_fit_full_window"):
    xzn.tk.Label.reset_mock()
    app._rebuild_ui()
    check(mf.call_args.args[1] is True and app._ui_tbar is not None,
          "macOS: content under the transparent title bar, own title row")
    check(any(c.kwargs.get("text") == "XZN" for c in xzn.tk.Label.call_args_list),
          "macOS: XZN centered in the title row (window buttons stay macOS ones)")
    mf.return_value = False
    app._apply_frame()
    check(not app._custom_frame and app._ui_tbar is None, "macOS: not possible -> normal title bar, no second row")
    app._custom_frame = True
    mf.return_value = True
    macwin = mock.MagicMock(); macwin.grid_slaves.return_value = []; macwin.pack_slaves.return_value = []
    fr = xzn.OwnFrame(macwin, app.palette, "INFO")
    fr.enable(True)
    fr._mac()
    check(fr.row is not None and mf.call_args.args == (macwin, True), "macOS: tool windows get the title row too")
with mock.patch.object(app, "_fit_full_window"):
    app._rebuild_ui()

# switch to the system title bar and back
with mock.patch.object(xzn, "_x11_set_decorations", return_value=True) as xd, \
     mock.patch.object(app, "_fit_full_window"):
    app.toggle_custom_frame()
    check(not app._custom_frame and app._ui_tbar is None and xd.call_args.args[1] is True
          and not app._frameless, "Ctrl+Shift+T: back to the system title bar")
    check(json.load(open(xzn.SETTINGS_PATH))["custom_frame"] is False, "choice is saved")
    app.toggle_custom_frame()
    check(app._custom_frame and app._ui_tbar is not None and xd.call_args.args[1] is False,
          "and back to XZN's own title bar")

# no X11 frame control possible: keep the system frame, no double bar
with mock.patch.object(xzn, "_x11_set_decorations", return_value=False), \
     mock.patch.object(app, "_fit_full_window"):
    app._apply_frame()
    check(not app._custom_frame and app._ui_tbar is None, "frame cannot be removed: system title bar, no second bar")
# the resize grips get a margin of their own: the window is that much bigger
app._custom_frame = True
with mock.patch.object(app, "_fit_full_window"):
    app._rebuild_ui()
app._mini = False; app._pl_hidden = False
app._main_frame.winfo_reqwidth.return_value = 540
app._main_frame.winfo_reqheight.return_value = 650
app._fit_full_window()
G = app.GRIP
check(app._frameless and app.root.minsize.call_args.args == (540 + 2 * G, 700),
      f"resize margin added to the window size {app.root.minsize.call_args}")
check(app._main_frame.pack_configure.call_args.kwargs == {"padx": G, "pady": (0, G)},
      "content sits inside the margin, grips never cover it")
spots = {n: s for n, (g, sides, s) in app._grips.items()}
check(spots["s"]["height"] == G and spots["e"]["width"] == G, "grips are exactly as wide as the margin")
# ---------------------------------------------------------------- tool windows
win = mock.MagicMock()
win.grid_slaves.return_value = []
win.pack_slaves.return_value = [mock.MagicMock()]
win.protocol.return_value = "close_cmd"
with mock.patch.object(xzn, "_x11_set_decorations", return_value=True) as xd:
    fr = xzn.OwnFrame(win, app.palette, "EQUALIZER", resizable=True)
    xzn.tk.Label.reset_mock()
    fr.enable(True)
    titles = [c for c in xzn.tk.Label.call_args_list if c.kwargs.get("text") == "EQUALIZER"]
    check(fr.frameless and fr.row is not None and xd.call_args.args[1] is False and titles,
          "tool window: system frame off, own title row with its name")
    check(any(c.kwargs == {"relx": 0.5, "rely": 0.5, "anchor": "center"}
              for c in xzn.tk.Label.return_value.place.call_args_list), "title is centered in the row")
    check(len(fr.grips) == 7, "resizable tool window gets resize grips")
    fr._close()
    check(win.tk.call.call_args.args == ("close_cmd",), "close button runs the window's own close handler")
    win.winfo_x.return_value, win.winfo_y.return_value = 100, 100
    win.winfo_width.return_value, win.winfo_height.return_value = 400, 300
    win.minsize.return_value = (240, 160)
    fr._grip_press(Ev(500, 400), "se"); fr._grip_drag(Ev(450, 300))
    check(win.geometry.call_args.args == ("350x200+100+100",), f"tool window resizes at the corner {win.geometry.call_args}")
    fr.enable(False)
    check(not fr.frameless and fr.row is None and xd.call_args.args[1] is True, "and gets the system frame back")
with mock.patch.object(xzn, "IS_WINDOWS", True):
    fr = xzn.OwnFrame(win, app.palette, "VIDEO", resizable=True)
    win.overrideredirect.reset_mock()
    fr.enable(True)
    check(win.overrideredirect.call_args.args == (True,), "Windows: tool window without system frame")
    fr.suspend()
    check(win.overrideredirect.call_args.args == (False,), "video full screen: own row away, normal window meanwhile")
    fr.resume()
    check(win.overrideredirect.call_args.args == (True,), "after full screen: own title row again")
win.grid_slaves.return_value = [mock.MagicMock()]
fr = xzn.OwnFrame(win, app.palette, "X")
with mock.patch.object(xzn, "_x11_set_decorations") as xd:
    fr.enable(True)
    check(not xd.called and fr.row is None, "window laid out with grid: keeps the system frame")

# the app gives its tool windows the row and switches them along
with mock.patch.object(xzn, "OwnFrame") as OF:
    app._own_frames = []
    app._custom_frame = True
    app._eq_win = None
    app.show_equalizer()
    check(OF.call_args.args[2] == "EQUALIZER" and OF.return_value.enable.call_args.args == (True,),
          "equalizer opens with XZN's own title row")
    with mock.patch.object(xzn, "_alive", return_value=True), mock.patch.object(app, "_rebuild_ui"):
        app.toggle_custom_frame()
    check(OF.return_value.enable.call_args.args == (False,), "Ctrl+Shift+T switches open tool windows too")
# Linux: window manager keeps its own title bar anyway -> no double bar
app._custom_frame = True
with mock.patch.object(app, "_fit_full_window"):
    app._rebuild_ui()
with mock.patch.object(xzn, "_x11_frame_top", return_value=37), mock.patch.object(app, "_fit_full_window"):
    app._x11_check_frame()
check(not app._custom_frame and app._ui_tbar is None and xzn._X11_FRAME_IGNORED
      and json.load(open(xzn.SETTINGS_PATH))["custom_frame"] is False,
      "GNOME keeps its title bar: XZN switches to the system bar instead of showing two")
with mock.patch.object(app, "_fit_full_window"), mock.patch.object(xzn, "_x11_frame_top", return_value=0):
    app.toggle_custom_frame()
    check(app._custom_frame and not xzn._X11_FRAME_IGNORED, "Ctrl+Shift+T tries the own title bar again")
    app._x11_check_frame()
    check(app._custom_frame, "no system title bar found: own bar stays")
# windows found later: F1 overview and tag editor get the row too
with mock.patch.object(app, "_own_frame") as of, mock.patch.object(xzn, "ShortcutsWindow"):
    app._help_win = None
    app.toggle_shortcuts()
    check(of.call_args.args[1] == "SHORTCUTS", "F1 overview has XZN's own title row")
print("ALL PASS" if ok else "SOME FAILED")
