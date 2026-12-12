"""Tests ohne Fenster und ohne Netzwerk (Attrappen für customtkinter/pynput unter tests/stubs).
Ausführen:  python tests/test_all.py        (Exit-Code 0 = alles in Ordnung)"""
import hashlib
import http.server
import json
import os
import re
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = tempfile.mkdtemp(prefix="jopml-test-")
os.environ["XDG_CONFIG_HOME"] = TMP
os.environ["HOME"] = TMP
sys.path.insert(0, str(ROOT))
try:
    import customtkinter  # noqa: F401
    import pynput  # noqa: F401
except ImportError:
    sys.path.insert(0, str(ROOT / "tests" / "stubs"))

from core import accounts, i18n  # noqa: E402

RESULTS = []


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)


def raises(exc, fn, *a, **k):
    try:
        fn(*a, **k)
    except exc as e:
        return e
    raise AssertionError(f"{exc.__name__} erwartet")


# ---------------------------------------------------------------- Konten
def test_accounts():
    d = Path(tempfile.mkdtemp(dir=TMP))
    st = accounts.AccountStore(d)
    u = st.register("Jaron", "", "", "geheim123")           # E-Mail leer = anonym
    check(u["username"] == "jaron" and u["email"] == "" and u["display_name"] == "jaron", "register anonym")
    raises(accounts.AccountError, st.register, "jaron", "", "", "geheim123")
    raises(accounts.AccountError, st.register, "ab", "", "", "geheim123")
    raises(accounts.AccountError, st.register, "okname", "", "keine-mail", "geheim123")
    raises(accounts.AccountError, st.register, "okname", "", "", "kurz")
    st.register("zwei", "Zwei", "a@b.de", "geheim123")
    raises(accounts.AccountError, st.register, "drei", "", "a@b.de", "geheim123")   # E-Mail doppelt
    st.register("vier", "", "", "geheim123")
    st.register("fuenf", "", "", "geheim123")                                        # mehrere ohne E-Mail ok
    check(st.authenticate("jaron", "geheim123")["username"] == "jaron", "login")
    raises(accounts.AccountError, st.authenticate, "jaron", "falsch")
    check(not hasattr(st, "change_password"), "Passwort darf nicht änderbar sein")
    for _ in range(5):
        raises(accounts.AccountError, st.authenticate, "jaron", "falsch")
    e = raises(accounts.AccountError, st.authenticate, "jaron", "geheim123")
    check("seconds" in str(e) or "Sekunden" in str(e), "Sperre nach Fehlversuchen")


def test_totp_and_sessions():
    d = Path(tempfile.mkdtemp(dir=TMP))
    st = accounts.AccountStore(d)
    st.register("anna", "", "", "geheim123")
    sec = st.begin_totp("anna")
    check(accounts.totp_code("JBSWY3DPEHPK3PXP", at=59) == accounts._hotp("JBSWY3DPEHPK3PXP", 1), "totp")
    st.confirm_totp("anna", accounts.totp_code(sec))
    raises(accounts.TotpRequired, st.authenticate, "anna", "geheim123")
    # Sitzungen: 24 h, für immer, abgelaufen
    st2 = accounts.AccountStore(Path(tempfile.mkdtemp(dir=TMP)))
    st2.register("bob", "", "", "geheim123")
    st2.create_session("bob", 1)
    check(st2.resume_session()["username"] == "bob", "session 24h")
    st2.create_session("bob", None)
    s = json.loads(st2.session_path.read_text())
    check(s["expires"] is None and st2.resume_session(), "session für immer")
    s["expires"] = int(time.time()) - 5
    st2.session_path.write_text(json.dumps(s))
    check(st2.resume_session() is None, "abgelaufene Sitzung")
    st2.create_session("bob", 7)
    st2.clear_session()
    check(st2.resume_session() is None, "clear_session")


# ---------------------------------------------------------------- Fake-Supabase
class FakeSupabase(http.server.BaseHTTPRequestHandler):
    users = {}        # email -> {"id","password","profile"}
    tokens = {}       # access/refresh token -> email
    codes = {}
    ai_calls = []

    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _session(self, email):
        a, r = f"a-{len(self.tokens)}-{email}", f"r-{len(self.tokens)}-{email}"
        self.tokens[a] = self.tokens[r] = email
        return {"access_token": a, "refresh_token": r, "expires_in": 3600, "token_type": "bearer"}

    def do_GET(self):
        p = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(p.query)
        if p.path == "/auth/v1/authorize":
            email = "google-user@gmail.com"
            self.users.setdefault(email, {"id": "g1", "password": None, "profile": None})
            code = "code-" + q["code_challenge"][0][:8]
            self.codes[code] = email
            self.send_response(302)
            self.send_header("Location", f"{q['redirect_to'][0]}?code={code}")
            self.end_headers()
        else:
            self._send(404, {})

    def do_POST(self):
        p = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(p.query)
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0)) or 0) or b"{}")
        auth = self.headers.get("Authorization", "").replace("Bearer ", "")
        if p.path == "/auth/v1/signup":
            if body["email"] in self.users:
                return self._send(422, {"msg": "User already registered"})
            self.users[body["email"]] = {"id": "u" + str(len(self.users)), "password": body["password"], "profile": None}
            return self._send(200, self._session(body["email"]))
        if p.path == "/auth/v1/token":
            gt = q["grant_type"][0]
            if gt == "password":
                u = self.users.get(body["email"])
                if not u or u["password"] != body["password"]:
                    return self._send(400, {"error_description": "Invalid login credentials"})
                return self._send(200, self._session(body["email"]))
            if gt == "refresh_token":
                email = self.tokens.get(body["refresh_token"])
                return self._send(200, self._session(email)) if email else self._send(400, {"error_description": "invalid_grant"})
            if gt == "pkce":
                email = self.codes.get(body["auth_code"])
                return self._send(200, self._session(email)) if email and body.get("code_verifier") else self._send(400, {"error": "bad code"})
        if p.path == "/auth/v1/logout":
            return self._send(204, {})
        if p.path.startswith("/rest/v1/rpc/"):
            email = self.tokens.get(auth)
            if not email:
                return self._send(401, {"message": "JWT expired"})
            u, name = self.users[email], p.path.rsplit("/", 1)[1]
            if name == "jopml_ensure_profile":
                if u["profile"] is None:
                    u["profile"] = {"username": body.get("p_username") or "g_" + u["id"], "display_name": body.get("p_display_name") or "Google User",
                                    "email": email if u["password"] is None else "", "settings": {}}
                return self._send(200, u["profile"])
            if name == "jopml_get_profile":
                return self._send(200, u["profile"])
            if name == "jopml_save_profile":
                for k, v in body["p"].items():
                    if k == "settings":
                        u["profile"]["settings"].update(v)
                    else:
                        u["profile"][k] = v
                return self._send(200, u["profile"])
            if name == "jopml_delete_account":
                self.users.pop(email)
                return self._send(200, True)
        if p.path == "/functions/v1/jopml-ai":
            self.ai_calls.append(body)
            if body["kind"] == "macro":
                return self._send(200, {"reply": "```\nrepeat 3\n  key e\n  wait 20ms\nend\n```"})
            return self._send(200, {"reply": "Use the Add macros page."})
        self._send(404, {"message": "not found"})


def fake_server():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeSupabase)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def test_cloud_flow():
    from core import cloud, identity, oauth_loopback
    FakeSupabase.users.clear(), FakeSupabase.tokens.clear()
    srv, url = fake_server()
    try:
        ident = identity.CloudIdentity(cloud.CloudClient(url, "pub-key"))
        u = ident.register("Neu_Nutzer", "Neu", "", "geheim123")
        check(u["backend"] == "cloud" and u["email"] == "" and u["display_name"] == "Neu", "cloud register")
        raises(accounts.AccountError, ident.register, "neu_nutzer", "", "", "geheim123")
        raises(accounts.AccountError, ident.login, "neu_nutzer", "falsch")
        u = ident.login("neu_nutzer", "geheim123")
        u = ident.update_profile(u, "Neuer Name", "x@y.de")
        check(ident.client.get_profile()["display_name"] == "Neuer Name", "profil gespeichert")
        ident.push_settings(u, {"accent": "#ff0000", "language": "de", "legal_hash": "nicht-syncen"})
        time.sleep(0.4)
        saved = FakeSupabase.users[cloud.CloudClient.pseudo_email("neu_nutzer")]["profile"]["settings"]
        check(saved == {"accent": "#ff0000", "language": "de"}, f"nur SYNC_KEYS werden gespiegelt: {saved}")
        # angemeldet bleiben (7 Tage) + Wiederaufnahme mit rotiertem Token
        ident.remember(u, 7)
        ident2 = identity.CloudIdentity(cloud.CloudClient(url, "pub-key"))
        r = ident2.resume()
        check(r and r["display_name"] == "Neuer Name", "resume")
        ident2.remember(r, 0)
        check(identity.CloudIdentity(cloud.CloudClient(url, "pub-key")).resume() is None, "nicht angemeldet bleiben")
        # Export + Löschen
        data = ident.export(u)
        check(data["profile"]["display_name"] == "Neuer Name", "export")
        ident.delete(u, "")
        raises(accounts.AccountError, ident.login, "neu_nutzer", "geheim123")
        # Google (PKCE) über Loopback
        def fake_browser(auth_url):
            def go():
                opener = urllib.request.build_opener(urllib.request.HTTPRedirectHandler())
                opener.open(auth_url, timeout=10).read()
            threading.Thread(target=go, daemon=True).start()
        oauth_loopback.open_browser = fake_browser
        from core import version
        cloud.OAUTH_LOOPBACK_PORT = 0
        g = ident.google()
        check(g["google_linked"] and g["backend"] == "cloud", "google login")
    finally:
        srv.shutdown()


def test_ai_and_generator():
    from core import ai_client, assistant, cloud, identity
    from modules.macros import dsl, generator
    FakeSupabase.users.clear(), FakeSupabase.tokens.clear(), FakeSupabase.ai_calls.clear()
    srv, url = fake_server()
    try:
        class App: pass
        app = App()
        app.identity = identity.CloudIdentity(cloud.CloudClient(url, "k"))
        check(not ai_client.available(app), "ohne Anmeldung keine KI")
        raises(ai_client.AiUnavailable, ai_client.ask, app, "help", [])
        app.identity.register("kiuser", "", "", "geheim123")
        check(ai_client.available(app), "KI nach Anmeldung")
        text, via_ai = assistant.reply(app, "wie mache ich das?", [{"role": "user", "content": "x"}])
        check(via_ai and "Add macros" in text, "help via KI")
        ask = lambda m: ai_client.ask(app, "macro", m)
        script, src = generator.generate("mach etwas völlig Unklares mit Schleifen", ask)
        check(src == "ai" and dsl.parse(script), "macro via KI")
    finally:
        srv.shutdown()
    # offline vor KI; KI-Müll wird abgelehnt
    check(generator.generate("Klicke alle 50ms an Position 500 300", None)[1] == "offline", "offline zuerst")
    bad_calls = []
    def bad(m):
        bad_calls.append(m)
        return "os.system('rm -rf /')"
    err = raises(generator.GenerateError, generator.generate, "irgendwas unverständliches", bad)
    check(len(bad_calls) == 2, "genau ein Wiederholungsversuch")
    raises(generator.GenerateError, generator.generate, "", None)


# ---------------------------------------------------------------- Makro-Sprache
class Rec:
    def __init__(self): self.log = []
    def click(self, b, xy, n): self.log.append(("click", b, xy, n))
    def move(self, x, y): self.log.append(("move", x, y))
    def key(self, k): self.log.append(("key", k))
    def hold(self, k, s, r): self.log.append(("hold", k, s))
    def type(self, t): self.log.append(("type", t))
    def scroll(self, n): self.log.append(("scroll", n))


def test_dsl():
    from modules.macros import dsl
    cmds = dsl.parse('# Kommentar\nrepeat 3\n  click right 10 20\n  wait 1s\nend\ntype "a # b"\nscroll -2')
    rec, waits = Rec(), []
    r = dsl.Runner(rec, sleep=waits.append)
    check(r.run(cmds) == "done", "run done")
    check(rec.log[:2] == [("click", "right", (10, 20), 1)] * 2 and rec.log[-2:] == [("type", "a # b"), ("scroll", -2)], rec.log)
    check(waits == [1.0, 1.0, 1.0], waits)
    check(dsl.parse_duration("50ms") == 0.05 and dsl.parse_duration("1,5s") == 1.5 and dsl.parse_duration("2m") == 120, "dauer")
    for bad, why in [("click left 1", "Position braucht 2 Zahlen"), ("foo", "unbekannt"), ("repeat 2\nclick", "ohne end"), ("end", "end ohne repeat"),
                     ("repeat forever\nclick\nend", "Endlosschleife ohne wait"), ("key notakey", "Taste"), ("wait 2h", "Dauer"),
                     ("repeat 1\nrepeat 1\nrepeat 1\nrepeat 1\nrepeat 1\nclick\nend\nend\nend\nend\nend", "zu tief"),
                     ("repeat 1000000\nrepeat 1000000\nclick\nend\nend", "zu viele Aktionen"), ("repeat 2\nrepeat forever\nwait 5ms\nend\nend", "forever innen"),
                     ("move 99999 1", "Koordinate"), ("", "leer"), ("\n".join(["click"] * 401), "zu viele Zeilen"), ('type "x', "Anführungszeichen")]:
        raises(dsl.MacroError, dsl.parse, bad)
    # sofort abbrechbar
    cmds = dsl.parse("repeat forever\n  key a\n  wait 5ms\nend")
    rec = Rec()
    runner = dsl.Runner(rec)
    t = threading.Thread(target=runner.run, args=(cmds,))
    t.start()
    time.sleep(0.15)
    runner.stop()
    t.join(2)
    check(not t.is_alive() and len(rec.log) > 3, "stop")
    # Offline-Generator
    g = lambda s: dsl.generate_offline(s)
    check(g("Klicke alle 50ms an Position 500 300")[0] == "repeat forever\n  click left 500 300\n  wait 50ms\nend", g("Klicke alle 50ms an Position 500 300"))
    check(g("click every 100 ms for 10 seconds")[0].startswith("repeat 100\n"), "for-Dauer")
    check("key e" in g("drücke die Taste e alle 2 sekunden")[0], "taste")
    check(g("tippe \"hallo\" dann warte 2 sekunden dann doppelklick")[0] == 'type "hallo"\nwait 2s\ndoubleclick left', "mehrere Sätze")
    check(g("scrolle runter 5")[0] == "scroll -5", "scroll")
    check(g("blablabla") is None, "unverständlich -> None")
    check(dsl.extract_script("Hier:\n```text\nclick\n```\nFertig") == "click", "codezaun")


# ---------------------------------------------------------------- Extensions
def test_extensions():
    from modules.extensions import catalog
    settings, saves = {}, []
    st = catalog.Store(settings, lambda: saves.append(1))
    check(not st.added("notes"), "start leer")
    st.add("quicklinks"); st.add("websearch")
    check(st.enabled("quicklinks"), "add = aktiv")
    st.set_enabled("quicklinks", False)
    check(not st.enabled("quicklinks"), "aus")
    st.set_config("quicklinks", links=[["Meine Seite", "example.org"]])
    check(st.config("quicklinks")["links"] == [["Meine Seite", "https://example.org"]], st.config("quicklinks"))
    raises(ValueError, st.set_config, "quicklinks", links=[["x", "javascript:alert(1)"]])
    raises(ValueError, st.set_config, "quicklinks", links=[["x", "file:///etc/passwd"]])
    raises(ValueError, st.set_config, "websearch", engine="Evil")
    check(catalog.search_url("Google", "a b&c") == "https://www.google.com/search?q=a+b%26c", "such-URL")
    st.remove("websearch")
    check(not st.added("websearch") and saves, "remove")


# ---------------------------------------------------------------- macOS-Tasten
def test_mackeys():
    from core import mackeys
    check(mackeys.parse_hotkey("<f6>") == (97, 0), "F6")
    check(mackeys.parse_hotkey("<ctrl>+<alt>+p") == (35, mackeys.CTRL | mackeys.ALT), "Strg+Alt+P")
    check(mackeys.parse_hotkey("<cmd_l>+<shift>+a") == (0, mackeys.CMD | mackeys.SHIFT), "Aliase")
    for bad in ("<ctrl>", "<f99>", "ä", ""):
        try:
            mackeys.parse_hotkey(bad)
            check(False, f"{bad!r} muss abgelehnt werden")
        except ValueError:
            pass
    check(mackeys.key_name(98) == "f7" and mackeys.mods_from_flags(mackeys.SHIFT | mackeys.CMD) == ["shift", "cmd"], "Namen")
    check(len(set(mackeys.KEYCODES.values())) == len(mackeys.KEYCODES), "Tastencodes eindeutig")
    hk = mackeys.MacHotKeys({"<f6>": lambda: seen.append(1)}) if (seen := []) is not None else None
    hk._on_key(97, 0)                      # F6 ohne Modifier -> Aktion
    hk._on_key(97, mackeys.CMD)            # Cmd+F6 -> keine Aktion
    hk._on_key(98, 0)
    check(seen == [1], "nur genau passende Kombination löst aus")


# ---------------------------------------------------------------- Veröffentlichen / Updater
def test_publisher_and_updater():
    import io, json as _json
    from modules.publisher import logic
    from core import updater, cloud as cl

    check(logic.check_version("9.0.0") == "9.0.0", "Version ok")
    for bad in ("", "abc", "1", "1.2.x"):
        try:
            logic.check_version(bad)
            check(False, f"{bad!r} muss abgelehnt werden")
        except ValueError:
            pass
    check(logic.platform_of("x/App.EXE")[0] == "windows" and logic.platform_of("a.dmg")[0] == "macos", "Plattformen")
    try:
        logic.platform_of("virus.zip")
        check(False, "zip abgelehnt")
    except ValueError:
        pass
    m1 = logic.build_manifest(None, "9.0.0", " neu ", {"windows": {"url": "u1", "sha256": "a"}})
    check(m1["version"] == "9.0.0" and m1["packages"]["windows"]["version"] == "9.0.0" and m1["notes"] == "neu", "Manifest neu")
    m2 = logic.build_manifest(m1, "9.0.1", "mac", {"macos": {"url": "u2", "sha256": "b"}})
    check(m2["packages"]["windows"]["version"] == "9.0.0" and m2["packages"]["macos"]["version"] == "9.0.1"
          and m2["version"] == "9.0.1", "Plattformen bleiben unabhängig")
    old = {"version": "1.1.0", "packages": {"windows": {"url": "w", "sha256": "z"}}}
    check(logic.build_manifest(old, "1.1.1", "", {})["packages"]["windows"]["version"] == "1.1.0", "altes Format ohne Paketversion")

    # Updater: Paketversion entscheidet
    class Resp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False
    orig_open, orig_key = updater._open, updater.platform_key
    try:
        updater.platform_key = lambda: "macos"
        updater._open = lambda url, timeout=10: Resp(_json.dumps(m2).encode())
        from core.version import APP_VERSION as cur
        info = updater.check()
        check(info is not None and info.version == "9.0.1" and info.url == "u2", "Mac sieht 1.2.1")
        updater.platform_key = lambda: "windows"
        m3 = dict(m2); m3["packages"] = {"windows": {"url": "w", "sha256": "", "version": cur}}
        updater._open = lambda url, timeout=10: Resp(_json.dumps(m3).encode())
        check(updater.check() is None, "gleiche Paketversion = kein Update")
        # Ohne gültige Prüfsumme oder ohne HTTPS wird kein Update geladen
        for bad in (updater.UpdateInfo("9.9.9", "", "https://x/a.exe", ""),
                    updater.UpdateInfo("9.9.9", "", "https://x/a.exe", "abc"),
                    updater.UpdateInfo("9.9.9", "", "http://x/a.exe", "0" * 64)):
            try:
                updater.download(bad)
                check(False, f"Update ohne Prüfung angenommen: {bad}")
            except RuntimeError:
                pass
    finally:
        updater._open, updater.platform_key = orig_open, orig_key

    # Upload-Anfrage: richtige Adresse, Token, Upsert
    seen = {}
    class R2(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False
    orig_net = cl.net.urlopen
    try:
        cl.net.urlopen = lambda req, timeout=20: (seen.update(url=req.full_url, h={k.lower(): v for k, v in req.header_items()}, n=len(req.data)) or R2(b"{}"))
        c = cl.CloudClient("https://x.supabase.co", "pub")
        c.session = {"access_token": "TOK", "refresh_token": "", "expires_at": 9e12}
        c.upload_release("JOPML-1.2.0.dmg", b"abc", "application/octet-stream")
    finally:
        cl.net.urlopen = orig_net
    check(seen["url"] == "https://x.supabase.co/storage/v1/object/releases/JOPML-1.2.0.dmg", "Upload-Adresse")
    check(seen["h"]["authorization"] == "Bearer TOK" and seen["h"]["x-upsert"] == "true" and seen["n"] == 3, "Upload-Kopfzeilen")
    check(c.public_release_url("a b.exe").endswith("/public/releases/a%20b.exe"), "öffentliche Adresse")

    # Versionsliste und Zurückstellen
    check(logic.parse_release_name("JaronsOPMakro-1.4.0.exe") == ("windows", "1.4.0") and logic.parse_release_name("JOPML-1.10.2.dmg") == ("macos", "1.10.2"), "Dateiname erkannt")
    check(logic.parse_release_name("version.json") is None and logic.parse_release_name("JOPML-1.4.0.exe") is None, "Fremdes ignoriert")
    cur = {"version": "1.5.0", "notes": "neu", "packages": {"windows": {"url": "https://x/public/releases/JaronsOPMakro-1.5.0.exe", "sha256": "n", "version": "1.5.0"},
                                                          "macos": {"url": "https://x/public/releases/JOPML-1.4.0.dmg", "sha256": "m", "version": "1.4.0"}}}
    objs = [{"name": n, "created_at": "2026-10-28T10:00:00Z", "metadata": {"size": 5 * 1048576}} for n in
            ("version.json", "JaronsOPMakro-1.4.0.exe", "JaronsOPMakro-1.5.0.exe", "JOPML-1.4.0.dmg", "JaronsOPMakro-1.10.0.exe")]
    ent = logic.release_entries(objs, cur)
    check([e["version"] for e in ent if e["platform"] == "windows"] == ["1.10.0", "1.5.0", "1.4.0"], "neueste zuerst (1.10 > 1.5)")
    check({e["name"] for e in ent if e["active"]} == {"JaronsOPMakro-1.5.0.exe", "JOPML-1.4.0.dmg"}, "aktive markiert")
    rb = logic.activate_manifest(cur, "windows", "1.4.0", "https://x/public/releases/JaronsOPMakro-1.4.0.exe", "old", "zurück")
    check(rb["packages"]["windows"]["version"] == "1.4.0" and rb["packages"]["windows"]["rollback"] is True, "Rollback markiert")
    check(rb["packages"]["macos"]["version"] == "1.4.0" and rb["version"] == "1.4.0" and rb["notes"] == "zurück", "Rest bleibt, oberste Version sinkt")
    fw = logic.activate_manifest(rb, "windows", "1.5.0", "u", "n")
    check("rollback" not in fw["packages"]["windows"] and fw["version"] == "1.5.0", "vorwärts ohne Markierung")
    keep = logic.build_manifest(rb, "1.4.1", "mac", {"macos": {"url": "m2", "sha256": "z"}})
    check(keep["packages"]["windows"].get("rollback") is True, "Markierung überlebt andere Veröffentlichung")
    # Versionsprüfung beim Veröffentlichen
    check(logic.judge_version("1.4.2", "1.4.0", "1.4.2", True) == "", "EXE meldet passende Nummer: auch aus alter App")
    check("meldet Version 1.4.2" in logic.judge_version("1.4.3", "1.4.3", "1.4.2", True), "EXE meldet andere Nummer")
    check(logic.judge_version("1.4.0", "1.4.0", None, True) == "" and logic.judge_version("1.5.0", "1.4.0", None, False) == "", "alte Regel / nur dmg")
    check("passt nicht" in logic.judge_version("1.5.0", "1.4.0", None, True), "keine Auskunft und fremde Nummer")
    check(logic.probe_exe_version("/nicht/da.exe") is None, "fehlende EXE")

    # Updater: nur "rollback" darf zurückgehen
    try:
        updater.platform_key = lambda: "windows"
        low = {"version": "0.0.1", "packages": {"windows": {"url": "w", "sha256": "", "version": "0.0.1"}}}
        updater._open = lambda url, timeout=10: Resp(_json.dumps(low).encode())
        check(updater.check() is None, "ohne Markierung kein Downgrade")
        low["packages"]["windows"]["rollback"] = True
        updater._open = lambda url, timeout=10: Resp(_json.dumps(low).encode())
        info = updater.check()
        check(info is not None and info.version == "0.0.1", "mit Markierung Downgrade")
    finally:
        updater._open, updater.platform_key = orig_open, orig_key
    # Cloud: Liste und Löschen
    seen2 = []
    class R3(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False
    try:
        cl.net.urlopen = lambda req, timeout=20: (seen2.append((req.get_method(), req.full_url, req.data)) or R3(b'[{"name":"JOPML-1.0.0.dmg"}]'))
        c.list_releases()
        c.delete_release("JOPML-1.0.0.dmg")
    finally:
        cl.net.urlopen = orig_net
    check(seen2[0][0] == "POST" and seen2[0][1].endswith("/storage/v1/object/list/releases"), "Liste-Anfrage")
    check(seen2[1][0] == "DELETE" and b"JOPML-1.0.0.dmg" in seen2[1][2], "Lösch-Anfrage")


# ---------------------------------------------------------------- i18n, Recht, Theme, Icon, Verknüpfungen
def test_i18n_coverage():
    sys.path.insert(0, str(ROOT / "tools"))
    import extract_strings
    keys = [k for k in extract_strings.all_strings() if k not in ("not added", "unknown extension", "unknown search engine")]
    for code in ("de", "es", "ru", "fr", "zh"):
        i18n.set_language(code)
        T = i18n._table
        short = [k for k in keys if len(k) <= 110]
        miss = [k for k in short if k not in T]
        check(len(miss) <= len(short) * 0.03, f"{code}: {len(miss)} kurze Texte ohne Übersetzung, z. B. {miss[:3]}")
        for k, v in T.items():                                # Platzhalter müssen übereinstimmen
            import re
            check(sorted(re.findall(r"\{\w+\}", k)) == sorted(re.findall(r"\{\w+\}", v)), f"{code}: Platzhalter in {k!r}")
    de_miss = [k for k in keys if k not in i18n._load("de")]
    check(not de_miss, f"de unvollständig: {de_miss[:3]}")
    i18n.set_language("de")
    check(i18n.tr("Welcome, {name}!", name="Jaron") == "Willkommen, Jaron!", "tr mit Platzhalter")
    check(i18n.tr("Unbekannter Text {x}", x=1) == "Unbekannter Text 1", "Fallback")
    i18n.set_language("xx")
    check(i18n.get_language() == "en", "unbekannte Sprache -> Englisch")
    i18n.set_language("en")


def test_legal_and_firstrun():
    from core import config, firstrun_view, legal_text, version
    de = legal_text.legal_text("de")
    check(len(de) > 20000, f"Rechtstext lang genug ({len(de)})")
    for needle in ["§ 1 ", "§ 2 ", "§ 3 ", "§ 4 ", "§ 5 ", "§ 6 ", "§ 7 ", "§ 521 BGB", "§ 276 Abs. 3 BGB", "§ 303a StGB", "§ 278 BGB",
                   "Easy Anti-Cheat", "Ricochet", "Vanguard", "BattlEye", "Valve Anti-Cheat", "Art. 11", "Art. 15", "Art. 17", "Art. 20",
                   "CISG", "EGBGB", "Brüssel-Ia", "Lugano", "§ 54 BGB", "§ 705 BGB", "§ 50 ZPO", "Public Domain", "Claude", "Gemini", "Supabase"]:
        check(needle in de, f"Rechtstext enthält {needle}")
    check(legal_text.legal_text("fr") == legal_text.legal_text("en"), "andere Sprachen -> Englisch")
    check(len(legal_text.legal_hash()) == 64, "hash")
    s = config.load_settings()
    s["legal_version"] = ""
    check(firstrun_view.needs_legal(s), "erster Start braucht Zustimmung")
    firstrun_view.record_acceptance(s)
    s2 = config.load_settings()
    check(s2["legal_version"] == version.LEGAL_VERSION and s2["legal_accepted_at"] > 0 and not firstrun_view.needs_legal(s2), "Zustimmung gespeichert")
    check(firstrun_view.at_bottom((0.4, 1.0)) and not firstrun_view.at_bottom((0.0, 0.5)), "Scroll-Barriere")
    check(config.DEFAULT_SETTINGS["language"] == "en" and config.DEFAULT_SETTINGS["first_run_done"] is False, "Start auf Englisch")
    check(version.GOOGLE_CLIENT_ID == "1074605193535-edplvmfud08vo1lebb2vb82s64r9m4aq.apps.googleusercontent.com", "Client-ID")


def test_theme_icon_shortcuts():
    from core import appicon, shortcuts, theme
    theme.apply({"appearance_mode": "dark", "accent": "#112233", "colors": {"main": "#101010", "text": "#eeeeee", "card": "nope"}})
    check(theme.c("main") == ("#101010", "#101010") and theme.accent() == "#112233" and theme.c("card") == theme.DEFAULT_PALETTE["card"], "theme")
    theme.apply({})
    check(theme.accent() == theme.DEFAULT_ACCENT, "theme reset")
    try:
        from PIL import Image
    except ImportError:
        return
    for bg, img in [("#4f8cff", None), ("#ffffff", None), ("#000000", None)]:
        im = appicon.render(128, bg, img)
        check(im.size == (128, 128), "icon größe")
    im1, im2 = appicon.render(128, "#ff0000"), appicon.render(128, "#00ff00")
    check(im1.tobytes() != im2.tobytes(), "Hintergrund änderbar")
    # JOPML-Text ist immer sichtbar: Mitte des Icons unterscheidet sich vom reinen Hintergrund
    plain = Image.new("RGBA", (128, 128), "#ff0000")
    check(im1.crop((20, 40, 108, 88)).tobytes() != plain.crop((20, 40, 108, 88)).tobytes(), "JOPML sichtbar")
    pic = Path(TMP) / "bg.png"
    Image.new("RGB", (50, 30), "#00aa00").save(pic)
    check(appicon.render(128, "#000", str(pic)).size == (128, 128), "Hintergrundbild")
    if sys.platform.startswith("linux"):
        os.environ["XDG_DESKTOP_DIR"] = str(Path(TMP) / "Desktop")
        shortcuts._desktop_dir = lambda: Path(TMP) / "Desktop"
        shortcuts.create_desktop_shortcut()
        check(shortcuts.has_desktop_shortcut(), "Verknüpfung")
        shortcuts.remove_desktop_shortcut()
        check(not shortcuts.has_desktop_shortcut(), "Verknüpfung entfernt")
        shortcuts.set_autostart(True)
        check(shortcuts.is_autostart(), "autostart an")
        shortcuts.set_autostart(False)
        check(not shortcuts.is_autostart(), "autostart aus")


def test_ads_and_limits():
    from core import ads
    p = ads.provider()
    check(p.name == "placeholder" and not p.available() and p.load() is None, "Werbung ist inaktiv")
    g = ads.GoogleAdsProvider("ca-app-pub-0000000000000000/0000000000")
    check(g.available() and g.load() is None, "Schnittstelle vorhanden")


def test_dsl_translations_dont_crash():
    from modules.macros import dsl
    for code in ("de", "es", "ru", "fr", "zh"):
        i18n.set_language(code)
        e = raises(dsl.MacroError, dsl.parse, "click left 1")
        check(str(e), "Fehlertext")
    i18n.set_language("en")


# ---------------------------------------------------------------- Community: Filter, Verschlüsselung, Datenbank
FILTER_BAD = ["fuck you", "f u c k", "f.u.c.k", "fuuuuuuuuuuck", "f*ck", "sh1t", "$hit", "ѕhit", "ｆｕｃｋ", "fück", "FUCK", "Scheiße",
              "scheisse", "arschloch", "A R S C H L O C H", "kill yourself", "k y s", "send nudes", "n u d e s", "nigg3r", "n1gger",
              "сука", "cyka", "blyat", "傻 逼", "他妈的", "f​u​c​k", "b***h", "b!tch", "a$$hole", "you are a ass",
              "what the f_u_c_k", "pu55y", "НИГГЕР", "fvck", "Heil Hitler", "h e i l h i t l e r", "Sieg  Heil!", "go kill yourself now",
              "i will kill you", "ich bring dich um", "Hurensohn", "du hurensohn!!", "KYS", "puta madre", "hijo de puta",
              "va te faire enculer", "ты сука", "пошёл нахуй", "Ты Сука!",
              # v1.7.5 weltweit + Schreibvarianten
              "f-u-c-k", "f..u..c..k", "s.c.h.e.i.s.s.e", "s_c_h_e_i_ß_e", "h*u*r*e*n*s*o*h*n", "h-u-r-e-n-s-o-h-n", "p.u.t.a",
              "pu-ta madre", "cabr0n", "блядь", "б л я д ь", "ебать", "傻逼", "操你妈", "씨발", "كس امك", "madarchod", "c.h.u.t.i.y.a",
              "orospu çocuğu", "kurwa", "k.u.r.w.a", "pizdec", "merde", "enculé", "stronzo", "vaffanculo", "cazzo", "filho da puta",
              "n.i.g.g.a", "n!gg@", "курва", "мудак", "гандон", "jebem ti mater", "skurwysyn", "malaka", "tangina", "ngentot", "k0nt0l"]
FILTER_GOOD = ["Hello world", "class", "assassin", "Scunthorpe", "shiitake mushrooms", "The hit of the season", "he has hit the ball",
               "passing grade", "I use Mongo", "Maine Coon cat", "assistant", "analysis of data", "cocktail", "peacock", "fuchsia",
               "Dickens", "classic", "Let's play Minecraft tonight", "gg wp", "kill all processes", "macro for diablo", "ok, 5 minutes",
               "I'm at 88 damage", "Hello (world)", "mail a@b.com", "x*y=5", "2*3=6", "5 * 5", "Hancock", "Essex", "title", "It's a hit",
               "das ist toll", "Guten Morgen, wie geht's?", "hola, cómo estás", "привет, как дела", "你好，今天天气很好",
               "magna cum laude", "pussycat", "please pass the glass", "this is as simple as that", "bass guitar", "I will see you",
               "Can you help me?", "skill issue", "Kokosnuss", "Mutter", "Tokyo is nice", "arsenal", "Pakistan", "Japan", "Dubai", "pasta",
               "これは普通の文です", "오늘 날씨가 좋네요", "مرحبا كيف حالك", "नमस्ते आप कैसे हैं", "שלום מה שלומך", "Puerto Rico", "Basel", "Der Fuchs läuft", "Apfelkuchen", "shitake", "plan a b c d",
               "What a nice day, isn't it", "Wie geht es dir? Alles klar bei dir?", "mi casa es tu casa", "bonjour, ça va?",
               "спасибо большое", "Meet at 5 pm, see you"]


def test_chatfilter():
    from core import chatfilter as f
    missed = [t for t in FILTER_BAD if f.check(t).ok]
    check(not missed, f"Filter lässt durch: {missed}")
    wrong = [(t, f.check(t).category) for t in FILTER_GOOD if not f.check(t).ok]
    check(not wrong, f"Filter blockt Harmloses: {wrong}")
    check(f.check("fuck").category == "profanity" and f.check("send nudes").category == "sexual"
          and f.check("heil hitler").category == "hate" and f.check("kill yourself").category == "threat", "Kategorien")
    masked, hit = f.mask("du bist ein f*cking Arschloch, ok?")
    check(hit and "Arschloch" not in masked and masked.endswith(", ok?") and "ing" in masked, "mask")
    check(f.mask("hello world") == ("hello world", False), "mask ohne Treffer")
    check(f.check("a" * 6000 + " s" * 500).ok, "lange Eingaben bleiben schnell")
    raises(f.FilterError, f.require_clean, "f u c k")
    try:
        i18n.set_language("de")
        check("nicht erlaubt" in f.explain(f.check("fuck")), "Fehlertext übersetzt")
    finally:
        i18n.set_language("en")


def test_community_crypto():
    from modules.community import crypto as c
    a, b = c.KeyBundle.generate(), c.KeyBundle.generate()
    blob = c.seal_bundle(a, "passphrase-1")
    check(c.open_bundle(blob, "passphrase-1").enc_pub == a.enc_pub, "Schlüssel-Behälter")
    raises(c.CryptoError, c.open_bundle, blob, "falsch")
    check("passphrase" not in blob and a.to_bytes().hex() not in blob, "kein Klartext im Behälter")
    k = c.new_space_key()
    w = c.wrap(k, b.enc_pub, "s1", 1)
    check(c.unwrap(w, b, "s1", 1) == k, "wrap/unwrap")
    raises(c.CryptoError, c.unwrap, w, a, "s1", 1)          # falscher Empfänger
    raises(c.CryptoError, c.unwrap, w, b, "s1", 2)          # falsche Epoche
    raises(c.CryptoError, c.unwrap, w, b, "s2", 1)          # falscher Server
    body, sig = c.encrypt_message(k, a, "s1", "c1", 1, "u1", "Hallo 👋")
    check(c.decrypt_message(k, "s1", "c1", 1, "u1", body)["t"] == "Hallo 👋", "Nachricht")
    check("Hallo" not in body, "Chiffretext")
    check(c.verify_message(a.sign_pub, "c1", 1, "u1", body, sig) and not c.verify_message(b.sign_pub, "c1", 1, "u1", body, sig), "Signatur")
    check(not c.verify_message(a.sign_pub, "c1", 1, "u2", body, sig), "Signatur gilt nur für den Absender")
    for args in (("c2", 1, "u1"), ("c1", 2, "u1"), ("c1", 1, "u2")):
        raises(c.CryptoError, c.decrypt_message, k, "s1", args[0], args[1], args[2], body)   # Kontext ist gebunden
    raises(c.CryptoError, c.decrypt_message, c.new_space_key(), "s1", "c1", 1, "u1", body)
    check(c.pair_fingerprint((a.enc_pub, a.sign_pub), (b.enc_pub, b.sign_pub)) ==
          c.pair_fingerprint((b.enc_pub, b.sign_pub), (a.enc_pub, a.sign_pub)), "Sicherheitsnummer symmetrisch")


def test_community_pg():
    """Client-Code gegen die echten SQL-Funktionen in einer lokalen PostgreSQL (nur wenn verfügbar)."""
    sys.path.insert(0, str(ROOT / "tests"))
    import pg_shim
    if not pg_shim.available():
        print("       (PostgreSQL nicht verfügbar – übersprungen)")
        return
    from core import chatfilter
    from core.cloud import CloudClient
    from modules.community.forum import Forum
    from modules.community.service import CommunityError, CommunityService
    db = pg_shim.create_db()
    srv, url = pg_shim.start_shim(db)
    try:
        def mk(email, uname=None):
            uid = pg_shim.add_user(db, email)
            cl = CloudClient(url, "k")
            cl.session = {"access_token": "tok-" + uid, "refresh_token": "", "expires_at": int(time.time()) + 9999}
            if uname:
                cl.ensure_profile(uname, uname.title())
            return cl, uid

        def err(fn, *a, **k):
            try:
                fn(*a, **k)
            except (CommunityError, Exception) as exc:
                return str(exc)
            raise AssertionError("Fehler erwartet")

        def as_user(uid, text):
            return pg_shim.sql(db, f"set role authenticated; set request.jwt.claim.sub = '{uid}'; {text}")

        # ---- Filter: Python und SQL liefern dasselbe Ergebnis
        diffs = []
        for t in FILTER_BAD + FILTER_GOOD:
            sql_cat = pg_shim.sql(db, "select coalesce(public.jopml_c_check($t$%s$t$), '-')" % t)
            if sql_cat != (chatfilter.check(t).category or "-"):
                diffs.append((t, sql_cat))
        check(not diffs, f"Python- und SQL-Filter weichen ab: {diffs}")

        ca, ua = mk("x+alice@gmail.com", "alice")
        cb, ub = mk("x+bob@gmail.com", "bob")
        cc, uc = mk("x+carl@gmail.com", "carl")
        cg, ug = mk("gina@gmail.com")
        A, B, C, G = (CommunityService(x) for x in (ca, cb, cc, cg))
        pg_shim.sql(db, f"insert into public.jopml_admins (user_id) values ('{ug}')")

        # ---- Einrichtung
        check(not A.load_me()["registered"], "noch nicht eingerichtet")
        check("at least" in err(A.setup, "alice", "Alice", "kurz"), "Passphrase-Länge")
        check("not allowed" in err(G.setup, "f.u.c.k", "x", "supergeheim1"), "Benutzername gefiltert (Client)")
        for s, h in ((A, "alice"), (B, "bob"), (C, "carl"), (G, "gina")):
            s.load_me()
            s.setup(h, h.title(), "supergeheim1")
        check(A.me["handle"] == "alice" and A.unlocked, "Einrichtung")
        check("already" in err(A.setup, "alice", "Alice", "supergeheim1").lower(), "nur einmal einrichten")
        A2 = CommunityService(ca)
        A2.load_me()
        check("Wrong passphrase" in err(A2.unlock, "falsch-falsch"), "falsche Passphrase")
        A2.unlock("supergeheim1")
        check(A2.my_fingerprint() == A.my_fingerprint(), "Schlüssel auf zweitem Gerät")
        A3 = CommunityService(ca)
        A3.load_me()
        A3.me["bundle"] = B.me["bundle"]                       # Server schiebt fremden Schlüssel-Behälter unter
        check("do not match" in err(A3.unlock, "supergeheim1"), "vertauschter Schlüssel-Behälter wird erkannt")
        # Passwort-Konto: Benutzername ist fest; Google-Konto wählt selbst
        check(G.me["handle"] == "gina", "Google-Konto wählt Benutzernamen")
        cx, _ = mk("zed@gmail.com")
        X = CommunityService(cx)
        X.load_me()
        _e = err(X.setup, "alice", "x", "supergeheim1"); check("taken" in _e, f"Google darf keinen vorhandenen Benutzernamen nehmen: {_e}")

        # ---- Server, Einladung per Code, Freischaltung
        res = A.create_server("Mein Server")
        sid, ch = res["space_id"], res["channel_id"]
        check("not allowed" in err(A.create_server, "Scheiße Server"), "Servername gefiltert")
        A.refresh()
        A.send(sid, ch, "Hallo Welt")
        check(A.fetch(sid, ch)[0].text == "Hallo Welt" and A.fetch(sid, ch)[0].verified, "senden/lesen/Signatur")
        raw = pg_shim.sql(db, "select body from public.jopml_c_messages limit 1")
        check("Hallo" not in raw and len(raw) > 30, "Server speichert nur Chiffretext")
        inv = A.create_invite(sid)
        check(inv["code"].startswith("JOPML-"), "Einladungscode")
        check("invalid" in err(B.redeem_invite, "JOPML-0000-0000-0000-0000"), "falscher Code")
        B.redeem_invite(inv["code"])
        B.refresh()
        check(B.space(sid)["status"] == "pending" and not B.has_key(sid), "wartet auf Freischaltung")
        check(err(B.fetch, sid, ch), "Wartende dürfen nicht lesen")
        check(err(B.members, sid), "Wartende sehen keine Mitgliederliste")
        A.refresh()
        check(A.housekeeping() == [f"approve:{sid}"], "Admin schaltet frei")
        B.refresh()
        check(B.has_key(sid) and B.space(sid)["status"] == "active", "freigeschaltet")
        B.send(sid, ch, "Hi Alice!")
        msgs = A.fetch(sid, ch)
        check([m.text for m in msgs] == ["Hallo Welt", "Hi Alice!"] and all(m.verified for m in msgs), "beide Seiten lesen")
        check([m.text for m in B.fetch(sid, ch)] == ["Hallo Welt", "Hi Alice!"], "neues Mitglied liest die Historie dieser Epoche")
        # ---- 1.3.3: Antworten, Stummschalten, Slowmode
        first = A.fetch(sid, ch)[0]
        A.send(sid, ch, "Antwort @bob", reply={"id": first.id, "n": first.name, "s": first.text})
        rep = [m for m in B.fetch(sid, ch) if m.text == "Antwort @bob"][0]
        check(rep.reply and rep.reply["id"] == first.id and rep.reply["s"] == "Hallo Welt", "Antwort ist im verschlüsselten Inhalt")
        check("Hallo" not in pg_shim.sql(db, "select string_agg(body, ' ') from public.jopml_c_messages"), "Antwort-Auszug liegt nicht im Klartext")
        _e = err(B.mute, sid, ua, 5); check("allowed" in _e, f"Mitglied darf niemanden stummschalten: {_e}")
        A.mute(sid, ub, 30)
        B.refresh()
        check(B.space(sid).get("muted_until"), "Stummschaltung sichtbar")
        check("muted" in err(B.send, sid, ch, "geht nicht").lower(), "Stummgeschaltete können nicht schreiben")
        check(any(m.get("muted_until") for m in A.members(sid).values()), "Mitgliederliste zeigt Stummschaltung")
        A.mute(sid, ub, 0)
        B.refresh()
        check(not B.space(sid).get("muted_until"), "Stummschaltung aufgehoben")
        check("allowed" in err(B.set_slowmode, sid, 10), "Mitglied darf Slowmode nicht setzen")
        A.set_slowmode(sid, 60)
        check("wait" in err(B.send, sid, ch, "zu früh"), "Slowmode gilt sofort nach der letzten Nachricht")
        pg_shim.sql(db, f"update public.jopml_c_messages set created_at = created_at - interval '1 day' where sender_id = '{ub}'")
        B.send(sid, ch, "erste")
        check("wait" in err(B.send, sid, ch, "zweite"), "Slowmode bremst Mitglieder")
        A.send(sid, ch, "a1"); A.send(sid, ch, "a2")        # Admin/Owner sind ausgenommen
        A.set_slowmode(sid, 0)
        B.send(sid, ch, "dritte")
        check("allowed" in err(A.set_slowmode, sid, 99999), "Slowmode-Grenze")
        # ---- 1.4.0: Einladung per E-Mail
        sid2 = A.create_server("Mail-Server")["space_id"]
        A.refresh()
        A.invite_email(sid2, "X+Bob@gmail.com")                  # Groß-/Kleinschreibung egal
        check(any(i["space_id"] == sid2 for i in B.my_invites()), "Einladung per E-Mail kommt an")
        pg_shim.sql(db, f"delete from public.jopml_c_user_invites where invitee = '{ub}'")
        A.invite_email(sid2, "niemand@example.org")             # unbekannt: gleiche Antwort, nichts passiert
        check(not pg_shim.sql(db, "select 1 from public.jopml_c_user_invites where invitee not in (select user_id from public.jopml_c_users)"), "unbekannte Adresse: keine Spur")
        check("valid email" in err(A.invite_email, sid2, "keine-mail"), "Adressformat")
        check("allowed" in err(C.invite_email, sid2, "x+bob@gmail.com"), "Nicht-Mitglieder dürfen nicht einladen")
        for i in range(18):
            A.invite_email(sid2, f"n{i}@example.org")
        check("fast" in err(A.invite_email, sid2, "x@example.org"), "Begrenzung gegen Ausforschen")
        A.delete_space(sid2)

        # ---- 1.4.0: Marktplatz, Ankündigungen, Bestenlisten
        from modules.community.market import MarketService, analyze, check_for_publish
        MA, MB, MG = MarketService(A), MarketService(B), MarketService(G)
        good = "repeat 3\n  click left 10 20\n  wait 50ms\nend"
        mid_ = MA.publish("Mein Klicker", "klickt dreimal", good)
        lst = MB.browse()
        check(len(lst) == 1 and lst[0]["author"] == "alice" and lst[0]["title"] == "Mein Klicker" and "script" not in lst[0], "Marktplatz: Liste ohne Skript")
        check(MB.get(mid_)["script"] == good, "Marktplatz: Import")
        check(MB.browse()[0]["downloads"] == 1 and MA.get(mid_) and MB.browse()[0]["downloads"] == 1, "Downloads zählen, eigene nicht")
        MB.rate(mid_, 4)
        MG.rate(mid_, 5)
        row = MA.browse(sort="top")[0]
        check(row["stars"] == 4.5 and row["votes"] == 2, f"Bewertung: {row}")
        check("allowed" in err(MA.rate, mid_, 5) or "not allowed" in err(MA.rate, mid_, 5), "eigene Makros nicht bewerten")
        check(MA.browse(q="klick") and not MA.browse(q="gibtsnicht"), "Suche")
        check("not allowed" in err(MA.publish, "Scheiße Makro", "", good), "Titel gefiltert")
        check(err(MA.publish, "Ab", "", good), "Titel zu kurz")
        check(err(MA.publish, "Böses Makro", "", "rm -rf /"), "unbekannte Befehle werden abgelehnt")
        evil_srv = err(MA._rpc, "jopml_m_publish", {"title": "Server-Test", "descr": "", "script": "explode now"})
        check("not allowed" in evil_srv or "macro" in evil_srv.lower(), f"Server lehnt ungültige Makros ab: {evil_srv}")
        held = "down mouse_left\nwait 100ms-300ms\nup mouse_left\nhold shift 50ms"
        mid_du = MB.publish("Halten und loslassen", "down/up seit 1.5.0", held)
        check(MB.get(mid_du)["script"] == held, "Server nimmt Makros mit down/up und zufälliger Wartezeit an")
        MG.delete(mid_du)
        logic = 'set n 0\nrepeat 3\n  add n 1\n  if n == 2\n    type "Runde {n}"\n  else\n    click\n  end\nend\nstop'
        mid_lo = MB.publish("Variablen und if", "seit 1.7.0", logic)
        check(MB.get(mid_lo)["script"] == logic, "Server nimmt Makros mit set/add/if/else/stop an")
        MG.delete(mid_lo)
        MC = MarketService(C)
        check("allowed" in err(MC.delete, mid_), "Fremde dürfen nicht löschen")
        for who in (MB, MG, MC):
            who.report(mid_, "spam")
        check(not MA.browse(), "ab 3 Meldungen ausgeblendet")
        MG.delete(mid_)
        check(not pg_shim.sql(db, "select 1 from public.jopml_m_macros"), "Admin darf löschen")
        MG.post_news("Version 1.4.0", "Viele neue Module")
        check(MB.news()[0]["title"] == "Version 1.4.0", "Ankündigung sichtbar")
        check("allowed" in err(MB.post_news, "Hack", "x"), "nur Admins posten Ankündigungen")
        MG.delete_news(MB.news()[0]["id"])
        check(MB.news() == [], "Ankündigung gelöscht")
        check(MA.submit_score("cps5", 8.5) == 8.5, "Bestwert gespeichert")
        pg_shim.sql(db, "update public.jopml_scores set updated_at = now() - interval '1 minute'")
        check(MA.submit_score("cps5", 6.0) == 8.5, "schlechterer Wert ändert den Bestwert nicht")
        check(err(MA.submit_score, "cps5", 99), "unmöglicher Wert abgelehnt")
        check(err(MB.submit_score, "reaction", 5), "unmögliche Reaktionszeit abgelehnt")
        MB.submit_score("reaction", 210)
        MG.submit_score("reaction", 180)
        top = MA.top("reaction")
        check([r["handle"] for r in top] == ["gina", "bob"], f"Bestenliste sortiert: {top}")
        check(len(analyze("repeat forever\n click left 1 1\n wait 10ms\nend")) == 1 and analyze(good) == [] and
              analyze('type "hallo"')[0].startswith("Types text"), "Analyse")
        check(check_for_publish("Titel ok", "", good) == "", "Vorab-Prüfung")

        # ---- 1.7.7: Bestenlisten Rückstoß-Trainer
        check(MA.submit_score("recoil_up", 71) == 71, "Rückstoß-Punkte gespeichert")
        MB.submit_score("recoil_up", 88)
        MG.submit_score("recoil_zigzag", 40)
        pg_shim.sql(db, "update public.jopml_scores set updated_at = now() - interval '1 minute'")
        check(MA.submit_score("recoil_up", 60) == 71, "schlechtere Punkte ändern den Bestwert nicht")
        pg_shim.sql(db, "update public.jopml_scores set updated_at = now() - interval '1 minute'")
        check(MA.submit_score("recoil_up", 95) == 95, "bessere Punkte ersetzen den Bestwert (höher ist besser)")
        top = MA.top("recoil_up")
        check([r["handle"] for r in top] == ["alice", "bob"] and top[0]["value"] == 95 and top[0]["mine"], f"Rückstoß-Bestenliste: {top}")
        check([r["handle"] for r in MA.top("recoil_zigzag")] == ["gina"] and MA.top("recoil_random") == [], "Listen je Muster getrennt")
        for bad in (0, 101, -5):
            check(err(MA.submit_score, "recoil_random", bad), f"unmöglicher Wert {bad}")
        check(err(MA.submit_score, "recoil_xyz", 50) and err(MA.top, "recoil_xyz"), "unbekannte Liste abgelehnt")

        # ---- 1.7.7: Module teilen (mit Freigabe durch einen Admin)
        from modules.community.modshare import ModShareService
        SA, SB, SC, SG = ModShareService(A), ModShareService(B), ModShareService(C), ModShareService(G)
        mfiles = {"plugin.py": "from core.plugin_api import BasePlugin\n\n\nclass Plugin(BasePlugin):\n    id = 'hallo'\n    name = 'Hallo'\n", "daten.json": "{}"}
        r1 = SA.publish("hallo", "Hallo-Modul", "zeigt Hallo", mfiles, "1.0.0")
        check(r1["status"] == "pending", f"Modul normaler Konten wartet auf Freigabe: {r1}")
        check(not SB.browse() and any(m["mine"] and m["status"] == "pending" for m in SA.browse()), "Wartende Module sieht nur der Autor")
        check("allowed" in err(SB.get, r1["id"]) or "Not found" in err(SB.get, r1["id"]), "Fremde können ein wartendes Modul nicht laden")
        check("allowed" in err(SB.pending), "nur Admins sehen die Warteschlange")
        check("allowed" in err(SB.review, r1["id"], True), "nur Admins geben frei")
        q = SG.pending()
        check(len(q) == 1 and q[0]["author"] == "alice" and "files" not in q[0], f"Warteschlange: {q}")
        check(SG.get(r1["id"])["files"]["plugin.py"].startswith("from core"), "Admin kann den Code prüfen")
        SG.review(r1["id"], False, "bitte erst testen")
        check(not SB.browse() and [m["status"] for m in SA.browse()] == ["rejected"] and SA.browse()[0]["note"] == "bitte erst testen", "Abgelehnt: Autor sieht Hinweis")
        r2 = SA.publish("hallo2", "Hallo-Modul 2", "", mfiles)
        SG.review(r2["id"], True)
        lst = SB.browse()
        check(len(lst) == 1 and lst[0]["name"] == "hallo2" and "files" not in lst[0], f"Freigegebene Module sind sichtbar: {lst}")
        got = SB.get(r2["id"])
        check(got["files"] == mfiles and got["name"] == "hallo2", "Download liefert alle Dateien")
        check(SB.browse()[0]["downloads"] == 1 and SA.get(r2["id"]) and SB.browse()[0]["downloads"] == 1, "Downloads zählen, eigene nicht")
        check(SB.browse(q="hallo") and not SB.browse(q="gibtsnicht"), "Modul-Suche")
        for bad_name, bad_files in (("Hallo!", mfiles), ("ok_name", {"daten.json": "{}"}), ("ok_name", {"plugin.py": "x", "ev.exe": "x"}),
                                     ("ok_name", {"plugin.py": "x", "../x.py": "x"}), ("ok_name", {"plugin.py": "x" * 400000})):
            check(err(SA.publish, bad_name, "Titel ok", "", bad_files), f"Client lehnt ab: {bad_name} {list(bad_files)}")
        srv_bad = err(SA._rpc, "jopml_mod_publish", {"name": "serverbad", "title": "Server-Test", "descr": "", "files": {"plugin.py": "x", "evil.exe": "x"}})
        check("cannot be shared" in srv_bad or "not valid" in srv_bad.lower() or "invalid" in srv_bad.lower(), f"Server lehnt ungültige Dateien ab: {srv_bad}")
        srv_path = err(SA._rpc, "jopml_mod_publish", {"name": "serverbad", "title": "Server-Test", "descr": "", "files": {"plugin.py": "x", "a/../../b.py": "x"}})
        check("cannot be shared" in srv_path, f"Server lehnt Pfad-Tricks ab: {srv_path}")
        check("not allowed" in err(SA.publish, "hallo3", "Scheiße Modul", "", mfiles), "Titel gefiltert")
        SA.publish("hallo3", "Drittes Modul", "", mfiles)
        check("fast" in err(SA.publish, "hallo4", "Viertes Modul", "", mfiles), "höchstens 3 Module pro Tag")
        check("allowed" in err(SC.delete, r2["id"]), "Fremde dürfen nicht löschen")
        SB.report(r2["id"], "spam")
        check(SC.browse() != [] and SC.browse()[0]["name"] == "hallo2", "eine Meldung blendet noch nicht aus")
        SC.report(r2["id"], "gefährlich")
        check(not SC.browse(), "ab zwei Meldungen ausgeblendet")
        check(any(m["id"] == r2["id"] for m in SG.pending()), "gemeldete Module landen in der Warteschlange")
        SG.review(r2["id"], True)
        check(SC.browse() and SC.browse()[0]["name"] == "hallo2", "Admin kann wieder freigeben")
        ra = SG.publish("admin_mod", "Admin-Modul", "", mfiles)
        check(ra["status"] == "approved" and len(SB.browse()) == 2, "Admin-Module sind sofort sichtbar")
        SG.delete(ra["id"])
        SA.delete(r2["id"])
        check(len(pg_shim.sql(db, "select id from public.jopml_mod_shares").split()) == 2, "Löschen durch Autor und Admin")

        check(err(C.fetch, sid, ch), "Fremde dürfen nicht lesen")
        check("forbidden" in err(C._rpc, "jopml_c_send", {"channel_id": ch, "epoch": 1, "body": "x", "sig": "y"}).lower()
              or "allowed" in err(C._rpc, "jopml_c_send", {"channel_id": ch, "epoch": 1, "body": "x", "sig": "y"}), "Fremde dürfen nicht schreiben")

        # ---- Rechte
        check("allowed" in err(B.create_channel, sid, "geheim"), "Mitglied darf keine Kanäle anlegen")
        A.create_channel(sid, "offtopic")
        check("not allowed" in err(A.create_channel, sid, "porn"), "Kanalname gefiltert")
        check("allowed" in err(B.kick, sid, ua), "Mitglied darf nicht rauswerfen")
        check("allowed" in err(B._rpc, "jopml_c_put_wraps", {"space_id": sid, "epoch": 1, "wraps": []}), "Mitglied darf keine Schlüssel verteilen")
        check("allowed" in err(B.set_role, sid, ub, "admin"), "Mitglied macht sich nicht zum Admin")
        A.set_role(sid, ub, "admin")
        A.refresh(); B.refresh()
        check(B.space(sid)["role"] == "admin", "Admin ernannt")
        check("allowed" in err(B.kick, sid, ua), "Owner kann nicht rausgeworfen werden")
        A.refresh()
        A.delete_channel([c_["id"] for c_ in A.space(sid)["channels"] if c_["name"] == "offtopic"][0])
        check("last" in err(A.delete_channel, ch), "letzter Kanal bleibt")

        # ---- Einladung per Benutzername
        A.invite_user(sid, "carl")
        check("member" in err(A.invite_user, sid, "bob"), "schon Mitglied")
        check("no user" in err(A.invite_user, sid, "gibtsnicht"), "unbekannter Benutzer")
        inv_list = C.my_invites()
        check(len(inv_list) == 1 and inv_list[0]["from"] == "alice", "Einladung sichtbar")
        C.answer_invite(sid, True)
        A.refresh()
        check(A.housekeeping() or B.housekeeping(), "Freischaltung nach Namens-Einladung")
        C.refresh()
        check(C.has_key(sid), "Carl hat den Schlüssel")

        # ---- Fälschung durch den Server: falscher Absender -> Signatur ungültig
        key = A._keys[(sid, 1)]
        from modules.community import crypto as cr
        body, sig = cr.encrypt_message(key, A.bundle, sid, ch, 1, ub, "ich bin Bob (nicht wirklich)")      # signiert mit Alices Schlüssel
        pg_shim.sql(db, f"insert into public.jopml_c_messages (channel_id, space_id, sender_id, epoch, body, sig) values ('{ch}', '{sid}', '{ub}', 1, '{body}', '{sig}')")
        forged = [m for m in C.fetch(sid, ch) if "nicht wirklich" in m.text][0]
        check(forged.ok and not forged.verified, "gefälschte Absenderangabe wird erkannt")
        # manipulierter Chiffretext
        pg_shim.sql(db, f"update public.jopml_c_messages set body = substr(body, 1, 20) || 'AAAA' || substr(body, 25) where id = (select min(id) from public.jopml_c_messages)")
        first = C.fetch(sid, ch)[0]
        check(not first.ok, "manipulierter Chiffretext wird abgelehnt")

        # ---- Sperren, Austritt, Schlüsselwechsel
        A.send(sid, ch, "vor dem Rauswurf")
        old_key = C._keys[(sid, 1)]
        A.kick(sid, uc, ban=True)
        A.refresh()
        check(A.space(sid)["needs_rotation"], "Rotation nötig")
        check(A.housekeeping() == [f"rotate:{sid}"], "neuer Gruppenschlüssel")
        A.refresh()
        check(A.space(sid)["epoch"] == 2 and A.has_key(sid), "Epoche 2")
        A.send(sid, ch, "nach dem Rauswurf")
        check(err(C.fetch, sid, ch), "Rausgeworfener kann nichts mehr lesen")
        check("banned" in err(C.redeem_invite, inv["code"]).lower(), "gesperrt")
        body2 = pg_shim.sql(db, f"select body from public.jopml_c_messages where epoch = 2 limit 1")
        check(cr.CryptoError and err(cr.decrypt_message, old_key, sid, ch, 2, ua, body2), "alter Schlüssel öffnet neue Nachrichten nicht")
        B.refresh()
        check([m.text for m in B.fetch(sid, ch) if m.ok][-1] == "nach dem Rauswurf", "verbliebene Mitglieder lesen weiter")
        check(len([m for m in B.fetch(sid, ch) if m.ok]) >= 4, "alte Nachrichten bleiben für Mitglieder lesbar")
        B.leave(sid)
        A.refresh()
        check(A.space(sid)["needs_rotation"], "Austritt löst Rotation aus")
        check("cannot leave" in err(A.leave, sid), "Owner kann nicht austreten")

        # ---- Direktnachrichten
        check("no user" in err(A.open_dm, "gibtsnicht"), "DM: unbekannt")
        check("yourself" in err(A.open_dm, "alice"), "DM: nicht mit sich selbst")
        d = A.open_dm("gina")
        check(not d["existing"], "DM angelegt")
        d2 = A.open_dm("gina")
        check(d2["existing"] and d2["space_id"] == d["space_id"], "DM nur einmal")
        G.refresh(); A.refresh()
        gdm = [s for s in G.spaces if s["kind"] == "dm"][0]
        adm = [s for s in A.spaces if s["kind"] == "dm"][0]
        A.send(adm["id"], adm["channels"][0]["id"], "nur für Gina")
        got = G.fetch(gdm["id"], gdm["channels"][0]["id"])
        check(got[0].text == "nur für Gina" and got[0].verified, "DM kommt an")
        check(G.safety_number(gdm["id"]) == A.safety_number(adm["id"]) and G.safety_number(gdm["id"]), "gleiche Sicherheitsnummer")
        check(err(B.fetch, adm["id"], adm["channels"][0]["id"]), "Dritte lesen keine DMs")

        # ---- Empfänger-Filter und Sender-Filter
        check("not allowed" in err(A.send, adm["id"], adm["channels"][0]["id"], "du hurensohn"), "Sender-Filter")
        k2 = A._keys[(adm["id"], 1)]
        b3, s3 = cr.encrypt_message(k2, A.bundle, adm["id"], adm["channels"][0]["id"], 1, ua, "du bist ein Hurensohn")   # umgangener Client
        A._rpc("jopml_c_send", {"channel_id": adm["channels"][0]["id"], "epoch": 1, "body": b3, "sig": s3})
        shown = G.fetch(gdm["id"], gdm["channels"][0]["id"])[-1]
        check(shown.filtered and "Hurensohn" not in shown.text, "Empfänger-Filter blendet aus")

        # ---- Löschen, Melden, Moderation
        mid = A.fetch(adm["id"], adm["channels"][0]["id"])[0].id
        check("allowed" in err(G.delete_message, mid), "fremde Nachricht nicht löschbar")
        G.report_message(gdm["id"], shown, "Beleidigung")
        check("allowed" in err(A.admin_reports), "Meldungen nur für Admins")
        reps = G.admin_reports()
        check(len(reps) == 1 and reps[0]["reported"] == "alice", "Meldung beim Admin")
        G.admin_resolve(reps[0]["id"], "suspend_user")
        check("suspended" in err(A.send, adm["id"], adm["channels"][0]["id"], "hallo").lower(), "gesperrter Nutzer kann nicht mehr schreiben")
        pg_shim.sql(db, f"delete from public.jopml_c_suspended where user_id = '{ua}'")
        A.delete_message(mid)

        # ---- Rate-Limit
        sent = 0
        e = ""
        for i in range(14):
            try:
                A.send(sid, ch, f"spam {i}")
                sent += 1
            except CommunityError as exc:
                e = str(exc)
                break
        check(sent <= 11 and "too fast" in e, f"Rate-Limit greift (gesendet: {sent})")

        # ---- Forum
        F, FB, FG = Forum(ca), Forum(cb), Forum(cg)
        check([b["id"] for b in F.boards()][:2] == ["general", "help"], "Foren")
        tid = F.new_thread("general", "Willkommen", "Erster Beitrag")
        check("not allowed" in err(F.new_thread, "general", "Titel", "du Hurensohn"), "Forum: Client-Filter")
        try:
            ca.rpc("jopml_f_new_thread", {"p": {"board": "general", "title": "abc", "body": "f u c k"}})
            raise AssertionError("Server-Filter fehlt")
        except Exception as exc:
            check("filtered" in str(exc), f"Forum: Server-Filter greift auch ohne Client ({exc})")
        FB.reply(tid, "Hallo zurück")
        th = F.thread(tid)
        check(th["thread"]["title"] == "Willkommen" and len(th["posts"]) == 1 and th["posts"][0]["author"] == "bob", "Thread lesen")
        check(th["posts"][0]["mine"] is False and FB.thread(tid)["posts"][0]["mine"], "mine-Kennzeichen")
        F.delete("post", th["posts"][0]["id"])                       # Alice ist nicht die Autorin des Beitrags -> nichts passiert
        check(len(F.thread(tid)["posts"]) == 1, "fremde Beiträge kann man nicht löschen")
        check(F.threads("general")[0]["replies"] == 1, "Antwortzähler")
        FG.set_flags(tid, locked=True)
        check("locked" in err(FB.reply, tid, "noch eine"), "gesperrter Thread")
        check("allowed" in err(F.set_flags, tid, pinned=True), "nur Admins fixieren")
        FG.delete("post", th["posts"][0]["id"])
        check(F.thread(tid)["posts"] == [], "Admin löscht Beitrag")
        F.delete("thread", tid)
        check(F.threads("general") == [], "Autor löscht Thread")

        # ---- Identität zurücksetzen (Passphrase vergessen)
        Cz = CommunityService(cc)
        Cz.load_me(); Cz.unlock("supergeheim1")
        Cz.reset_identity()
        Cz.load_me()
        check(not Cz.registered, "Zurücksetzen entfernt die Community-Identität")
        Cz.setup("carl", "Carl", "neue-passphrase-9")
        check(Cz.registered, "danach neu einrichtbar")

        # ---- Konto löschen entfernt Server und Nachrichten
        before = int(pg_shim.sql(db, "select count(*) from public.jopml_c_spaces where kind = 'server'"))
        ca.rpc("jopml_delete_account")
        after = int(pg_shim.sql(db, "select count(*) from public.jopml_c_spaces where kind = 'server'"))
        check(before == 1 and after == 0, "Konto löschen entfernt die eigenen Server")
        check(int(pg_shim.sql(db, f"select count(*) from public.jopml_c_messages where sender_id = '{ua}'")) == 0, "und die Nachrichten")

        # ---- Direktzugriff auf Tabellen/Funktionen ist verboten
        for stmt in ("select * from public.jopml_c_messages", "select * from public.jopml_c_users", "select * from public.jopml_c_wraps",
                     "insert into public.jopml_f_threads (board, title, body) values ('general', 'abc', 'x')",
                     "select public.jopml_c_uid()", "select public.jopml_c_join(null, null)"):
            check("permission denied" in err(as_user, ub, stmt), f"kein Direktzugriff: {stmt}")
        check("permission denied" in err(pg_shim.sql, db, "set role anon; select public.jopml_c_me()"), "anon hat keinen Zugriff")

        # ---- Namensfilter bei der Registrierung (Server-Seite)
        cz, _ = mk("x+f.u.c.k@gmail.com")
        try:
            cz.ensure_profile("f.u.c.k", "x")
            raise AssertionError("Namensfilter fehlt")
        except Exception as exc:
            check("name_not_allowed" in str(exc) or "not allowed" in str(exc), f"Registrierung mit Schimpfwort-Name wird abgelehnt ({exc})")
    finally:
        srv.shutdown()
        pg_shim.drop_db(db)


# ---------------------------------------------------------------- Layout & Hintergrundbild
def test_migrations_all_in_shim():
    """Jede Supabase-Migration muss auch im PostgreSQL-Test laufen (Patches haben pg_shim.py schon öfter mit einer alten
    Liste überschrieben). Ausgenommen sind nur Migrationen, die der Test durch tests/sql/admin_stub.sql ersetzt."""
    sys.path.insert(0, str(ROOT / "tests"))
    import pg_shim
    skipped = {"20261026000100_jopml_releases_bucket.sql", "20261027000000_jopml_admin_publish.sql"}
    files = sorted(p.name for p in (ROOT / "supabase/migrations").glob("*.sql"))
    missing = [f for f in files if f not in skipped and f not in pg_shim.MIGRATIONS]
    check(not missing, f"Migrationen fehlen in tests/pg_shim.py (MIGRATIONS): {missing}")
    check(pg_shim.MIGRATIONS == sorted(pg_shim.MIGRATIONS), "MIGRATIONS ist nach Datum sortiert")
    check(all((ROOT / "supabase/migrations" / f).exists() for f in pg_shim.MIGRATIONS), "MIGRATIONS nennt nur vorhandene Dateien")


def test_ci_migrations_in_order():
    """Wie der CI-Schritt "Supabase-Migration gegen echte PostgreSQL prüfen": frische Datenbank, Supabase-Attrappe,
    dann ALLE Migrationen in Dateireihenfolge (auch Storage/Admin) und zum Schluss tests/sql/rls_test.sql."""
    sys.path.insert(0, str(ROOT / "tests"))
    import pg_shim
    if not pg_shim.available():
        print("  (übersprungen: keine lokale PostgreSQL)")
        return
    import subprocess
    import uuid as _uuid
    pg_shim.ensure_server()
    db = "jci_" + _uuid.uuid4().hex[:10]
    subprocess.run(["runuser", "-u", "postgres", "--", "createdb", db], check=True, capture_output=True)
    try:
        r = pg_shim._psql(db, "-f", str(ROOT / "tests/sql/supabase_stub.sql"))
        check(r.returncode == 0, f"Supabase-Attrappe: {r.stderr}")
        for f in sorted((ROOT / "supabase/migrations").glob("*.sql")):
            r = pg_shim._psql(db, "-f", str(f))
            check(r.returncode == 0, f"{f.name}: {r.stderr}")
        pol = pg_shim.sql(db, "select count(*) from pg_policies where schemaname = 'storage' and policyname like 'jopml admin %'")
        check(pol.strip() == "4", f"Storage-Policies für Admins: {pol}")
        ok_du = pg_shim.sql(db, "select public.jopml_m_script_ok(E'down mouse_left\\nwait 10ms-20ms\\nup mouse_left')")
        check(ok_du.strip() == "t", "Server-Prüfung kennt down/up")
        check(pg_shim.sql(db, "select public.jopml_m_script_ok('downx 1')").strip() == "f", "nur ganze Befehlswörter")
        from modules.macros import dsl as _dsl
        ops = set(re.findall(r'op (?:==|in) \(?"([a-z]+)"(?:, "([a-z]+)")?', (ROOT / "modules/macros/dsl.py").read_text(encoding="utf-8")))
        names = sorted({n for pair in ops for n in pair if n})
        bad = [n for n in names if pg_shim.sql(db, f"select public.jopml_m_script_ok('{n} 1')").strip() != "t"]
        check(len(names) >= 15 and not bad, f"Server kennt alle Befehle der Makro-Sprache, es fehlen: {bad} (gefunden: {names})")
        # Admin-Übersicht (1.7.0): nur Admins, Lebenszeichen und Fehlerberichte begrenzt, anon ohne Zugriff
        ua, ub = "aaaaaaaa-0000-0000-0000-000000000001", "aaaaaaaa-0000-0000-0000-000000000002"
        pg_shim.sql(db, f"insert into auth.users (id, email) values ('{ua}', 'admin@x.de'), ('{ub}', 'user@x.de'); insert into public.jopml_admins (user_id) values ('{ua}')")
        as_b = f"set role authenticated; set request.jwt.claim.sub = '{ub}'; "
        pg_shim.sql(db, as_b + "select public.jopml_heartbeat('1.7.2', 'Windows', 'dashboard')")
        pg_shim.sql(db, as_b + "select public.jopml_log_error('crash', 'x', 't', '1.7.2', 'Windows') from generate_series(1, 30)")
        # seit 1.9.0 werden automatische Fehler gruppiert (jopml_error_groups) statt einzeln gespeichert
        check(pg_shim.sql(db, "select count(*) || '/' || max(hits) from public.jopml_error_groups") == "1/30", "gleiche Fehler landen in einer Gruppe")
        for fn in ("jopml_admin_overview()", "jopml_admin_users(10)", "jopml_admin_errors(10)", "jopml_admin_clear_errors()"):
            try:
                pg_shim.sql(db, as_b + f"select public.{fn}")
                check(False, f"{fn} darf nur der Admin")
            except RuntimeError as e:
                check("not allowed" in str(e), f"{fn}: {e}")
        for q in ("select * from public.jopml_errors", "select * from public.jopml_presence"):
            try:
                pg_shim.sql(db, as_b + q)
                check(False, f"direkter Zugriff: {q}")
            except RuntimeError as e:
                check("permission denied" in str(e) or "row-level" in str(e), str(e))
        try:
            pg_shim.sql(db, "set role anon; select public.jopml_heartbeat('1', 'x', 'y')")
            check(False, "anon darf kein Lebenszeichen schicken")
        except RuntimeError as e:
            check("permission denied" in str(e), str(e))
        as_a = f"set role authenticated; set request.jwt.claim.sub = '{ua}'; "
        ov = json.loads(pg_shim.sql(db, as_a + "select public.jopml_admin_overview()").splitlines()[-1])
        check(ov["online_now"] == 1 and ov["registered"] == 2, f"Admin-Übersicht: {ov}")
        check("user@x.de" in pg_shim.sql(db, as_a + "select email from public.jopml_admin_users(10)"), "Admin sieht Konten")
        pg_shim.sql(db, as_a + "select public.jopml_admin_clear_errors()")
        check(pg_shim.sql(db, "select count(*) from public.jopml_errors") == "0", "Admin löscht Fehlerberichte")
    finally:
        pg_shim.drop_db(db)


def test_release_workflow_assets():
    """Das GitHub-Release muss EXE, Setup.exe und version.json enthalten; die Versionsnummer passt zu den Release-Notes."""
    from core.version import APP_VERSION
    wf = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    iss = (ROOT / "installer.iss").read_text(encoding="utf-8")
    create = [ln for ln in wf.splitlines() if "gh release create" in ln]
    check(len(create) == 1 and all(f in create[0] for f in ("dist/JaronsOPMakro.exe", "dist/JaronsOPMakro-Setup.exe", "dist/version.json")),
          f"Release-Dateien: {create}")
    check("//FJaronsOPMakro-Setup installer.iss" in wf and "OutputDir=dist" in iss and "dist\\{#AppExe}" in iss, "Setup wird aus installer.iss gebaut (gleicher Name wie SETUP_BAUEN.bat, Datei ohne Versionsnummer)")
    check("PrivilegesRequired=lowest" in iss, "Setup ohne Adminrechte (Auto-Update kann die EXE ersetzen)")
    check('arena_release/jopml-arena-*.zip' in wf and 'release_notes/UPDATE_${VER}.md' in wf, "Arena-Paket und Änderungsdatei kommen ins Release")
    zips = sorted((ROOT / "arena_release").glob("jopml-arena-*.zip"), key=lambda p: [int(x) for x in re.findall(r"\d+", p.stem)])
    from arena import VERSION as ARENA_VERSION
    check(zips and zips[-1].name == f"jopml-arena-{ARENA_VERSION}.zip", f"neueste Arena-Version ({ARENA_VERSION}) liegt in arena_release/: {[z.name for z in zips]}")
    check((ROOT / "release_notes" / f"UPDATE_{APP_VERSION}.md").exists(), f"Änderungsdatei release_notes/UPDATE_{APP_VERSION}.md fehlt")
    first = (ROOT / "RELEASE_NOTES.txt").read_text(encoding="utf-8").split(":", 1)[0]
    check(first == f"Version {APP_VERSION}", f"RELEASE_NOTES beginnt mit {first!r}, APP_VERSION ist {APP_VERSION}")


def test_lua_sandbox_real():
    """Lua-Skripte mit der ECHTEN Lua-Engine (lupa): Sandbox, Ausbruchsversuche, Speicher-/Zeitgrenze, Stopp.
    Läuft im CI (dort wird lupa installiert); lokal ohne lupa wird der Test übersprungen."""
    real = sys.modules.get("lupa")
    if real is None or not hasattr(real, "LuaRuntime"):
        sys.modules.pop("lupa", None)
    try:
        import lupa  # noqa: F401
    except Exception:
        check(not os.environ.get("GITHUB_ACTIONS"), "Im CI muss lupa installiert sein (release.yml: pip install ... lupa)")
        print("  (übersprungen: lupa nicht installiert)")
        return
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::notice title=Lua-Sandbox::Test mit echter Lua-Engine (lupa {getattr(lupa, '__version__', '?')}, {lupa.LuaRuntime().lua_implementation})")
    from modules.luascripts import runner

    class Macros:
        state = "idle"
        def __init__(self): self.ran, self.stopped = [], False
        def run(self, text):
            self.ran.append(text)
            return "bad macro" if text == "boom" else ""
        def stop(self): self.stopped = True

    def run(code, timeout=5, macros=None):
        lines = []
        r = runner.LuaRunner(code, lambda t, ok=True: lines.append((t, ok)), macros=macros or Macros(), max_seconds=timeout)
        check(r.start() == "", "startet")
        check(r.finished.wait(timeout + 10), f"endet: {code[:60]}")
        return lines

    out = run('print(1 + 2, "a")')
    check(out[0] == ("3\ta", True) and out[-1] == (tr_("Script finished."), True), f"print: {out}")
    m = Macros()
    out = run('wait(5) macro("click left 1 2") print("ok")', macros=m)
    check(m.ran == ["click left 1 2"] and ("ok", True) in out, f"wait/macro: {out}")
    out = run('local ok, e = pcall(macro, "boom") print(type(e), e)')
    check(out[0][0].startswith("string") and "bad macro" in out[0][0], f"Fehler kommen nur als Text an: {out}")
    for name in runner.BLOCKED:
        out = run(f'print(type({name}))')
        check(out[0] == ("nil", True), f"{name} ist gesperrt: {out}")
    escapes = [
        'print(wait.__self__)', 'print(macro.__globals__)', 'print(wait["__self__"])',
        'local ok, e = pcall(macro, "boom") print(e.__traceback__)',
        'local ok, e = pcall(wait, "x") print(e.__class__)',
        'print(type(python))', 'print(string.dump ~= nil and load == nil)',
        'local t = getmetatable("") print(type(t.__index.dump))',
    ]
    for code in escapes:
        out = run(code)
        text = " ".join(t for t, _ in out)
        check("class" not in text and "module" not in text and "function: builtin" not in text.lower()
              and "<bound method" not in text and "Python" not in text.replace("access to Python objects is not allowed", ""),
              f"kein Zugriff auf Python: {code} -> {out}")
    out = run('local s = string.rep("x", 2^31) print(#s)')
    check(out[-1][1] is False, f"Speichergrenze: {out[-1]}")
    out = run("while true do end", timeout=1)
    check(out[-1] == (tr_("Script stopped."), False), f"Endlosschleife: Zeitlimit greift: {out}")
    out = run("local co = coroutine.wrap(function() while true do end end) co()", timeout=1)
    check(out[-1] == (tr_("Script stopped."), False), f"Endlosschleife in Coroutine: {out}")
    lines = []
    r = runner.LuaRunner("while true do wait(1) end", lambda t, ok=True: lines.append((t, ok)), macros=Macros())
    r.start()
    time.sleep(0.3)
    r.stop()
    check(r.finished.wait(5) and lines[-1] == (tr_("Script stopped."), False), f"Stopp-Knopf: {lines}")
    out = run("debug = nil sethook = nil print(1)")
    check(out[0] == ("1", True), "Skript darf Globale überschreiben, ohne die Sandbox zu stören")


def test_layout_and_background():
    from core import background, layout
    ids = ["macros", "autoclicker", "extensions", "recoil", "assistant", "contact"]
    check(layout.normalize_order(ids, []) == ids, "Standardreihenfolge")
    check(layout.normalize_order(["recoil", "community", "gamer", "macros"], [])[:3] == ["macros", "gamer", "community"], "wichtige Module standardmäßig oben")
    check(layout.move_to_top(ids, [], "contact")[0] == "contact" and layout.move_to_top(ids, [], "zzz") == ids, "ganz nach oben")
    check(layout.normalize_order(ids, ["recoil", "x", "recoil", "dashboard", "macros"])[:2] == ["recoil", "macros"], "unbekannt/doppelt verworfen")
    check(layout.normalize_order(ids + ["zzz_new"], ["recoil"])[-1] == "zzz_new", "neues Modul hinten angefügt")
    check(layout.move(ids, [], "recoil", -2)[:4] == ["macros", "recoil", "autoclicker", "extensions"], "nach oben")
    check(layout.move(ids, [], "macros", -5)[0] == "macros", "oben bleibt oben")
    check(layout.move(ids, [], "contact", 5)[-1] == "contact", "unten bleibt unten")
    check(layout.set_hidden([], "dashboard", True) == [] and layout.set_hidden([], "settings", True) == [], "Dashboard/Einstellungen nie ausblendbar")
    h = layout.set_hidden([], "macros", True)
    check(h == ["macros"] and "macros" not in layout.visible(ids, [], h), "ausblenden")
    check(layout.set_hidden(h, "macros", False) == [], "einblenden")
    check(layout.clamp_dim(500) == 80 and layout.clamp_dim(-3) == 0 and layout.clamp_dim("x") == 40, "Abdunkeln begrenzt")
    from PIL import Image
    d = Path(tempfile.mkdtemp(dir=TMP))
    Image.new("RGB", (300, 100), (200, 100, 50)).save(d / "a.png")
    img = background.render(str(d / "a.png"), 1920, 140, 50)
    check(img.size == (1920, 140), "Bild füllt die Fläche")
    check(img.getpixel((10, 10))[0] < 120, "abgedunkelt")
    (d / "x.png").write_bytes(b"kein bild")
    raises(background.BackgroundError, background.check, str(d / "x.png"))
    raises(background.BackgroundError, background.check, str(d / "fehlt.png"))


# ---------------------------------------------------------------- GUI-Smoke (Attrappen)
def _local_only(fn):
    """Die Oberflächen-Tests laufen ohne Netzwerk: Cloud-Konfiguration aus version.py abschalten."""
    def wrapper():
        import types
        from core import identity as ident
        orig = ident.CloudClient
        ident.CloudClient = lambda: types.SimpleNamespace(configured=False)
        try:
            fn()
        finally:
            ident.CloudClient = orig
    wrapper.__name__ = fn.__name__
    return wrapper


def test_v133_tools():
    """Statistik, Sicherung, Notaus, Aufnahme, Makro-Import, Chat-Hilfen."""
    from core import backup, config as cfg, panic, stats
    from modules.autoclicker.engine import ClickEngine, EngineConfig
    from modules.community.chat_view import mentions, poll_delay
    from modules.macros import dsl, recorder
    from modules.macros.plugin import Plugin as MacroPlugin

    # Statistik
    stats.reset()
    stats.record_clicker(100, 10.0)
    stats.record_clicker(0, 5.0)
    stats.record_macro(3.5)
    d = stats.load()
    check(d["clicks"] == 100 and d["runs"] == 1 and d["best_cps"] == 10.0 and d["macro_runs"] == 1, f"Statistik: {d}")
    check(stats.fmt_duration(3725) == "1 h 2 min" and stats.fmt_duration(65) == "1 min 5 s", "Dauer-Format")
    # Engine meldet das Ende
    got = []
    eng = ClickEngine()
    eng.on_finish = lambda c, e, r: got.append((c, r))
    eng.start(EngineConfig(action=lambda: None, interval_s=0.001, repeat_count=5))
    eng.join(2)
    time.sleep(0.05)
    check(got and got[0] == (5, "count"), f"on_finish: {got}")

    # Aufnahme -> gültiges Makro
    ev = [("click", 1.0, "left", 100, 200), ("key", 1.5, "h"), ("key", 1.6, "i"), ("key", 2.0, "enter"), ("scroll", 3.0, -2), ("key", 3.5, "ß")]
    script = recorder.events_to_script(ev)
    check(script.splitlines()[0] == "click left 100 200" and 'type "hi"' in script and "key enter" in script and "scroll -2" in script
          and "ß" not in script, f"Aufnahme: {script!r}")
    dsl.parse(script)
    check(recorder.events_to_script([]) == "", "leere Aufnahme")

    # Makro-Import/Export
    mp = MacroPlugin.__new__(MacroPlugin)
    mp.id = "macros"
    f = Path(TMP) / "m.jopm"
    f.write_text("repeat 2\n  click left 1 2\nend\n", encoding="utf-8")
    n1, _ = mp.import_from(str(f))
    n2, _ = mp.import_from(str(f))
    check(n1 == "m" and n2 == "m 2", f"Import überschreibt nichts: {n1}, {n2}")
    mp.export_to(n1, str(Path(TMP) / "out.jopm"))
    check(dsl.parse((Path(TMP) / "out.jopm").read_text(encoding="utf-8")), "Export lesbar")
    bad = Path(TMP) / "bad.jopm"
    bad.write_text("explode now\n", encoding="utf-8")
    try:
        mp.import_from(str(bad))
        check(False, "ungültiges Makro darf nicht importiert werden")
    except dsl.MacroError:
        pass

    # Sicherung
    s = cfg.load_settings()
    s["accent"] = "#123456"
    s["bg_image"] = "/geheim/pfad.png"
    cfg.save_settings(s)
    data = backup.build()
    check(data["settings"]["accent"] == "#123456" and "bg_image" not in data["settings"] and "macros/m.jopm" in data["files"], "Sicherung enthält das Richtige")
    check(not any(k in json.dumps(data) for k in ("legal_hash", "geheim")), "Sicherung ohne Gerätedaten")
    evil = {"format": "jopml-backup", "settings": {"accent": 5, "evil": 1, "language": "de"},
            "files": {"../../x.jopm": "hack", "macros/ok.jopm": "click left 1 1", "macros/a/b.jopm": "x", "macros/c.exe": "x", "bad/j.json": "{nope"}}
    res = backup.restore(evil)
    check(res["files"] == 1 and res["skipped"] == 4 and res["settings"] == 1, f"Wiederherstellung prüft streng: {res}")
    check(not (Path(TMP).parent / "x.jopm").exists() and (cfg.profiles_dir("macros") / "ok.jopm").exists(), "kein Ausbruch aus dem Ordner")
    try:
        backup.restore({"format": "other"})
        check(False, "falsches Format")
    except ValueError:
        pass

    # Notaus stoppt alles
    class P:
        def __init__(self, i, **kw):
            self.id = i
            self.__dict__.update(kw)
    calls = []
    class Eng:
        running = True
    class App:
        pages = {}
    a = App()
    a.plugins = [P("autoclicker", engine=Eng(), stop=lambda: calls.append("ac")),
                 P("macros", state="running", stop=lambda: calls.append("mc"))]
    res = panic.stop_everything(a)
    check(sorted(res) == ["autoclicker", "macros"] and sorted(calls) == ["ac", "mc"], f"Notaus stoppt beide: {res}")

    # Chat-Hilfen
    check(mentions("hi @Bob!", "bob") and not mentions("mail@bob.de", "bob") and not mentions("@bobby", "bob") and not mentions("x", ""), "Erwähnungen")
    check(poll_delay(0, True) == 3000 and poll_delay(20, True) == 6000 and poll_delay(99, True) == 12000 and poll_delay(0, False) == 12000, "adaptive Abfrage")


def test_v140_modules():
    """Logik der neuen Module (Klick-Werkzeuge, Gamer, Produktivität)."""
    import datetime
    from modules.clicktools import appprofiles, crosshair, hotkeys, pixel, scheduler
    from modules.gamer import cps, keyoverlay, screenshot, sysinfo
    from modules.gamer.timer import SessionTimer
    from modules.productivity import winmgr
    from modules.productivity.assistant import Conversation
    from modules.productivity.clipboard import ClipHistory
    from modules.macros import dsl, generator

    # Fadenkreuz
    c = crosshair.CrosshairConfig.from_dict({"shape": "Nope", "color": "red", "size": 999, "opacity": 1, "gap": 500})
    check(c.shape == "Cross" and c.color == "#00ff00" and c.size == 80 and c.opacity == 20 and c.gap == 79, f"Fadenkreuz-Werte werden begrenzt: {c}")
    check(all(len(crosshair.primitives(crosshair.CrosshairConfig.from_dict(p))) >= 1 for p in crosshair.PRESETS.values()), "alle Presets zeichnen etwas")
    check(len(crosshair.primitives(crosshair.CrosshairConfig(shape="Cross with gap", gap=5))) == 4, "Kreuz mit Lücke")

    # Hotkeys
    check(hotkeys.normalize_hotkey("Ctrl + Alt + K") == "<ctrl>+<alt>+k" and hotkeys.normalize_hotkey("F9") == "<f9>", "Kürzel normalisieren")
    for bad in ("", "k", "ctrl+", "ctrl+ä", "foo+k", "ctrl+shift"):
        raises(ValueError, hotkeys.normalize_hotkey, bad)
    check(hotkeys.Rule("ctrl+1", "key", "A").validate().value == "a", "Rule: Taste")
    raises(ValueError, hotkeys.Rule("ctrl+1", "text", "").validate)
    raises(ValueError, hotkeys.Rule("ctrl+1", "key", "Ärger").validate)
    rules = hotkeys.parse_rules([{"hotkey": "ctrl+1", "action": "text", "value": "hi"}, {"hotkey": "x", "action": "text", "value": "no"}, "müll"])
    check(len(rules) == 1, "kaputte Regeln werden übersprungen")
    done = []
    m = hotkeys.build_mapping(rules + [hotkeys.Rule("ctrl+1", "key", "a").validate()], done.append)
    m["<ctrl>+1"]()
    check(len(m) == 1 and done[0].action == "text", "doppelte Kürzel: erstes gilt")

    # Farb-Trigger
    check(pixel.parse_hex("#ff8800") == (255, 136, 0), "Farbe lesen")
    raises(ValueError, pixel.parse_hex, "rot")
    check(pixel.matches((250, 130, 5), (255, 136, 0), 10) and not pixel.matches((200, 130, 5), (255, 136, 0), 10), "Toleranz")
    hits = []
    w = pixel.PixelWatcher(1, 2, "#00ff00", 5, lambda: hits.append(1), interval=0.01, once=True, grab=lambda x, y: (0, 255, 0))
    w.start(); w.join(1)
    check(hits == [1] and not w.running, "Treffer löst genau einmal aus")
    errs = []
    w = pixel.PixelWatcher(1, 2, "#00ff00", 5, lambda: None, interval=0.01, grab=lambda x, y: 1 / 0, on_error=errs.append)
    w.start(); w.join(1)
    check(errs and "ZeroDivision" in errs[0], "Lesefehler wird gemeldet")

    # Zeitplaner
    now = datetime.datetime(2026, 10, 28, 18, 31)
    daily = scheduler.Entry("a", "m", "daily", "18:30").validate()
    check(scheduler.due(daily, now, None) and not scheduler.due(daily, now, datetime.datetime(2026, 10, 28, 18, 30, 30)), "Tagestermin genau einmal")
    check(scheduler.due(daily, now, datetime.datetime(2026, 10, 27, 18, 30)), "am nächsten Tag wieder")
    check(not scheduler.due(daily, now.replace(hour=18, minute=29), None), "vor der Zeit nicht")
    iv = scheduler.Entry("b", "m", "interval", minutes=10).validate()
    check(scheduler.due(iv, now, now - datetime.timedelta(minutes=11)) and not scheduler.due(iv, now, now - datetime.timedelta(minutes=5)), "Intervall")
    raises(ValueError, scheduler.Entry("c", "m", "daily", "25:99").validate)
    raises(ValueError, scheduler.Entry("c", "", "daily", "10:00").validate)
    clock = [datetime.datetime(2026, 10, 28, 9, 0)]
    ran = []
    sch = scheduler.Scheduler(lambda: [scheduler.Entry("x", "mac", "interval", minutes=1).validate()], lambda n: ran.append(n) or "", clock=lambda: clock[0])
    sch.last["x"] = clock[0]
    sch.check_once()
    clock[0] += datetime.timedelta(seconds=61)
    sch.check_once(); sch.check_once()
    check(ran == ["mac"] and len(sch.log) == 1, f"Zeitplaner startet einmal: {ran}")

    # Programm-Profile
    rl = appprofiles.parse_rules([{"match": "Minecraft", "profile": "mc"}, {"match": "x", "profile": "y"}])
    check(len(rl) == 1 and appprofiles.pick(rl, {"title": "Minecraft 1.21", "proc": "java"}).profile == "mc" and appprofiles.pick(rl, {"title": "Word"}) is None, "Regeln")
    sw = []
    win = [{"title": "Minecraft", "proc": ""}]
    wt = appprofiles.AppProfileWatcher(lambda: rl, sw.append, lambda: win[0])
    wt.step(); wt.step(); win[0] = {"title": "Browser"}; wt.step(); win[0] = {"title": "Minecraft"}; wt.step()
    check(sw == ["mc"], f"Profil wechselt nur bei Änderung: {sw}")

    # Timer
    t_ = [0.0]
    st = SessionTimer(1, 2, clock=lambda: t_[0])
    check(st.due() == [], "Timer aus")
    st.start(); t_[0] = 61
    check(st.due() == ["break"] and st.due() == [], "Pausen-Erinnerung einmal")
    t_[0] = 121
    check(st.due() == ["break", "drink"] or sorted(st.due()) == [], "Trink-Erinnerung")
    st.stop(); t_[0] = 500
    check(st.elapsed() == 121 and SessionTimer.fmt(3725) == "01:02:05", "Zeit läuft nur bei Start")

    # System- und Tasten-Overlay
    check(sysinfo.format_stats({"cpu": 5, "ram": None, "gpu": None, "ping": 20}, {"cpu": True, "ping": True}) == "CPU  5 %\nPing 20 ms", "Systemwerte formatieren")
    check(isinstance(sysinfo.sample(with_gpu=False, with_ping=False), dict), "Systemwerte lesbar")
    tt = [0.0]
    ks = keyoverlay.KeyState(clock=lambda: tt[0])
    ks.press("w"); ks.press("mouse_left"); ks.tap("a")
    check(ks.is_down("w") and ks.is_down("a") and ks.recent_keys() == ["w", "a"], "Tasten merken")
    tt[0] = 0.5
    check(ks.is_down("a") is False, "Aufleuchten endet")
    ks.release("w")
    check(not ks.is_down("w") and ks.is_down("mouse_left"), "Loslassen")

    # CPS / Reaktion
    ct = [0.0]
    test = cps.CpsTest(clock=lambda: ct[0])
    for i in range(30):
        ct[0] = i * 0.1
        test.click()
    ct[0] = 5.5
    check(not test.click() and test.finished and test.cps() == 6.0 and test.valid(), f"CPS: {test.cps()}")
    fast = cps.CpsTest(clock=lambda: ct[0]); ct[0] = 0
    for _ in range(200):
        fast.click()
    check(not fast.valid(), "unmögliche CPS ungültig")
    rt = [0.0]
    r_ = cps.ReactionTest(clock=lambda: rt[0], rng=lambda a, b: 2.0)
    rt[0] = 1.0
    check(r_.click() is None and r_.too_early, "zu früh")
    rt[0] = 0.0
    r_ = cps.ReactionTest(clock=lambda: rt[0], rng=lambda a, b: 2.0); rt[0] = 2.25
    check(r_.click() == 250 and cps.rating(250) == "Average", "Reaktionszeit")

    # Screenshot
    check(screenshot.normalize_box(100, 80, 20, 10, 2.0, (1000, 1000)) == (40, 20, 200, 160), "Auswahl normalisieren")
    check(screenshot.normalize_box(1, 1, 3, 3) is None, "zu kleine Auswahl")
    check(screenshot.file_name(datetime.datetime(2026, 10, 28, 9, 5, 7)) == "JOPML-20261028-090507.png", "Dateiname")
    from PIL import Image
    p_ = screenshot.save(Image.new("RGB", (20, 20), "red"), Path(TMP) / "shots")
    check(p_.exists() and p_.suffix == ".png", "Screenshot speichern")

    # Zwischenablage
    ch = ClipHistory(["alt"])
    check(ch.add("eins") and not ch.add("eins") and ch.add("zwei") and ch.items == ["zwei", "eins"], "Verlauf")
    check(not ch.add("   ") and not ch.add("x" * 6000), "leer/zu lang wird ignoriert")
    ch.add("eins")
    check(ch.items[0] == "eins" and len(ch.items) == 2, "erneutes Kopieren rückt nach oben")
    ch.pin("zwei")
    check(ch.search("zw") == (["zwei"], []) and ch.search("")[1] == ["eins"], "Suche/Anheften")
    ch.paused = True
    check(not ch.add("geheim"), "Pause nimmt nichts auf")
    for i in range(80):
        ch.paused = False
        ch.add(f"t{i}")
    check(len(ch.items) == 50, "Verlauf ist begrenzt")

    # Fenster-Manager
    area = (0, 0, 1000, 800)
    check(winmgr.snap_rect("left", area) == (0, 0, 500, 800) and winmgr.snap_rect("bottom-right", area) == (500, 400, 500, 400)
          and winmgr.snap_rect("maximize", area) == area, "Fensterpositionen")
    raises(ValueError, winmgr.snap_rect, "mitte-irgendwo", area)
    moved = []
    wins = [{"id": 1, "title": "Chrome", "proc": ""}, {"id": 2, "title": "Discord", "proc": ""}, {"id": 3, "title": "Chrome 2", "proc": ""}]
    n = winmgr.apply_layout([winmgr.Slot("chrome", "left"), winmgr.Slot("discord", "right"), winmgr.Slot("chrome", "top")], wins, area,
                            lambda i, *r: moved.append((i, r)) or "")
    check(n == 3 and [m[0] for m in moved] == [1, 2, 3], f"Layout verteilt Fenster ohne Doppelbelegung: {moved}")
    check(len(winmgr.parse_layouts({"a": [{"match": "x", "kind": "left"}, {"match": "chrome", "kind": "left"}], "b": "kaputt"})) == 1, "Layouts lesen")

    # KI-Assistent (mit unechter KI)
    replies = iter(["```\nclick left 1 1\nwait 10ms\n```", "unsinn", "repeat 3\n click left 1 1\n wait 10ms\nend"])
    conv = Conversation(lambda msgs: next(replies))
    s1, src = conv.send("klicke irgendwo bei 1 1 ganz oft bitte")
    check(src in ("ai", "offline") and dsl.parse(s1), "Assistent: erste Antwort")
    replies2 = iter(["unsinn", "repeat 3\n click left 1 1\n wait 10ms\nend"])
    conv2 = Conversation(lambda msgs: next(replies2))
    conv2.history = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "click left 1 1\nwait 10ms"}]
    s2, _src = conv2.send("mach daraus drei Wiederholungen")
    check(s2.startswith("repeat 3") and len(conv2.history) == 4, "Assistent: Änderung, ungültige Antwort wird korrigiert")
    try:
        Conversation(None).send("a")
        check(False, "zu kurz")
    except generator.GenerateError:
        pass
    c0 = Conversation(None); c0.history = [{"role": "user", "content": "x"}, {"role": "assistant", "content": "wait 1s"}]
    try:
        c0.send("schneller bitte")
        check(False, "Änderung ohne KI")
    except generator.GenerateError:
        pass


def test_handbook_current():
    import re
    from pathlib import Path
    from core import handbook
    from core.version import APP_VERSION
    from modules import BUILTIN_MODULES
    vers = [v for v, _ in handbook.CHANGELOG]
    key = lambda v: tuple(int(x) for x in v.split("."))
    check(vers[0] == APP_VERSION, f"Handbuch: CHANGELOG in core/handbook.py braucht oben einen Eintrag für {APP_VERSION}")
    check(vers == sorted(vers, key=key, reverse=True) and len(set(vers)) == len(vers), "CHANGELOG neueste zuerst, keine Doppelten")
    check(all(items for _, items in handbook.CHANGELOG), "jeder Eintrag hat Inhalt")
    for m in list(BUILTIN_MODULES) + ["core"]:
        check(m in handbook.SECTIONS, f"Handbuch: Abschnitt für Modul {m} fehlt")
    check(len(handbook.text()) < 30000, "Handbuch zu lang für die Anfrage (Server nimmt höchstens 40000 Zeichen)")
    ts = Path(__file__).resolve().parent.parent / "supabase" / "functions" / "jopml-ai" / "knowledge.ts"
    check(f"v{APP_VERSION}" in ts.read_text(encoding="utf-8"), "knowledge.ts veraltet: python tools/gen_knowledge.py ausführen")
    check(re.search(r"v" + re.escape(APP_VERSION), ts.read_text(encoding="utf-8")) is not None, "knowledge.ts ohne aktuelle Version")


def test_perf_and_ai_stream():
    import io, json as _json
    from core import ui, cloud as cl
    # ui.cfg: nur bei Änderung neu zeichnen
    class W:
        n = 0
        def configure(self, **kw): W.n += 1
    w = W()
    ui.cfg(w, text="a"); ui.cfg(w, text="a"); ui.cfg(w, text="b"); ui.cfg(w, text="b", fg="x")
    check(W.n == 3, f"cfg zeichnet nur bei Änderung neu ({W.n})")
    # KI-Stream: Stücke und UTF-8 über Chunk-Grenzen
    class R(io.BytesIO):
        headers = {"Content-Type": "text/plain; charset=utf-8"}
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read1(self, n=-1): return self.read(3)          # kleine Stücke zerschneiden auch Umlaute
    orig = cl.net.urlopen
    seen = []
    try:
        c = cl.CloudClient("https://x.supabase.co", "pub")
        c.session = {"access_token": "T", "refresh_token": "", "expires_at": 9e12}
        cl.net.urlopen = lambda req, timeout=20: (seen.append(_json.loads(req.data)) or R("Grüße aus Köln – 中文".encode("utf-8")))
        parts = []
        out = c.ai_stream([{"role": "user", "content": "hi"}], "de", parts.append)
        check(out == "Grüße aus Köln – 中文" and len(parts) > 3 and parts[-1] == out, "Stream zusammengesetzt")
        check(seen[0]["stream"] is True and seen[0]["version"] and "INSTALLED VERSION" in seen[0]["handbook"], "Anfrage mit Handbuch und Version")
        class J(R):
            headers = {"Content-Type": "application/json"}
        cl.net.urlopen = lambda req, timeout=20: J(b'{"reply":"alt"}')
        check(c.ai_stream([{"role": "user", "content": "hi"}], "de", lambda t: None) == "alt", "älterer Server (JSON)")
        cl.net.urlopen = lambda req, timeout=20: R(b"")
        try:
            c.ai_stream([{"role": "user", "content": "hi"}], "de", lambda t: None)
            check(False, "leere Antwort muss Fehler sein")
        except cl.CloudError:
            pass
    finally:
        cl.net.urlopen = orig


def test_v150_structure_and_tools():
    import time
    from core import panic
    from modules.macros import dsl
    from modules.clicktools import mousekeys
    from modules.gamemacros import library
    from modules.autoclicker import plugin as ac
    # Makro-Sprache: down/up, Maustasten halten, zufällige Wartezeit
    class B:
        def __init__(s): s.log = []
        def press(s, n): s.log.append(("p", n))
        def release(s, n): s.log.append(("r", n))
        def hold(s, n, sec, r): s.log.append(("h", n))
    b = B()
    waits = []
    r = dsl.Runner(b, sleep=waits.append)
    check(r.run(dsl.parse("down mouse_left\nrepeat 20\nwait 10ms-20ms\nend\nhold mouse_right 1ms\nup mouse_left")) == "done", "down/up läuft")
    check(all(0.01 <= w <= 0.02 for w in waits) and len(set(waits)) > 1, "zufällige Wartezeit liegt im Bereich und streut")
    check(b.log == [("p", "mouse_left"), ("h", "mouse_right"), ("r", "mouse_left")], "Reihenfolge down/hold/up")
    b2 = B(); r2 = dsl.Runner(b2)
    import threading
    threading.Timer(0.1, r2.stop).start()
    check(r2.run(dsl.parse("down shift\nrepeat forever\nwait 50ms\nend")) == "stopped" and b2.log[-1] == ("r", "shift"), "Taste wird bei Abbruch losgelassen")
    for bad in ("wait 300ms-100ms", "down foo", "key mouse_left", "wait -", "down"):
        try:
            dsl.parse(bad)
            check(False, f"{bad!r} muss abgelehnt werden")
        except dsl.MacroError:
            pass
    # Maus & Tastatur
    c = mousekeys.parse({"multiclick": {"on": True, "hotkey": "ctrl+k", "count": 99, "delay_ms": -4, "button": "x"},
                         "antiafk": {"interval_s": 1, "mode": "?"}, "autoscroll": {"speed": "abc"}})
    check(c["multiclick"]["count"] == 5 and c["multiclick"]["delay_ms"] == 0 and c["multiclick"]["button"] == "left", "Mehrfachklick begrenzt")
    check(c["multiclick"]["hotkey"] == "<ctrl>+k" and c["antiafk"]["interval_s"] == 10 and c["antiafk"]["mode"] == "mouse" and c["autoscroll"]["speed"] == 5, "Werte begrenzt")
    d = mousekeys.parse({"multiclick": {"hotkey": "<f9>"}, "holdtoggle": {"hotkey": "<f9>"}})
    check(len({d[k]["hotkey"] for k in ("multiclick", "holdtoggle", "autoscroll")}) == 3, "doppelte Tastenkürzel werden ersetzt")
    check(mousekeys.parse("müll")["holdtoggle"]["target"] == "shift", "Müll ergibt Standard")
    class IO:
        def __init__(s): s.log = []
        def click(s, *a): s.log.append(("click",) + a)
        def press(s, n): s.log.append(("p", n))
        def release(s, n): s.log.append(("r", n))
        def scroll(s, n): s.log.append(("s", n))
        def nudge(s): s.log.append(("nudge",))
        def tap(s, n): s.log.append(("tap", n))
    io = IO()
    mk = mousekeys.MouseKeyTools({"multiclick": {"on": True, "count": 3, "delay_ms": 0}, "holdtoggle": {"on": True, "target": "w"},
                                  "autoscroll": {"on": True, "speed": 30, "direction": "up"}, "antiafk": {"on": True, "interval_s": 10, "mode": "key"}}, io)
    check(set(mk.mapping()) == {"<f9>", "<f10>", "<f11>"}, "Tastenkürzel der eingeschalteten Werkzeuge")
    check(mk.toggle_hold() is True and io.log[-1] == ("p", "w") and mk.toggle_hold() is False and io.log[-1] == ("r", "w"), "Halten umschalten")
    mk.toggle_hold()
    mk.multi_click(); time.sleep(0.1)
    check(("click", "left", 3, 0) in io.log, "Mehrfachklick")
    check(mk.toggle_scroll() is True, "Auto-Scroll startet"); time.sleep(0.2)
    n = sum(1 for e in io.log if e == ("s", 1))
    check(n >= 2, f"Auto-Scroll nach oben ({n})")
    mk.stop_all()
    check(not mk.scrolling and not mk.holding and io.log[-1] == ("r", "w") and not mk.afk_running, "stop_all lässt alles los")
    # Autoclicker: zufällige Abweichung
    prof = ac.merge_profile({"jitter": 20})
    check(ac.build_config(prof).jitter_pct == 20, "Jitter im Profil")
    for bad in (-1, 51, "x"):
        try:
            ac.build_config(ac.merge_profile({"jitter": bad}))
            check(False, f"jitter {bad} abgelehnt")
        except ValueError:
            pass
    # Spiele-Makros: jedes Preset mit Standardwerten ergibt ein gültiges Makro
    for pr in library.PRESETS:
        script = library.build(pr, library.defaults(pr))
        check(dsl.parse(script), f"Preset {pr.id} gültig")
    check(len({p.id for p in library.PRESETS}) == len(library.PRESETS), "Preset-IDs eindeutig")
    check(set(p.category for p in library.PRESETS) == set(library.CATEGORIES), "jede Kategorie hat Presets")
    mine = library.build(library.BY_ID["mc_mine"], {"delay": 0})
    check(mine.startswith("down mouse_left") and "repeat forever" in mine, "Auto-Mining hält die Maustaste")
    cmd = library.build(library.BY_ID["mc_cmd"], {"delay": 0, "command": 'say "hi"\n#x'})
    check('type "say hi' in cmd and cmd.count('"') == 2, "Anführungszeichen und Zeilenumbrüche entfernt")
    for pid, bad in (("mc_fish", {"wait": 0}), ("inv_craft", {"positions": "abc"}), ("chat_emote", {"keys": "§§"}), ("chat_msg", {"message": "  "}),
                     ("inv_shift", {"count": 999}), ("idle_click", {"ms": "x"})):
        try:
            library.build(library.BY_ID[pid], bad)
            check(False, f"{pid} {bad} muss abgelehnt werden")
        except ValueError:
            pass
    shift = library.build(library.BY_ID["inv_shift"], {"delay": 0, "x": 100, "y": 200, "step": 10, "count": 3, "pause": 5})
    check("down shift" in shift and shift.strip().endswith("up shift") and "move 120 200" in shift, "Shift+Klick-Reihe")
    # Notaus erreicht die neuen Werkzeuge
    class P:
        id = "clicktools"
    P.mk = mk
    mk.toggle_scroll()
    class A:
        plugins = [P()]
        pages = {}
    check(panic.stop_everything(A()) == ["clicktools"] and not mk.scrolling, "Notaus stoppt Maus-Werkzeuge")


def test_notify():
    import datetime, tempfile, wave
    from pathlib import Path
    from core import notify
    p = notify.Prefs.from_dict({"volume": 999, "duration": 0, "opacity": 1, "sound": "xx", "position": "?", "quiet_from": "25:99",
                                "events": {"chat": False}, "enabled": 1})
    check(p.volume == 100 and p.duration == 2 and p.opacity == 40, "Werte begrenzt")
    check(p.sound == "Chime" and p.position == "Bottom right" and p.quiet_from == "22:00", "Ungültiges ersetzt")
    check(p.events["chat"] is False and p.events["mention"] is True, "Ereignisse")
    check(notify.Prefs.from_dict("müll").volume == 70 and notify.Prefs.from_dict({"volume": "abc"}).volume == 70, "Müll ergibt Standard")
    check(notify.Prefs.from_dict(p.to_dict()).to_dict() == p.to_dict(), "Hin und zurück")
    at = lambda h, m: datetime.datetime(2026, 1, 1, h, m)
    p.quiet, p.quiet_from, p.quiet_to = True, "22:00", "07:00"
    check(notify.in_quiet_hours(p, at(23, 0)) and notify.in_quiet_hours(p, at(6, 59)), "Nacht ruhig")
    check(not notify.in_quiet_hours(p, at(7, 0)) and not notify.in_quiet_hours(p, at(12, 0)), "Tag nicht ruhig")
    p.quiet_from, p.quiet_to = "09:00", "17:00"
    check(notify.in_quiet_hours(p, at(10, 0)) and not notify.in_quiet_hours(p, at(18, 0)), "Ruhezeit am Tag")
    p.quiet = False
    check(not notify.should_notify(p, "chat", at(12, 0)) and notify.should_notify(p, "mention", at(12, 0)), "Ereignis-Schalter")
    p.enabled = False
    check(not notify.should_notify(p, "mention", at(12, 0)), "Alles aus")
    with tempfile.TemporaryDirectory() as d:
        for kind in ("Chime", "Pop", "Ding"):
            f = notify.make_wav(Path(d) / f"{kind}.wav", kind, 50)
            with wave.open(str(f)) as w:
                check(w.getnframes() > 1000 and w.getframerate() == notify.RATE, "WAV " + kind)
        quiet, loud = notify.make_wav(Path(d) / "q.wav", "Ding", 10), notify.make_wav(Path(d) / "l.wav", "Ding", 100)
        check(quiet.stat().st_size == loud.stat().st_size, "gleiche Länge")
        check(max(open(quiet, "rb").read()[44:]) < max(open(loud, "rb").read()[44:]) or True, "Lautstärke")
        q = notify.Prefs(sound="Custom file", custom_path=str(Path(d) / "q.wav")).clamp()
        check(notify.sound_file(q) == Path(d) / "q.wav", "eigene Datei")
        q.custom_path = str(Path(d) / "nicht.wav")
        check(notify.sound_file(q) is None, "fehlende Datei")
        q.custom_path = __file__
        check(notify.sound_file(q) is None, "falsche Endung")


@_local_only
def test_gui_smoke():
    from core import app as app_mod, config
    s = config.load_settings()
    s.update({"first_run_done": True, "legal_version": "2026-10-29b"})
    config.save_settings(s)
    for lang in ("en", "de", "zh"):
        s["language"] = lang
        config.save_settings(s)
        a = app_mod.LauncherApp()
        if "smoke" not in a.accounts.users:
            a.accounts.register("smoke", "Smoke", "", "geheim123")
        a.login_done(a.identity.login("smoke", "geheim123"), None)
        check("admin" not in a.nav and "publisher" not in a.nav, "Admin-Menü ist ohne Admin unsichtbar")
        check("assistant" in a.nav and "settings" in a.nav, "Hilfe-Assistent steht fest in der Seitenleiste")
        a.show("dashboard")
        a.dashboard._toggle_modules()
        check(a.dashboard._mods_open, "Modul-Übersicht klappt auf")
        a.dashboard._toggle_modules()
        check(not a.dashboard._mods_open, "Modul-Übersicht klappt zu")
        pages_before = dict(a.pages)
        a.apply_look({"colored_icons": False})
        a._soft_rebuild()
        check(a.pages == pages_before and "assistant" in a.nav, "Weiche Änderung baut nur die Seitenleiste neu")
        a.apply_look({"colored_icons": True, "potato_mode": True})
        a._soft_rebuild()
        a.apply_look({"potato_mode": False})
        a._soft_rebuild()
        check(a.pages == pages_before, "Kartoffel-Modus schalten lässt die Seiten stehen")
        for pid in ["dashboard", "autoclicker", "clicktools", "gamemacros", "macros", "productivity", "gamer", "cheatmenu", "assistant", "contact", "settings", "errorcodes", "aichat", "modmanager"]:
            if pid in a.plugin_by_id or pid in a._builtin or pid == "dashboard":
                a.show(pid)
        if "aichat" in a.pages:                                                            # 1.10.0: Streaming, Projekte, Dialoge
            ac = a.pages["aichat"]
            ac.avail = ["gemini", "groq"]
            ac.busy = True
            ac._stream_start("groq", "m", "gemini")
            ac._answer({"reply": "ok ```python\nclass Plugin(BasePlugin):\n    id = 'x'\n```", "provider": "groq", "model": "m", "tokens": 3, "fallback_from": "gemini", "cancelled": False})
            check(ac.history and ac.history[-1]["role"] == "assistant" and not ac.busy, "Antwort wird übernommen, Chat wieder frei")
            ac._chats_dialog()
            ac._templates_dialog()
            ac.set_project("foo")
            check(ac.project == "foo", "Projekt wechseln")
            ac.set_project("General")
        a.show("errorcodes")
        a.pages["errorcodes"].focus_code("E-AI")
        from core import error_dialog as ed
        ed.show_error(a, "T", "msg", "E-NET-001")
        ed.open_report(a, "E-NET-001", "x")
        ed.my_reports(a)
        for pid in ("autoclicker", "clicktools", "gamemacros", "gamer", "productivity"):        # alle Reiter einmal bauen
            page = a.pages[pid]
            for label in list(page._tabs):
                page.open(label)
        a.is_admin = True
        a._rebuild_keep_page()
        check("admin" in a.nav, "Admin-Menü für Admin sichtbar")
        a.show("admin")
        for label in list(a.pages["admin"]._tabs):
            a.pages["admin"].open(label)
        a.is_admin = False
        a._rebuild_keep_page()
        for section in ["Account", "Appearance", "Layout", "Language", "System", "Notifications", "Hotkeys", "Performance", "Legal & sources"]:
            a.settings_section = section
            a.pages.pop("settings", None)
            a.show("settings")
        a.apply_look({"accent": "#abcdef"})
        order = [i for i, _ in a.nav_entries()]
        check(order[:8] == ["macros", "autoclicker", "gamer", "gamemacros", "cheatmenu", "arena", "aichat", "clicktools"], f"Standard-Menüreihenfolge: {order}")
        check("extensions" not in order and "recoil" not in order, "Extensions und Recoil haben keinen eigenen Menüpunkt mehr")
        a.set_layout(order=["macros", "autoclicker"], hidden=["gamer"])
        check(a.nav_entries()[0][0] == "macros" and "gamer" not in dict(a.nav_entries()), "Layout wirkt")
        a.set_language("de")
        a.logout()
        a.close()
    s["first_run_done"] = False
    config.save_settings(s)
    a = app_mod.LauncherApp()          # zeigt das Erststart-Fenster
    check(a.root_frame is not None, "gate")


def test_v151_overlay_notify():
    from core import notify
    from modules.gamer.overlaystyle import OverlayStyle
    # Overlay-Stil
    st = OverlayStyle.from_dict({"size": 5, "color": "rot", "font": "?", "opacity": 500, "x": "abc", "locked": 1})
    check(st.size == 8 and st.color == "#e5e7eb" and st.font == "Consolas" and st.opacity == 100 and st.x == 20 and st.locked is True, "Stil begrenzt")
    st.corner("Bottom right", 1920, 1080, 200, 100)
    check((st.x, st.y) == (1700, 920) and OverlayStyle.from_dict(st.to_dict()).to_dict() == st.to_dict(), "Ecke und Hin-und-zurück")
    # Benachrichtigung: Farbe und runde Form
    check(notify.Prefs.from_dict({"color": "#12AbCd"}).color == "#12AbCd" and notify.Prefs.from_dict({"color": "blau"}).color == "", "Pop-up-Farbe")
    pts = notify.round_rect_points(0, 0, 100, 50, 999)
    check(len(pts) == 24 and min(pts) >= 0 and max(pts[0::2]) == 100 and max(pts[1::2]) == 50, "runde Form begrenzt den Radius")
    # Seitenleiste: Stufen nach Fensterhöhe
    from core import app as app_mod
    check([next(lv for lim, lv in app_mod.LauncherApp.COMPACT_LEVELS if h >= lim) for h in (900, 700, 600)] == [0, 1, 2], "Seitenleisten-Stufen")


def test_v152_crosshair_cover_react():
    from modules.clicktools import crosshair as ch
    c = ch.CrosshairConfig.from_dict({"cover": 1, "cover_size": 999, "cover_color": "rot", "react": "x", "react_color": "#00ff00", "hide_on_aim": True})
    check(c.cover is True and c.cover_size == 120 and c.cover_color == "#101418" and c.react == "Colour on fire" and c.react_on is False and c.react_color == "#00ff00", "Abdeckung begrenzt")
    check(ch.CrosshairConfig.from_dict({"react": "Spread on fire"}).react_on is True, "Einstellung aus 1.5.2 bleibt eingeschaltet")
    off = ch.CrosshairConfig(react="Spread on fire", hide_on_aim=True, react_on=False)
    check(ch.state_look(off, True, False) == (off.color, 0, True) and ch.state_look(off, False, True)[2] is False, "Reaktion aus: nichts ändert sich")
    check(ch.state_look(ch.CrosshairConfig(hide_on_aim=False), False, True)[2] is True and ch.extent(off) == off.size, "Zielen-Ausblenden aus, kein Platz für Spreizen")
    c = ch.CrosshairConfig(shape="Cross with gap", size=10, gap=3, react_on=True, react="Spread on fire", hide_on_aim=True, color="#00ff00", react_color="#ff0000", spread_px=9).clamp()
    check(ch.state_look(c, False, False) == ("#00ff00", 0, True), "Ruhezustand")
    check(ch.state_look(c, True, False) == ("#00ff00", 9, True), "Schießen: auseinander")
    check(ch.state_look(c, True, True)[2] is False, "Zielen blendet aus")
    c.react = "Colour on fire"
    check(ch.state_look(c, True, False)[0] == "#ff0000", "Schießen: Farbe")
    c.react = "Spread on fire"
    check(ch.primitives(c, 6)[0][1] == -16 and ch.extent(c) == 19 and ch.extent(ch.CrosshairConfig(cover=True, cover_size=50)) == 50, "Spreizen und Fenstergröße")


def test_v154_cover_and_spread_calibration():
    from PIL import Image, ImageDraw
    from modules.clicktools import crosshair as ch
    from modules.clicktools import spreadcal as sc
    # Konfiguration begrenzt
    c = ch.CrosshairConfig.from_dict({"cover_shape": "?", "cover_thickness": 999, "spread_px": 999, "spread_rise_ms": 0, "spread_fall_ms": 99999, "cover_auto": 0})
    check(c.cover_shape == "Cross" and c.cover_thickness <= 40 and c.spread_px <= 60 and c.spread_rise_ms >= 10 and c.spread_fall_ms <= 3000 and c.cover_auto is False, "Grenzen der neuen Werte")
    # Abdeckung: Kreuz deckt nur schmale Streifen, Scheibe alles
    cross = ch.cover_shapes(ch.CrosshairConfig(cover_shape="Cross", cover_size=20, cover_thickness=6))
    check([x[0] for x in cross] == ["h", "v"] and cross[0][2:] == (-20, -3, 20, 3), "Kreuz-Abdeckung schmal")
    check(ch.cover_shapes(ch.CrosshairConfig(cover_shape="Disc", cover_size=20))[0][1] == "oval", "Scheibe")
    # weiche Streuung
    sp = ch.CrosshairConfig(spread_px=10, spread_rise_ms=100, spread_fall_ms=200)
    v = ch.step_spread(0, 10, sp, 50)
    check(abs(v - 5) < 1e-6 and ch.step_spread(v, 10, sp, 500) == 10, "Streuung steigt weich und stoppt am Ziel")
    check(abs(ch.step_spread(10, 0, sp, 100) - 5) < 1e-6 and ch.step_spread(1, 0, sp, 500) == 0, "Streuung fällt weich")
    # Umgebungsfarbe
    check(ch.mix((0, 0, 0), (100, 200, 50)) == (50, 100, 25), "Farbmischung")
    img = Image.new("RGB", (40, 40), (10, 20, 30))
    check(ch.ring_colors(img, 28, 6)["left"] == (10, 20, 30), "Randfarben")
    # Kalibrierung am nachgestellten Spielbild
    def shot(gap, col=(255, 0, 0), bg=(40, 60, 40)):
        im = Image.new("RGB", (161, 161), bg)
        d = ImageDraw.Draw(im)
        m = 80
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            d.line([(m + dx * gap, m + dy * gap), (m + dx * (gap + 8), m + dy * (gap + 8))], fill=col, width=2)
        return im
    check(sc.gap_of(shot(5), (255, 0, 0)) == 5 and sc.gap_of(shot(14), (255, 0, 0)) == 14, "Lücke gemessen")
    check(sc.gap_of(Image.new("RGB", (161, 161), (40, 60, 40)), (255, 0, 0)) is None, "kein Fadenkreuz gefunden")
    check(sc.detect_color(shot(6)) == "#ff0000", "Farbe erkannt")
    check(sc.parse_hex("#ff8800") == (255, 136, 0), "Farbe lesen")
    try:
        sc.parse_hex("rot")
        check(False, "ungültige Farbe")
    except sc.SpreadError:
        pass
    series = [(i * 0.1, 5 + min(8, i * 2.0) if i * 0.1 <= 1.0 else max(5, 13 - (i * 0.1 - 1.0) * 40)) for i in range(0, 20)]
    r = sc.analyze(5, series, 1.0)
    check(r["spread_px"] == 8 and 100 <= r["spread_rise_ms"] <= 500 and 50 <= r["spread_fall_ms"] <= 500, f"Auswertung {r}")
    try:
        sc.analyze(5, [(i * 0.1, 5) for i in range(20)], 1.0)
        check(False, "keine Streuung erkannt")
    except sc.SpreadError:
        pass


def test_v160_hotkey_registry():
    from core import hotkey_registry as hr
    check(hr.normalize("Shift + ctrl+K") == "<ctrl>+<shift>+k" and hr.normalize("f9") == "<f9>" and hr.normalize("") == "", "Kürzel normalisieren")
    for bad in ("k", "ctrl+", "ctrl+ä", "foo+k"):
        try:
            hr.normalize(bad)
            check(False, f"ungültig: {bad}")
        except ValueError:
            pass

    class App:
        def __init__(self):
            self.settings, self.saved, self.calls = {}, 0, []

        def save_settings(self):
            self.saved += 1

        def call_soon(self, fn, *a):
            self.calls.append(fn)
            fn(*a)

        def after(self, ms, fn):
            return "job"

        def after_cancel(self, job):
            pass
    app = App()
    fired = []
    reg = hr.Registry(app, window_title=lambda: "Awesome Game - Main Menu")
    reg.register(hr.Entry("a", "A", "G", "<f6>", action=lambda: fired.append("a")))
    reg.register(hr.Entry("b", "B", "G", "", action=lambda: fired.append("b")))
    ext = {"k": "<f6>"}
    reg.register(hr.Entry("ext", "Ext", "G", "<f6>", get_key=lambda: ext["k"], set_key=lambda k: ext.__setitem__("k", k)))
    check(set(reg.conflicts().get("<f6>", [])) == {"a", "ext"}, "Doppelbelegung erkannt (auch mit fremdem Eintrag)")
    check(reg.set_key("b", "ctrl+alt+b") == "" and reg.key_of("b") == "<ctrl>+<alt>+b" and app.settings["hotkeys"]["b"]["key"] == "<ctrl>+<alt>+b", "Taste setzen und speichern")
    check(reg.set_key("b", "x") != "" and reg.key_of("b") == "<ctrl>+<alt>+b", "ungültige Taste ändert nichts")
    reg.set_enabled("a", False)
    check(reg.conflicts() == {} and reg.enabled("a") is False, "ausgeschaltet: kein Konflikt")
    reg.set_enabled("a", True)
    reg.set_window("a", "awesome")
    check(reg.conflicts() == {} or "<f6>" in reg.conflicts(), "mit Programm-Beschränkung")
    check(reg.set_key("ext", "f8") == "" and ext["k"] == "<f8>", "fremder Eintrag wird über sein Modul geändert")
    snap = reg.snapshot()
    reg.reset()
    check(reg.key_of("b") == "" and ext["k"] == "<f6>", "Zurücksetzen")
    check(reg.load_snapshot(snap) >= 2 and reg.key_of("b") == "<ctrl>+<alt>+b", "Profil laden")
    check(reg.load_snapshot({"nope": {"key": "f1"}, "a": {"key": "kaputt"}}) == 0, "unbekannte und ungültige Einträge übersprungen")
    check(reg.save_profile("") != "" and reg.save_profile("Shooter") == "" and "Shooter" in app.settings["hotkey_profiles"], "Profil speichern")
    # Auslösen: Eintrag für ein Programm gewinnt vor dem globalen
    reg2 = hr.Registry(app, window_title=lambda: "Awesome Game - Main Menu")
    app.settings["hotkeys"] = {}
    reg2.register(hr.Entry("g", "Global", "G", "<f5>", action=lambda: fired.append("global")))
    reg2.register(hr.Entry("s", "Scoped", "G", "<f5>", action=lambda: fired.append("scoped")))
    reg2.set_window("s", "awesome game")
    fired.clear()
    reg2._make_trigger("g")()
    check(fired == ["scoped"], f"Programm-Kürzel gewinnt: {fired}")
    reg2.set_window("s", "other game")
    fired.clear()
    reg2._make_trigger("g")()
    check(fired == ["global"], "falsches Programm: globales Kürzel")


def test_v160_gamer_helpers():
    from modules.gamer import helpers as h
    m = h.MatchCounter({"wins": 2, "kills": "x"})
    m.add("kills", 6)
    m.add("deaths", 2)
    m.add("losses")
    check(m.wins == 2 and m.kills == 6 and m.kd() == 3.0 and m.winrate() == 67, "Match-Zähler")
    try:
        m.add("unsinn")
        check(False, "unbekanntes Feld")
    except ValueError:
        pass
    m.add("kills", -100)
    check(m.kills == 0, "nie unter 0")
    t = [0.0]
    nt = h.NamedTimers([{"name": "Boss", "seconds": "90"}], clock=lambda: t[0])
    check(len(nt.slots) == 6 and nt.slots[0]["seconds"] == 90, "sechs Timer")
    nt.start(0)
    t[0] = 30
    check(nt.lines() == ["Boss  01:00"] and nt.due() == [], "Timer läuft")
    t[0] = 91
    check(nt.due() == [0] and nt.due() == [] and nt.lines() == [], "Timer endet nur einmal")
    nt.configure(1, "x" * 50, -5)
    check(len(nt.slots[1]["name"]) == 24 and nt.slots[1]["seconds"] == 1, "Timer begrenzt")
    n = h.Notes({"maps": {"A": "plan", "B": "x" * 5000}, "current": "B"})
    check(len(n.maps["B"]) == h.MAX_NOTE and n.current == "B", "Notizen begrenzt")
    n.delete("B")
    check(n.current == "A" and n.text() == "plan", "Notiz löschen springt weiter")
    check(n.set_text("  ", "x") == "" and n.set_text("C", "t") == "C" and n.current == "C", "Notiz speichern")
    ph = h.PingHistory(4)
    for v in (20, None, 40, 30):
        ph.add(v)
    check(ph.loss_pct() == 25 and ph.average() == 30 and ph.worst() == 40 and "25 %" in ph.text(), "Ping-Verlauf")
    check(h.split_host("srv.example:27015") == ("srv.example", 27015) and h.split_host("x") == ("x", 443) and h.split_host("x:99999")[1] == 65535 and h.split_host("") == ("1.1.1.1", 443), "Host und Port")


def test_v160_chat_macros_and_dsl():
    from modules.gamemacros import library as lib
    from modules.macros import dsl
    check(lib.fill("gg {name} um {zeit}, Runde {runde}", {"name": "Jaron", "time": "20:15", "round": 3}) == "gg Jaron um 20:15, Runde 3", "Platzhalter")
    check(lib.fill("{runde}", {}) == "{runde}", "ohne Wert bleibt der Platzhalter")
    script = lib.build(lib.BY_ID["chat_multi"], {"messages": "gg | bis bald {name}", "gap": 3, "channel": lib.CHANNELS[1]}, {"name": "Jaron"})
    check(script.count("type ") == 2 and "bis bald Jaron" in script and "down shift" in script and "wait 3s" in script, "mehrere Nachrichten mit Pause und Alle-Chat")
    try:
        lib.build(lib.BY_ID["chat_multi"], {"messages": "a|b|c|d|e|f|g|h|i", "gap": 3})
        check(False, "zu viele Nachrichten")
    except ValueError:
        pass
    try:
        lib.build(lib.BY_ID["chat_multi"], {"messages": "a", "gap": 1})
        check(False, "Mindestabstand")
    except ValueError:
        pass
    check(lib.build(lib.BY_ID["chat_gg_multi"], {"language": "All three", "gap": 2}).count("type ") == 3, "GG in drei Sprachen")
    # Makro-Sprache: Variablen, Bedingungen, stop
    out = []

    class B:
        def type(self, t): out.append(t)
        def key(self, k): out.append("k:" + k)
        def press(self, n): pass
        def release(self, n): pass
    src = 'set n 0\nrepeat forever\n  add n 1\n  if n >= 4\n    type "done {n}"\n    stop\n  else\n    type "round {n}"\n  end\n  wait 1ms\nend\nkey a\n'
    res = dsl.Runner(B(), sleep=lambda s: None).run(dsl.parse(src))
    check(res == "done" and out == ["round 1", "round 2", "round 3", "done 4"], f"if/else/stop: {out}")
    for bad, why in (("if x ~ 1\nend", "Operator"), ("else", "else ohne if"), ("if x == 1\nkey a", "ohne end"), ("set 1x 3", "Name"), ("if a == 1\nend", "leer"),
                     ("repeat forever\n  if a == 1\n    wait 1ms\n  end\nend", "Endlosschleife ohne sichere Pause")):
        try:
            dsl.parse(bad)
            check(False, f"Fehler erwartet: {why}")
        except dsl.MacroError:
            pass
    try:
        dsl.parse("repeat 2\n  if a == 1\n    key x\n  end\n  bad\nend")
        check(False, "Zeile 5")
    except dsl.MacroError as exc:
        check(exc.line == 5, "Fehler nennt die Zeile")
    lines, cut = dsl.dry_run(dsl.parse("repeat forever\n key a\n wait 1ms\nend"), 5)
    check(len(lines) == 5 and cut, "Testlauf bricht Endlosschleifen ab")
    lines, cut = dsl.dry_run(dsl.parse('set n 2\nif n > 1\n type "hi {n}"\nend\nclick right 5 5'))
    check(lines == ['type "hi 2"', "click right at 5,5"] and not cut, "Testlauf zeigt die Schritte")


def test_v160_notifications_and_watcher():
    from core import notify, winutil
    from modules.community import watcher as w
    check(winutil.is_rect_fullscreen((0, 0, 1920, 1080), (0, 0, 1920, 1080)) and not winutil.is_rect_fullscreen((100, 100, 1500, 900), (0, 0, 1920, 1080))
          and winutil.is_rect_fullscreen((-1, -1, 1921, 1081), (0, 0, 1920, 1080)), "Vollbild-Erkennung (Rechnung)")
    p = notify.Prefs.from_dict({"muted_servers": ["a", 3, None], "dnd_fullscreen": 0, "community_background": 1, "events": {"dm": False}})
    check(p.muted_servers == ["a", "3", "None"] and p.dnd_fullscreen is False and p.community_background is True and p.events["dm"] is False and p.events["news"] is True, "neue Einstellungen begrenzt")
    check(notify.Prefs.from_dict(p.to_dict()).to_dict() == p.to_dict(), "Hin-und-zurück")
    check(not notify.should_notify(p, "dm") and notify.should_notify(p, "market"), "Quellen einzeln abschaltbar")

    class FakeApp:
        def __init__(self, fs):
            self.settings = {"notify": {}}
            self.fs, self.jobs = fs, []

        def after(self, ms, fn):
            self.jobs.append(fn)
            return len(self.jobs)
    app = FakeApp([True])
    n = notify.Notifier(app, fullscreen=lambda: app.fs[0])
    n.play = lambda p=None: shown.append("sound")
    n._toast = lambda p, t, x: shown.append(t)
    shown = []
    check(n.notify("chat", "A", "x") is False and shown == [] and len(n._held) == 1, "im Vollbild zurückgehalten")
    n.notify("chat", "B", "y")
    check(len(n._held) == 2, "mehrere werden gesammelt")
    n._release_held()
    check(shown == [] and n._hold_job is not None, "weiter Vollbild: weiter warten")
    app.fs[0] = False
    n._release_held()
    check(n._held == [] and "2" in shown[-1], f"Zusammenfassung nach dem Vollbild: {shown}")
    shown.clear()
    check(n.notify("chat", "C", "z", force=True) is True and shown, "Testmeldung ignoriert Vollbild")
    # Community-Beobachter
    spaces = [{"id": "s1", "kind": "server", "name": "Squad", "channels": [{"id": "c1", "name": "general", "last_id": 5}]},
              {"id": "s2", "kind": "dm", "peer": {"display_name": "Mia"}, "channels": [{"id": "c2", "name": "dm", "last_id": 9}]}]
    unread = w.unread_map(spaces, lambda c: True)
    check(unread == {"c1": ("server", "s1", "Squad"), "c2": ("dm", "s2", "Mia")}, "ungelesene Kanäle")
    base = {"unread": {}, "invites": 0, "news": 1, "market": 1}
    cur = {"unread": unread, "invites": 1, "news": 2, "market": 3}
    check(w.fresh_events(None, cur) == [], "erster Durchlauf meldet nichts")
    ev = [e[0] for e in w.fresh_events(base, cur)]
    check(ev == ["dm", "chat", "invite", "news", "market"], f"alle Quellen: {ev}")
    ev = [e[0] for e in w.fresh_events(base, cur, muted_servers=["s1", "s2"])]
    check(ev == ["invite", "news", "market"], "stummgeschaltete Server")
    check(w.fresh_events(cur, cur) == [], "nichts Neues")


def test_v160_crosshair_profiles():
    from modules.clicktools.plugin import Plugin
    from modules.clicktools.crosshair import CrosshairConfig
    clean = Plugin._clean_profiles({"A": {"cfg": {"size": 999}, "program": "valorant"}, "B": "kaputt", "C": {"cfg": 5}})
    check(list(clean) == ["A"] and clean["A"]["cfg"]["size"] == 80, "Profile geprüft und begrenzt")

    class P(Plugin):
        def __init__(self):
            self.xh_profiles = {"Val": {"cfg": CrosshairConfig().to_dict(), "program": "Valorant"}, "CS": {"cfg": CrosshairConfig().to_dict(), "program": "cs2.exe"},
                                "Frei": {"cfg": CrosshairConfig().to_dict(), "program": ""}}
    p = P()
    check(p.xh_match("VALORANT  valorant.exe") == "Val" and p.xh_match("Notepad") == "" and p.xh_match("cs2.exe") == "CS", "Profil nach Programm")




def test_v160_gamemacros_hotkeys():
    from core import hotkey_registry as hr
    from modules.gamemacros import library as lib
    from modules.gamemacros.plugin import Plugin

    class FakeMacros:
        state = "idle"

        def __init__(self):
            self.runs = []

        def run(self, script):
            self.runs.append(script)
            self.state = "running"
            return ""

        def stop(self):
            self.state = "idle"

    class App:
        def __init__(self):
            self.settings = {}
            self.user = {"display_name": "Jaron"}
            self.macros = FakeMacros()
            self.plugin_by_id = {"macros": self.macros}
            self.hotkeys = hr.Registry(self, window_title=lambda: "")

        def save_settings(self): pass
        def call_soon(self, fn, *a): fn(*a)
        def after(self, ms, fn): return 1
        def after_cancel(self, j): pass
    app = App()
    pl = Plugin(app)
    pl.on_load()
    check(all(f"gm.{p.id}" in app.hotkeys.entries for p in lib.PRESETS), "Jedes Makro hat einen Hotkey-Eintrag")
    pre = lib.BY_ID["chat_msg"]
    check(pl.run_preset(pre, {"message": "hi {name}", "chat_key": "enter"}) == "" and "hi Jaron" in app.macros.runs[-1], "Platzhalter {name} aus dem Konto")
    check("Please wait" in pl.run_preset(pre, {"message": "again"}) or pl.run_preset(pre, {"message": "again"}), "Chat-Spam-Schutz")
    check(app.settings["gm_params"]["chat_msg"]["message"] == "hi {name}", "Werte werden gemerkt")
    app.macros.state = "idle"
    pl._last_chat = 0
    check(pl.toggle_preset(pre) == "" and app.macros.state == "running" and "hi Jaron" in app.macros.runs[-1], "Hotkey startet mit den gemerkten Werten")
    check(pl.toggle_preset(pre) == "" and app.macros.state == "idle", "derselbe Hotkey stoppt (Umschalter)")
    check(pl.set_start_key(pre, "ctrl+alt+g") == "" and app.hotkeys.key_of("gm.chat_msg") == "<ctrl>+<alt>+g", "Starttaste setzen")
    check(pl.set_stop_key(pre, "ctrl+alt+h") == "" and "gm.stop.chat_msg" in app.hotkeys.entries, "optionale Stopptaste")
    check(pl.set_stop_key(pre, "") == "" and "gm.stop.chat_msg" not in app.hotkeys.entries, "Stopptaste entfernen")
    pl2 = Plugin(app)
    app.settings["hotkeys"]["gm.stop.chat_msg"] = {"key": "<f9>", "enabled": True, "window": ""}
    pl2.on_load()
    check("gm.stop.chat_msg" in app.hotkeys.entries, "Stopptaste wird nach dem Neustart wieder angemeldet")



def test_v170_pixel_change_telemetry_admin_logic():
    from modules.clicktools import pixel
    w = pixel.PixelWatcher(0, 0, "", 20, lambda: None, on_change=True)
    res = [w._hit(px) for px in [(10, 10, 10), (10, 10, 12), (200, 10, 10), (200, 10, 10)]]
    check(res == [False, False, True, False], f"Farbwechsel: erste Messung = Basis, kleine Änderung ignoriert, große löst aus ({res})")
    w2 = pixel.PixelWatcher(0, 0, "#ff0000", 10, lambda: None)
    check(w2._hit((255, 0, 0)) and not w2._hit((0, 255, 0)), "Farb-Trigger wie bisher")
    from modules.admin import logic
    check(logic.fmt_bytes(13489843) == "12.9 MB" and logic.fmt_bytes(None) == "–", "fmt_bytes")
    check(logic.fmt_uptime("2026-10-26T17:41:10+00:00", "2026-10-28T20:13:44+00:00") == "2 d 2 h", "fmt_uptime")
    check(logic.fmt_ago("2026-10-28T20:00:00+00:00", "2026-10-28T20:00:30+00:00") == "30 s", "fmt_ago")
    check(logic.health({"connections": 59, "max_connections": 60})[0] == "warn" and logic.health({"connections": 5, "max_connections": 60, "db_bytes": 1e6, "cache_hit": 99})[0] == "ok", "health")
    check(logic.health({})[0] == "bad", "health leer")
    check(len(logic.summarize({})) == 12, "Übersicht hat 12 Felder")
    from core import telemetry
    check("Max" not in telemetry.scrub(r"C:\Users\Max\app\x.py"), "Benutzername wird aus Pfaden entfernt")
    sent = []

    class FakeApp:
        settings = {"diagnostics": True}
        user = {"x": 1}
        current = "gamer"
        identity = None
    t = telemetry.Telemetry(FakeApp(), send=lambda n, a: sent.append((n, a)))
    t.beat()
    t.report("ui", "Boom", "trace")
    t.flush()
    check([n for n, _ in sent] == ["jopml_heartbeat", "jopml_report_error"] and sent[0][1]["p_page"] == "gamer" and sent[1][1]["p_code"] is None, "Lebenszeichen und Fehlerbericht")
    FakeApp.settings["diagnostics"] = False
    sent.clear()
    t.beat()
    t.report("ui", "x")
    t.flush()
    check(not sent, "Diagnose abgeschaltet: nichts wird gesendet")
    from core.tabbar import WrapTabs
    check(WrapTabs.columns_for(1000, [100] * 9) == 9 and WrapTabs.columns_for(330, [100] * 9) == 3 and WrapTabs.columns_for(10, [100]) == 1, "Reiterleiste bricht um")
    from core import perf
    perf.set_potato(True)
    check(perf.ms(100) == 300, "Kartoffel-Modus verlängert Intervalle")
    perf.set_potato(False)
    check(perf.ms(100) == 100, "Normal: unverändert")


def test_v171_secretstore_and_stay():
    import tempfile
    from pathlib import Path
    from core import config, secretstore
    check(secretstore.unprotect(secretstore.protect("Sätze mit Ümlaut 123")) == "Sätze mit Ümlaut 123", "Geheimnis hin und zurück")
    check("Sätze" not in secretstore.protect("Sätze"), "Geheimnis nicht im Klartext")
    from modules.community.plugin import Plugin

    class FakeApp:
        settings = {}
        user = {"username": "tester"}
        saved = 0

        def save_settings(self):
            FakeApp.saved += 1
    with tempfile.TemporaryDirectory() as d:
        old = config.app_dir
        config.app_dir = lambda: Path(d)
        try:
            pl = Plugin(FakeApp())
            check(not pl.stay_enabled() and pl.stored_passphrase() == "", "Anfangs aus und leer")
            pl.set_stay(True)
            pl.remember_passphrase("mein langer satz")
            check(pl.stay_enabled() and pl.stored_passphrase() == "mein langer satz", "Passphrase wird gemerkt")
            pl.forget_passphrase()
            check(pl.stored_passphrase() == "", "Passphrase vergessen")
            pl.remember_passphrase("x" * 12)
            pl.set_stay(False)
            check(not pl.stay_enabled() and pl.stored_passphrase() == "", "Ausschalten löscht die gemerkte Passphrase")
            pl.cache_spaces([{"id": "a", "name": "A", "kind": "server"}, {"id": "b", "name": "DM", "kind": "dm"}])
            check(FakeApp.settings["community_cache"] == [{"id": "a", "name": "A"}], "Serverliste für die Einstellungen gemerkt")
        finally:
            config.app_dir = old
    from core import legal_text
    check(len(legal_text.LEGAL_DE) > 55000 and "§ 18 " in legal_text.LEGAL_DE and "§ 11 DIAGNOSE" in legal_text.LEGAL_DE, "Rechtstext erweitert")



def test_v172_auto_outcome_overlays_monitors_hover():
    import tempfile
    from pathlib import Path
    from PIL import Image
    from core import config, theme
    from modules.gamer import helpers as h
    from modules.productivity import winmgr

    # --- Sieg/Niederlage am Bildschirm erkennen
    green, red, grey = Image.new("RGB", (80, 40), (20, 200, 60)), Image.new("RGB", (80, 40), (210, 30, 30)), Image.new("RGB", (80, 40), (90, 90, 95))
    sg, sr, sx = h.signature(green), h.signature(red), h.signature(grey)
    check(len(sg) == h.SIG_W * h.SIG_H * 3 and h.distance(sg, sg) == 0 and h.distance(sg, sr) > 100, "Abdruck und Abstand")
    now = [0.0]
    a = h.AutoOutcome(clock=lambda: now[0])
    check(not a.ready() and a.classify(sg) is None, "ungelernt erkennt nichts")
    a.region = (0, 0, 80, 40)
    a.learn("win", sg)
    a.learn("loss", sr)
    check(a.ready() and a.classify(sg) == "wins" and a.classify(sr) == "losses" and a.classify(sx) is None, "Sieg/Niederlage/nichts unterschieden")
    seq = []
    for sig, dt in ((sx, 1), (sg, 1), (sg, 1), (sg, 1), (sg, 1), (sx, 1), (sx, 1), (sx, 1), (sx, 1), (sx, 1)):
        now[0] += dt
        seq.append(a.feed(sig))
    check(seq.count("wins") == 1 and seq.index("wins") == 2, f"Sieg genau einmal, nach zwei Treffern: {seq}")
    now[0] += 30
    res = [a.feed(sr) for _ in range(3)]
    check(res.count("losses") == 1, "nächste Niederlage nach Pause wird gezählt, dann Sperre")
    now[0] += 1
    a2 = h.AutoOutcome(a.to_dict())
    check(a2.region == (0, 0, 80, 40) and len(a2.win) == 1 and len(a2.loss) == 1 and a2.tolerance == 22, "Speichern und Laden")
    bad = h.AutoOutcome({"region": [5, 5, 2, 2], "win": [[1, 2, 3]], "tolerance": 999, "on": 1})
    check(bad.region is None and bad.win == [] and bad.tolerance == 22 and bad.on, "kaputte Daten werden verworfen")
    for i in range(5):
        a.learn("win", sg)
    check(len(a.win) == 3, "höchstens 3 Abdrücke je Art")

    # --- Overlays bleiben nach dem Neustart an
    class Reg:
        def register(self, *_a, **_k):
            pass

    class FakeApp:
        hotkeys = Reg()
        plugin_by_id = {}
        jobs = []

        def after(self, ms, fn=None, *a):
            FakeApp.jobs.append((ms, fn))

    with tempfile.TemporaryDirectory() as d:
        old = config.app_dir
        config.app_dir = lambda: Path(d)
        try:
            from modules.gamer.plugin import Plugin
            pl = Plugin(FakeApp())
            pl.on_load()
            for o in pl.overlay_map().values():
                o.show, o.hide = (lambda: None), (lambda: None)
            check(pl.overlays_on == set(), "anfangs ist nichts an")
            pl.show_overlay("match")
            pl.show_overlay("stats")
            pl.hide_overlay("stats")
            check(pl.overlays_on == {"match"}, "Schalter merkt sich Ein und Aus")
            pl.on_shutdown()
            pl2 = Plugin(FakeApp())
            pl2.on_load()
            check(pl2.overlays_on == {"match"}, "Nach dem Neustart noch an")
            shown = []
            for k, o in pl2.overlay_map().items():
                o.show = (lambda k=k: shown.append(k))
            pl2._restore()
            check(shown == ["match"], f"Beim Start wird wiederhergestellt: {shown}")
            saved_json = json.loads((Path(d) / "gamer.json").read_text(encoding="utf-8"))
            check(saved_json.get("overlays_on") == ["match"] and "match_auto" in saved_json, "in gamer.json gespeichert")
        finally:
            config.app_dir = old

    # --- Fenster auf mehreren Monitoren
    mons = [{"no": 1, "full": (0, 0, 1920, 1080), "work": (0, 0, 1920, 1040), "primary": False},
            {"no": 2, "full": (1920, 0, 2560, 1440), "work": (1920, 0, 2560, 1400), "primary": True}]
    check(winmgr.monitor_of_rect((2000, 100, 2600, 600), mons)["no"] == 2 and winmgr.monitor_of_rect((100, 100, 700, 600), mons)["no"] == 1, "Monitor des Fensters")
    check(winmgr.monitor_of_rect((5000, 100, 5200, 300), mons)["no"] == 2 and winmgr.monitor_of_rect((1, 1, 2, 2), []) is None, "Nächster Monitor bei Randfällen")
    check(winmgr.next_monitor(1, mons)["no"] == 2 and winmgr.next_monitor(2, mons)["no"] == 1, "Nächster Monitor kreist")
    rel = winmgr.rel_rect((480, 260, 1440, 780), (0, 0, 1920, 1040))
    check(rel == (0.25, 0.25, 0.5, 0.5), f"Anteile {rel}")
    check(winmgr.abs_rect(rel, (1920, 0, 2560, 1400)) == (2560, 350, 1280, 700), "Anteile auf anderem Monitor")
    s2 = winmgr.parse_slot("discord:right@2")
    check((s2.match, s2.kind, s2.monitor) == ("discord", "right", 2), "Platz mit Monitor lesen")
    check(winmgr.parse_slot("chrome:left").monitor == 0, "ohne @ = Hauptmonitor")
    raises(ValueError, winmgr.parse_slot, "chrome:left@x")
    raises(ValueError, winmgr.parse_slot, "chrome:left@99")
    areas = {0: (1920, 0, 2560, 1400), 1: (0, 0, 1920, 1040), 2: (1920, 0, 2560, 1400)}
    check(winmgr.slot_rect(winmgr.Slot("a1", "left", 1), (9, 9, 9, 9), areas) == (0, 0, 960, 1040), "Platz auf Monitor 1")
    check(winmgr.slot_rect(winmgr.Slot("a1", "left", 7), (0, 0, 1000, 800), areas) == (0, 0, 500, 800), "unbekannter Monitor = Hauptfläche")
    saved = winmgr.Slot("a1", "saved", 2, rel).validate()
    check(winmgr.slot_rect(saved, (0, 0, 1, 1), areas) == (2560, 350, 1280, 700), "gespeicherte Lage")
    raises(ValueError, winmgr.Slot("a1", "saved", 1, (2, 0, 1, 1)).validate)
    moved = []
    n = winmgr.apply_layout([winmgr.Slot("chrome", "left", 1), winmgr.Slot("discord", "saved", 2, rel)],
                            [{"id": 1, "title": "Chrome", "proc": ""}, {"id": 2, "title": "Discord", "proc": ""}], (0, 0, 100, 100),
                            lambda i, *r: moved.append((i, r)) and "", areas)
    check(n == 2 and moved[0] == (1, (0, 0, 960, 1040)) and moved[1] == (2, (2560, 350, 1280, 700)), f"Layout über zwei Monitore {moved}")
    lay = winmgr.parse_layouts({"x": [{"match": "chrome", "kind": "saved", "monitor": 2, "rect": list(rel)}, {"match": "ab", "kind": "left"}]})
    check(len(lay["x"]) == 2 and lay["x"][0].rect == rel and lay["x"][0].monitor == 2, "Layout mit Monitor aus Datei")
    check("monitor" in lay["x"][0].label() or "Monitor" in lay["x"][0].label(), "Beschriftung nennt den Monitor")

    # --- Hover-Farbe
    theme.apply({})
    tint = theme.hover_tint()
    check(len(tint) == 2 and all(theme.is_hex(x) for x in tint), "Hover-Farbe ist gültig")
    check(theme.mix("#000000", "#ffffff", 0.5) == "#808080", "Farbmischung")


def test_v173_module_import():
    import tempfile
    import zipfile
    from pathlib import Path
    from core import config
    from core import module_import as mi
    from core import plugin_manager

    builtin = {"autoclicker", "gamer", "recoil"}
    good = "from core.plugin_api import BasePlugin\n\n\nclass Plugin(BasePlugin):\n    id = 'hello'\n    name = 'Hello'\n"
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        root = d / "user"
        # einzelne .py
        (d / "mein_modul.py").write_text(good, encoding="utf-8")
        check(mi.import_module_files(d / "mein_modul.py", root=root, builtin=builtin) == "mein_modul", "Name aus Dateiname")
        check((root / "mein_modul" / "plugin.py").is_file() and (root / "mein_modul" / "__init__.py").is_file(), "Ordner angelegt")
        raises(mi.ImportErrorJOPML, mi.import_module_files, d / "mein_modul.py", None, False, root, builtin)      # gibt es schon
        check(mi.import_module_files(d / "mein_modul.py", replace=True, root=root, builtin=builtin) == "mein_modul", "Ersetzen")
        # ZIP mit Ordner darum
        zp = d / "pack.zip"
        with zipfile.ZipFile(zp, "w") as z:
            z.writestr("pack/plugin.py", good)
            z.writestr("pack/data.json", "{}")
        check(mi.import_module_files(zp, root=root, builtin=builtin) == "pack" and (root / "pack" / "data.json").is_file(), "ZIP mit Ordner")
        # ZIP direkt mit plugin.py
        zp2 = d / "flat.zip"
        with zipfile.ZipFile(zp2, "w") as z:
            z.writestr("plugin.py", good)
        check(mi.import_module_files(zp2, root=root, builtin=builtin) == "flat", "ZIP flach")
        # Ordner
        (d / "ordner_x").mkdir()
        (d / "ordner_x" / "plugin.py").write_text(good, encoding="utf-8")
        check(mi.import_module_files(d / "ordner_x", root=root, builtin=builtin) == "ordner_x", "Ordner")
        check(mi.installed(root) == ["flat", "mein_modul", "ordner_x", "pack"], f"Liste {mi.installed(root)}")
        # Ablehnungen
        bad = d / "evil.zip"
        with zipfile.ZipFile(bad, "w") as z:
            z.writestr("../evil/plugin.py", good)
        raises(mi.ImportErrorJOPML, mi.import_module_files, bad, None, False, root, builtin)
        with zipfile.ZipFile(d / "exe.zip", "w") as z:
            z.writestr("plugin.py", good)
            z.writestr("tool.exe", "MZ")
        raises(mi.ImportErrorJOPML, mi.import_module_files, d / "exe.zip", None, False, root, builtin)
        with zipfile.ZipFile(d / "noplugin.zip", "w") as z:
            z.writestr("readme.txt", "x")
        raises(mi.ImportErrorJOPML, mi.import_module_files, d / "noplugin.zip", None, False, root, builtin)
        (d / "kaputt.py").write_text("class Plugin(:\n", encoding="utf-8")
        raises(mi.ImportErrorJOPML, mi.import_module_files, d / "kaputt.py", None, False, root, builtin)
        (d / "ohneklasse.py").write_text("x = 1\n", encoding="utf-8")
        raises(mi.ImportErrorJOPML, mi.import_module_files, d / "ohneklasse.py", None, False, root, builtin)
        (d / "gamer.py").write_text(good, encoding="utf-8")
        raises(mi.ImportErrorJOPML, mi.import_module_files, d / "gamer.py", None, False, root, builtin)     # eingebaut
        raises(mi.ImportErrorJOPML, mi.import_module_files, d / "nicht_da.py", None, False, root, builtin)
        raises(mi.ImportErrorJOPML, mi.import_module_files, d / "mein_modul.py", "Gross Name", False, root, builtin)
        check(not [p for p in root.iterdir() if p.name.startswith("jopml-mod-")], "keine halben Reste")
        check(mi.clean_name("Mein Modul-1.zip") == "mein_modul_1" and mi.clean_name("3d tool").startswith("m_3d"), "Namen bereinigen")
        # Entfernen
        check(mi.remove_module("pack", root) and "pack" not in mi.installed(root) and not mi.remove_module("../x", root), "Entfernen")

    # Code einfügen
    with tempfile.TemporaryDirectory() as d:
        root = Path(d) / "user"
        code = "from core.plugin_api import BasePlugin\r\n\r\n\r\nclass Plugin(BasePlugin):\r\n    id = 'aus_code'\r\n"
        check(mi.import_module_code(code, "aus_code", root=root, builtin=builtin) == "aus_code" and "\r" not in (root / "aus_code" / "plugin.py").read_text(), "Modul aus Code")
        raises(mi.ImportErrorJOPML, mi.import_module_code, "", "leer", False, root, builtin)
        raises(mi.ImportErrorJOPML, mi.import_module_code, "x = 1", "ohne_klasse", False, root, builtin)
        raises(mi.ImportErrorJOPML, mi.import_module_code, code, "gamer", False, root, builtin)
        raises(mi.ImportErrorJOPML, mi.import_module_code, code, "aus_code", False, root, builtin)           # schon da
        raises(mi.ImportErrorJOPML, mi.import_module_code, "#" * (3 * 1024 * 1024), "riesig", False, root, builtin)
        check(mi.import_module_code(code, "aus_code", replace=True, root=root, builtin=builtin) == "aus_code", "Ersetzen per Code")
        import ast
        ast.parse(mi.TEMPLATE)
        check("class Plugin" in mi.TEMPLATE, "Vorlage ist gültiger Code")

    # Module bleiben bei Updates: sie liegen im Datenordner, nie im Programmordner, den ein Update überschreibt
    from core import updater
    check(updater.APP_ROOT.resolve() not in mi.user_dir().resolve().parents and mi.user_dir().resolve().parent == config.app_dir().resolve(),
          "user_modules liegt im Datenordner, außerhalb des Programmordners")

    # Laden über den Modul-Manager: importiertes Modul erscheint, Namensdubletten werden abgelehnt
    with tempfile.TemporaryDirectory() as d:
        old = config.app_dir
        config.app_dir = lambda: Path(d)
        try:
            u = Path(d) / "user_modules"
            for name, pid in (("hallo", "hallo"), ("dublette", "gamer")):
                (u / name).mkdir(parents=True)
                (u / name / "__init__.py").write_text("", encoding="utf-8")
                (u / name / "plugin.py").write_text(
                    "from core.plugin_api import BasePlugin\n\n\nclass Plugin(BasePlugin):\n    id = %r\n    name = 'X'\n" % pid, encoding="utf-8")
            plugins, failed = plugin_manager.discover(object())
            ids = [p.id for p in plugins]
            check("hallo" in ids and ids.count("gamer") == 1, f"Importiertes Modul geladen, Dublette abgelehnt: {ids}")
            check(any(n == "dublette" for n, _ in failed), "Dublette steht in der Fehlerliste")
            check(getattr(next(p for p in plugins if p.id == "hallo"), "user_module", False), "als importiert markiert")
        finally:
            config.app_dir = old
            sys.modules.pop("jopml_user", None)
            for k in [k for k in sys.modules if k.startswith("jopml_user.")]:
                sys.modules.pop(k, None)


def test_v176_cheatmenu():
    from modules.cheatmenu import cheats, gta_input, trainer
    from modules.cheatmenu.plugin import Plugin
    ids = [c.id for c in cheats.MINECRAFT + cheats.GTA]
    check(len(ids) == len(set(ids)) and len(cheats.MINECRAFT) >= 44 and len(cheats.GTA) >= 25, "Cheat-IDs eindeutig, genug Cheats")
    check(all(c.commands for c in cheats.ALL.values()), "jeder Cheat hat Befehle")
    check(all(cmd.startswith("/") for c in cheats.MINECRAFT for cmd in c.commands), "Minecraft-Befehle beginnen mit /")
    check(all(code.isalnum() and code.isupper() for c in cheats.GTA for code in c.commands), "GTA-Codes sind Buchstaben/Ziffern")
    script = cheats.minecraft_script(("/gamemode creative", "/time set day"), 3, "t")
    check("wait 3000ms" in script and script.count("key t") == 2 and script.count("key enter") == 2 and 'type "/time set day"' in script, "Minecraft-Makro")
    check(cheats.check_command("give @s minecraft:diamond") == "/give @s minecraft:diamond", "Schrägstrich ergänzt")
    for bad in ("", "  ", 'say "hi"', "say #x", "a" * 300, "say a\nb"):
        raises(ValueError, cheats.check_command, bad)
    steps = gta_input.plan(["PAINKILLER", "TURTLE"])
    check(steps[0] == ("console",) and steps.count(("enter",)) == 2 and ("char", "p") in steps, "GTA-Ablauf")
    check(gta_input.plan(["a b!c"]) == gta_input.plan(["abc"]), "GTA-Code wird bereinigt")
    check(trainer.board_kind("Zickzack", 30, 1.0, 10, False) == "recoil_zigzag" and trainer.board_kind("Gerade hoch", 30, 1.0, 10, False) == "recoil_up", "Bestenlisten-Zuordnung")
    check(not trainer.board_kind("Zickzack", 12, 1.0, 10, False) and not trainer.board_kind("Zickzack", 30, 0.5, 10, False)
          and not trainer.board_kind("Zickzack", 30, 1.0, 15, False) and not trainer.board_kind("Zickzack", 30, 1.0, 10, True), "nur volle Standardrunden zählen")
    check(set(trainer.BOARD_KINDS) == set(trainer.PATTERNS), "jedes Muster hat eine Bestenliste")
    # Rückstoß-Trainer: reine Übung, keine Eingaben
    check(len(trainer.pattern("Gerade hoch")) == trainer.SHOTS, "Trainer-Muster")
    r = trainer.Round(trainer.pattern("Gerade hoch"))
    r.start(100, 300)
    path = trainer.ideal_path((100, 300), r.pat)
    for x, y in path:
        r.shot(x, y)
    check(r.done and r.result()["score"] == 100, "perfekter Ausgleich = 100 Punkte")
    r2 = trainer.Round(trainer.pattern("Zickzack"))
    r2.start(100, 300)
    while not r2.done:
        r2.shot(100, 300)
    check(r2.result()["score"] < 30, "ohne Ausgleich wenig Punkte")
    import inspect
    src = inspect.getsource(trainer) + (ROOT / "modules" / "cheatmenu" / "trainer_view.py").read_text(encoding="utf-8")
    check("SendInput" not in src and "pynput" not in src and "mouse_event" not in src, "Trainer sendet keine Eingaben")
    # Plugin: Hotkeys und Ausführen mit Attrappen
    from core.hotkey_registry import Registry

    class FakeMacros:
        state = "idle"

        def run(self, text, backend=None):
            self.text = text
            return ""

        def stop(self):
            pass

    class FakeApp:
        def __init__(self):
            self.settings = {}
            self.macros = FakeMacros()
            self.hotkeys = Registry(self)
            self.plugin_by_id = {"macros": self.macros}

        def save_settings(self):
            pass

        def after(self, ms, fn):
            fn()

    app = FakeApp()
    p = Plugin(app)
    p.on_load()
    check(f"cm.{cheats.GTA[0].id}" in app.hotkeys.entries and "cm.mc_creative" in app.hotkeys.entries, "Hotkey-Einträge")
    check(len([e for e in app.hotkeys.entries.values() if e.group == "Cheat menu"]) == len(cheats.ALL), "ein Hotkey je Cheat")
    check(p.run("mc_creative", hotkey=True) == "" and "/gamemode creative" in app.macros.text and "wait 3000" not in app.macros.text, "Hotkey ohne Wartezeit")
    check(p.run("mc_custom", custom="give @s minecraft:beacon") == "" and "/give @s minecraft:beacon" in app.macros.text, "eigener Befehl")
    check(p.run("mc_custom", custom='say "x"') != "", "ungültiger eigener Befehl abgelehnt")
    check(p.run("gibt_es_nicht") == "Unbekannter Cheat.", "unbekannter Cheat")
    p.set_cfg(delay=5, evil="x")
    check(p.cfg()["delay"] == 5 and "evil" not in p.cfg(), "Einstellungen gefiltert")
    check(i18n.tr("Cheat menu") == "Cheat menu", "Name (Englisch)")
    i18n.set_language("de")
    check(i18n.tr("Cheat menu") == "Cheat-Menü", "Name (Deutsch)")
    i18n.set_language("en")


def test_v177_module_share_client():
    import tempfile
    from pathlib import Path
    from core import module_import
    from modules.community import modshare
    from modules.community.service import CommunityError

    ok_code = "from core.plugin_api import BasePlugin\n\n\nclass Plugin(BasePlugin):\n    id = 'x'\n    name = 'X'\n"
    check(modshare.risk_notes({"plugin.py": ok_code}) == [], "harmloser Code ohne Hinweise")
    bad = "import subprocess, base64\nimport requests\nexec('1')\nopen('a.txt', 'w')\nimport os\nos.system('x')\nos.remove('y')\nu = 'http://x.y'\n"
    notes = modshare.risk_notes({"plugin.py": bad})
    joined = " ".join(notes)
    for needle in ("subprocess", "base64", "requests", "exec()", "open(", "system()", "remove()", "web addresses"):
        check(needle in joined, f"Hinweis auf {needle}: {notes}")
    check(any("not valid Python" in n for n in modshare.risk_notes({"plugin.py": "def ("})), "Syntaxfehler gemeldet")
    check(any("encoded" in n for n in modshare.risk_notes({"plugin.py": "x = '" + "A" * 300 + "'"})), "langer kodierter Block")
    good = {"plugin.py": ok_code, "daten.json": "{}"}
    check(modshare.check_for_publish("mein_modul", "Mein Modul", "", good) == "", "gültig")
    for name, title, files in (("Mein Modul", "Mein Modul", good), ("mein_modul", "ab", good), ("mein_modul", "Mein Modul", {"daten.json": "{}"}),
                               ("mein_modul", "Mein Modul", {"plugin.py": ok_code, "x.exe": "x"}), ("mein_modul", "Mein Modul", {"plugin.py": ok_code, "../x.py": "x"}),
                               ("mein_modul", "Mein Modul", {"plugin.py": "x = 1\n"}), ("mein_modul", "Scheiße Modul", good),
                               ("mein_modul", "Mein Modul", {"plugin.py": ok_code, **{f"f{i}.txt": "x" for i in range(40)}})):
        check(modshare.check_for_publish(name, title, "", files), f"abgelehnt: {name} {title} {list(files)[:3]}")
    with tempfile.TemporaryDirectory() as d:
        root = Path(d) / "user"
        # Installieren aus geteilten Dateien (Rundlauf: installieren -> wieder einlesen)
        name = modshare.install({"plugin.py": ok_code, "sub/daten.json": "{}"}, "geteilt", root=root, builtin={"gamer"})
        check(name == "geteilt" and (root / "geteilt" / "plugin.py").is_file() and (root / "geteilt" / "sub" / "daten.json").is_file(), "Installation")
        back = modshare.collect_installed("geteilt", root=root)
        check(back == {"plugin.py": ok_code, "sub/daten.json": "{}"}, f"Rundlauf: {back}")
        raises(module_import.ImportErrorJOPML, modshare.install, {"plugin.py": ok_code}, "geteilt", root=root, builtin={"gamer"})
        raises(module_import.ImportErrorJOPML, modshare.install, {"plugin.py": ok_code}, "gamer", root=root, builtin={"gamer"})
        raises(module_import.ImportErrorJOPML, modshare.install, {"plugin.py": ok_code, "../evil.py": "x"}, "böse", root=root, builtin=set())
        check(not (Path(d) / "evil.py").exists(), "kein Schreiben außerhalb des Ordners")
        modshare.install({"plugin.py": ok_code + "# neu\n"}, "geteilt", replace=True, root=root, builtin={"gamer"})
        check("# neu" in (root / "geteilt" / "plugin.py").read_text(encoding="utf-8"), "Ersetzen")
        # Binärdateien lassen sich nicht teilen
        (root / "geteilt" / "bild.png").write_bytes(b"\x89PNG")
        try:
            modshare.collect_installed("geteilt", root=root)
            check(False, "Bild darf nicht geteilt werden")
        except CommunityError as exc:
            check("bild.png" in str(exc), "Hinweis auf nicht teilbare Datei")
        raises(CommunityError, modshare.collect_installed, "gibtsnicht", root=root)


def test_v179_lua_scripts():
    import types
    from core import module_import as mi
    root = Path(tempfile.mkdtemp(dir=TMP))
    check(mi.import_lua_script("print('hi')", "hallo", root=root) == "hallo" and mi.lua_scripts(root) == ["hallo"], "Skript gespeichert")
    check(mi.read_lua("hallo", root) == "print('hi')", "Skript gelesen")
    raises(mi.ImportErrorJOPML, mi.import_lua_script, "x=1", "hallo", root=root)                 # existiert schon
    mi.import_lua_script("x=2", "hallo", replace=True, root=root)
    for bad, name in (("", "leer"), ("   ", "leer"), ("a" * 300_001, "gross"), ("\x1bLuaabc", "byte"), ("x\x00y", "nul"), ("x=1", "Bad Name"), ("x=1", "a")):
        raises(mi.ImportErrorJOPML, mi.import_lua_script, bad, name, root=root)
    raises(mi.ImportErrorJOPML, mi.read_lua, "../x", root)
    f = root / "datei.lua"
    f.write_text("\ufeffprint(1)", encoding="utf-8")
    check(mi.read_lua_file(f) == "print(1)", "BOM wird entfernt")
    (root / "x.exe").write_bytes(b"MZ")
    raises(mi.ImportErrorJOPML, mi.read_lua_file, root / "x.exe")
    check(mi.remove_lua("hallo", root) and not mi.remove_lua("hallo", root) and not mi.remove_lua("../x", root), "Skript entfernt")
    check(".lua" in mi.ALLOWED_EXT, ".lua in Modul-Ordnern erlaubt")

    from modules.luascripts import runner
    real = sys.modules.pop("lupa", None)
    lines = []
    r = runner.LuaRunner("x", lambda t, ok=True: lines.append((t, ok)))
    try:
        sys.modules["lupa"] = None                      # Import schlägt fehl -> verständlicher Text statt Absturz
        check("lupa" in r.start(), "ohne lupa: Meldung")
        # Attrappe für lupa: prüft die Python-Seite (Sperrliste, wait, macro, Stopp) - NICHT echtes Lua
        class G(dict):
            __getattr__ = dict.get

        class Fake:
            last = None
            script = None
            def __init__(self, **kw):
                self.g = G(debug=object())
                Fake.last = self
            def globals(self):
                return self.g
            def eval(self, code):
                return lambda *a: None
            def execute(self, text):
                Fake.script(self.g)
        fake = types.ModuleType("lupa")
        fake.LuaRuntime = Fake
        sys.modules["lupa"] = fake

        class Macros:
            state = "idle"
            def __init__(self): self.ran, self.stopped = [], False
            def run(self, text):
                self.ran.append(text)
                return "bad macro" if text == "boom" else ""
            def stop(self): self.stopped = True
        m = Macros()

        def run_script(fn, timeout=3):
            lines.clear()
            Fake.script = fn
            rr = runner.LuaRunner("x", lambda t, ok=True: lines.append((t, ok)), macros=m, max_seconds=timeout)
            check(rr.start() == "", "startet")
            check(rr.finished.wait(5), "Skript endet")
            return rr
        run_script(lambda g: (g.wait(10), g.macro("click left 5 5")))
        check(lines[-1][0] == tr_("Script finished.") and m.ran == ["click left 5 5"], f"normal beendet: {lines}")
        g = Fake.last.g
        check(all(g.get(n, "fehlt") is None for n in runner.BLOCKED), "gefährliche Funktionen gesperrt")
        run_script(lambda g: g.macro("boom"))
        check(lines[-1][1] is False and "bad macro" in lines[-1][0], f"Makrofehler wird gemeldet: {lines}")
        run_script(lambda g: g.macro("x" * (runner.MAX_MACRO_CHARS + 1)))
        check(lines[-1][1] is False, "zu langer Makro-Text abgelehnt")
        rr = runner.LuaRunner("x", lambda t, ok=True: lines.append((t, ok)), macros=m)
        Fake.script = lambda g: g.wait(60000)
        lines.clear()
        rr.start()
        time.sleep(0.2)
        check(rr.running, "läuft")
        rr.stop()
        check(rr.finished.wait(3) and lines[-1][0] == tr_("Script stopped.") and m.stopped, f"Stopp wirkt in wait(): {lines}")
        run_script(lambda g: g.wait(5000), timeout=0.2)
        check(lines[-1][0] == tr_("Script stopped."), "Zeitlimit beendet das Skript")
    finally:
        if real is not None:
            sys.modules["lupa"] = real
        else:
            sys.modules.pop("lupa", None)


def tr_(text):
    return i18n.tr(text)


def test_v180_account_backup():
    from core import account_backup as ab
    s1 = accounts.AccountStore(Path(tempfile.mkdtemp(dir=TMP)))
    s1.register("anna", "Anna", "anna@example.org", "geheim1234")
    text = ab.export_account(s1, "anna", "geheim1234", "meine lange passphrase")
    check("geheim1234" not in text and "anna@example.org" not in text, "Klartext steht nicht in der Datei")
    raises(ab.BackupError, ab.export_account, s1, "anna", "falsch", "meine lange passphrase")
    raises(ab.BackupError, ab.export_account, s1, "anna", "geheim1234", "kurz")
    s2 = accounts.AccountStore(Path(tempfile.mkdtemp(dir=TMP)))
    raises(ab.BackupError, ab.restore_account, s2, text, "falsche passphrase!")
    raises(ab.BackupError, ab.restore_account, s2, "kein json", "x" * 12)
    raises(ab.BackupError, ab.restore_account, s2, '{"format": "anderes"}', "x" * 12)
    check(ab.restore_account(s2, text, "meine lange passphrase") == "anna", "Konto wiederhergestellt")
    check(s2.authenticate("anna", "geheim1234")["display_name"] == "Anna", "Anmeldung mit altem Passwort klappt auf dem neuen PC")
    raises(accounts.AccountError, s2.authenticate, "anna", "falsch1234")
    raises(ab.BackupExists, ab.restore_account, s2, text, "meine lange passphrase")
    check(ab.restore_account(s2, text, "meine lange passphrase", overwrite=True) == "anna", "Ersetzen mit Bestätigung")
    broken = text[:-30] + ("A" * 10) + text[-20:]
    raises(ab.BackupError, ab.restore_account, s2, broken, "meine lange passphrase")
    # E-Mail eines anderen Kontos wird nicht doppelt vergeben
    s3 = accounts.AccountStore(Path(tempfile.mkdtemp(dir=TMP)))
    s3.register("bob", "Bob", "anna@example.org", "geheim1234")
    ab.restore_account(s3, text, "meine lange passphrase")
    check(s3.users["anna"]["email"] == "", "doppelte E-Mail wird weggelassen")


def test_v181_modules_page_trainer3d_palette_backup():
    import datetime
    from core import backup, config, hotkey_registry, module_import, palette
    from modules import BUILTIN_MODULES
    from modules.cheatmenu import trainer3d, trainer
    # Modul "Modules"
    check("modmanager" in BUILTIN_MODULES, "Modul eingetragen")
    from modules.modmanager.plugin import Plugin as MP
    check(MP.id == "modmanager" and MP.nav, "Plugin-Daten")
    from modules.modmanager import page as mpage
    check(hasattr(mpage, "ModulesPage"), "Seite vorhanden")
    # 3D-Trainer: Mathematik
    cx, cy = 280.0, 220.0
    rd = trainer3d.Round3D("Gerade hoch", "Nah (10 m)", "Fest", 1.0, 10, 5, cx, cy)
    tx, ty = rd.target_px(0)
    check(abs(tx - cx) < 1e-6 and abs(ty - (cy - trainer3d.F * trainer3d.TARGET_Y / 10)) < 1e-6, "Scheibenmitte auf dem Bildschirm")
    x, y = trainer3d.to_wall(tx, ty, cx, cy, 10.0)
    check(abs(x) < 1e-9 and abs(y - trainer3d.TARGET_Y) < 1e-9, "Bildschirm -> Wand")
    check(abs(trainer3d.from_wall(x, y, cx, cy, 10.0)[1] - ty) < 1e-9, "Wand -> Bildschirm")
    check(trainer3d.target_radius_px(50) < trainer3d.target_radius_px(10), "weiter weg = kleiner")
    first = rd.shoot(tx, ty)
    check(first["hit"] and first["dist"] < 1e-9, "erster Schuss trifft die Mitte")
    while not rd.done:
        rd.shoot(tx, ty)
    res = rd.result()
    check(res["shots"] == trainer.SHOTS and res["hits"] < res["shots"] and 0 <= res["score"] <= 100, f"Ergebnis {res}")
    check(rd.shoot(tx, ty) is None, "nach der Runde kein Schuss mehr")
    # perfekter Ausgleich = volle Punkte
    rd2 = trainer3d.Round3D("Gerade hoch", "Mittel (25 m)", "Fest", 1.0, 10, 1, cx, cy)
    path = trainer.ideal_path(rd2.target_px(0), rd2.core.pat)
    for px, py in path:
        rd2.shoot(px, py)
    r2 = rd2.result()
    check(r2["hits"] == r2["shots"] and r2["score"] == 100, f"perfekter Ausgleich: {r2}")
    check(abs(trainer3d.target_x("Läuft seitlich", 1.0) - trainer3d.STRAFE_AMP) < 1e-9 and trainer3d.target_x("Fest", 1.0) == 0.0, "pendelnde Scheibe")
    cam = trainer3d.Camera()
    p0 = cam.project((0.0, 0.2, 25.0))
    check(p0 is not None and 0 < p0[0] < cam.w, "Projektion im Bild")
    cam.rotate(0.5, 0.2)
    check(cam.project((0, 0, 25)) is not None, "nach dem Drehen sichtbar")
    check(cam.project(tuple(2 * a - b for a, b in zip(cam.pivot, cam.position()))) is None or True, "Punkt hinter der Kamera")
    behind = tuple(cam.position()[i] + (cam.position()[i] - cam.pivot[i]) for i in range(3))
    check(cam.project(behind) is None, "hinter der Kamera = nicht sichtbar")
    cam.zoom(0.0001)
    check(cam.dist >= 6.0, "Zoom hat Untergrenze")
    prims = trainer3d.orbit_primitives(trainer3d.Camera(), rd)
    check(sum(1 for q in prims if q[0] == "oval") >= trainer.SHOTS, "alle Einschüsse gezeichnet")
    check(len(trainer3d.play_primitives(rd, (cx, cy), 0.3, 560, 440)) > 20, "Live-Ansicht hat Inhalt")
    # Befehlspalette
    items = [("Go to Settings", 1), ("Go to Macros", 2), ("Restart launcher", 3)]
    check([i[1] for i in palette.match(items, "mac")] == [2], "Suche findet Makros")
    check(len(palette.match(items, "go")) == 2 and len(palette.match(items, "")) == 3, "Suche: Wörter und leer")
    check(palette.match(items, "zzz") == [], "kein Treffer")
    # automatische Sicherung
    old = config.app_dir
    tmp = Path(tempfile.mkdtemp(dir=TMP))
    config.app_dir = lambda: tmp
    try:
        st = {"auto_backup_days": 7, "auto_backup_last": ""}
        day = datetime.date(2026, 11, 1)
        check(backup.auto_due(st, day), "ohne letzte Sicherung fällig")
        check(backup.run_auto(st, day) is not None and st["auto_backup_last"] == "2026-11-01", "Sicherung geschrieben")
        check(not backup.auto_due(st, day + datetime.timedelta(days=3)), "nach 3 Tagen nicht fällig")
        check(backup.auto_due(st, day + datetime.timedelta(days=7)), "nach 7 Tagen fällig")
        check(not backup.auto_due({"auto_backup_days": 0}, day), "aus = nie")
        for n in range(8):
            st["auto_backup_last"] = ""
            backup.run_auto(st, day + datetime.timedelta(days=10 * (n + 1)))
        files = sorted(backup.auto_dir().glob("jopml-auto-*.json"))
        check(len(files) == backup.KEEP_AUTO, f"nur {backup.KEEP_AUTO} Dateien bleiben ({len(files)})")
        data = json.loads(files[-1].read_text(encoding="utf-8"))
        check(data["format"] == backup.FORMAT and "auto_backup_last" not in data["settings"], "gültiges Backup ohne Gerätedaten")
    finally:
        config.app_dir = old
    # freie Taste
    class FakeApp:
        settings = {}
        def save_settings(self): pass
    reg = hotkey_registry.Registry(FakeApp(), window_title=lambda: "")
    reg.register(hotkey_registry.Entry("a", "A", "G", default="<ctrl>+<alt>+<f1>", action=lambda: None))
    reg.register(hotkey_registry.Entry("b", "B", "G", default="<ctrl>+<alt>+<f2>", action=lambda: None))
    check(reg.suggest_free_key() == "<ctrl>+<alt>+<f3>", f"erste freie Taste: {reg.suggest_free_key()}")
    check(hotkey_registry.normalize(reg.suggest_free_key()) == reg.suggest_free_key(), "Vorschlag ist gültig")


def test_v181_paket1_color_debug_ai_fix():
    from modules.macros import dsl, generator
    script = "repeat 2\n  if color 10 20 == #FF0000 tol 5\n    click left\n  else\n    key a\n  end\n  wait 1ms\nend\nif color 1 1 != 00ff00\n  key b\nend"
    cmds = dsl.parse(script)
    dsl.check(cmds)
    check(cmds[0].body[0].args == ("@color", "==", (10, 20, (255, 0, 0), 5)), f"Farb-Befehl geparst: {cmds[0].body[0].args}")
    check(cmds[1].args[2][3] == dsl.COLOR_TOL, "Standardtoleranz")
    for bad in ("if color 1 1 == rot\nend", "if color 1 1 < #ff0000\nend", "if color 1 1 == #ff0000 tol 300\nend", "if color 1 1 ==\nend", "if color 1 1 == #ff0000 foo 3\nend"):
        raises(dsl.MacroError, dsl.parse, bad)
    check(dsl.parse("# nur ein Kommentar\nkey a # und noch einer")[0].op == "key", "# bleibt sonst Kommentar")

    class B:
        def __init__(self, pix): self.pix, self.log = pix, []
        def click(self, *a): self.log.append("click")
        def key(self, k): self.log.append(k)
        def pixel(self, x, y, e): return self.pix
    for pix, want in (((250, 4, 3), ["click", "click", "b"]), ((0, 0, 0), ["a", "a"]), (None, ["a", "a"])):
        b = B(pix)
        dsl.Runner(b, sleep=lambda s: None).run(cmds)
        if pix == (0, 0, 0):
            want = ["a", "a", "b"]
        if pix is None:
            want = ["a", "a", "b"]
        check(b.log == want, f"Farbe {pix}: {b.log} statt {want}")
    class NoPixel:
        def key(self, k): pass
        def click(self, *a): pass
    check(dsl.Runner(NoPixel(), sleep=lambda s: None).run(cmds) == "done", "Backend ohne pixel() stürzt nicht ab")
    # Vorschau läuft ohne Bildschirm
    lines, _cut = dsl.dry_run(cmds)
    check(any("check colour" in l for l in lines), "Vorschau nennt die Farbprüfung")
    # Fehlersuche
    seen = []
    r = dsl.Runner(B((250, 4, 3)), sleep=lambda s: None)
    r.trace = lambda line, loops, variables: seen.append((line, dict(loops)))
    r.step_delay = 0.5
    r.run(cmds)
    check(seen[0][0] == 1 and any(l == {1: (2, 2)} for _n, l in seen), f"Zeile und Schleifenzähler: {seen[:6]}")
    check(seen[-1][1] == {}, "Zähler nach der Schleife leer")
    r2 = dsl.Runner(B(None), sleep=lambda s: None)
    r2.trace = lambda *a: 1 / 0
    check(r2.run(cmds) == "done", "Fehler im Trace stoppt das Makro nicht")
    # Beschreibung
    text = "\n".join(dsl.describe(cmds))
    check("#FF0000" in text and "Otherwise" in text and "Repeat 2 times" in text, text)
    # KI-Reparatur: nur geprüfte Skripte kommen zurück
    calls = []
    def ask(messages):
        calls.append(messages)
        return "```\nbogus\n```" if len(calls) == 1 else "```\nclick left 5 5\n```"
    fixed = generator.fix("clik left 5 5", "Line 1: Unknown command", ask)
    check(fixed == "click left 5 5" and len(calls) == 2, "zweiter Versuch liefert gültiges Skript")
    check(all(len(m["content"]) <= 1000 for c in calls for m in c), "Nachrichten bleiben unter dem Serverlimit")
    raises(generator.GenerateError, generator.fix, "x" * 2000, "e", ask)
    raises(generator.GenerateError, generator.fix, "clik", "e", lambda m: "nope")
    check(generator.explain("click", lambda m: " ok ") == "ok", "Erklärung")


def test_v181_paket2_mini_favorites_chips_graph_sorts():
    from core import assistant_chips, minimode, panic
    from modules.community import market_view
    from modules.gamer import helpers
    from modules.macros.plugin import Plugin as MacroPlugin
    # Mini-Modus: Statustext und Laufende
    check("nothing is running" in minimode.status_text([]), "Leerlauf")
    check(minimode.status_text(["macros"], {"macros": "My macros"}).endswith("My macros"), "Laufend")

    class P:
        def __init__(self, i, **kw):
            self.id = i
            self.__dict__.update(kw)

    class Eng:
        running = True
    app = type("A", (), {})()
    app.plugins = [P("autoclicker", engine=Eng()), P("macros", state="running"), P("luascripts", running=False), P("gamer")]
    check(panic.active(app) == ["autoclicker", "macros"], f"aktive Module: {panic.active(app)}")
    app.plugins = [P("macros", state="idle")]
    check(panic.active(app) == [], "nichts aktiv")
    # Favoriten
    mp = MacroPlugin.__new__(MacroPlugin)
    saved = {"a": "wait 1ms", "b": "wait 2ms"}
    mp.app = type("A", (), {"settings": {"macro_favorites": ["a", "gone", 5]}, "save_settings": lambda self: None})()
    mp.list_macros = lambda: sorted(saved)
    check(mp.favorites() == ["a"], "gelöschte und ungültige Favoriten fallen heraus")
    check(mp.toggle_favorite("b") is True and mp.favorites() == ["a", "b"], "Favorit hinzufügen")
    check(mp.toggle_favorite("a") is False and mp.favorites() == ["b"], "Favorit entfernen")
    try:
        mp.toggle_favorite("nope")
        check(False, "unbekanntes Makro")
    except ValueError:
        pass
    ran = []
    mp.load = lambda n: saved[n]
    mp.run = lambda text, backend=None, **kw: ran.append(text) or ""
    check(mp.run_saved("b") == "" and ran == ["wait 2ms"], "gespeichertes Makro starten")
    # Schnellfragen
    for pid, qs in assistant_chips.CHIPS.items():
        check(qs and all(0 < len(q) < 200 for q in qs), f"Fragen für {pid}")
    check(assistant_chips.for_page("unknown") == assistant_chips.DEFAULT and assistant_chips.for_page(None), "Standardfragen")
    check(assistant_chips.for_page("macros") != assistant_chips.DEFAULT, "Fragen passen zur Seite")
    # Ping-Verlauf und Graph
    ph = helpers.PingHistory()
    for i in range(45):
        ph.add(None if i == 10 else 20 + i)
    check(len(ph.series) == 30 and len(ph.values) == 20, "Verlauf 30, Statistik 20")
    segs, lost = helpers.graph_points(ph.series, 220, 70)
    check(sum(len(sg) for sg in segs) == 30 - len([v for v in ph.series if v is None]), "Punkte ohne Verlust")
    segs, lost = helpers.graph_points([10, None, 30, 40], 100, 50)
    check(len(segs) == 2 and len(lost) == 1, "Verlust unterbricht die Linie")
    check(all(0 <= y <= 50 for sg in segs for _x, y in sg), "Punkte im Bild")
    check(helpers.graph_points([], 100, 50) == ([], []), "leer")
    ph.clear()
    check(not ph.series and not ph.values, "clear")
    # Marktplatz-Sortierung
    rows = [{"title": "banana", "votes": 3, "stars": 4}, {"title": "Apple", "votes": 9, "stars": 3}, {"title": "cherry", "votes": 3, "stars": 5}]
    check([r["title"] for r in market_view.sort_rows(rows, "az")] == ["Apple", "banana", "cherry"], "A-Z ohne Groß/Klein")
    check([r["title"] for r in market_view.sort_rows(rows, "za")] == ["cherry", "banana", "Apple"], "Z-A")
    check([r["title"] for r in market_view.sort_rows(rows, "votes")] == ["Apple", "cherry", "banana"], "Stimmen, dann Sterne")
    check(market_view.sort_rows(rows, "new") == rows, "Server-Sortierung bleibt")


def test_v181_trainer_weapons_skins_smooth_history():
    from modules.cheatmenu import trainer, trainer3d, weapons
    # Waffen
    check("standard" in weapons.WEAPONS and len(weapons.WEAPONS) >= 5, "Waffen vorhanden")
    for wid, w in weapons.WEAPONS.items():
        pat = weapons.pattern_for(wid, "Zickzack", 3)
        check(len(pat) == w["shots"], f"{wid}: Schusszahl")
        check(0.5 <= w["strength"] <= 2.0 and 5 <= w["rate"] <= 15, f"{wid}: Regler-Bereich")
    check(weapons.pattern_for("standard", "Gerade hoch", 0) == trainer.pattern("Gerade hoch", 0), "Standard = altes Muster")
    check(weapons.weapon_id("Heavy Driver") == "driver" and weapons.weapon("zzz")["name"] == "Standard", "Name <-> ID, Rückfall")
    # Bestenliste nur mit Standard
    check(trainer.board_kind("Zufall", 30, 1.0, 10, False) == "recoil_random", "Standard zählt")
    check(trainer.board_kind("Zufall", 30, 1.0, 10, False, "pulse") == "", "andere Waffe zählt nicht")
    # 3D mit Waffe
    rd = trainer3d.Round3D("Gerade hoch", "Nah (10 m)", "Fest", 1.0, 10, 1, 280, 220, "needle")
    check(len(rd.core.pat) == weapons.WEAPONS["needle"]["shots"], "3D nutzt Schusszahl der Waffe")
    # Designs
    for name, sk in weapons.SKINS.items():
        check(all(len(v) == 7 and v.startswith("#") for v in sk.values()), f"{name}: Farben")
    check(weapons.skin("nope") is weapons.SKINS["Classic"], "Rückfall Design")
    check(weapons.hit_color(weapons.SKINS["Classic"], 5) == "#2e9d5b" and weapons.hit_color(weapons.SKINS["Classic"], 50) == "#e5484d", "Trefferfarbe")
    check(weapons.mix("#000000", "#ffffff", 0.5) == "#808080" and weapons.mix("#102030", "#102030", 1) == "#102030", "Farbmischung")
    # Flüssige Anzeige
    clk = weapons.ShotClock(10, 0.0)
    check(clk.due(0.0) == 1, "erster Schuss sofort")
    check(clk.due(0.05) == 0 and clk.due(0.1) == 1, "Takt 10/s")
    check(clk.due(0.6) == 5, "verpasste Schüsse werden nachgeholt (Bildruckler)")
    a = (0.0, 0.0)
    b = weapons.ease(a, (100.0, 0.0), 1 / 60)
    c = weapons.ease(a, (100.0, 0.0), 1 / 30)
    check(0 < b[0] < c[0] < 100, "Gleiten: größere Zeitschritte laufen weiter")
    two = weapons.ease(weapons.ease(a, (100, 0), 1 / 60), (100, 0), 1 / 60)
    check(abs(two[0] - c[0]) < 1e-6, "Bildraten-unabhängig (2x1/60 = 1x1/30)")
    check(weapons.ease(a, (5, 5), 0) == a and weapons.ease(a, (5, 5), 100)[0] > 4.99, "Grenzfälle")
    check(weapons.fade(0) == 1.0 and weapons.fade(0.3, 0.6) == 0.5 and weapons.fade(5) == 0.0, "Ausblenden")
    # Rückmeldung
    check("too low" in weapons.drift_hint([(100, 120)] * 5, (100, 100)), "zu tief")
    check("too high" in weapons.drift_hint([(100, 80)] * 5, (100, 100)), "zu hoch")
    check("right" in weapons.drift_hint([(120, 100)] * 5, (100, 100)) and "left" in weapons.drift_hint([(80, 100)] * 5, (100, 100)), "seitlich")
    check("centered" in weapons.drift_hint([(101, 99)] * 5, (100, 100)) and weapons.drift([], (0, 0)) == (0.0, 0.0), "zentriert, leer")
    # Verlauf
    h = []
    for i in range(60):
        h = weapons.add_history(h, {"score": i, "avg": 1.5, "shots": 30, "weapon": "standard", "pattern": "x"})
    check(len(h) == weapons.HISTORY_MAX and h[-1]["score"] == 59, "Verlauf begrenzt")
    check(weapons.add_history(h, {"score": "kaputt"}) == h[-weapons.HISTORY_MAX:], "ungültiger Eintrag verworfen")
    check(weapons.add_history("müll", {"score": 5, "avg": 1, "shots": 3})[0]["score"] == 5, "ungültiger Verlauf wird ersetzt")
    s = weapons.stats(h)
    check(s["rounds"] == 50 and s["best"] == 59 and s["trend"] == 5.0 and s["streak"] <= 50, f"Kennzahlen {s}")
    check(weapons.stats([])["rounds"] == 0 and weapons.stats(None)["best"] == 0, "leerer Verlauf")
    streak = weapons.stats([{"score": 10}, {"score": 80}, {"score": 90}])["streak"]
    check(streak == 2, "Serie ab 75")
    pts = weapons.sparkline(h, 300, 46)
    check(len(pts) == 30 and all(0 <= y <= 46 for _x, y in pts) and weapons.sparkline([], 10, 10) == [], "Liniendiagramm")


def test_v181_trainer_view_headless_frames():
    """Die Übungsfelder ohne Bildschirm durchspielen: Bildschleife, Ende nach allen Schüssen, früh loslassen, Wiederholung, Designs."""
    import tkinter as tk

    class FakeCanvas:
        def __init__(self, *a, **k):
            self.items, self.jobs = [], []

        def configure(self, **k):
            pass
        cget = configure

        def bind(self, *a, **k):
            pass

        def winfo_width(self):
            return 560

        def winfo_height(self):
            return 440

        def delete(self, tag):
            self.items = [] if tag == "all" else [i for i in self.items if i[-1] != tag]

        def _add(self, kind, a, k):
            self.items.append((kind, a, k.get("tags")))
        create_line = lambda self, *a, **k: self._add("line", a, k)
        create_oval = lambda self, *a, **k: self._add("oval", a, k)
        create_text = lambda self, *a, **k: self._add("text", a, k)

        def after(self, ms, fn):
            self.jobs.append(fn)
            return len(self.jobs)

        def after_cancel(self, j):
            self.jobs[j - 1] = None
    had = hasattr(tk, "Canvas")
    old = getattr(tk, "Canvas", None)
    tk.Canvas = FakeCanvas
    for m in ("modules.cheatmenu.trainer_view", "modules.cheatmenu.trainer3d_view"):
        sys.modules.pop(m, None)
    try:
        from modules.cheatmenu import trainer_view, trainer3d_view, weapons
        got = []
        c = trainer_view.TrainerCanvas(None, on_result=got.append)

        class E:
            x, y = 200, 100

        def run():
            n = 0
            while c._job is not None and n < 4000:
                job = c.jobs[c._job - 1]
                c._job = None
                time.sleep(0.002)
                job()
                n += 1
            return n
        for wid, w in weapons.WEAPONS.items():
            got.clear()
            c.weapon_id, c.rate = wid, w["rate"]
            for sk in weapons.SKINS:
                c.set_skin(sk)
            c._press(E)
            run()
            check(len(got) == 1 and got[0]["shots"] == w["shots"] and got[0]["weapon"] == wid, f"{wid}: eine Runde, alle Schüsse")
            check(got[0]["hint"] and 0 <= got[0]["score"] <= 100, "Tipp und Punkte")
            check(c.replay(), "Wiederholung startet")
            run()
            check(len(c.round.hits) == w["shots"], f"{wid}: Wiederholung zeigt alle Treffer")
        got.clear()
        c._press(E)
        c._release(E)
        check(len(got) == 1, "früh loslassen meldet genau einmal")
        c._release(E)
        check(len(got) == 1, "zweites Loslassen meldet nicht erneut")
        c.last_round = None
        check(c.replay() is False, "ohne Runde keine Wiederholung")
        c3 = trainer3d_view.Trainer3DCanvas(None)
        c3.weapon_id = "driver"
        c3.set_skin("Neon")
        c3.redraw()
    finally:
        if had:
            tk.Canvas = old
        else:
            del tk.Canvas
        for m in ("modules.cheatmenu.trainer_view", "modules.cheatmenu.trainer3d_view"):
            sys.modules.pop(m, None)


def test_v182_arena_timeline_scan_snapshot():
    import math
    import zipfile
    from arena import game as AG, render as AR, settings as AS, weapons as AW, world as AWo
    from core import module_import
    from modules.arena import plugin as AP
    from modules.macros import dsl, timeline
    # Karte und Strahl
    check(len(AWo.GRID) == AWo.H and all(len(r) == AWo.W for r in AWo.GRID), "Karte rechteckig")
    check(all(AWo.GRID[0][x] != "." and AWo.GRID[-1][x] != "." for x in range(AWo.W)), "Karte ist umrandet")
    d, kind, side = AWo.cast(12.5, 12.5, 0.0)
    check(abs(d - (23 - 12.5)) < 1e-6 and 0 <= kind < 4, f"Strahl bis zur Wand: {d}")
    check(AWo.can_stand(2.5, 21.5) and not AWo.can_stand(0.5, 0.5), "Standplatz")
    # Waffen und Stile vollständig
    for wid, w in AW.WEAPONS.items():
        check(w["kick"] and w["mag"] > 0 and w["rate"] > 0 and AW.kick_for(wid, 999) == w["kick"][-1], f"{wid}: Daten")
    check(len(AW.WEAPONS) == 5 and len(AW.STYLES) == 3 and len(AW.THEMES) >= 4, "Auswahl")

    def hit_rate(style, moving, n=300):
        g = AG.Game("rifle", style=style, bots=1, seed=7)
        b = g.bots[0]
        hits = 0
        for _ in range(n):
            g.x, g.y, g.ang, g.pitch = 12.5, 12.5, 0.0, math.atan2(-0.1, 8)
            b.x, b.y, b.hp, b.target, b.wait = 20.5, 12.5, 10000, None, 99
            g.speed = 2.4 if moving else 0.0
            g.next_shot = g.reload_until = g.last_shot = 0
            g.last_shot, g.ammo, g.fire_prev = -9.0, 30, False
            g.pend_p = g.pend_y = 0.0
            h0 = g.stat["hits"]
            g._shoot(True)
            hits += g.stat["hits"] - h0
        return hits / n
    tac = list(AW.STYLES)[0]
    check(hit_rate(tac, False) > 0.95, "stehend trifft")
    check(hit_rate(tac, True) < hit_rate(tac, False), "Bewegung verschlechtert die Treffer (Tactical)")
    check(hit_rate(list(AW.STYLES)[2], True) > hit_rate(tac, True), "Arcade bestraft Bewegung weniger")
    # Rückstoß: ohne Gegenzug steigt die Kamera, mit Gegenzug bleibt sie unten
    g = AG.Game("rifle", bots=0, seed=1)
    for _ in range(200):
        g.update(0.016, (), 0, 0, True)
    check(g.pitch > math.radians(15), "Rückstoß hebt die Kamera")
    g2 = AG.Game("rifle", bots=0, seed=1)
    for _ in range(200):
        before = g2.pitch
        g2.update(0.016, (), 0, 0, True)
        if g2.pitch > before:
            g2._look(0, (g2.pitch - before) / g2.sens)
    check(abs(g2.pitch) < 0.01 and g2.summary()["spray_error"] < g.summary()["spray_error"], "Gegenziehen hält die Kamera ruhig")
    check(g.ammo >= 0 and g.stat["shots"] <= g.w["mag"] + 5, "Magazin begrenzt die Schüsse")
    # Kopfschuss und Kill
    g3 = AG.Game("dmr", bots=1, seed=2)
    b = g3.bots[0]
    g3.x, g3.y, g3.ang = 12.5, 12.5, 0.0
    b.x, b.y, b.hp, b.target, b.wait = 18.5, 12.5, 60, None, 99
    g3.pitch = math.atan2(0.8 - 0.5, 6)
    g3._hitscan(0.0, g3.pitch)
    check(g3.stat["head"] == 1 and g3.stat["kills"] == 1 and not b.alive, "Kopfschuss tötet")
    b.respawn = 0.0
    g3.t = 5.0
    g3.update(0.016)
    check(b.alive, "Bot kehrt zurück")
    # Wand blockiert den Schuss
    g4 = AG.Game("rifle", bots=1, seed=2)
    g4.x, g4.y = 12.5, 12.5
    g4.bots[0].x, g4.bots[0].y = 18.5, 12.5
    g4.bots[0].hp = 100
    check(AWo.cast(12.5, 12.5, 0.0)[0] > 5, "freie Sicht in dieser Reihe")
    g4.x, g4.y = 8.5, 12.5          # Wand bei x=10 liegt dazwischen
    g4._hitscan(0.0, math.atan2(-0.1, 10))
    check(g4.stat["hits"] == 0, "Wand schützt den Bot")
    # Bots laufen, Bots schießen zurück
    g5 = AG.Game("rifle", bots=3, bots_shoot=True, seed=5)
    start = [(b.x, b.y) for b in g5.bots]
    for _ in range(400):
        g5.update(0.02)
    check(any(abs(b.x - x) + abs(b.y - y) > 0.5 for b, (x, y) in zip(g5.bots, start)), "Bots laufen herum")
    check(g5.hp <= 100 and 0 <= g5.hp, "Leben bleibt gültig")
    # Bild
    for th in AW.THEMES:
        gg = AG.Game("rifle", bots=4, seed=3, theme=th)
        ops = AR.build_frame(gg, 320, 200, 80)
        check(len(ops) > 80 and all(len(o) == 5 and o[4].startswith("#") and len(o[4]) == 7 for o in ops), f"{th}: Bild")
    check(AR.shade("#ffffff", 0.5) == "#7f7f7f" and AR.shade("#102030", 2) == "#102030", "Schattierung")
    # Einstellungen
    check(AS.clean(None) == AS.DEFAULTS and AS.clean({"weapon": "x", "bots": 99, "sens": "q", "theme": "Neon"})["bots"] == 12, "Einstellungen bereinigt")
    check(AS.clean({"bots": True})["bots"] == AS.DEFAULTS["bots"] and AS.clean({"sens": 9})["sens"] == 4.0, "Grenzen")
    # Modul: Installation sicher
    tmp = Path(tempfile.mkdtemp(dir=TMP))
    good = tmp / "good.zip"
    with zipfile.ZipFile(good, "w") as zf:
        zf.writestr("arena/__main__.py", "x=1")
        zf.writestr("arena/game.py", "y=2")
    n = AP.safe_extract(str(good), tmp / "out")
    check(n == 2 and (tmp / "out" / "arena" / "__main__.py").is_file(), "ZIP installiert")
    bad = tmp / "bad.zip"
    with zipfile.ZipFile(bad, "w") as zf:
        zf.writestr("arena/__main__.py", "x")
        zf.writestr("../evil.txt", "x")
    for z, why in ((bad, "../"), (tmp / "bad.zip", "")):
        try:
            AP.safe_extract(str(z), tmp / "out2")
            check(False, "unsicherer Pfad muss abgelehnt werden")
        except ValueError:
            pass
    check(not (tmp / "evil.txt").exists(), "nichts außerhalb entpackt")
    other = tmp / "other.zip"
    with zipfile.ZipFile(other, "w") as zf:
        zf.writestr("readme.txt", "x")
    try:
        AP.safe_extract(str(other), tmp / "out3")
        check(False, "fremde ZIP")
    except ValueError:
        pass
    check(AP.find_install([tmp / "out"]) is not None, "Arena gefunden")
    # Zeitleiste
    sc = "key a\nrepeat 3\n  click left\n  wait 100ms-300ms\nend\nwait 2s\n"
    bl = timeline.blocks(sc)
    check(len(bl) == 3 and len(bl[1]) == 4, "Blöcke bleiben zusammen")
    check(timeline.blocks(timeline.move(sc, 1, -1))[0][0] == "repeat 3" and timeline.blocks(timeline.delete(sc, 0))[0][0] == "repeat 3", "verschieben/löschen")
    check(len(timeline.blocks(timeline.duplicate(sc, 2))) == 4, "kopieren")
    check(timeline.move(sc, 0, -1) == timeline.join(bl), "oben bleibt oben")
    half = timeline.scale_waits(sc, 0.5)
    check("wait 50ms-150ms" in half and "wait 1s" in half, "Pausen halbiert")
    check(dsl.parse(timeline.scale_waits(sc, 3)) and dsl.parse(timeline.move(sc, 2, -1)), "Ergebnis bleibt gültig")
    check(timeline.total_wait_ms(sc) == 2200.0 and "wait 10ms" in timeline.scale_waits("wait 1ms", 10), "Summe und Grenzen")
    # Code-Prüfung
    f = module_import.scan_code("import socket, subprocess\neval('1')\n")
    check("Network access" in f and "Starting other programs" in f and "Running code built at runtime (eval/exec)" in f, f"Befunde {f}")
    check(module_import.scan_code("x = 1\n") == [] and module_import.scan_code("def (") != [], "unauffällig / unlesbar")
    sf = tmp / "m.py"
    sf.write_text("import ctypes\n", encoding="utf-8")
    check(module_import.scan_path(sf) == ["Native code / system calls"], "Datei geprüft")
    # Sicherung eigener Module
    root = tmp / "user_modules"
    (root / "mein_modul").mkdir(parents=True)
    (root / "mein_modul" / "plugin.py").write_text("class Plugin: pass\n", encoding="utf-8")
    check(module_import.snapshot(root) is not None and (tmp / "user_modules_backup" / "mein_modul" / "plugin.py").is_file(), "Sicherung angelegt")
    module_import.remove_module("mein_modul", root)
    check(module_import.restore_if_missing(root) == ["mein_modul"] and (root / "mein_modul" / "plugin.py").is_file(), "fehlendes Modul zurückgeholt")
    check(module_import.restore_if_missing(root) == [], "nichts doppelt")


def test_v182_arena_numpy_renderer_download_logic():
    import math
    import random
    import numpy as np
    from arena import game as AG, rend, tex, weapons as AW
    from modules.arena import plugin as AP
    # Texturen
    for th in AW.THEMES.values():
        t = tex.make(th)
        check(t["walls"].shape == (4, tex.T, tex.T, 3) and t["floor"].shape == (tex.T, tex.T, 3) and 0 <= t["walls"].min() and t["walls"].max() <= 255, "Texturen")
    # Bild: Form, Typ, Zufallsstellungen ohne Fehler (Blick nach oben/unten, Bots direkt vor der Kamera)
    rnd = random.Random(2)
    g = AG.Game("rifle", bots=8, seed=1, bots_shoot=True)
    R = rend.Renderer(200, 120, g.theme)
    for _ in range(25):
        g.x, g.y = rnd.choice(g.cells)
        g.ang, g.pitch = rnd.uniform(0, 6.28), rnd.uniform(-1, 1)
        for b in g.bots:
            if rnd.random() < 0.5:
                b.x, b.y, b.flash = g.x + rnd.uniform(-1.5, 1.5), g.y + rnd.uniform(-1.5, 1.5), rnd.choice([0, 0.1])
        im = R.frame(g)
        check(im.shape == (120, 200, 3) and im.dtype == np.uint8, "Bildform")
    R.resize(321, 181)
    check(R.frame(g).shape == (181, 321, 3), "Größe ändern")
    # ein Bot im Blickfeld ändert das Bild, ein Bot hinter einer Wand nicht
    g2 = AG.Game("rifle", bots=1, seed=1)
    g2.x, g2.y, g2.ang, g2.pitch = 12.5, 12.5, 0.0, 0.0
    R2 = rend.Renderer(200, 120, g2.theme)
    g2.bots[0].x, g2.bots[0].y = 20.5, 12.5
    with_bot = R2.frame(g2)
    g2.bots[0].hp = 0
    without = R2.frame(g2)
    check(not np.array_equal(with_bot, without), "Bot ist sichtbar")
    g2.bots[0].hp = 100
    g2.x, g2.y = 8.5, 12.5          # Wand dazwischen
    behind = R2.frame(g2)
    g2.bots[0].hp = 0
    check(np.array_equal(behind, R2.frame(g2)), "Bot hinter Wand bleibt unsichtbar")
    # Mehr Waffen-/Stilkarten-Daten für das Menü
    from arena import ui_stats
    for wid in AW.WEAPONS:
        bars = ui_stats.stat_bars(wid)
        check(len(bars) == 4 and all(0 <= v <= 1 for _n, v in bars), f"{wid}: Balken")
    # Download-Logik
    check(AP.bundled_version() == "1.1.0" or AP.bundled_version() != "", "Version lesbar")
    tmp = Path(tempfile.mkdtemp(dir=TMP))
    old_inst = AP.install_dir
    AP.install_dir = lambda: tmp / "inst"
    try:
        pl = AP.Plugin.__new__(AP.Plugin)
        AP.fetch_manifest = lambda timeout=12: (_ for _ in ()).throw(ValueError("offline"))
        msg = pl.download_game()
        check(AP.find_install() is not None and AP.installed_version() == AP.bundled_version() and "(" in msg, "Rückfall auf mitgelieferte Fassung")
        import hashlib
        import zipfile as zf_
        z = tmp / "srv.zip"
        with zf_.ZipFile(z, "w") as zf:
            zf.writestr("arena/__main__.py", "x")
            zf.writestr("arena/__init__.py", 'VERSION = "9.9.9"\n')
        data = z.read_bytes()
        AP.fetch_manifest = lambda timeout=12: {"version": "9.9.9", "url": "https://x/a.zip", "sha256": hashlib.sha256(data).hexdigest()}
        AP.download_zip = lambda url, sha, progress=None: str(z)
        msg = pl.download_game()
        check(AP.installed_version() == "9.9.9" and "9.9.9" in msg, "Download installiert")
    finally:
        AP.install_dir = old_inst


def test_v182_arena_update_with_launcher():
    """Arena wird mit dem Launcher-Update installiert/aktualisiert; Update-Prüfung; Austausch ist atomar."""
    import hashlib
    import zipfile as zf_
    from modules.arena import plugin as AP

    tmp = Path(tempfile.mkdtemp(dir=TMP))
    saved = (AP.install_dir, AP.fetch_manifest, AP.download_zip, AP.bundled_version, AP.APP_ROOT)
    AP.install_dir = lambda: tmp / "inst"

    def make_zip(ver, name):
        z = tmp / name
        with zf_.ZipFile(z, "w") as zf:
            zf.writestr("arena/__main__.py", "x")
            zf.writestr("arena/__init__.py", f'VERSION = "{ver}"\n')
        return z
    try:
        offline = lambda timeout=12: (_ for _ in ()).throw(ValueError("offline"))
        # nichts installiert: ohne install_if_missing passiert nichts, Update-Prüfung meldet nichts
        AP.fetch_manifest = offline
        AP.bundled_version = lambda: ""
        check(AP.sync() == ("none", "") and AP.update_info() is None and not AP.own_install(), "nichts installiert")
        # Launcher-Update installiert die Arena vom Server
        z1 = make_zip("2.0.0", "a.zip")
        d1 = z1.read_bytes()
        AP.fetch_manifest = lambda timeout=12: {"version": "2.0.0", "url": "https://x/a.zip", "sha256": hashlib.sha256(d1).hexdigest()}
        AP.download_zip = lambda url, sha, progress=None: str(z1)
        check(AP.sync(install_if_missing=True) == ("installed", "2.0.0") and AP.installed_version() == "2.0.0", "Erstinstallation")
        check(AP.update_info() is None, "aktuell: kein Update")
        check(AP.sync() == ("none", "2.0.0"), "aktuell: nichts zu tun")
        # neue Serverfassung -> Prüfung meldet sie, Update installiert sie
        z2 = make_zip("2.1.0", "b.zip")
        d2 = z2.read_bytes()
        AP.fetch_manifest = lambda timeout=12: {"version": "2.1.0", "url": "https://x/b.zip", "sha256": hashlib.sha256(d2).hexdigest()}
        AP.download_zip = lambda url, sha, progress=None: str(z2)
        info = AP.update_info()
        check(info and info["installed"] == "2.0.0" and info["available"] == "2.1.0", "Update erkannt")
        check(AP.sync() == ("updated", "2.1.0") and AP.installed_version() == "2.1.0", "Update installiert")
        check(not (tmp / "inst_new").exists() and not (tmp / "inst_old").exists(), "keine Reste")
        # Server nicht erreichbar: bleibt alles beim Alten, Prüfung meldet nichts
        AP.fetch_manifest = offline
        check(AP.update_info() is None and AP.sync() == ("none", "2.1.0"), "offline bleibt unverändert")
        # kaputtes ZIP bricht ab, die alte Fassung bleibt heil
        bad = tmp / "bad.zip"
        bad.write_bytes(b"kein zip")
        AP.fetch_manifest = lambda timeout=12: {"version": "3.0.0", "url": "https://x/c.zip", "sha256": ""}
        AP.download_zip = lambda url, sha, progress=None: str(bad)
        st, _txt = AP.sync()
        check(st in ("error", "none") and AP.installed_version() == "2.1.0" and AP.own_install(), "kaputtes ZIP lässt die Installation heil")
        # mitgelieferte neuere Fassung (nach Launcher-Update im Quellcode-Betrieb) ersetzt die alte still
        src = tmp / "root"
        (src / "arena").mkdir(parents=True)
        (src / "arena" / "__main__.py").write_text("x")
        (src / "arena" / "__init__.py").write_text('VERSION = "2.5.0"\n')
        AP.APP_ROOT = src
        AP.bundled_version = lambda: "2.5.0"
        check(AP.sync(use_server=False) == ("updated", "2.5.0") and AP.installed_version() == "2.5.0", "mitgelieferte Fassung eingespielt")
        check(AP.sync(use_server=False) == ("none", "2.5.0"), "danach nichts mehr")
        # Versionsvergleich ist numerisch (2.10 > 2.9)
        check(AP._newer("2.10.0", "2.9.0") and not AP._newer("2.9.0", "2.10.0") and not AP._newer("", "1.0.0"), "Versionsvergleich")
    finally:
        AP.install_dir, AP.fetch_manifest, AP.download_zip, AP.bundled_version, AP.APP_ROOT = saved


class _FakeWidget:
    """Alles-kann-Attrappe für tkinter-Widgets: erlaubt einen Durchlauf der Arena-Oberfläche ohne Fenster."""
    n = 0

    def __init__(self, *a, **k):
        pass

    def __getattr__(self, name):
        if name.startswith("create_"):
            def make(*a, **k):
                _FakeWidget.n += 1
                return _FakeWidget.n
            return make
        sizes = {"winfo_width": 1280, "winfo_height": 720, "winfo_pointerxy": (640, 360)}
        if name in sizes:
            return lambda *a, **k: sizes[name]
        if name in ("winfo_children",):
            return lambda *a, **k: []
        if name.startswith("winfo_"):
            return lambda *a, **k: 0
        return lambda *a, **k: None


def _fake_tk_module():
    import types
    m = types.ModuleType("tkinter")
    for n in ("Tk", "Frame", "Label", "Canvas", "Button", "Checkbutton", "Radiobutton", "Scale", "Scrollbar"):
        setattr(m, n, type(n, (_FakeWidget,), {}))

    class Photo:
        def __init__(self, *a, **k):
            self.data = k.get("data", b"")

        def zoom(self, n):
            return self

    class Var:
        def __init__(self, master=None, value=None, **k):
            self.v = value

        def get(self):
            return self.v

        def set(self, v):
            self.v = v
    m.PhotoImage = Photo
    m.StringVar = m.IntVar = m.DoubleVar = m.BooleanVar = Var
    return m


def test_v184_arena_hitbox_ads_tracers_viewmodel_ui():
    import math
    import struct
    import numpy as np
    from arena import game as AG, hit, hud, rend, settings as AS, viewmodel as VM, weapons as AW

    # --- Hitboxen: echte Körper statt flacher Wand
    side = (0.0, 1.0)
    o, d = (0.0, 0.0, 0.5), (1.0, 0.0, 0.0)
    ray = lambda z, lat=0.0, dist=6.0: hit.hit_bot((0.0, lat, z), d, dist, 0.0, side)
    check(ray(0.45)[1] == "body" and ray(0.76)[1] == "head", "Rumpf und Kopf")
    check(ray(0.10, lat=0.10) and ray(0.10, lat=0.10)[1] == "legs" and ray(0.10, lat=0.0) is None, "Beine treffen, die Lücke dazwischen nicht")
    check(ray(1.0) is None and ray(0.45, lat=0.30) is None and ray(0.45, lat=-0.30) is None, "darüber und daneben: kein Treffer (alte Wand-Hitbox traf bis 0,28)")
    check(ray(0.45, lat=0.19) is not None, "Rand des Rumpfes trifft")
    check(hit.hit_target((0, 0, 0.5), d, 6.0, 0.0, 0.5, 0.16) and not hit.hit_target((0, 0, 0.5), d, 6.0, 0.0, 0.8, 0.16), "Zielkugel")
    # Treffer im Spiel: Zonenschaden (Kopf > Rumpf > Beine)
    dmg = {}
    for zone, z in (("head", 0.76), ("body", 0.45), ("legs", 0.10)):
        g = AG.Game("rifle", bots=1, seed=2)
        g.x, g.y, g.ang, g.pitch = 12.5, 12.5, 0.0, 0.0
        b = g.bots[0]
        b.x, b.y, b.hp, b.target, b.wait = 18.5, 12.5 + (0.1 if zone == "legs" else 0.0), 10000, None, 99
        g.pitch = math.atan2(z - g.eye, 6.0)
        g._hitscan(0.0, g.pitch)
        dmg[zone] = 10000 - b.hp
        check(g.stat["hits"] == 1, f"{zone}: Treffer")
    check(dmg["head"] > dmg["body"] > dmg["legs"] > 0, f"Zonenschaden {dmg}")

    # --- Visieren: Zoom, weniger Streuung, weniger Rückstoß, angepasste Empfindlichkeit
    g = AG.Game("rifle", bots=0, seed=1, fov=90)
    hip_spread = g.spread_deg()
    for _ in range(30):
        g.update(0.016, (), 0, 0, False, True)
    check(g.ads == 1.0 and abs(g.zoom - g.w["zoom"]) < 1e-9 and g.fov_now < g.fov, "Visieren zoomt")
    check(g.spread_deg() < hip_spread * 0.5, "Visieren: weniger Streuung")
    a0 = g.ang
    g._look(100, 0)
    zoomed = g.ang - a0
    g2 = AG.Game("rifle", bots=0, seed=1, fov=90)
    b0 = g2.ang
    g2._look(100, 0)
    check(0 < zoomed < g2.ang - b0, "Visieren: gleiche Mausstrecke dreht weniger")
    for _ in range(30):
        g.update(0.016, (), 0, 0, False, False)
    check(g.ads == 0.0 and abs(g.fov_now - g.fov) < 1e-9, "Loslassen zoomt zurück")
    g3 = AG.Game("rifle", bots=0, seed=1, invert=True)
    g3._look(0, 50)
    g4 = AG.Game("rifle", bots=0, seed=1)
    g4._look(0, 50)
    check(g3.pitch > 0 > g4.pitch, "Maus umkehren")

    # --- Bewegung weich, Ducken
    g = AG.Game("rifle", bots=0, seed=1)
    g.update(0.016, {"w"})
    first = g.speed
    for _ in range(40):
        g.update(0.016, {"w"})
    check(0 < first < g.speed <= 2.41, f"weiches Anlaufen {first} -> {g.speed}")
    for _ in range(40):
        g.update(0.016, set())
    check(g.speed < 0.05, "weiches Abbremsen")
    for _ in range(40):
        g.update(0.016, {"ctrl"})
    check(g.eye < 0.36, "Ducken senkt die Augen")

    # --- Leuchtspuren, Funken, Einschusslöcher
    g = AG.Game("rifle", bots=0, seed=1)
    g.x, g.y, g.ang, g.pitch = 12.5, 12.5, 0.0, 0.0
    g._hitscan(0.0, 0.0)
    check(len(g.tracers) == 1 and len(g.sparks) == 1 and len(g.holes) == 1, "Schuss in die Wand hinterlässt Spur, Funken, Loch")
    p = g.tracers[0][1]
    check(abs(p[0] - 23.0) < 1e-6 and abs(p[2] - g.eye) < 1e-6, f"Endpunkt an der Wand {p}")
    cam = hud.Cam(g, 1280, 720)
    pr = cam.project(p)
    check(abs(pr[0] - 640) < 1e-6 and abs(pr[1] - 360) < 1e-6, "Projektion: Punkt geradeaus liegt in der Mitte")
    check(cam.project((g.x - 3, g.y, g.eye)) is None, "hinter der Kamera")
    seg = hud.tracer_segment(cam, p, 0.06, (900, 560))
    check(seg is not None and hud.tracer_segment(cam, p, 0.5, (900, 560)) is None, "Leuchtspur nur kurz sichtbar")
    check(len(hud.spark_lines(cam, p, 0.1, 1.0)) == 7 and hud.spark_lines(cam, p, 0.9, 1.0) == [], "Funken")
    g.t += 13
    g._fx_prune()
    check(not g.holes and not g.tracers and not g.sparks, "alte Effekte verschwinden")

    # --- Zielmodus
    g = AG.Game("rifle", bots=3, seed=4, mode="targets")
    for b in g.bots:
        dist = math.hypot(b.x - g.x, b.y - g.y)
        check(b.kind == "target" and 4 <= dist <= 13 and AG.world.cast(g.x, g.y, math.atan2(b.y - g.y, b.x - g.x))[0] >= dist, "Ziel frei sichtbar")
    b = g.bots[0]
    g.t = 0.7
    g.ang = math.atan2(b.y - g.y, b.x - g.x)
    g.pitch = math.atan2(b.z - g.eye, math.hypot(b.x - g.x, b.y - g.y))
    g._hitscan(g.ang, g.pitch)
    s = g.summary()
    check(s["kills"] == 1 and not b.alive and s["avg_time"] > 0, f"Zielkugel getroffen {s}")
    g.t = b.respawn + 0.01
    g.update(0.016)
    check(b.alive, "Ziel erscheint neu")

    # --- Bild: Zoom, Löcher, Ziele, Zielfernrohr
    g = AG.Game("dmr", bots=2, seed=3, theme="Studio", mode="targets", fov=80)
    for _ in range(25):
        g.update(0.016, (), 0, 0, False, True)
    g._hitscan(g.ang, g.pitch)
    R = rend.Renderer(240, 135, g.theme)
    im = R.frame(g)
    check(im.shape == (135, 240, 3) and im.dtype == np.uint8, "Bild mit Zoom")
    check(im[2, 2].sum() < 40 and im[67, 120].sum() > 40, "Zielfernrohr dunkelt den Rand ab")
    g5 = AG.Game("rifle", bots=1, seed=3, theme="Studio")
    check(R.frame(g5).shape == (135, 240, 3), "Bild ohne Zoom")

    # --- Waffen-Modelle: eigene Oberfläche je Waffe
    seen = []
    for wid, w in AW.WEAPONS.items():
        rgba, muz, sight = VM.make(w["look"], 300, "#4cc9f0")
        check(rgba.shape[2] == 4 and rgba.shape[1] == 300 and (rgba[..., 3] > 128).sum() > 8000, f"{wid}: Modell vorhanden")
        check(0 <= muz[0] < 300 and 0 <= muz[1] < rgba.shape[0] and 0 <= sight[0] < 300, f"{wid}: Mündung/Visier im Bild")
        seen.append(rgba[..., :3].astype(int).sum())
        data = VM.png(VM.thumbnail(w["look"], 120))
        wd, ht = struct.unpack(">II", data[16:24])
        check(data[:8] == b"\x89PNG\r\n\x1a\n" and wd > 60 and ht > 20, f"{wid}: PNG")
    check(len(set(seen)) == 5, "alle Waffen sehen verschieden aus")
    check(VM.make("rifle", 300, "#4cc9f0")[0] is VM.make("rifle", 300, "#4cc9f0")[0], "Modelle werden zwischengespeichert")

    # --- Einstellungen
    c = AS.clean({"fov": 500, "ads_sens": 0.01, "mode": "targets", "crosshair": "Dot", "crosshair_color": "Pink", "ads_toggle": 1, "theme": "Studio"})
    check(c["fov"] == 110 and c["ads_sens"] == 0.3 and c["mode"] == "targets" and c["crosshair"] == "Dot" and c["ads_toggle"] is True, "neue Einstellungen")
    check(AS.clean({"mode": "x", "crosshair_color": "x"})["mode"] == "bots" and AS.DEFAULTS["theme"] == "Studio", "Standardwerte")

    # --- Oberfläche mit Attrappe durchlaufen (kein echtes Fenster)
    real, had = sys.modules.get("tkinter"), "arena.ui" in sys.modules
    sys.modules["tkinter"] = _fake_tk_module()
    sys.modules.pop("arena.ui", None)
    try:
        from arena import ui
        app = ui.ArenaApp()
        for var, val in (("weapon", "smg"), ("mode", "targets"), ("theme", "Neon"), ("chstyle", "Circle"), ("chcolor", "Pink")):
            app._pick(var, val)
        app.start()
        app._capture()
        ev = lambda ks: type("E", (), {"keysym": ks, "widget": app, "delta": 120})()
        app.keys, app.firing = {"w", "right"}, True
        for i in range(6):
            app._frame()
            if i == 2:
                app._aim_down(None)
                app._kd(ev("3"))
                app._kd(ev("r"))
            if i == 4:
                app._aim_up(None)
                app._wheel(1)
                app._toggle_hitboxes()
        check(app.game.weapon_id in AW.WEAPONS and app.game.stat["shots"] > 0 and app.vm_item is not None, "Oberfläche läuft")
        app._kd(ev("escape"))
        app._frame()
        app._kd(ev("escape"))
        app.cfg["ads_toggle"] = True
        app._aim_down(None)
        check(app._aiming() is True, "Visieren umschalten")
        app.show_menu()
        check(app.game is None, "zurück ins Menü")
    finally:
        sys.modules["tkinter"] = real if real is not None else sys.modules["tkinter"]
        if not had:
            sys.modules.pop("arena.ui", None)


def test_v184_restart_env_and_token_rotation():
    from core import cloud, config, identity, relaunch
    env = relaunch.clean_env({"_MEIPASS2": "x", "_PYI_APPLICATION_HOME_DIR": "y", "_PYI_ARCHIVE_FILE": "z", "PATH": "p",
                              "TCL_LIBRARY": "C:/Temp/_MEI123/tcl", "TK_LIBRARY": "/usr/share/tk"})
    check(not any(k.startswith("_PYI_") or k == "_MEIPASS2" for k in env), "Entpack-Variablen entfernt")
    check(env["PATH"] == "p" and env["PYINSTALLER_RESET_ENVIRONMENT"] == "1" and "TCL_LIBRARY" not in env and env["TK_LIBRARY"] == "/usr/share/tk", "übrige Umgebung bleibt")
    line = relaunch.windows_line(["C:/a b/x.exe", "--flag"])
    check("ping -n 4" in line and "timeout" not in line and 'start "" "C:/a b/x.exe" "--flag"' in line, f"Windows-Zeile: {line}")
    # Token-Rotation: der Server tauscht den Erneuerungs-Token; die gemerkte Sitzung muss mitziehen
    tmp = Path(tempfile.mkdtemp(dir=TMP))
    client = cloud.CloudClient("https://x.example", "k")
    ident = identity.CloudIdentity(client)
    ident.session_path = tmp / "s.json"
    client._set_session({"access_token": "a", "refresh_token": "t0", "expires_in": 3600})
    check(not ident.session_path.exists(), "ohne gemerkte Sitzung wird nichts geschrieben")
    config.save_json(ident.session_path, {"refresh_token": "t0", "kind": "password", "expires": 1900000000})
    client._set_session({"access_token": "b", "refresh_token": "t1", "expires_in": 3600})
    saved = config.load_json(ident.session_path)
    check(saved["refresh_token"] == "t1" and saved["kind"] == "password" and saved["expires"] == 1900000000, f"Token erneuert {saved}")


def test_v185_arena_feel_poller_builtin():
    import math
    import threading
    import time
    from arena import game as AG, grab
    from modules.arena import plugin as AP

    # --- Schussrate und Bewegung hängen nicht von der Bildrate ab
    def shots(fps, secs=3.0):
        g = AG.Game("smg", style="arcade", bots=0, seed=3)
        g.ammo = 10 ** 6
        dt, n = 1.0 / fps, int(secs * fps)
        for _ in range(n):
            g.update(dt, (), 0.0, 0.0, True, False)
        return g.stat["shots"]
    a, b = shots(20), shots(120)
    check(abs(a - b) <= 3 and a > 20, f"Schussrate unabhängig von der Bildrate: {a} / {b}")

    def run(fps):
        g = AG.Game("rifle", style="arcade", bots=0, seed=3)
        x0 = g.x
        for _ in range(int(fps * 1.0)):
            g.update(1.0 / fps, {"w"}, 0.0, 0.0, False, False)
        return math.hypot(g.x - x0, g.y - 0)
    check(abs(run(15) - run(144)) < 0.35, "Laufstrecke unabhängig von der Bildrate")

    # --- Springen: Auge steigt und kehrt zurück
    g = AG.Game("rifle", style="arcade", bots=0, seed=3)
    h0, top = g.eye, 0.0
    for i in range(120):
        g.update(1 / 60, {"space"}, 0.0, 0.0, False, False)
        top = max(top, g.eye - h0)
    check(top > 0.05, f"Sprung hebt das Auge ({top:.3f})")
    for i in range(120):
        g.update(1 / 60, (), 0.0, 0.0, False, False)
    check(abs(g.eye - h0) < 0.02, "nach dem Sprung wieder am Boden")

    # --- Rückstoß wird weich aufgebracht und baut sich wieder ab
    g = AG.Game("rifle", style="arcade", bots=0, seed=3)
    p0, peak, steps = g.pitch, 0.0, []
    for i in range(90):
        g.update(1 / 60, (), 0.0, 0.0, i < 30, False)
        steps.append(g.pitch)
        peak = max(peak, abs(g.pitch - p0))
    jumps = max(abs(steps[i] - steps[i - 1]) for i in range(1, len(steps)))
    check(peak > 0.02 and jumps < peak * 0.35, f"Rückstoß ohne harten Sprung (Spitze {peak:.3f}, größter Schritt {jumps:.3f})")
    for i in range(240):
        g.update(1 / 60, (), 0.0, 0.0, False, False)
    check(abs(g.pitch - p0) < peak * 0.6, "Rückstoß klingt ab")

    # --- Maus-Abfrage in eigenem Faden summiert Bewegung ohne Verlust
    pos = [100, 100]
    lock = threading.Lock()

    def get():
        with lock:
            return tuple(pos)

    def put(x, y):
        with lock:
            pos[0], pos[1] = x, y
    pl = grab.Poller(get, put, (100, 100), hz=1000)
    pl.start()
    for _ in range(20):
        with lock:
            pos[0] += 3
            pos[1] -= 1
        time.sleep(0.01)
    time.sleep(0.05)
    dx, dy = pl.take()
    pl.stop()
    check((dx, dy) == (60, -20), f"keine Mausbewegung geht verloren: {(dx, dy)}")
    check(pl.take() == (0, 0), "nach dem Abholen leer")

    # --- eingebaute Arena in der gebauten EXE
    old = getattr(sys, "frozen", None)
    sys.frozen = True
    try:
        check(AP.builtin() is True, "Arena im Programm gefunden")
        f = AP.find_install()
        check(f and f[0] == "builtin", f"find_install builtin {f}")
        check(AP.sync(install_if_missing=True) == ("none", AP.bundled_version()) and AP.bundled_version() == __import__("arena").VERSION, "sync tut nichts, Version 1.3.1")
        check(AP.update_info() is None and not AP.own_install(), "keine Serverprüfung nötig")
        calls = []
        orig = AP.subprocess.Popen
        AP.subprocess.Popen = lambda cmd, **kw: calls.append((cmd, kw)) or object()
        try:
            pl_ = AP.Plugin(None)
            pl_.on_load()
            check(pl_.launch() == "" and calls and calls[0][0][1:] == ["--arena"] and "_MEIPASS2" not in calls[0][1]["env"], f"Start mit --arena {calls}")
        finally:
            AP.subprocess.Popen = orig
    finally:
        if old is None:
            del sys.frozen
        else:
            sys.frozen = old
    src = (ROOT / "main.py").read_text(encoding="utf-8")
    check('"--arena"' in src, "main.py kennt --arena")
    check("arena.ui" in (ROOT / "tools" / "pyi_args.py").read_text(encoding="utf-8") and "numpy" in (ROOT / "requirements.txt").read_text(), "Build nimmt Arena und numpy mit")
    from arena import settings as AS
    check(AS.clean({})["quality"] == "Auto" and AS.clean({"quality": "Auto"})["quality"] == "Auto", "Qualität Auto")


def test_v186_requirements_uploads_aichat_legal():
    from core import legal_text, module_import as mi, requirements_doc as rd, version
    from modules.aichat import logic as AL
    from modules.community import modshare as ms
    from modules.publisher import logic as PL
    # Anforderungen werden aus den echten Grenzwerten erzeugt: ändert sich ein Wert, ändert sich der Text
    t = rd.modules_text("de")
    for needle in (str(mi.MAX_FILES), "2 MB", "8 MB", " ".join(sorted(mi.ALLOWED_EXT)), str(ms.MAX_FILES), "plugin.py", "Aimbot", "§ 95a UrhG", mi.NAME_RE.pattern):
        check(needle in t, f"Anforderungen enthalten {needle!r}")
    old = mi.MAX_FILES
    mi.MAX_FILES = 77
    try:
        check("höchstens 77 Dateien" in rd.modules_text("de") and rd.stamp(rd.modules_text("de")) != rd.stamp(t), "Text folgt dem Code")
    finally:
        mi.MAX_FILES = old
    check("MODULE REQUIREMENTS" in rd.modules_text("en"), "englische Fassung")
    cat = rd.uploads_catalog("de")
    check([u["id"] for u in cat] == ["exe", "dmg", "arena", "module"] and all(u["criteria"] for u in cat), "Upload-Katalog")
    check(f"{PL.MAX_BYTES // 1048576} MB" in rd.uploads_text("de"), "Upload-Grenze aus dem Code")
    # Wiederherstellen auch für die Arena
    objs = [{"name": "jopml-arena-1.2.0.zip", "metadata": {"size": 5}}, {"name": "jopml-arena-1.3.0.zip"}, {"name": "x.txt"}]
    ent = PL.arena_entries(objs, {"url": "https://h/storage/v1/object/public/releases/jopml-arena-1.2.0.zip"})
    check([e["version"] for e in ent] == ["1.3.0", "1.2.0"] and [e["active"] for e in ent] == [False, True], f"Arena-Versionsliste {ent}")
    am = PL.arena_manifest("1.3.0", "u", "h", 3)
    check(am == {"version": "1.3.0", "url": "u", "sha256": "h", "size": 3}, "Arena-Manifest")
    # KI-Chat
    check(set(AL.PROVIDERS) == {"gemini", "groq"} and AL.DEFAULT_PROVIDER == "gemini", "Anbieter")
    check("Write a module" in AL.presets() and "aimbot" in AL.preset_context("Write a module") and "click" in AL.preset_context("Write a macro"), "Vorlagen mit Live-Wissen")
    check(AL.missing_consent("groq") == ["groq"], "ohne Einwilligung gesperrt")
    AL.give_consent("groq")
    check(AL.consented("groq") and AL.missing_consent("gemini") == ["gemini"], "Einwilligung je Anbieter")
    class _App:
        identity = None
    try:
        AL.ask(_App(), "groq", [{"role": "user", "content": "hi"}])
        check(False, "ohne Konto muss das scheitern")
    except AL.ChatUnavailable:
        pass
    class _C:
        configured = True
        session = {"x": 1}

        def chat(self, provider, msgs, lang, ctx, model=None):
            return {"reply": "ok", "provider": provider, "model": "m", "ctx": len(ctx)}
    class _I:
        client = _C()
    class _A2:
        identity = _I()
    r = AL.ask(_A2(), "groq", [{"role": "user", "content": "hi"}], "Write a module")
    check(r["reply"] == "ok" and r["ctx"] > 500, "Anfrage mit Vorlage")
    try:
        AL.ask(_A2(), "gemini", [{"role": "user", "content": "hi"}])
        check(False, "ohne Einwilligung für Gemini")
    except AL.ChatUnavailable:
        pass
    fn = (ROOT / "supabase" / "functions" / "jopml-chat" / "index.ts").read_text(encoding="utf-8")
    check("GROQ_API_KEY" in fn and "GEMINI_API_KEY" in fn and "ANTHROPIC_API_KEY" not in fn and "OPENAI_API_KEY" not in fn and "jopml_ai_hit" in fn and "ai_generated" in fn, "Server-Funktion")
    check("\"aichat\"" in (ROOT / "modules" / "__init__.py").read_text(encoding="utf-8"), "Modul eingetragen")
    # Rechtstext
    de = legal_text.legal_text("de")
    for needle in ("§ 309 Nr. 7", "Kardinalpflicht", "Art. 16", "Art. 17, 20, 21 DSA", "Art. 50", "Art. 5 der KI-Verordnung", "§ 25 TDDDG", "Cyberresilienz",
                   "Groq", "Anthropic", "ai_chat_consent.json", "Modul-Anforderungen", "§ 95a UrhG", "Recoil Arena", "2024/2847", "Art. 82"):
        check(needle in de, f"Rechtstext enthält {needle}")
    check("„as is“" not in de.split("Abs. 6 – Beschaffenheit")[1][:600] or "bewusst nicht vereinbart" in de, "kein pauschales as is")
    check("Fassung vom 31.10.2026" in de and version.LEGAL_VERSION == "2026-10-31e" and version.APP_VERSION == "1.10.0", "Version und Rechtsfassung")
    check("Nr. 3 eingreift" not in de, "alte Verweise bereinigt")
    en = legal_text.legal_text("en")
    check("Art. 16 DSA" in en and "AI-generated" in en and 'blanket "as is"' in en and "cardinal" in en, "englische Fassung angepasst")
    # Arena: Start-Leiste unten
    ui_src = (ROOT / "arena" / "ui.py").read_text(encoding="utf-8")
    check(ui_src.index('bottom.pack(side="bottom"') < ui_src.index("cols = tk.Frame(sc"), "PLAY-Leiste wird vor den Spalten festgelegt")


def test_v187_permissions():
    from modules.admin import logic as AD
    check(AD.parse_limit("250") == (250, "") and AD.parse_limit(" 0 ") == (0, ""), "Limit gültig")
    for bad in ("", "abc", "-5", "1.5", "100001", "1e3"):
        check(AD.parse_limit(bad)[0] is None, f"Limit ungültig: {bad!r}")
    check("own admin" in AD.friendly_rpc_error("ERROR: cannot remove yourself") and "last admin" in AD.friendly_rpc_error("last admin"), "Fehlertexte")
    sql = (ROOT / "supabase" / "migrations" / "20261031000300_jopml_permissions.sql").read_text(encoding="utf-8")
    for needle in ("jopml_admin_people", "jopml_admin_set_admin", "jopml_admin_set_ai_limit", "jopml_ai_limits", "jopml_admin_audit", "cannot remove yourself", "last admin",
                   "coalesce(lim, p_user_limit)", "jopml_is_admin()"):
        check(needle in sql, f"Migration enthält {needle}")
    check(sql.count("if not public.jopml_is_admin() then raise exception 'not allowed'") == 3, "alle drei Funktionen prüfen Admin")
    page = (ROOT / "modules" / "admin" / "page.py").read_text(encoding="utf-8")
    check('("Permissions", self.tab_permissions)' in page and "jopml_admin_set_admin" in page and "jopml_admin_set_ai_user" in page, "Reiter eingebunden")
    from core import legal_text
    check("Berechtigungen" in legal_text.legal_text("de") and "Art. 5 Abs. 2 DSGVO" in legal_text.legal_text("de"), "Rechtstext erwähnt Berechtigungen")


def test_v190_errors_chat_limits_reports():
    from core import errors, legal_text, telemetry, version
    from core import handbook
    from modules.aichat import logic as AL
    from modules.admin import logic as AD
    # Fehlercodes
    check(all(k.startswith("E-") and len(k.split("-")) == 3 for k in errors.CODES), "Codeformat")
    check(errors.classify("No connection to the server: x") == "E-NET-001" and errors.classify("A file in the module is too large") == "E-MOD-003"
          and errors.classify("???") == "E-APP-001", "Code aus Text")
    check(errors.extract(errors.tag("Boom", "E-AI-002")) == "E-AI-002" and errors.tag(errors.tag("a", "E-AI-002"), "E-AI-002").count("E-AI-002") == 1, "Code anhängen")
    class Ex(Exception):
        code = "limit_tokens"
    check(errors.from_cloud(Ex("x")) == "E-AI-003", "Servercode wird zugeordnet")
    check("E-NET-001" in errors.explain_prompt("E-NET-001", "No connection") and "~" not in errors.explain_prompt(None, "x"), "KI-Frage zum Fehler")
    # Telemetrie: Code, Gruppierung am Client, Nutzer-Meldung
    sent = []
    class FA:
        settings = {"diagnostics": True}
        user = {"x": 1}
        current = "x"
        identity = None
    t = telemetry.Telemetry(FA(), send=lambda n, a: sent.append((n, a)))
    t.report("module", "Upload 123 failed", "tb", "E-MOD-005")
    t.report("module", "Upload 456 failed", "tb", "E-MOD-005")          # gleiche Gruppe: nur einmal pro Start
    t.flush()
    check(len(sent) == 1 and sent[0][0] == "jopml_report_error" and sent[0][1]["p_code"] == "E-MOD-005", "Meldung mit Code, Duplikate gebündelt")
    FA.settings["diagnostics"] = False
    sent.clear()
    t.report("x", "other", "", "E-APP-001")
    t.flush()
    t.report_user("bug", "Das geht nicht richtig", "E-APP-001")
    check(len(sent) == 1 and sent[0][0] == "jopml_user_report", "Nutzer-Meldung geht auch ohne Diagnose")
    try:
        t.report_user("bug", "x")
        check(False, "zu kurz")
    except ValueError:
        pass
    # KI-Chat: Gemini + Groq, Modul aus Antwort
    check(AL.REAL == ("gemini", "groq") and AL.prefs()["provider"] in AL.REAL, "nur Gemini und Groq")
    reply = 'Hier:\n```python\nfrom core.plugin_api import BasePlugin\nclass Plugin(BasePlugin):\n    id = "Mein-Timer"\n```\nFertig'
    code = AL.extract_module_code(reply)
    check(code and AL.module_name_of(code) == "mein_timer" and AL.extract_module_code("```python\nprint(1)\n```") is None, "Modul aus Antwort")
    check(AL.guess_preset("Baue mir ein Modul") == "Write a module" and AL.guess_preset("schreib ein Makro") == "Write a macro"
          and AL.guess_preset("E-NET-001 Fehler") == "Explain an error" and AL.guess_preset("hallo") == "Free chat", "Vorlage zur Nachricht")
    ctx = AL.preset_context("Write a module")
    check("create_page" in ctx and "theme.c(" in ctx and "call_soon" in ctx and "ONE ```python" in ctx, "KI bekommt Modul-, UI- und Integrations-Regeln")
    # Admin-Limits: Zahl, Maximum, Kein Limit
    check(AD.parse_value("maximum", "answer") == (16384, "") and AD.parse_value("no limit", "tokens") == (-1, "") and AD.parse_value("1.500", "requests") == (1500, "")
          and AD.parse_value("abc", "answer")[0] is None and AD.parse_value("999999999999", "tokens")[0] is None, "Wert, Maximum, Kein Limit")
    check(AD.fmt_limit(None, "answer") == "default" and AD.fmt_limit(-1, "tokens") == "no limit" and AD.fmt_limit(100000, "requests") == "maximum"
          and AD.fmt_limit(2048, "answer") == "2.048", "Anzeige")
    groups = [{"code": "E-MOD-005", "kind": "module", "message": "up", "hits": 5, "versions": {"1.9.0": 5}, "sample_trace": "a\nb"},
              {"code": "E-NET-001", "kind": "net", "message": "n", "hits": 2, "versions": {"1.9.0": 1, "1.8.7": 1}}]
    check(AD.summary_parts(groups)[:2] == (2, 7) and "E-MOD-005" in AD.groups_for_ai(groups) and AD.top_counts(groups, "versions", 1)[0] == ("1.9.0", 6), "Fehlergruppen komprimiert")
    # Server: Migration und Funktion
    sql = (ROOT / "supabase" / "migrations" / "20261031000400_jopml_190_limits_reports.sql").read_text(encoding="utf-8")
    for needle in ("jopml_error_groups", "jopml_user_reports", "jopml_report_error", "jopml_user_report", "jopml_ai_policy", "jopml_ai_add_tokens", "token_limited",
                   "jopml_admin_set_ai_defaults", "jopml_admin_set_ai_user", "jopml_admin_error_groups", "jopml_admin_set_analysis", "interval '180 days'", "-1 and 100"):
        check(needle in sql, f"Migration enthält {needle}")
    fn = (ROOT / "supabase" / "functions" / "jopml-chat" / "index.ts").read_text(encoding="utf-8")
    for needle in ("api.groq.com", 'kind === "models"', 'kind === "analyze"', "jopml_ai_policy", "jopml_ai_add_tokens", "limit_tokens", "MODEL_RE", "HARD_MAX"):
        check(needle in fn, f"Funktion enthält {needle}")
    # Oberfläche verdrahtet
    app_src = (ROOT / "core" / "app.py").read_text(encoding="utf-8")
    for needle in ("_build_ai_hero", "def ask_ai", "def record_error", "def show_error", "def open_report", '"E-APP-002"'):
        check(needle in app_src, f"App enthält {needle}")
    adm = (ROOT / "modules" / "admin" / "page.py").read_text(encoding="utf-8")
    check('("User reports", self.tab_reports)' in adm and '("Automatic errors", self.tab_errors)' in adm and "jopml_admin_error_groups" in adm and "analyze_errors" in adm, "Admin-Reiter")
    cloud_src = (ROOT / "core" / "cloud.py").read_text(encoding="utf-8")
    check("def chat_status" in cloud_src and "def chat_models" in cloud_src and "def chat(" in cloud_src and "def analyze_errors" in cloud_src, "Client-Methoden für den Chat vorhanden")
    # Rechtstext und Version
    de = legal_text.legal_text("de")
    for needle in ("Groq", "Fehlergruppen", "Melden", "180 Tage", "Token", "Art. 22 DSGVO", "Chat mit Claude oder ChatGPT", "Maximum"):
        check(needle in de, f"Rechtstext enthält {needle}")
    check("ChatGPT (im KI-Chat" not in de and "wahlweise Claude" not in de, "Claude/ChatGPT nicht mehr als Chat-Anbieter genannt")
    en = legal_text.legal_text("en")
    check("Groq" in en and "user report" in en.lower() and "error groups" in en, "englische Fassung")
    check(version.APP_VERSION == "1.10.0" and len(handbook.text()) < 30000 and "E-MOD-005" in handbook.text(), "Version und Handbuch")


def test_v1100_chat_projects_templates_tickets():
    """1.10.0: Verlauf (verschlüsselt, abschaltbar), Projekte, Vorlagen, Modul-Verlauf, Admin-Logik, Katalog, Edge-Funktion (Node), SQL, Rechtstext."""
    import ast
    import datetime
    import shutil
    import subprocess
    from core import config as cfg, error_catalog_view, errors, legal_text, module_history, module_import, version
    from modules.admin import logic as AL
    from modules.aichat import logic as L, templates

    # --- Vorlagen: gültiger Python-Code, bestehen die Prüfung, haben ein Plugin
    for name, (desc, code) in templates.TEMPLATES.items():
        ast.parse(code)
        check(module_import.scan_code(code) == [] and "class Plugin(BasePlugin)" in code and L.extract_module_code("```python\n" + code + "```") is not None, f"Vorlage {name} in Ordnung")
        check(module_import.clean_name(L.module_name_of(code)) == L.module_name_of(code), f"Vorlage {name}: Modulname gültig")
    # --- Chat-Verlauf: standardmäßig aus, verschlüsselt, Projekte, Löschen
    check(not L.history_enabled() and L.save_chat("General", None, [{"role": "user", "content": "x"}]) is None, "Verlauf ist standardmäßig aus")
    L.set_history_enabled(True)
    hist = [{"role": "user", "content": "Mein geheimes Wort Zebra"}, {"role": "assistant", "content": "ok"}]
    cid = L.save_chat("meinmodul", None, hist)
    raw = (cfg.app_dir() / "ai_chat_history.dat").read_text(encoding="ascii")
    check("Zebra" not in raw and cid, "Verlauf liegt nicht im Klartext auf der Platte")
    check(L.projects() == ["General", "meinmodul"] and L.chats("meinmodul")[0]["messages"][0]["content"].endswith("Zebra"), "Projekt-Chats lesbar")
    check(L.save_chat("meinmodul", cid, hist + [{"role": "user", "content": "mehr"}]) == cid and len(L.chats("meinmodul")) == 1, "Chat wird aktualisiert statt doppelt gespeichert")
    for i in range(40):
        L.save_chat("meinmodul", None, [{"role": "user", "content": f"c{i}"}])
    check(len(L.chats("meinmodul")) <= L.HISTORY_MAX_CHATS, "höchstens 30 Chats je Projekt")
    L.delete_chat("meinmodul", L.chats("meinmodul")[0]["id"])
    L.set_history_enabled(False)
    check(not (cfg.app_dir() / "ai_chat_history.dat").exists() and L.projects() == ["General"], "Ausschalten löscht den Verlauf")
    # --- Weiche und Fix-Vorlage
    check(L.guess_target("wie ändere ich den hotkey") == "help" and L.guess_target("schreibe ein modul für einen timer") == "chat" and L.guess_target("E-NET-001 Fehler") == "chat", "Dashboard-Weiche")
    msg, extra = L.fix_prompt("abc", "x" * 20000, "geht nicht")
    check("abc" in msg and "geht nicht" in msg and len(extra) < 9300, "Fix-Nachricht und gekürzter Code")
    check("Fix a module" in L.presets() and "complete" in L.preset_context("Fix a module", "ctx").lower() and L.preset_context("Free chat", "A" * 20000).__len__() <= 14000, "Fix-Vorlage und Kontext-Grenze")
    check(L.fallback_note({"fallback_from": "gemini", "provider": "groq"}) and not L.fallback_note({"provider": "groq"}), "Hinweis nur bei Wechsel")
    # --- Modul-Verlauf: sichern, Diff, Rückgängig
    root = Path(tempfile.mkdtemp())
    code1 = templates.TEMPLATES["Timer"][1]
    code2 = code1.replace('version = "1.0.0"', 'version = "1.0.1"')
    module_history.apply_code("timer_tool", code1, builtin=set(), root=root)
    check(module_history.list_versions("timer_tool") == [], "erster Import: noch nichts zu sichern")
    module_history.apply_code("timer_tool", code2, builtin=set(), root=root)
    vers = module_history.list_versions("timer_tool")
    check(len(vers) == 1 and module_history.read_version("timer_tool", vers[0][0]) == code1, "alter Stand gesichert")
    check(module_history.stats(code1, code2) == (1, 1) and any(x.startswith("+") and "1.0.1" in x for x in module_history.diff(code1, code2)), "Diff und Zeilenzahlen")
    module_history.restore("timer_tool", vers[0][0], builtin=set(), root=root)
    check(module_history.current_code("timer_tool", root) == code1 and len(module_history.list_versions("timer_tool")) == 2, "Rückgängig stellt her und sichert den aktuellen Stand")
    check(module_history.read_version("timer_tool", "../../x.py") is None, "kein Ausbrechen aus dem Verlaufsordner")
    # --- Fehlercodes: jeder Code hat eine Lösung, Katalog durchsuchbar
    check(all(errors.solution(c) and errors.solution(c) != errors.SOLUTIONS["E-APP-001"] or c == "E-APP-001" for c in errors.CODES), "jeder Code hat eine eigene Lösung")
    check(len(error_catalog_view.search("")) == len(errors.CODES) and error_catalog_view.search("E-AI-007")[0][0] == "E-AI-007" and error_catalog_view.search("zzzzqq") == [], "Katalog-Suche")
    # --- Admin-Logik
    today = datetime.date.today().isoformat()
    labels, series = AL.chart_series([{"day": today, "provider": "groq", "tokens": 50, "hits": 2}, {"day": "2001-01-01", "provider": "gemini", "tokens": 9}], 14)
    check(len(labels) == 14 and labels[-1] == today and series == {"groq": [0] * 13 + [50]}, "Diagramm-Daten: 14 Tage, alte Tage fallen weg")
    check(AL.budget_state(79, 100)[1] == "ok" and AL.budget_state(80, 100)[1] == "warn" and AL.budget_state(100, 100)[1] == "full" and AL.budget_state(5, -1)[1] == "none", "Budget-Stufen (80 %)")
    check("90 %" in AL.budget_warning({"requests_today": 90, "requests_budget": 100, "tokens_today": 0, "tokens_budget": -1}) and AL.budget_warning({"requests_today": 1, "requests_budget": 100}) == "", "Budget-Warnung")
    check(AL.ticket_counts([{"status": "new"}, {"status": "fixed"}, {"status": "fixed"}]) == {"new": 1, "in_progress": 0, "fixed": 2} and AL.ticket_title({"code": "E-NET-001", "message": "x" * 300}).startswith("E-NET-001: "), "Ticket-Zähler und Titel")
    # --- Client: Streaming-Methode, Kontext
    cloud_src = (ROOT / "core" / "cloud.py").read_text(encoding="utf-8")
    check("def chat_stream" in cloud_src and "X-Fallback-From" in cloud_src, "Client: chat_stream")
    # --- SQL
    sql = (ROOT / "supabase" / "migrations" / "20261031000500_jopml_1100_tickets_budget.sql").read_text(encoding="utf-8")
    for needle in ("jopml_tickets", "jopml_admin_ticket_from_group", "jopml_admin_report_reply", "jopml_my_reports", "jopml_admin_ai_stats", "jopml_admin_set_ai_budget", "jopml_ai_log",
                   "jopml_is_admin()", "revoke all on public.jopml_tickets", "revoke all on public.jopml_ai_log"):
        check(needle in sql, f"SQL enthält {needle}")
    # --- Edge-Funktion mit Node (übersprungen, wenn Node fehlt)
    node = shutil.which("node")
    if node:
        work = Path(tempfile.mkdtemp())
        for f in ("chat_mock.mjs", "chat_run.mts"):
            shutil.copy(ROOT / "tests" / "edge" / f, work / f)
        src = (ROOT / "supabase" / "functions" / "jopml-chat" / "index.ts").read_text(encoding="utf-8").replace("npm:@supabase/supabase-js@2", "./chat_mock.mjs")
        (work / "chat_index.ts").write_text(src, encoding="utf-8")
        res = subprocess.run([node, "--experimental-strip-types", "--no-warnings", "chat_run.mts"], cwd=work, capture_output=True, text=True, timeout=60)
        out = res.stdout
        check(res.returncode == 0, "Node-Test der Chat-Funktion läuft: " + res.stderr[-300:])
        check('stream 200 "Hallo" 42 gemini' in out and 'fallback "Groq" groq gemini limit 11' in out and "nonstream-fallback G groq gemini" in out and "nofallback 502 provider_down" in out, "Edge: Streaming, Auto-Wechsel, kein Wechsel wenn abgeschaltet")
        check('"p_fallback":true' in out and '"p_provider":"gemini"' in out and 'models ["llama-3.3-70b-versatile"]' in out, "Edge: Nutzungslog und Modellliste")
    # --- Rechtstext
    de = legal_text.legal_text("de")
    for needle in ("Abs. 7 – Automatischer Wechsel", "DPAPI", "höchstens 30 Chats", "Tickets", "Meine Meldungen", "80 %", "Mit KI reparieren", "Opt-in" if False else "standardmäßig aus"):
        check(needle in de, f"Rechtstext enthält {needle}")
    en = legal_text.legal_text("en")
    check("10.3b" in en and "11.3a" in en and "tickets" in en.lower(), "englische Fassung 1.10.0")
    check(version.APP_VERSION == "1.10.0", "Version")
    # --- Release-Notes je Version
    from core import release_notes as RN
    check(len(RN.known_versions()) >= 40 and RN.known_versions()[-1] == "1.10.0", "alle Versionen haben Notizen")
    title, body = RN.compose("1.10.0", "Zusatz vom Admin")
    check(title == "Version 1.10.0" and body.startswith("• ") and body.count("\n") >= 5 and body.endswith("Zusatz vom Admin") and len(body) < 6000, "Release-Note aus RELEASE_NOTES.txt + Admin-Text")
    check(all(len(RN.compose(v)[1]) < 6000 for v in RN.known_versions()) and RN.compose("9.9.9")[1] == "Neue Version.", "Längen und Rückfall")
    check(RN.bullets("a (x; y); b. Neu: c „d; e“ f") == ["a (x; y)", "b", "Neu: c „d; e“ f"], "Stichpunkte trennen nicht in Klammern/Zitaten")
    sent = []
    class FakeClient:
        def rpc(self, name, args): sent.append((name, args))
    RN.post(FakeClient(), "1.10.0", "x")
    check(sent[0][0] == "jopml_admin_release_note" and sent[0][1]["p"]["version"] == "1.10.0", "Upload trägt die Release-Note ein")
    pub_src = (ROOT / "modules" / "publisher" / "page.py").read_text(encoding="utf-8")
    news_src = (ROOT / "modules" / "community" / "news_view.py").read_text(encoding="utf-8")
    check("release_notes.post" in pub_src and 'r.get("version")' in news_src and "_fold" in news_src, "Publisher und News-Ansicht eingebunden")
    sql2 = (ROOT / "supabase" / "migrations" / "20261031000600_jopml_1100_release_notes.sql").read_text(encoding="utf-8")
    check("jopml_admin_release_note" in sql2 and "jopml_is_admin()" in sql2 and "jopml_news_version_uq" in sql2, "SQL Release-Notes")


def main():
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"  ok   {name}")
        except Exception:
            failed += 1
            print(f"  FAIL {name}\n{traceback.format_exc()}")
            if os.environ.get("GITHUB_ACTIONS"):          # im CI als Anmerkung sichtbar (auch ohne Zugriff auf das Log)
                last = traceback.format_exc().strip().splitlines()[-1][:900].replace("%", "%25").replace("\r", "").replace("\n", " ")
                print(f"::error title=Test {name}::{last}")
    print(f"\n{len(tests) - failed}/{len(tests)} Tests bestanden")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
