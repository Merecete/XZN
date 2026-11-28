"""Button styles (Classic / Flat / Outline) and the two-column Color
Scheme window."""
import os, sys, json
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import xzn

ok = True
def check(c, m):
    global ok; ok &= bool(c); print(("PASS " if c else "FAIL ") + m)

p = xzn.build_palette("#b48cff")

def look(style, active=False, parent_bg="#123456", ring=False):
    w = mock.MagicMock()
    w._xzn_ring = ring
    w.master.cget.return_value = parent_bg
    xzn.style_button(w, p, active=active, style=style)
    return w.config.call_args.kwargs

check(look("Classic") == {"relief": "raised", "bd": 1, "highlightthickness": 0}, "Classic: raised edge")
check(look("Classic", True)["relief"] == "sunken", "Classic: switched-on buttons are pressed in")
fl = look("Flat")
check(fl["relief"] == "flat" and fl["bd"] == 0 and fl["highlightthickness"] == 1
      and fl["highlightbackground"] == "#123456", "Flat: no edge (line in the color behind it)")
check(look("Flat", True)["highlightbackground"] == p["ACCENT_LO"], "Flat: switched on = thin accent line")
ol = look("Outline")
check(ol["highlightbackground"] == "#123456" and look("Outline", True)["highlightbackground"] == p["ACCENT_LO"],
      "Outline: plain text on the panel, no box (thin accent line only when switched on)")
check(look("Outline", ring=True)["highlightbackground"] == p["ACCENT_LO"]
      and look("Outline", True, ring=True)["highlightbackground"] == p["ACCENT"],
      "Outline: the small title buttons keep their fine line")
check(xzn.button_bg(p, style="Outline") == p["PANEL"] and xzn.button_bg(p, style="Flat") == p["RAISED"]
      and xzn.button_bg(p, "#ff0000", style="Outline") == "#ff0000",
      "Outline buttons are dark; explicit colors are kept")
# same outer size in every style: 1 px edge (bd) or 1 px line (highlight)
check(all(look(s).get("bd", 0) + look(s).get("highlightthickness", 0) == 1 for s in xzn.BUTTON_STYLES),
      "all styles have the same size, the layout never moves")

# whole app follows the choice and remembers it
xzn.ensure_sample_track = lambda: None
with mock.patch.object(xzn.Player, "start"):
    app = xzn.App()
with mock.patch.object(app, "_rebuild_ui") as rb:
    app.set_button_style("Outline")
    check(xzn.BUTTON_STYLE == "Outline" and rb.called, "choosing a style rebuilds the buttons")
    check(json.load(open(xzn.SETTINGS_PATH))["button_style"] == "Outline", "style is saved")
    app.set_button_style("Shiny")
    check(xzn.BUTTON_STYLE == "Outline", "unknown style names are ignored")
data = json.load(open(xzn.SETTINGS_PATH)); data["button_style"] = "nonsense"
json.dump(data, open(xzn.SETTINGS_PATH, "w"))
check(xzn.load_settings()["button_style"] == "Classic", "broken setting falls back to Classic")

# Color Scheme window: style buttons on the right, click switches and reopens
tw = xzn.ThemeWindow(app.root, app)
check(set(tw.style_buttons) == set(xzn.BUTTON_STYLES), "Color Scheme window offers all styles")
with mock.patch.object(app, "set_button_style") as sbs:
    tw._pick_style("Flat")
    check(sbs.call_args.args == ("Flat",) and app.root.after.call_args.args[1] == app.show_theme,
          "picking a style applies it and opens the window again")
src = open(xzn.__file__, encoding="utf-8").read()
check('tk.Label(right, text="Custom Color"' in src and 'tk.Label(right, text="Button Style"' in src,
      "Custom Color and Button Style sit in the right column")
# open tool windows switch at once (no closing, nothing lost)
class FakeBtn:
    def __init__(self, children=()):
        self.cfg, self.binds, self.kids, self.master = {}, {}, list(children), mock.MagicMock()
        self.master.cget.return_value = p["PANEL"]
    def config(self, **kw): self.cfg.update(kw)
    def bind(self, seq, fn, add=None): self.binds.setdefault(seq, []).append(fn)
    def winfo_children(self): return self.kids
    def winfo_class(self): return "Label"
xzn.BUTTON_STYLE = "Classic"
b1, b2 = FakeBtn(), FakeBtn()
xzn.register_button(b1, p)
xzn.register_button(b2, p, bg="#ff0000")
xzn.style_button(b2, p, active=True)
window = FakeBtn([FakeBtn([b1]), b2])
if True:
    xzn.BUTTON_STYLE = "Outline"
    xzn.restyle_buttons(window, p)
check(b1.cfg["bg"] == p["PANEL"] and b1.cfg["highlightbackground"] == p["PANEL"] and b1.cfg["relief"] == "flat",
      "button inside an open window gets the new style")
check(b2.cfg["bg"] == "#ff0000" and b2.cfg["highlightbackground"] == p["ACCENT_LO"],
      "explicit colors and switched-on state are kept")
for fn in b1.binds["<Enter>"]: fn(None)
check(b1.cfg["bg"] == xzn.lighten(p["PANEL"], 0.15) and b1.cfg["highlightbackground"] == p["PANEL"],
      "hover uses the new colors (no box appears under the mouse)")
for fn in b1.binds["<Leave>"]: fn(None)
check(b1.cfg["bg"] == p["PANEL"], "and goes back to the new color")
if True:
    xzn.BUTTON_STYLE = "Flat"
    xzn.restyle_buttons(window, p)
for fn in b1.binds["<Enter>"]: fn(None)
check(b1.cfg["highlightbackground"] == p["PANEL"], "no Outline glow left over after switching to Flat")
with mock.patch.object(app, "_rebuild_ui"), mock.patch.object(xzn, "restyle_buttons") as rs:
    top = mock.MagicMock(); top.winfo_class.return_value = "Toplevel"
    app.root.winfo_children.return_value = [top, object()]
    app.set_button_style("Outline")
    check(rs.call_args.args[0] is top, "choosing a style restyles every open window")
# a new color scheme reaches open windows too (they stay open)
class FakeW:
    def __init__(self, kids=(), **opts): self.o, self.kids = dict(opts), list(kids)
    def cget(self, k):
        if k not in self.o: raise Exception("no such option")
        return self.o[k]
    def config(self, **kw): self.o.update(kw)
    def winfo_children(self): return self.kids
    def winfo_class(self): return "Frame"
old, new = xzn.build_palette("#b48cff"), xzn.build_palette("#6fe6a0")
lbl = FakeW(bg=old["PANEL"], fg=old["ACCENT"])
other = FakeW(bg="#123456")
cdwin = FakeW([lbl, other], bg=old["PANEL"])
xzn.recolor_tree(cdwin, old, new)
check(cdwin.o["bg"] == new["PANEL"] and lbl.o["bg"] == new["PANEL"] and lbl.o["fg"] == new["ACCENT"],
      "open window takes on the new color scheme")
check(other.o["bg"] == "#123456", "colors that are not part of the scheme stay")
class FakeObj: pass
cd = FakeObj(); cd.palette = old; cd.win = object()
app._cd_win = cd
with mock.patch.object(app, "_rebuild_ui"), mock.patch.object(xzn, "recolor_tree") as rt:
    top = mock.MagicMock(); top.winfo_class.return_value = "Toplevel"
    app.root.winfo_children.return_value = [top]
    app.apply_accent("#6fe6a0", persist=False, rebuild=True)
    check(rt.call_args.args[0] is top and rt.call_args.args[2] is app.palette and cd.palette is app.palette,
          "changing the accent color recolors open tool windows (CD window included)")
app._cd_win = None
xzn.BUTTON_STYLE = "Classic"
print("ALL PASS" if ok else "SOME FAILED")
