"""Opening files from the file manager: play at once, one XZN only,
and hiding the playlist keeps the window width."""
import os, sys, time, tempfile
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import xzn

ok = True
def check(c, m):
    global ok; ok &= bool(c); print(("PASS " if c else "FAIL ") + m)

d = tempfile.mkdtemp()
a, b, c = (os.path.join(d, n) for n in ("a.mp3", "b.flac", "c.mkv"))
for p in (a, b, c):
    open(p, "wb").close()

# ---------------------------------------------------------------- single instance
port = 40000 + os.getpid() % 9000
with mock.patch.object(xzn, "_instance_port", return_value=port):
    srv = xzn.InstanceServer.start()
    check(isinstance(srv, xzn.InstanceServer), "first XZN listens for later starts")
    check(xzn.InstanceServer.start() is False, "second XZN sees that one is running")
    check(xzn.send_to_running_instance([b, c]), "second XZN hands its files over")
    time.sleep(0.1)
    check(srv.take() == [b, c] and srv.take() is None, "running XZN receives the files once")
    check(xzn.send_to_running_instance([]) and srv.take() == [], "plain second start just brings XZN to the front")
    with open(xzn._instance_key_path(), "w") as f:
        f.write("wrong")
    check(not xzn.send_to_running_instance([a], wait=0.3) and srv.take() is None,
          "a message without the right key is ignored")
with mock.patch.object(xzn, "_instance_port", return_value=port + 1):
    t0 = time.monotonic()
    check(not xzn.send_to_running_instance([a], wait=0.3) and time.monotonic() - t0 < 2,
          "no running XZN: start normally")

# ---------------------------------------------------------------- open = play
xzn.ensure_sample_track = lambda: None
with mock.patch.object(xzn.Player, "start"):
    # sizes below without the own title bar's margin (see test_titlebar.py)
    _load = xzn.load_settings
    xzn.load_settings = lambda *a, **k: dict(_load(*a, **k), custom_frame=False)
    app = xzn.App()
app.playlist[:] = [a]
with mock.patch.object(app.player, "open_file") as of, mock.patch.object(app, "play_index") as pi, \
        mock.patch.object(app, "_persist_settings") as persist:
    app.open_files([b])
    check(app.playlist == [a] and of.call_args.args[0] == b and app._cd_queue == [b]
          and app._queue_kind == "files" and app.current_index == -1,
          "opened file plays at once and is NOT added to the playlist")
    check(app._marquee_text() == (app.player.title_text or "XZN — ready"),
          "one opened file: no [x/y] counter, no CD label")
    app.open_files([a])
    check(app.playlist == [a] and pi.call_args.args == (0,), "file already in the playlist: played from there")
    n = of.call_count
    app.open_files([os.path.join(d, "nope.mp3"), os.path.join(d, "x.txt")])
    check(of.call_count == n and pi.call_count == 1, "missing or non-media files are ignored")
    app.open_files([b, c])
    check(app._cd_queue == [b, c] and app.playlist == [a] and of.call_args.args[0] == b,
          "several opened files: played one after another, playlist untouched")
    check(app._active() == ([b, c], 0) and app._marquee_text().startswith("[1/2]"),
          "next / previous step through the opened files")
    srv2 = mock.MagicMock()
    app.attach_instance_server(srv2)
    srv2.take.return_value = [c]
    app._last_remote_open = 0.0
    with mock.patch.object(app, "_bring_to_front") as front:
        app._poll_instance_server()
        check(front.called and of.call_args.args[0] == c and app._cd_queue == [c] and app.playlist == [a],
              "file from a second start is played, window comes forward, playlist untouched")
        srv2.take.return_value = [b]
        n = of.call_count
        app._poll_instance_server()
        check(app._cd_queue == [c, b] and of.call_count == n and app.playlist == [a],
              "several files opened at once: first plays, the rest wait their turn")
    app._resume_before_files = {"path": a, "pos": 42.0}
    check(app._resume_state() == {"path": a, "pos": 42.0},
          "a file from outside does not replace the saved playlist position")
    app.play_index(0)
app._cd_queue = None
app._queue_kind = None

# ---------------------------------------------------------------- hide playlist keeps the width
app._mini = False
app._pl_hidden = False
app.root.winfo_width.return_value = 610
app.root.winfo_height.return_value = 800
app._main_frame.winfo_reqwidth.return_value = 660     # wider than the window
app._main_frame.winfo_reqheight.return_value = 380
app.toggle_playlist()
check(app.root.geometry.call_args.args == ("610x380",) and app.root.minsize.call_args.args[0] == 610,
      f"hiding the playlist keeps the width {app.root.geometry.call_args}")
app._main_frame.winfo_reqheight.return_value = 600
app.toggle_playlist()
check(app.root.geometry.call_args.args == ("660x800",),
      f"showing it again: wide enough for the playlist buttons {app.root.geometry.call_args}")
# narrowed while hidden -> showing the playlist widens just enough for its buttons
app._pl_hidden = False
app.root.winfo_width.return_value = 600
app._main_frame.winfo_reqwidth.return_value = 560
app._main_frame.winfo_reqheight.return_value = 380
app.toggle_playlist()                        # hide
check(app.root.minsize.call_args.args[0] == 560, "hidden: still as narrow as the buttons allow")
app.root.winfo_width.return_value = 470      # user narrows the window further
app._main_frame.winfo_reqwidth.return_value = 470
app.toggle_playlist()                        # show: buttons need 560 again
app._main_frame.winfo_reqwidth.return_value = 560
app._main_frame.winfo_reqheight.return_value = 600
app._fit_full_window(width=470, height=800)
check(app.root.geometry.call_args.args[0].startswith("560x") and app.root.minsize.call_args.args[0] == 560,
      f"shown again: window widens to fit the playlist buttons {app.root.geometry.call_args}")
print("ALL PASS" if ok else "SOME FAILED")
