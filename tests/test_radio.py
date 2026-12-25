"""Internet radio: station links, song titles from the stream, stations
outside the playlist, live behaviour (no seeking, pause = stop,
reconnect) and the saved station list."""
import io, os, sys, json, tempfile
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import xzn

ok = True
def check(c, m):
    global ok; ok &= bool(c); print(("PASS " if c else "FAIL ") + m)

check(xzn.is_stream_url("http://x/y") and xzn.is_stream_url("HTTPS://x") and not xzn.is_stream_url("/music/a.mp3")
      and not xzn.is_stream_url(None), "stream addresses are recognised")
pls = "[playlist]\nNumberOfEntries=2\nFile1=http://a.example/live\nTitle1=A\nFile2=https://b.example/live\n"
m3u = "#EXTM3U\n#EXTINF:-1,Station\nhttp://c.example/stream\n\nnot a url\n"
check(xzn.stream_urls_in(pls) == ["http://a.example/live", "https://b.example/live"]
      and xzn.stream_urls_in(m3u) == ["http://c.example/stream"], "station links (.pls / .m3u) are followed")

check(xzn.clean_pasted("  http://a.fm/live\r\n") == "http://a.fm/live"
      and xzn.clean_pasted("My\tStation\n Name ") == "My Station Name" and xzn.clean_pasted(None) == "",
      "pasted text loses line breaks and stray spaces (one-line fields)")
e = mock.MagicMock()
e.clipboard_get.return_value = "http://b.fm/s\r\n"
e.selection_present.return_value = False
r = xzn._entry_paste(mock.MagicMock(widget=e))
check(r == "break" and e.insert.call_args.args == ("insert", "http://b.fm/s"),
      "pasting puts in the cleaned text only (Tk's own paste is skipped)")

# Windows: frameless windows become normal windows owned by XZN (keyboard!)
import ctypes
calls = {}
user32 = mock.MagicMock()
user32.GetWindowLongPtrW.return_value = 0x80 | 0x100          # tool window + something else
user32.SetWindowLongPtrW.side_effect = lambda h, idx, v: calls.setdefault(idx, (h, v))
fake_windll = mock.MagicMock(user32=user32)
with mock.patch.object(ctypes, "windll", fake_windll, create=True), \
        mock.patch.object(xzn, "_win_hwnd", side_effect=lambda w: {"tool": 111, "main": 222}[w]):
    xzn._win_owned_window("tool", "main")
check(calls.get(-8) == (111, 222), "Windows: the window gets the XZN window as its owner (no taskbar button)")
check(calls.get(-20) == (111, 0x100), "Windows: no longer a tool window, so it takes the keyboard")
check(user32.SetWindowPos.called, "Windows: the change is applied right away")

# song titles are taken out of the stream, the sound stays clean
audio = bytes(range(256)) * 4                      # 1024 bytes of "audio"
def block(title):
    meta = f"StreamTitle='{title}';".encode()
    meta += b"\0" * ((-len(meta)) % 16)
    return bytes([len(meta) // 16]) + meta
raw = audio[:512] + block("Artist - It's a Song") + audio[512:1024] + b"\0" + audio[:256]
rs = xzn.RadioStream.__new__(xzn.RadioStream)
io.RawIOBase.__init__(rs)
titles = []
rs.on_title, rs.title, rs.metaint, rs.left = titles.append, "", 512, 512
rs.resp = io.BufferedReader(io.BytesIO(raw))
got = b""
while True:
    buf = bytearray(300)
    n = rs.readinto(buf)
    if not n:
        break
    got += bytes(buf[:n])
check(got == audio + audio[:256], "the sound arrives without the title blocks in it")
check(titles == ["Artist - It's a Song"], "the song title is read (apostrophes too)")

# stations, settings
check(len(xzn.DEFAULT_STATIONS) >= 3 and all(xzn.is_stream_url(s["url"]) for s in xzn.DEFAULT_STATIONS),
      "XZN comes with a few stations")
path = os.path.join(tempfile.mkdtemp(), "s.json")
with mock.patch.object(xzn, "SETTINGS_PATH", path):
    check(xzn.load_settings()["radio_stations"] == xzn.DEFAULT_STATIONS, "first start: the stations that come with XZN")
    xzn.save_settings({"radio_stations": [{"name": "Mine", "url": "http://m.example/s"}]})
    check(xzn.load_settings()["radio_stations"] == [{"name": "Mine", "url": "http://m.example/s"}],
          "own stations are saved")
    xzn.save_settings({"radio_stations": []})
    check(xzn.load_settings()["radio_stations"] == [], "all stations removed stays removed")
    json.dump({"radio_stations": [{"name": "Bad", "url": "file:///etc/passwd"}, 5]}, open(path, "w"))
    check(xzn.load_settings()["radio_stations"] == [], "broken entries are ignored")

# the player: live streams can't be seeked
pl = xzn.Player.__new__(xzn.Player)
pl.current_path, pl.state, pl.duration, pl._pending_seek = "http://x/s", "playing", 0.0, None
pl.seek(30)
check(pl._pending_seek is None, "no seeking in a live stream")

xzn.ensure_sample_track = lambda: None
with mock.patch.object(xzn.Player, "start"):
    app = xzn.App()
app.playlist[:] = ["/music/a.mp3"]
app._radio_stations[:] = [{"name": "One FM", "url": "http://one.example/s"},
                          {"name": "Two FM", "url": "http://two.example/s"}]
with mock.patch.object(app.player, "open_file") as of:
    app.play_radio(1)
    check(of.call_args.args[0] == "http://two.example/s" and app._queue_kind == "radio"
          and app.playlist == ["/music/a.mp3"] and app.current_index == -1,
          "a station plays outside the playlist")
    check(app.radio_playing_index() == 1 and app._provide_next() is None,
          "nothing is queued after a station")
    app.player.current_path = "http://two.example/s"
    app._on_stream_title("Band - Tune")
    check(app.player.title_text == "Two FM — Band - Tune" and app._marquee_text() == "[RADIO] Two FM — Band - Tune",
          "the song on air shows up in the display")
    app._on_live_meta({"live": True, "format": "mp3", "audio": ("mp3float", 44100, 2), "stream_title": "X - Y"})
    check(any(c.kwargs.get("text") == "LIVE" for c in app.dur_lbl.config.call_args_list),
          "length shows LIVE")
    app.next_track()
    check(of.call_args.args[0] == "http://one.example/s", "next = next station (round and round)")
    with mock.patch.object(app.player, "position", return_value=60.0):
        app.prev_track()
    check(of.call_args.args[0] == "http://two.example/s", "previous = previous station, also after a minute")
    app.next_track()
    app.player.state = "playing"
    with mock.patch.object(app, "stop_play") as sp, mock.patch.object(app.player, "pause") as pa:
        app.toggle_play()
    check(sp.called and not pa.called, "pause on the radio stops it (play again = live)")
    with mock.patch.object(app.root, "after") as af:
        app._radio_retry = 0
        app._on_ended()
        check(af.called and app._radio_retry == 1, "stream broke off: XZN reconnects")
        app._radio_retry = 5
        af.reset_mock()
        app._on_ended()
        check(not af.called, "gives up after 5 tries")
    app._radio_stations.append({"name": "Three FM", "url": "http://three.example/s"})
    with mock.patch.object(app, "_persist_settings") as ps:
        app.radio_stations_changed()
    check(app._cd_queue[-1] == "http://three.example/s" and app._cd_queue[app._cd_pos] == "http://one.example/s"
          and ps.called, "new station joins the list, the one on air keeps playing")
    app.play_index(0)
    check(app._queue_kind is None and app.radio_playing_index() == -1, "double-click in the playlist: back to it")
print("ALL PASS" if ok else "SOME FAILED")
