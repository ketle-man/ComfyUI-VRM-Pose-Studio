"""テキストから音声を作成(TTS)と、その API 設定。3D Pose Editor の pose_audio_server.py と同じ仕組み。

  GET/POST /vps/api/tts/settings   API 設定(エンジン・接続先・既定の声)
  GET      /vps/api/tts/health     選択中のエンジンへの接続テスト
  GET      /vps/api/tts/speakers   VOICEVOX の話者(スタイル)一覧
  POST     /vps/api/tts/generate   {text, voice?} → assets/audio/tts_*.wav|mp3 に保存し、アセット項目を返す

・設定は 3D Pose Editor と同じ <output>/vrm_pose_editor/api_settings.json を読み書きする(一度の設定で両方から使える)
・Lemonade(OpenAI 互換 /api/v1/audio/speech、Kokoro)/ VOICEVOX(/audio_query → /synthesis)
・接続先は「この PC(ループバック)の決まったポート」だけ。要求や api_settings.json からは変えられない(SSRF 対策)。
  ポートを変えるときは、このカスタムノードのフォルダに tts_endpoints.json を手で置く: {"lemonade_port": 13305, "voicevox_port": 50021}
・エンジンへ接続するルートと設定の保存は、ComfyUI を動かしている PC で開いた画面からだけ使える(request_guard.py)
・上流の応答本文は利用者へ返さずログに残す
"""

import asyncio
import http.client
import json
import logging
import re
import urllib.parse
from datetime import datetime

from aiohttp import web

from .config import ASSETS_DIR, POSE_EDITOR_OUT, ROOT_DIR
from .request_guard import local_only

log = logging.getLogger("VRMPoseStudio.tts")

MAX_TEXT_LEN = 2000
MAX_SETTING_LEN = 200
DEFAULT_LEMONADE = {"model": "kokoro-v1", "voice": "jf_alpha"}
DEFAULT_VOICEVOX = {"speaker": "3"}
ENGINES = ("lemonade", "voicevox")

# エンジンの接続先。ホストはループバック固定で、変えられるのはポートだけ
LOOPBACK_HOSTS = ("127.0.0.1", "::1")
DEFAULT_PORTS = {"lemonade": 13305, "voicevox": 50021}
ENDPOINTS_FILE = ROOT_DIR / "tts_endpoints.json"


def _settings_path():
    POSE_EDITOR_OUT.mkdir(parents=True, exist_ok=True)
    return POSE_EDITOR_OUT / "api_settings.json"


# エラーはコードで返す。メッセージは英語で、画面側(static/js/ui/audio-panel.js の ttsErrorText)が
# コードを i18n の辞書(ttsErr_<code>)で訳す。辞書に無いコードは英語のメッセージをそのまま出す
ERRORS = {
    "invalid_json": "Invalid JSON",
    "bad_settings": "Invalid settings",
    "bad_engine": "Invalid engine",
    "bad_engine_settings": "Invalid {name} settings",
    "bad_value": "{name}.{key} is empty or too long",
    "bad_speaker": "speaker must be a numeric speaker ID",
    "connect_failed": "Could not connect (check that the engine is running)",
    "speakers_failed": "Could not get the speaker list",
    "empty_text": "The text is empty",
    "text_too_long": "The text must be {max} characters or fewer",
    "generate_failed": "Could not create the speech (check that the engine is running, or see the server log)",
}


def _error_body(code, **params):
    return {"error": ERRORS[code].format(**params), "code": code, "params": params}


def _load_ports() -> dict:
    """接続先のポート。ComfyUI を動かす人が手で置いた tts_endpoints.json だけで変えられる。
    このファイルを書き換えるルートは作らないこと(要求から接続先を変えられてしまう)"""
    ports = dict(DEFAULT_PORTS)
    try:
        data = json.loads(ENDPOINTS_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ports
    except (OSError, ValueError):
        log.warning("tts_endpoints.json could not be read; using the default ports")
        return ports
    for engine in ENGINES:
        value = data.get(f"{engine}_port") if isinstance(data, dict) else None
        if value is None:
            continue
        if type(value) is int and 1 <= value <= 65535:
            ports[engine] = value
        else:
            log.warning("tts_endpoints.json: %s_port must be a number from 1 to 65535", engine)
    return ports


PORTS = _load_ports()


def _load_settings() -> dict:
    try:
        data = json.loads(_settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    result = {"engine": data.get("engine") if data.get("engine") in ENGINES else "lemonade"}
    for name, defaults in (("lemonade", DEFAULT_LEMONADE), ("voicevox", DEFAULT_VOICEVOX)):
        cfg = dict(defaults)
        saved = data.get(name)
        if isinstance(saved, dict):
            for key in defaults:
                if isinstance(saved.get(key), str) and saved[key].strip():
                    cfg[key] = saved[key].strip()
        result[name] = cfg
    return result


def _engine_request(engine, path, method="GET", body=None, headers=None, timeout=180):
    """この PC の音声エンジンを呼ぶ。path はこのファイル内で組み立てた固定のパスだけを渡す。
    ループバックへの接続が不定期に切れる(WinError 10054)ことがあるので、切断のときだけ最大 2 回やり直す
    (どの呼び出しも何度送っても結果が同じ)"""
    for attempt in range(3):
        try:
            return _engine_request_once(engine, path, method, body, headers, timeout)
        except (ConnectionResetError, ConnectionAbortedError):
            if attempt == 2:
                raise
            log.info("connection reset, retrying: %s %s", engine, path.partition("?")[0])


def _engine_request_once(engine, path, method, body, headers, timeout):
    """urllib は "Connection: close" を付け、Lemonade が返送中に接続を切るため http.client を使う。
    http.client はリダイレクトを追わないので、別のホストへ飛ばされることもない"""
    last_error = None
    for host in LOOPBACK_HOSTS:
        conn = http.client.HTTPConnection(host, PORTS[engine], timeout=timeout)
        try:
            try:
                conn.connect()
            except OSError as e:  # IPv4 / IPv6 の片方だけで待ち受けていることがある
                last_error = last_error or e
                continue
            conn.request(method, path, body=body, headers=headers or {})
            res = conn.getresponse()
            return res.status, res.read()
        finally:
            conn.close()
    raise last_error


def _call_lemonade(cfg, text, voice) -> bytes:
    payload = json.dumps({"model": cfg["model"], "input": text, "voice": voice}, ensure_ascii=False).encode("utf-8")
    status, data = _engine_request("lemonade", "/api/v1/audio/speech", "POST", payload,
                                   {"Content-Type": "application/json; charset=utf-8", "Content-Length": str(len(payload))})
    if status != 200:
        log.warning("Lemonade speech failed: HTTP %s %s", status, data.decode("utf-8", "replace")[:300])
        raise RuntimeError(f"HTTP {status}")
    if not data:
        raise RuntimeError("empty audio")
    return data


def _call_voicevox(cfg, text, speaker) -> bytes:
    q = urllib.parse.urlencode({"text": text, "speaker": speaker})
    status, query = _engine_request("voicevox", "/audio_query?" + q, "POST", b"", {"Content-Length": "0"}, timeout=60)
    if status != 200:
        log.warning("VOICEVOX audio_query failed: HTTP %s %s", status, query.decode("utf-8", "replace")[:300])
        raise RuntimeError(f"HTTP {status}")
    status, wav = _engine_request("voicevox", "/synthesis?" + urllib.parse.urlencode({"speaker": speaker}), "POST", query,
                                  {"Content-Type": "application/json", "Content-Length": str(len(query))})
    if status != 200:
        log.warning("VOICEVOX synthesis failed: HTTP %s %s", status, wav.decode("utf-8", "replace")[:300])
        raise RuntimeError(f"HTTP {status}")
    if not wav:
        raise RuntimeError("empty audio")
    return wav


def _err(code, status=400, **params):
    return web.json_response(_error_body(code, **params), status=status)


def _settings_response(settings):
    """設定に、表示用の接続先(読み取り専用)を足して返す"""
    return web.json_response({"settings": settings, "endpoints": {e: f"http://{LOOPBACK_HOSTS[0]}:{PORTS[e]}" for e in ENGINES}})


async def tts_settings_get(request):
    return _settings_response(_load_settings())


@local_only
async def tts_settings_post(request):
    try:
        body = await request.json()
    except Exception:
        return _err("invalid_json")
    if not isinstance(body, dict):
        return _err("bad_settings")
    current = _load_settings()
    if "engine" in body:
        if body["engine"] not in ENGINES:
            return _err("bad_engine")
        current["engine"] = body["engine"]
    for name, defaults in (("lemonade", DEFAULT_LEMONADE), ("voicevox", DEFAULT_VOICEVOX)):
        incoming = body.get(name)
        if incoming is None:
            continue
        if not isinstance(incoming, dict):
            return _err("bad_engine_settings", name=name)
        cleaned = {}
        for key in defaults:
            value = str(incoming.get(key, "")).strip()
            if not value or len(value) > MAX_SETTING_LEN:
                return _err("bad_value", name=name, key=key)
            cleaned[key] = value
        if name == "voicevox" and not cleaned["speaker"].isdigit():
            return _err("bad_speaker")
        current[name] = cleaned
    _settings_path().write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
    return _settings_response(current)


@local_only
async def tts_health(request):
    engine = _load_settings()["engine"]
    path = "/version" if engine == "voicevox" else "/api/v1/health"
    try:
        status, _ = await asyncio.to_thread(_engine_request, engine, path, timeout=5)
        if status != 200:
            raise RuntimeError(f"HTTP {status}")
    except Exception:  # noqa: BLE001
        log.exception("%s health check failed", engine)
        return web.json_response({"ok": False, **_error_body("connect_failed")})
    return web.json_response({"ok": True, "engine": engine, "status": f"HTTP {status}"})


@local_only
async def tts_speakers(request):
    try:
        status, data = await asyncio.to_thread(_engine_request, "voicevox", "/speakers", timeout=10)
        if status != 200:
            raise RuntimeError(f"HTTP {status}")
        speakers = [{"id": str(st["id"]), "name": f"{sp['name']} ({st['name']})"}
                    for sp in json.loads(data) for st in sp.get("styles", [])]
    except Exception:  # noqa: BLE001
        log.exception("VOICEVOX speakers fetch failed")
        return _err("speakers_failed", 502)
    return web.json_response({"speakers": speakers})


async def tts_generate(request, asset_item):
    try:
        body = await request.json()
    except Exception:
        return _err("invalid_json")
    text = str(body.get("text", "")).strip()
    if not text:
        return _err("empty_text")
    if len(text) > MAX_TEXT_LEN:
        return _err("text_too_long", max=MAX_TEXT_LEN)
    settings = _load_settings()
    engine = settings["engine"]
    cfg = settings[engine]
    if engine == "voicevox":
        voice = str(body.get("voice") or cfg["speaker"]).strip() or cfg["speaker"]
        if not voice.isdigit():
            return _err("bad_speaker")
        tag, ext, call = f"vv{voice}", "wav", _call_voicevox
    else:
        voice = str(body.get("voice") or cfg["voice"]).strip() or cfg["voice"]
        tag = re.sub(r"[^A-Za-z0-9_\-]", "", voice)[:32] or "voice"
        ext, call = "mp3", _call_lemonade
    try:
        audio = await asyncio.to_thread(call, cfg, text, voice)
    except Exception:  # noqa: BLE001
        log.exception("%s speech generation failed", engine)
        return _err("generate_failed", 502)

    out_dir = ASSETS_DIR / "audio"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    name = f"tts_{stamp}_{tag}.{ext}"
    n = 1
    while (out_dir / name).exists():
        name = f"tts_{stamp}_{tag}_{n}.{ext}"
        n += 1
    (out_dir / name).write_bytes(audio)
    return web.json_response(asset_item("audio", "local", out_dir, out_dir / name))


def setup_tts_routes(r, asset_item):
    r.add_get("/vps/api/tts/settings", tts_settings_get)
    r.add_post("/vps/api/tts/settings", tts_settings_post)
    r.add_get("/vps/api/tts/health", tts_health)
    r.add_get("/vps/api/tts/speakers", tts_speakers)

    @local_only
    async def generate(request):
        return await tts_generate(request, asset_item)

    r.add_post("/vps/api/tts/generate", generate)
