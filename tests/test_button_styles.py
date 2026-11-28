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

def look(style, active=False, parent_bg="#123456"):
    w = mock.MagicMock()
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
check(ol["highlightbackground"] == p["ACCENT_LO"] and look("Outline", True)["highlightbackground"] == p["ACCENT"],
      "Outline: accent line, brighter when switched on")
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
xzn.BUTTON_STYLE = "Classic"
print("ALL PASS" if ok else "SOME FAILED")
