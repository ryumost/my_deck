import os
import sys
import time
import socket
import base64
import asyncio
import threading
import subprocess
import webbrowser
import urllib.request
import json
import tempfile
import shutil
import sqlite3
import ctypes
from ctypes import cast, POINTER, wintypes

import psutil
import pyautogui
from flask import Flask, jsonify, render_template
from comtypes import CoInitialize, CLSCTX_ALL
from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume, EDataFlow, ERole

try:
    import pystray
    from PIL import Image, ImageDraw
    HAS_TRAY = True
except Exception:
    HAS_TRAY = False

try:
    from winsdk.windows.media.control import (
        GlobalSystemMediaTransportControlsSessionManager as MediaManager,
        GlobalSystemMediaTransportControlsSessionPlaybackStatus as PlaybackStatus,
    )
    from winsdk.windows.storage.streams import DataReader
    HAS_WINSDK = True
except Exception:
    HAS_WINSDK = False

try:
    import hid
    HAS_HID = True
except Exception:
    HAS_HID = False

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__, template_folder=os.path.join(BASE_DIR, "templates"))
app.config["TEMPLATES_AUTO_RELOAD"] = True
SOUND_VOLUME_VIEW_PATH = os.path.join(BASE_DIR, "SoundVolumeView.exe")
HEADSET_CACHE_PATH = os.path.join(BASE_DIR, "headset_battery_cache.json")

# 전역 상태 캐시
state = {
    "cpu": 0.0,
    "gpu": None,
    "audio_device": "확인 중...",
    "audio_device_id": None,
    "audio_outputs": [],  # [(cmd_id, display_name), ...]
    "mic_muted": False,
    "speaker_muted": False,
    "media": {
        "title": "재생 중인 미디어 없음",
        "artist": "",
        "is_playing": False,
        "thumbnail": None,
    },
    "mouse_battery": {
        "percentage": None,
        "level": None,
        "time": None,
        "name": "지슈라1",
    },
    "headset_battery": {
        "percentage": None,
        "online": False,
        "time": None,
        "name": "노바 5X",
    },
}

# 날씨 캐시 (10분 주기 갱신)
weather_cache = {
    "last_updated": 0,
    "data": {
        "icon": "⛅",
        "temp": "--",
        "desc": "불러오는 중...",
        "location": "대구 북구",
        "humidity": "--",
    },
}

# 네트워크 속도 계산용 전역 변수
last_net_io = psutil.net_io_counters()
last_net_time = time.time()


def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _bring_window_to_front(keywords):
    """제목에 keywords 중 하나가 포함된 창이 켜져 있으면 최소화 해제 후 최상단으로 올림"""
    user32 = ctypes.windll.user32
    found_hwnds = []

    def enum_cb(hwnd, lparam):
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value
                for kw in keywords:
                    if kw.lower() in title.lower():
                        found_hwnds.append(hwnd)
                        break
        return True

    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows(WNDENUMPROC(enum_cb), 0)

    if not found_hwnds:
        return False

    hwnd = found_hwnds[0]
    SW_RESTORE = 9
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    else:
        user32.ShowWindow(hwnd, 5)  # SW_SHOW

    user32.keybd_event(0x12, 0, 0, 0)  # Alt down
    user32.SetForegroundWindow(hwnd)
    user32.keybd_event(0x12, 0, 2, 0)  # Alt up
    return True


def _load_audio_outputs_via_svv():
    """SoundVolumeView.exe로 활성 출력 장치 목록과 실제 장치 이름(Device Name)을 조회"""
    if not os.path.exists(SOUND_VOLUME_VIEW_PATH):
        print("SoundVolumeView.exe를 찾을 수 없습니다:", SOUND_VOLUME_VIEW_PATH)
        return [], None, None

    tmp_json = os.path.join(tempfile.gettempdir(), "my_deck_audio_devices.json")
    try:
        subprocess.run(
            [SOUND_VOLUME_VIEW_PATH, "/sjson", tmp_json],
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            timeout=5,
        )
        if not os.path.exists(tmp_json):
            return [], None, None

        items = None
        for enc in ("utf-16", "utf-8-sig", "cp949"):
            try:
                with open(tmp_json, "r", encoding=enc) as f:
                    items = json.load(f)
                break
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue

        if not items:
            return [], None, None

        outputs = []
        default_id = None
        default_name = None

        for item in items:
            if item.get("Type") == "Device" and item.get("Direction") == "Render":
                dev_state = str(item.get("Device State", "")).lower()
                if dev_state in ("active", ""):
                    short_name = (item.get("Name") or "").strip()
                    dev_name = (item.get("Device Name") or "").strip()
                    cmd_id = item.get("Command-Line Friendly ID") or item.get("Item ID")

                    if short_name and dev_name and dev_name.lower() not in short_name.lower():
                        display_name = f"{short_name} ({dev_name})"
                    else:
                        display_name = dev_name or short_name

                    if display_name and cmd_id:
                        outputs.append((cmd_id, display_name))
                        if str(item.get("Default", "")).lower() == "render":
                            default_id = cmd_id
                            default_name = display_name

        if not default_id and outputs:
            default_id, default_name = outputs[0]

        return outputs, default_id, default_name
    except Exception as e:
        print("SoundVolumeView 장치 목록 조회 실패:", e)
        return [], None, None
    finally:
        try:
            if os.path.exists(tmp_json):
                os.remove(tmp_json)
        except Exception:
            pass


def _create_volume_interface(enumerator, data_flow):
    """기본 장치의 IAudioEndpointVolume 인터페이스 생성"""
    try:
        endpoint = enumerator.GetDefaultAudioEndpoint(
            data_flow.value, ERole.eConsole.value
        )
        interface = endpoint.Activate(
            IAudioEndpointVolume._iid_, CLSCTX_ALL, None
        )
        return cast(interface, POINTER(IAudioEndpointVolume))
    except Exception:
        return None


def _toggle_endpoint_mute(data_flow):
    """스피커(eRender) 또는 마이크(eCapture) 음소거 토글"""
    try:
        CoInitialize()
        enumerator = AudioUtilities.GetDeviceEnumerator()
        volume = _create_volume_interface(enumerator, data_flow)
        if volume is None:
            return None
        new_mute = not bool(volume.GetMute())
        volume.SetMute(1 if new_mute else 0, None)
        return new_mute
    except Exception as e:
        print("음소거 토글 실패:", e)
        return None


def _switch_audio_output():
    """버튼 클릭 시 장치 목록을 최신화하고 다음 출력 장치로 전환"""
    try:
        outputs, def_id, def_name = _load_audio_outputs_via_svv()
        if outputs:
            state["audio_outputs"] = outputs
            if def_id:
                state["audio_device_id"] = def_id
                state["audio_device"] = def_name

        active_outputs = state["audio_outputs"]
        if not active_outputs:
            return state["audio_device"]

        cur_id = state["audio_device_id"]
        cur_idx = 0
        for i, (did, _) in enumerate(active_outputs):
            if did == cur_id or (cur_id and cur_id in did):
                cur_idx = i
                break

        next_idx = (cur_idx + 1) % len(active_outputs)
        next_id, next_name = active_outputs[next_idx]

        if os.path.exists(SOUND_VOLUME_VIEW_PATH):
            subprocess.run(
                [SOUND_VOLUME_VIEW_PATH, "/SetDefault", next_id, "all"],
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            state["audio_device_id"] = next_id
            state["audio_device"] = next_name
        else:
            print("SoundVolumeView.exe를 찾을 수 없습니다:", SOUND_VOLUME_VIEW_PATH)

        return state["audio_device"]
    except Exception as e:
        print("오디오 출력 변경 실패:", e)
        return state["audio_device"]


def get_weather():
    """Open-Meteo API로 대구 북구 실시간 날씨 조회 (10분 캐시)"""
    now = time.time()
    if now - weather_cache["last_updated"] < 600:
        return weather_cache["data"]

    try:
        url = (
            "https://api.open-meteo.com/v1/forecast"
            "?latitude=35.8858&longitude=128.5829"
            "&current=temperature_2m,relative_humidity_2m,weather_code"
            "&timezone=Asia%2FSeoul"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = json.loads(resp.read().decode("utf-8"))

        cur = raw.get("current", {})
        temp = round(cur.get("temperature_2m", 0))
        humidity = cur.get("relative_humidity_2m", "--")
        code = cur.get("weather_code", 0)

        icon, desc = "⛅", "구름 조금"
        if code == 0:
            icon, desc = "☀️", "맑음"
        elif code in (1, 2):
            icon, desc = "⛅", "구름 조금"
        elif code == 3:
            icon, desc = "☁️", "흐림"
        elif code in (45, 48):
            icon, desc = "🌫️", "안개"
        elif code in (51, 53, 55, 61, 63, 65, 80, 81, 82):
            icon, desc = "🌧️", "비"
        elif code in (71, 73, 75, 77, 85, 86):
            icon, desc = "❄️", "눈"
        elif code in (95, 96, 99):
            icon, desc = "⛈️", "뇌우"

        weather_cache["data"] = {
            "icon": icon,
            "temp": temp,
            "desc": desc,
            "location": "대구 북구",
            "humidity": humidity,
        }
        weather_cache["last_updated"] = now
    except Exception as e:
        print("날씨 조회 실패:", e)

    return weather_cache["data"]


async def _fetch_media_async():
    """윈도우 전역 미디어 정보(제목, 아티스트, 재생상태, 썸네일) 비동기 조회"""
    if not HAS_WINSDK:
        return None
    try:
        sessions = await MediaManager.request_async()
        cur_session = sessions.get_current_session()
        if not cur_session:
            return {
                "title": "재생 중인 미디어 없음",
                "artist": "",
                "is_playing": False,
                "thumbnail": None,
            }

        props = await cur_session.try_get_media_properties_async()
        info = cur_session.get_playback_info()
        is_playing = info.playback_status == PlaybackStatus.PLAYING

        thumb_b64 = None
        if props.thumbnail:
            stream = await props.thumbnail.open_read_async()
            reader = DataReader(stream)
            await reader.load_async(stream.size)
            buf = bytearray(stream.size)
            reader.read_bytes(buf)
            thumb_b64 = "data:image/png;base64," + base64.b64encode(bytes(buf)).decode("utf-8")

        return {
            "title": props.title or "재생 중인 미디어 없음",
            "artist": props.artist or "",
            "is_playing": bool(is_playing),
            "thumbnail": thumb_b64,
        }
    except Exception:
        return None


def _cpu_sync_loop():
    """psutil로 정확히 1초 간격 CPU 사용률 측정"""
    psutil.cpu_percent(interval=None)
    while True:
        try:
            state["cpu"] = round(psutil.cpu_percent(interval=1.0), 1)
        except Exception:
            pass


def _gpu_sync_loop():
    """nvidia-smi를 창 없이(CREATE_NO_WINDOW) 호출해 GPU 사용률 실시간 갱신"""
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    while True:
        try:
            res = subprocess.run(
                [
                    "nvidia-smi",
                    "--query-gpu=utilization.gpu",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                creationflags=flags,
                timeout=3,
            )
            if res.returncode == 0 and res.stdout.strip():
                first_line = res.stdout.strip().splitlines()[0].strip()
                state["gpu"] = int(float(first_line))
            else:
                state["gpu"] = None
        except Exception:
            state["gpu"] = None
        time.sleep(2.0)


def _get_default_endpoint_id(enumerator, data_flow):
    """기본 오디오 장치의 COM 엔드포인트 ID 조회 (초경량)"""
    try:
        endpoint = enumerator.GetDefaultAudioEndpoint(
            data_flow.value, ERole.eConsole.value
        )
        return endpoint.GetId()
    except Exception:
        return None


def _audio_sync_loop():
    """오디오 상태 전담 스레드: COM으로 1초마다 기본 장치 변경을 감지하고 변경 시에만 이름 갱신"""
    outputs, def_id, def_name = _load_audio_outputs_via_svv()
    state["audio_outputs"] = outputs
    if def_id:
        state["audio_device_id"] = def_id
        state["audio_device"] = def_name

    CoInitialize()
    enumerator = AudioUtilities.GetDeviceEnumerator()
    mic_vol = _create_volume_interface(enumerator, EDataFlow.eCapture)
    spk_vol = _create_volume_interface(enumerator, EDataFlow.eRender)
    last_dev_id = state["audio_device_id"]
    last_spk_ep_id = _get_default_endpoint_id(enumerator, EDataFlow.eRender)
    last_mic_ep_id = _get_default_endpoint_id(enumerator, EDataFlow.eCapture)

    while True:
        try:
            cur_spk_ep_id = _get_default_endpoint_id(enumerator, EDataFlow.eRender)
            cur_mic_ep_id = _get_default_endpoint_id(enumerator, EDataFlow.eCapture)

            # 외부에서 기본 출력 장치가 바뀐 경우 (헤드셋/블루투스 연결 등)
            if cur_spk_ep_id and cur_spk_ep_id != last_spk_ep_id:
                last_spk_ep_id = cur_spk_ep_id
                outputs, def_id, def_name = _load_audio_outputs_via_svv()
                if outputs:
                    state["audio_outputs"] = outputs
                if def_id:
                    state["audio_device_id"] = def_id
                    state["audio_device"] = def_name
                    last_dev_id = def_id
                spk_vol = _create_volume_interface(enumerator, EDataFlow.eRender)
            elif state["audio_device_id"] != last_dev_id:
                # 프로그램 버튼으로 출력 장치를 전환한 경우
                last_dev_id = state["audio_device_id"]
                last_spk_ep_id = cur_spk_ep_id
                spk_vol = _create_volume_interface(enumerator, EDataFlow.eRender)

            # 기본 마이크 장치가 바뀐 경우 (헤드셋 마이크 자동 전환 등)
            if cur_mic_ep_id and cur_mic_ep_id != last_mic_ep_id:
                last_mic_ep_id = cur_mic_ep_id
                mic_vol = _create_volume_interface(enumerator, EDataFlow.eCapture)

            if mic_vol is not None:
                state["mic_muted"] = bool(mic_vol.GetMute())
            if spk_vol is not None:
                state["speaker_muted"] = bool(spk_vol.GetMute())
        except Exception:
            mic_vol = _create_volume_interface(enumerator, EDataFlow.eCapture)
            spk_vol = _create_volume_interface(enumerator, EDataFlow.eRender)
        time.sleep(1.0)


def _read_gpx_battery_from_lghub():
    """Logitech G HUB settings.db에서 지슈라1(PRO X Superlight) 배터리 잔량 조회"""
    local_app = os.environ.get("LOCALAPPDATA", "")
    src = os.path.join(local_app, "LGHUB", "settings.db")
    if not os.path.exists(src):
        return None

    tmp = os.path.join(tempfile.gettempdir(), "my_deck_lghub_settings.db")
    con = None
    try:
        shutil.copy2(src, tmp)
        for ext in ("-wal", "-shm"):
            if os.path.exists(src + ext):
                shutil.copy2(src + ext, tmp + ext)

        con = sqlite3.connect(tmp, timeout=2)
        cur = con.cursor()
        cur.execute("SELECT file FROM data ORDER BY _date_created DESC LIMIT 1")
        row = cur.fetchone()
        if not row or not row[0]:
            return None

        data = json.loads(row[0])
        pct_info = data.get("battery/proxwirelessmouse/percentage") or {}
        warn_info = data.get("battery/proxwirelessmouse/warning") or {}

        pct = pct_info.get("percentage")
        if pct is None:
            pct = warn_info.get("percentage")

        return {
            "percentage": int(pct) if pct is not None else None,
            "level": warn_info.get("level"),
            "time": pct_info.get("time"),
            "name": "지슈라1",
        }
    except Exception:
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
        for ext in ("", "-wal", "-shm"):
            try:
                if os.path.exists(tmp + ext):
                    os.remove(tmp + ext)
            except Exception:
                pass


def _mouse_battery_sync_loop():
    """30초 주기로 로지텍 지슈라1 배터리 잔량 갱신"""
    while True:
        info = _read_gpx_battery_from_lghub()
        if info:
            state["mouse_battery"] = info
        time.sleep(30.0)


def _load_headset_cache():
    try:
        if os.path.exists(HEADSET_CACHE_PATH):
            with open(HEADSET_CACHE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            return {
                "percentage": data.get("percentage"),
                "online": False,
                "time": data.get("time"),
                "name": "노바 5X",
            }
    except Exception:
        pass
    return {"percentage": None, "online": False, "time": None, "name": "노바 5X"}


def _save_headset_cache(percentage, timestamp):
    try:
        with open(HEADSET_CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump({"percentage": percentage, "time": timestamp}, f, ensure_ascii=False)
    except Exception:
        pass


def _read_nova5x_battery():
    """SteelSeries Arctis Nova 5X (VID 0x1038, PID 0x2253) HID 동글에서 직접 배터리 조회"""
    if not HAS_HID:
        return None
    try:
        devs = hid.enumerate(0x1038, 0x2253)
        target = None
        for d in devs:
            if d.get("interface_number") == 3 or d.get("usage_page") == 0xFFC0:
                target = d
                break
        if not target:
            return None

        h = hid.device()
        try:
            h.open_path(target["path"])
            h.set_nonblocking(0)
            req = [0x00, 0xB0] + [0x00] * 62
            h.write(req)
            resp = h.read(64, timeout_ms=500)
        finally:
            try:
                h.close()
            except Exception:
                pass

        if not resp or len(resp) < 4 or resp[0] != 0xB0:
            return None

        dongle_state = resp[1]
        pct = int(resp[3])
        # resp[1] == 2 는 헤드셋 오프라인(전원 꺼짐/미연결) 상태
        if dongle_state != 2 and 0 <= pct <= 100 and (dongle_state == 3 or pct > 0):
            ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            _save_headset_cache(pct, ts)
            return {"percentage": pct, "online": True, "time": ts, "name": "노바 5X"}

        return {"online": False}
    except Exception:
        return None


def _headset_battery_sync_loop():
    """15초 주기로 아크틱스 노바 5X 배터리 갱신 (꺼져 있으면 마지막 잔량 유지)"""
    state["headset_battery"] = _load_headset_cache()
    while True:
        res = _read_nova5x_battery()
        if res and res.get("online"):
            state["headset_battery"] = res
        else:
            state["headset_battery"]["online"] = False
        time.sleep(15.0)


def _media_sync_loop():
    """윈도우 미디어 정보만 전담하는 별도 스레드 (COM과 분리)"""
    while True:
        try:
            if HAS_WINSDK:
                media = asyncio.run(_fetch_media_async())
                if media:
                    state["media"] = media
        except Exception:
            pass
        time.sleep(1.0)


@app.route("/")
def index():
    resp = app.make_response(render_template("index.html"))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    return resp


@app.route("/api/stats")
def get_stats():
    global last_net_io, last_net_time

    ram = psutil.virtual_memory().percent

    current_net_io = psutil.net_io_counters()
    now_time = time.time()
    dt = now_time - last_net_time if now_time > last_net_time else 1.0

    bytes_sent_diff = max(0, current_net_io.bytes_sent - last_net_io.bytes_sent)
    bytes_recv_diff = max(0, current_net_io.bytes_recv - last_net_io.bytes_recv)

    mb_sent = (bytes_sent_diff / (1024 * 1024)) / dt
    mb_recv = (bytes_recv_diff / (1024 * 1024)) / dt

    last_net_io = current_net_io
    last_net_time = now_time

    return jsonify({
        "cpu": state["cpu"],
        "ram": ram,
        "gpu": state["gpu"],
        "net_down": round(mb_recv, 2),
        "net_up": round(mb_sent, 2),
        "weather": get_weather(),
        "audio_device": state["audio_device"],
        "mic_muted": state["mic_muted"],
        "speaker_muted": state["speaker_muted"],
        "media": state["media"],
        "mouse_battery": state["mouse_battery"],
        "headset_battery": state["headset_battery"],
    })


@app.route("/api/action/<action>", methods=["POST"])
def do_action(action):
    try:
        if action == "mic_mute":
            muted = _toggle_endpoint_mute(EDataFlow.eCapture)
            if muted is not None:
                state["mic_muted"] = muted
            return jsonify({"ok": True, "muted": state["mic_muted"]})

        elif action == "vol_mute":
            muted = _toggle_endpoint_mute(EDataFlow.eRender)
            if muted is not None:
                state["speaker_muted"] = muted
            return jsonify({"ok": True, "muted": state["speaker_muted"]})

        elif action == "audio_output":
            device = _switch_audio_output()
            return jsonify({"ok": True, "device": device})

        elif action == "media_prev":
            pyautogui.press("prevtrack")
            return jsonify({"ok": True})

        elif action == "media_play_pause":
            pyautogui.press("playpause")
            return jsonify({"ok": True})

        elif action == "media_next":
            pyautogui.press("nexttrack")
            return jsonify({"ok": True})

        elif action == "open_notepad":
            subprocess.Popen(["notepad.exe"])
            return jsonify({"ok": True})

        elif action == "open_calc":
            subprocess.Popen(["calc.exe"])
            return jsonify({"ok": True})

        elif action == "screenshot":
            pyautogui.hotkey("win", "shift", "s")
            return jsonify({"ok": True})

        elif action == "open_discord":
            if not _bring_window_to_front(["Discord"]):
                local_app = os.environ.get("LOCALAPPDATA", "")
                update_exe = os.path.join(local_app, "Discord", "Update.exe")
                if os.path.exists(update_exe):
                    subprocess.Popen([update_exe, "--processStart", "Discord.exe"])
                else:
                    webbrowser.open("https://discord.com/app")
            return jsonify({"ok": True})

        elif action == "open_kakao":
            if not _bring_window_to_front(["카카오톡", "KakaoTalk"]):
                kakao_paths = [
                    r"C:\Program Files (x86)\Kakao\KakaoTalk\KakaoTalk.exe",
                    r"C:\Program Files\Kakao\KakaoTalk\KakaoTalk.exe",
                ]
                for path in kakao_paths:
                    if os.path.exists(path):
                        subprocess.Popen([path])
                        break
            return jsonify({"ok": True})

        elif action == "open_youtube":
            webbrowser.open("https://www.youtube.com")
            return jsonify({"ok": True})

        return jsonify({"ok": False, "error": "unknown action"}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


def create_tray_icon():
    img = Image.new("RGB", (64, 64), (24, 26, 31))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([6, 6, 58, 58], radius=14, fill=(59, 130, 246))
    d.rounded_rectangle([18, 18, 28, 28], radius=3, fill=(255, 255, 255))
    d.rounded_rectangle([36, 18, 46, 28], radius=3, fill=(255, 255, 255))
    d.rounded_rectangle([18, 36, 28, 46], radius=3, fill=(255, 255, 255))
    d.rounded_rectangle([36, 36, 46, 46], radius=3, fill=(255, 255, 255))
    return img


def run_flask():
    app.run(host="0.0.0.0", port=5000, debug=False, use_reloader=False)


if __name__ == "__main__":
    threading.Thread(target=_cpu_sync_loop, daemon=True).start()
    threading.Thread(target=_gpu_sync_loop, daemon=True).start()
    threading.Thread(target=_audio_sync_loop, daemon=True).start()
    threading.Thread(target=_media_sync_loop, daemon=True).start()
    threading.Thread(target=_mouse_battery_sync_loop, daemon=True).start()
    threading.Thread(target=_headset_battery_sync_loop, daemon=True).start()

    ip = get_local_ip()
    url = f"http://{ip}:5000"

    if HAS_TRAY:
        threading.Thread(target=run_flask, daemon=True).start()

        def on_open(icon, item):
            webbrowser.open(url)

        def on_quit(icon, item):
            icon.stop()
            os._exit(0)

        menu = pystray.Menu(
            pystray.MenuItem(f"주소: {url}", on_open),
            pystray.MenuItem("브라우저에서 열기", on_open),
            pystray.MenuItem("종료", on_quit),
        )
        icon = pystray.Icon("MyStreamDeck", create_tray_icon(), "내 스트림덱", menu)
        icon.run()
    else:
        print(f"내 스트림덱 실행 중: {url}")
        run_flask()