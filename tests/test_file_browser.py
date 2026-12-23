"""XZN's own file browser: file type filters, places, the choice of
browser (XZN or system) and the remembered folders."""
import os, sys, json, tempfile
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import xzn

ok = True
def check(c, m):
    global ok; ok &= bool(c); print(("PASS " if c else "FAIL ") + m)

m = xzn._patterns_match
check(m("Song.MP3", ["*.mp3", "*.flac"]) and not m("cover.jpg", ["*.mp3"]),
      "file type filter, upper / lower case alike")
check(m("README", ["*.*"]) and m("x.y", ["*"]), "\"All files\" shows every file")
check(xzn._fmt_size(512) == "512 B" and xzn._fmt_size(1536) == "1.5 KB"
      and xzn._fmt_size(5 * 1024 ** 3) == "5.0 GB", "file sizes are readable")

home = tempfile.mkdtemp()
os.makedirs(os.path.join(home, "Musik"))
os.makedirs(os.path.join(home, ".config"))
with open(os.path.join(home, ".config", "user-dirs.dirs"), "w") as f:
    f.write('XDG_MUSIC_DIR="$HOME/Musik"\n')
with mock.patch.dict(os.environ, {"HOME": home, "XDG_CONFIG_HOME": os.path.join(home, ".config")}), \
        mock.patch.object(xzn, "IS_WINDOWS", False), mock.patch.object(xzn, "IS_MAC", False):
    places = dict(xzn.file_places())
check(places.get("Home") == home and places.get("Music") == os.path.join(home, "Musik"),
      "Linux: the user's folders come from user-dirs (local names like ~/Musik)")
with mock.patch.object(xzn, "IS_WINDOWS", False), mock.patch.object(xzn, "IS_MAC", False):
    check(xzn.file_drives()[0] == ("File system", "/"), "Linux: drives start with the file system")

xzn.ensure_sample_track = lambda: None
with mock.patch.object(xzn.Player, "start"):
    app = xzn.App()

class FakeBrowser:
    calls = []
    answer = ("/music/a.mp3", "/music/b.mp3")
    def __init__(self, app, mode, title, filetypes, start, multiple, defaultextension, **kw):
        FakeBrowser.calls.append((mode, title, start, multiple, kw))
    def show(self):
        return FakeBrowser.answer

app._custom_frame = True
app._dialog_dirs = {}
with mock.patch.object(xzn, "FileBrowser", FakeBrowser), \
        mock.patch.object(xzn.filedialog, "askopenfilenames") as native, \
        mock.patch.object(app, "_persist_settings") as persist:
    got = app.ask_file("open", "media", "Add files", [("Media", "*.mp3")], multiple=True)
check(got == FakeBrowser.answer and not native.called, "XZN title bar on: XZN's own file browser opens")
check(app._dialog_dirs.get("media") == "/music" and persist.called,
      "the folder is remembered and saved")
with mock.patch.object(xzn, "FileBrowser", FakeBrowser), mock.patch.object(os.path, "isdir", lambda p: True):
    FakeBrowser.calls.clear(); FakeBrowser.answer = ""
    app.ask_file("open", "media", "Add files", multiple=True)
check(FakeBrowser.calls[0][2] == "/music", "next time it starts in that folder")

app._custom_frame = False
with mock.patch.object(xzn, "FileBrowser", FakeBrowser), \
        mock.patch.object(xzn.filedialog, "askdirectory", return_value="/rip") as native, \
        mock.patch.object(app, "_persist_settings"):
    FakeBrowser.calls.clear()
    got = app.ask_file("dir", "rip", "Rip CDs to")
check(got == "/rip" and native.called and not FakeBrowser.calls,
      "system title bar: the system's file dialog, as before")

class Broken:
    def __init__(self, *a, **k): raise RuntimeError("boom")
app._custom_frame = True
with mock.patch.object(xzn, "FileBrowser", Broken), \
        mock.patch.object(xzn.filedialog, "asksaveasfilename", return_value="/x/list.m3u") as native, \
        mock.patch.object(app, "_persist_settings"):
    got = app.ask_file("save", "playlist", "Export playlist", defaultextension=".m3u")
check(got == "/x/list.m3u" and native.called, "if XZN's browser fails, the system dialog takes over")

# settings keep the folders
path = os.path.join(tempfile.mkdtemp(), "s.json")
with mock.patch.object(xzn, "SETTINGS_PATH", path):
    xzn.save_settings({"dialog_dirs": {"media": "/m", "bg": "/b"}})
    check(xzn.load_settings()["dialog_dirs"] == {"media": "/m", "bg": "/b"}, "remembered folders survive a restart")
    json.dump({"dialog_dirs": {"media": 5}}, open(path, "w"))
    check(xzn.load_settings()["dialog_dirs"] == {}, "broken entries are ignored")

# every file window of XZN goes through it
src = open(xzn.__file__, encoding="utf-8").read()
check(src.count("filedialog.ask") == 4 and src.count("ask_file(") >= 7,
      "all six file windows use it (system dialogs only as the fallback)")
print("ALL PASS" if ok else "SOME FAILED")
