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
import urllib.parse
import ssl
import re
import json
import tempfile
import shutil
import sqlite3
import ctypes
import faulthandler
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor

import psutil
import pyautogui
from flask import Flask, jsonify, render_template, request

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
    RESOURCE_DIR = getattr(sys, "_MEIPASS", BASE_DIR)
    DATA_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or BASE_DIR, "MyDeck")
    os.makedirs(DATA_DIR, exist_ok=True)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    RESOURCE_DIR = BASE_DIR
    DATA_DIR = BASE_DIR

app = Flask(
    __name__,
    template_folder=os.path.join(RESOURCE_DIR, "templates"),
    static_folder=os.path.join(RESOURCE_DIR, "static"),
)
app.config["TEMPLATES_AUTO_RELOAD"] = True
SOUND_VOLUME_VIEW_PATH = (
    os.path.join(BASE_DIR, "SoundVolumeView.exe")
    if os.path.exists(os.path.join(BASE_DIR, "SoundVolumeView.exe"))
    else os.path.join(RESOURCE_DIR, "SoundVolumeView.exe")
)
HEADSET_CACHE_PATH = os.path.join(DATA_DIR, "headset_battery_cache.json")
LOA_ROSTER_CACHE_PATH = os.path.join(DATA_DIR, "loa_roster_cache.json")
LOA_TASKS_STATE_PATH = os.path.join(DATA_DIR, "loa_tasks_state.json")
CRASH_LOG_PATH = os.path.join(DATA_DIR, "crash.log")
LOA_MAIN_CHAR = "제일님"

# 네이티브 크래시(0xc0000005 등) 발생 시 정확한 스택트레이스 기록
try:
    _crash_log_file = open(CRASH_LOG_PATH, "a", encoding="utf-8")
    faulthandler.enable(_crash_log_file)
except Exception:
    pass

# 오디오 COM / 장치 전환 동시 접근 방지용 락
_audio_lock = threading.Lock()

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
    "temps": {
        "gpu": None,
        "gpu_name": "GPU",
        "cpu": None,
        "mb": None,
        "ssd": [],
        "source": "nvidia-smi",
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

# 네트워크 속도 계산용 전역 변수 (로그오프/절전 복귀 시 스파이크 방지)
last_net_io = psutil.net_io_counters()
last_net_time = time.monotonic()
last_net_down = 0.0
last_net_up = 0.0

# 롤 인게임 기준 계정 및 빌드 캐시
LOL_MY_GAME_NAME = "제일님"
LOL_MY_TAG_LINE = "ryumost"
_lol_champ_cache = {}
_lol_champ_slug_cache = {}
_opgg_build_cache = {}  # (slug, mode) -> (ts, data)


def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _bring_window_to_front(keywords, process_names=None):
    """제목에 keywords 중 하나가 포함되거나 process_names에 해당하는 실행 중인 창을 최상단으로 올림 (트레이/최소화 포함)"""
    user32 = ctypes.windll.user32
    target_pids = set()
    if process_names:
        lower_names = {n.lower() for n in process_names}
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                if (proc.info.get("name") or "").lower() in lower_names:
                    target_pids.add(proc.info["pid"])
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

    visible_hwnds = []
    hidden_hwnds = []

    def enum_cb(hwnd, lparam):
        length = user32.GetWindowTextLengthW(hwnd)
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value

        matched = False
        if title:
            title_lower = title.lower()
            for kw in keywords:
                if kw.lower() in title_lower:
                    matched = True
                    break

        if not matched and target_pids:
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in target_pids and title:
                matched = True

        if matched:
            if user32.IsWindowVisible(hwnd):
                visible_hwnds.append(hwnd)
            else:
                hidden_hwnds.append(hwnd)
        return True

    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows(WNDENUMPROC(enum_cb), 0)

    candidates = visible_hwnds or hidden_hwnds
    if not candidates:
        return False

    hwnd = candidates[0]
    SW_RESTORE = 9
    SW_SHOW = 5
    if user32.IsIconic(hwnd) or not user32.IsWindowVisible(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    else:
        user32.ShowWindow(hwnd, SW_SHOW)

    user32.keybd_event(0x12, 0, 0, 0)  # Alt down
    user32.SetForegroundWindow(hwnd)
    user32.keybd_event(0x12, 0, 2, 0)  # Alt up
    return True


def _is_process_running(process_names):
    lower_names = {n.lower() for n in process_names}
    for proc in psutil.process_iter(["name"]):
        try:
            if (proc.info.get("name") or "").lower() in lower_names:
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return False


def _load_audio_state_via_svv():
    """SoundVolumeView.exe로 활성 출력 장치 목록, 기본 장치, 스피커/마이크 음소거 상태 조회 (COM/comtypes 미사용)"""
    if not os.path.exists(SOUND_VOLUME_VIEW_PATH):
        print("SoundVolumeView.exe를 찾을 수 없습니다:", SOUND_VOLUME_VIEW_PATH)
        return [], None, None, None, None

    tmp_json = os.path.join(tempfile.gettempdir(), "my_deck_audio_devices.json")
    try:
        subprocess.run(
            [SOUND_VOLUME_VIEW_PATH, "/sjson", tmp_json],
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            timeout=5,
        )
        if not os.path.exists(tmp_json):
            return [], None, None, None, None

        items = None
        for enc in ("utf-16", "utf-8-sig", "cp949"):
            try:
                with open(tmp_json, "r", encoding=enc) as f:
                    items = json.load(f)
                break
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue

        if not items:
            return [], None, None, None, None

        outputs = []
        default_id = None
        default_name = None
        speaker_muted = None
        mic_muted = None

        for item in items:
            if item.get("Type") != "Device":
                continue
            dev_state = str(item.get("Device State", "")).lower()
            if dev_state not in ("active", ""):
                continue

            direction = item.get("Direction")
            default_role = str(item.get("Default", "")).lower()
            is_muted = str(item.get("Muted", "")).lower() == "yes"

            if direction == "Render":
                short_name = (item.get("Name") or "").strip()
                dev_name = (item.get("Device Name") or "").strip()
                cmd_id = item.get("Command-Line Friendly ID") or item.get("Item ID")

                if short_name and dev_name and dev_name.lower() not in short_name.lower():
                    display_name = f"{short_name} ({dev_name})"
                else:
                    display_name = dev_name or short_name

                if display_name and cmd_id:
                    outputs.append((cmd_id, display_name))
                    if default_role == "render":
                        default_id = cmd_id
                        default_name = display_name
                        speaker_muted = is_muted
            elif direction == "Capture" and default_role == "capture":
                mic_muted = is_muted

        if not default_id and outputs:
            default_id, default_name = outputs[0]

        return outputs, default_id, default_name, speaker_muted, mic_muted
    except Exception as e:
        print("SoundVolumeView 장치 목록 조회 실패:", e)
        return [], None, None, None, None
    finally:
        try:
            if os.path.exists(tmp_json):
                os.remove(tmp_json)
        except Exception:
            pass


def _toggle_endpoint_mute(target_alias):
    """SoundVolumeView.exe로 기본 스피커(DefaultRenderDevice) 또는 마이크(DefaultCaptureDevice) 음소거 토글"""
    with _audio_lock:
        try:
            if not os.path.exists(SOUND_VOLUME_VIEW_PATH):
                print("SoundVolumeView.exe를 찾을 수 없습니다:", SOUND_VOLUME_VIEW_PATH)
                return None

            subprocess.run(
                [SOUND_VOLUME_VIEW_PATH, "/Switch", target_alias],
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                timeout=5,
            )
            outputs, def_id, def_name, spk_muted, mic_muted = _load_audio_state_via_svv()
            if outputs:
                state["audio_outputs"] = outputs
            if def_id:
                state["audio_device_id"] = def_id
                state["audio_device"] = def_name
            if spk_muted is not None:
                state["speaker_muted"] = spk_muted
            if mic_muted is not None:
                state["mic_muted"] = mic_muted

            return mic_muted if target_alias == "DefaultCaptureDevice" else spk_muted
        except Exception as e:
            print("음소거 토글 실패:", e)
            return None


def _switch_audio_output():
    """버튼 클릭 시 장치 목록을 최신화하고 다음 출력 장치로 전환"""
    with _audio_lock:
        try:
            outputs, def_id, def_name, spk_muted, mic_muted = _load_audio_state_via_svv()
            if outputs:
                state["audio_outputs"] = outputs
                if def_id:
                    state["audio_device_id"] = def_id
                    state["audio_device"] = def_name
            if spk_muted is not None:
                state["speaker_muted"] = spk_muted
            if mic_muted is not None:
                state["mic_muted"] = mic_muted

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
    """nvidia-smi를 창 없이(CREATE_NO_WINDOW) 호출해 GPU 사용률 및 온도 실시간 갱신"""
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    while True:
        try:
            res = subprocess.run(
                [
                    "nvidia-smi",
                    "--query-gpu=utilization.gpu,temperature.gpu,name",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                creationflags=flags,
                timeout=3,
            )
            if res.returncode == 0 and res.stdout.strip():
                first_line = res.stdout.strip().splitlines()[0].strip()
                parts = [p.strip() for p in first_line.split(",")]
                if len(parts) >= 1 and parts[0]:
                    state["gpu"] = int(float(parts[0]))
                if len(parts) >= 2 and parts[1]:
                    state["temps"]["gpu"] = round(float(parts[1]), 1)
                if len(parts) >= 3 and parts[2]:
                    state["temps"]["gpu_name"] = parts[2].replace("NVIDIA GeForce ", "")
            else:
                state["gpu"] = None
                state["temps"]["gpu"] = None
        except Exception:
            state["gpu"] = None
            state["temps"]["gpu"] = None
        time.sleep(2.0)


def _read_hwm_temps_via_wmi():
    """LibreHardwareMonitor / OpenHardwareMonitor WMI에서 CPU·메인보드·SSD 온도 조회"""
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    ps_script = (
        "$ErrorActionPreference='SilentlyContinue';"
        "foreach($ns in 'root/LibreHardwareMonitor','root/OpenHardwareMonitor'){"
        "$hw = Get-CimInstance -Namespace $ns -ClassName Hardware;"
        "if(-not $hw){continue};"
        "$hwMap=@{}; foreach($h in $hw){$hwMap[$h.Identifier]=$h};"
        "$sensors = Get-CimInstance -Namespace $ns -ClassName Sensor | Where-Object {$_.SensorType -eq 'Temperature'};"
        "if($sensors){"
        "$out = foreach($s in $sensors){"
        "$p=$hwMap[$s.Parent];"
        "[PSCustomObject]@{ns=$ns;name=$s.Name;val=[math]::Round([double]$s.Value,1);hwType=$p.HardwareType;hwName=$p.Name}"
        "};"
        "$out | ConvertTo-Json -Compress; break"
        "}}"
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            creationflags=flags,
            timeout=5,
        )
        raw = (res.stdout or "").strip()
        if not raw:
            return None
        data = json.loads(raw)
        if isinstance(data, dict):
            data = [data]
        return data
    except Exception:
        return None


def _parse_temp_value(val_str):
    if not val_str:
        return None
    m = re.search(r"(-?\d+(?:\.\d+)?)", str(val_str).replace(",", "."))
    if not m:
        return None
    v = float(m.group(1))
    return round(v, 1) if 0 < v < 130 else None


def _read_lhm_temps_via_http():
    """LibreHardwareMonitor 내장 웹서버(http://127.0.0.1:8085/data.json)에서 부품 온도 조회"""
    try:
        req = urllib.request.Request("http://127.0.0.1:8085/data.json")
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            root = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None

    cpu_temp = None
    mb_temp = None
    ssd_list = []

    def walk(node, hw_kind="", hw_name="", in_temps=False):
        nonlocal cpu_temp, mb_temp
        text = str(node.get("Text") or "").strip()
        sensor_id = str(node.get("SensorId") or "").lower()
        img = str(node.get("ImageURL") or "").lower()
        val = node.get("Value") or ""

        cur_kind = hw_kind
        cur_name = hw_name
        if "cpu.png" in img or "/amdcpu/" in sensor_id or "/intelcpu/" in sensor_id:
            cur_kind = "cpu"
            if not sensor_id:
                cur_name = text
        elif "mainboard.png" in img or "chip.png" in img or "/lpc/" in sensor_id:
            cur_kind = "mb"
            if not sensor_id:
                cur_name = text
        elif "hdd.png" in img or "/nvme/" in sensor_id or "/hdd/" in sensor_id:
            cur_kind = "ssd"
            if not sensor_id:
                cur_name = text
        elif "nvidia.png" in img or "ati.png" in img or "gpu" in img:
            cur_kind = "gpu"

        cur_in_temps = in_temps or (text.lower() == "temperatures") or ("/temperature/" in sensor_id)

        if sensor_id and "/temperature/" in sensor_id:
            t = _parse_temp_value(val)
            if t is not None:
                lname = text.lower()
                if cur_kind == "cpu":
                    if cpu_temp is None or any(k in lname for k in ("tctl", "tdie", "package", "average")):
                        cpu_temp = t
                elif cur_kind == "mb":
                    if mb_temp is None and any(k in lname for k in ("system", "motherboard", "mainboard", "chipset", "temperature #1", "temp #1", "temperature")):
                        mb_temp = t
                elif cur_kind == "ssd":
                    if "warning" not in lname and "critical" not in lname:
                        label = cur_name or "SSD"
                        if not any(x["name"] == label for x in ssd_list):
                            ssd_list.append({"name": label, "temp": t})

        for child in node.get("Children") or []:
            walk(child, cur_kind, cur_name, cur_in_temps)

    walk(root)
    return {
        "cpu": cpu_temp,
        "mb": mb_temp,
        "ssd": ssd_list[:2],
        "source": "LibreHardwareMonitor",
    }


def _temp_sync_loop():
    """부품 온도 갱신: LibreHardwareMonitor HTTP(8085) 우선, 미실행 시 WMI 보조"""
    while True:
        http_data = _read_lhm_temps_via_http()
        if http_data:
            state["temps"]["cpu"] = http_data["cpu"]
            state["temps"]["mb"] = http_data["mb"]
            state["temps"]["ssd"] = http_data["ssd"]
            state["temps"]["source"] = http_data["source"]
            time.sleep(3.0)
            continue

        sensors = _read_hwm_temps_via_wmi()
        if sensors:
            ns = sensors[0].get("ns", "")
            src = "LibreHardwareMonitor" if "Libre" in ns else "OpenHardwareMonitor"
            cpu_temp = None
            mb_temp = None
            ssd_list = []

            for s in sensors:
                hw_type = str(s.get("hwType") or "").lower()
                hw_name = str(s.get("hwName") or "").strip()
                name = str(s.get("name") or "").lower()
                val = s.get("val")
                if val is None or val <= 0 or val > 130:
                    continue

                if "cpu" in hw_type:
                    if cpu_temp is None or any(k in name for k in ("package", "tctl", "tdie", "average")):
                        cpu_temp = val
                elif "mainboard" in hw_type or "motherboard" in hw_type or "superio" in hw_type:
                    if mb_temp is None and any(k in name for k in ("temperature", "system", "motherboard", "mainboard", "chipset")):
                        mb_temp = val
                elif "storage" in hw_type or "hdd" in hw_type or "ssd" in hw_type:
                    if "temperature" in name and not any(x["name"] == hw_name for x in ssd_list):
                        ssd_list.append({"name": hw_name or "SSD", "temp": val})

            state["temps"]["cpu"] = cpu_temp
            state["temps"]["mb"] = mb_temp
            state["temps"]["ssd"] = ssd_list[:2]
            state["temps"]["source"] = src
        else:
            state["temps"]["cpu"] = None
            state["temps"]["mb"] = None
            state["temps"]["ssd"] = []
            state["temps"]["source"] = "nvidia-smi"
        time.sleep(10.0)


def _audio_sync_loop():
    """오디오 상태 전담 스레드: SoundVolumeView.exe로 2초마다 장치/음소거 상태 동기화 (comtypes 크래시 원천 제거)"""
    while True:
        try:
            with _audio_lock:
                outputs, def_id, def_name, spk_muted, mic_muted = _load_audio_state_via_svv()
                if outputs:
                    state["audio_outputs"] = outputs
                if def_id:
                    state["audio_device_id"] = def_id
                    state["audio_device"] = def_name
                if spk_muted is not None:
                    state["speaker_muted"] = spk_muted
                if mic_muted is not None:
                    state["mic_muted"] = mic_muted
        except Exception:
            pass
        time.sleep(2.0)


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


def _get_stove_path():
    candidates = [
        r"D:\Game\STOVE\STOVE.exe",
        r"C:\Program Files (x86)\Smilegate\STOVE\STOVE.exe",
        r"C:\ProgramData\Smilegate\STOVE\STOVE.exe",
        r"D:\Program Files\Smilegate\STOVE\STOVE.exe",
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return None


def _get_riot_client_path():
    installs_json = r"C:\ProgramData\Riot Games\RiotClientInstalls.json"
    if os.path.exists(installs_json):
        try:
            with open(installs_json, "r", encoding="utf-8") as f:
                data = json.load(f)
            for key in ("rc_live", "rc_default"):
                p = data.get(key)
                if p and os.path.exists(p):
                    return p
        except Exception:
            pass
    for p in (
        r"D:\Game\Riot Games\Riot Client\RiotClientServices.exe",
        r"C:\Riot Games\Riot Client\RiotClientServices.exe",
        r"D:\Riot Games\Riot Client\RiotClientServices.exe",
    ):
        if os.path.exists(p):
            return p
    return None


def _find_lcu_credentials():
    """실행 중인 롤 클라이언트(LeagueClientUx.exe)의 --app-port / --remoting-auth-token 또는 lockfile 파싱"""
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            if (proc.info.get("name") or "").lower() == "leagueclientux.exe":
                cmdline = " ".join(proc.info.get("cmdline") or [])
                m_port = re.search(r"--app-port=(\d+)", cmdline)
                m_token = re.search(r"--remoting-auth-token=([^\s\"']+)", cmdline)
                if m_port and m_token:
                    return int(m_port.group(1)), m_token.group(1)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    lockfile_candidates = [
        r"D:\Game\Riot Games\League of Legends\lockfile",
        r"C:\Riot Games\League of Legends\lockfile",
        r"D:\Riot Games\League of Legends\lockfile",
        r"C:\Game\Riot Games\League of Legends\lockfile",
    ]
    for lf in lockfile_candidates:
        if os.path.exists(lf):
            try:
                with open(lf, "r", encoding="utf-8") as f:
                    parts = f.read().strip().split(":")
                if len(parts) >= 4:
                    return int(parts[2]), parts[3]
            except Exception:
                continue
    return None, None


def _lcu_get(port, token, path, timeout=3):
    """LCU 로컬 HTTPS API 호출 (SSL 검증 무시)"""
    url = f"https://127.0.0.1:{port}{path}"
    auth = base64.b64encode(f"riot:{token}".encode("utf-8")).decode("ascii")
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Basic {auth}",
            "Accept": "application/json",
        },
    )
    ctx = ssl._create_unverified_context()
    with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _get_lol_champ_map(port, token):
    """LCU에서 챔피언 ID -> 이름 매핑을 1회 조회 후 캐시"""
    if _lol_champ_cache:
        return _lol_champ_cache
    try:
        items = _lcu_get(port, token, "/lol-game-data/assets/v1/champion-summary.json", timeout=4)
        if isinstance(items, list):
            for c in items:
                cid = c.get("id")
                name = c.get("name")
                if cid is not None and name and cid != -1:
                    _lol_champ_cache[int(cid)] = name
    except Exception:
        pass
    return _lol_champ_cache


def _format_tier(tier, division="", lp=None):
    if not tier or str(tier).upper() in ("NONE", "UNRANKED", ""):
        return "언랭크"
    t = str(tier).upper()
    tier_kr = {
        "IRON": "아이언",
        "BRONZE": "브론즈",
        "SILVER": "실버",
        "GOLD": "골드",
        "PLATINUM": "플래티넘",
        "EMERALD": "에메랄드",
        "DIAMOND": "다이아",
        "MASTER": "마스터",
        "GRANDMASTER": "그랜드마스터",
        "CHALLENGER": "챌린저",
    }.get(t, t.title())
    if t in ("MASTER", "GRANDMASTER", "CHALLENGER"):
        return f"{tier_kr} {lp}LP" if lp is not None else tier_kr
    div_str = f" {division}" if division and str(division).upper() != "NA" else ""
    lp_str = f" {lp}LP" if lp is not None else ""
    return f"{tier_kr}{div_str}{lp_str}"


def _extract_ranked_info(port, token, puuid):
    if not puuid:
        return "언랭크", "언랭크", "UNRANKED"
    try:
        stats = _lcu_get(port, token, f"/lol-ranked/v1/ranked-stats/{puuid}", timeout=3)
        queue_map = stats.get("queueMap") or {}
        q = queue_map.get("RANKED_SOLO_5x5") or {}
        if not q.get("tier") or str(q.get("tier")).upper() in ("NONE", ""):
            flex = queue_map.get("RANKED_FLEX_SR") or {}
            if flex.get("tier") and str(flex.get("tier")).upper() not in ("NONE", ""):
                q = flex

        cur_tier_raw = q.get("tier") or "UNRANKED"
        cur_div = q.get("division") or ""
        cur_lp = q.get("leaguePoints")
        prev_tier_raw = q.get("previousSeasonEndTier") or "UNRANKED"
        prev_div = q.get("previousSeasonEndDivision") or ""

        cur_text = _format_tier(cur_tier_raw, cur_div, cur_lp if str(cur_tier_raw).upper() not in ("NONE", "UNRANKED", "") else None)
        prev_text = _format_tier(prev_tier_raw, prev_div, None)
        return cur_text, prev_text, str(cur_tier_raw).upper()
    except Exception:
        return "조회 실패", "언랭크", "UNRANKED"


@app.route("/api/stats")
def get_stats():
    global last_net_io, last_net_time, last_net_down, last_net_up

    ram = psutil.virtual_memory().percent

    current_net_io = psutil.net_io_counters()
    now_time = time.monotonic()
    dt = now_time - last_net_time

    # 로그오프/절전 복귀 후 장시간 공백 또는 비정상적 짧은 간격(중복 요청) 스파이크 방지
    if dt < 0.25:
        mb_recv = last_net_down
        mb_sent = last_net_up
    elif (
        dt > 5.0
        or current_net_io.bytes_sent < last_net_io.bytes_sent
        or current_net_io.bytes_recv < last_net_io.bytes_recv
    ):
        last_net_io = current_net_io
        last_net_time = now_time
        last_net_down = 0.0
        last_net_up = 0.0
        mb_recv = 0.0
        mb_sent = 0.0
    else:
        bytes_sent_diff = current_net_io.bytes_sent - last_net_io.bytes_sent
        bytes_recv_diff = current_net_io.bytes_recv - last_net_io.bytes_recv
        mb_sent = (bytes_sent_diff / (1024 * 1024)) / dt
        mb_recv = (bytes_recv_diff / (1024 * 1024)) / dt
        if mb_sent > 10000 or mb_recv > 10000:
            mb_sent = 0.0
            mb_recv = 0.0
        last_net_io = current_net_io
        last_net_time = now_time
        last_net_down = mb_recv
        last_net_up = mb_sent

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
        "temps": state["temps"],
    })


async def _control_media_async(cmd):
    """윈도우 SMTC 세션에 직접 재생/일시정지/이전/다음 명령 전송 (최상단 프로그램/게임/관리자 권한 무관)"""
    if not HAS_WINSDK:
        return False
    try:
        sessions = await MediaManager.request_async()
        target = sessions.get_current_session()
        if not target:
            all_sessions = list(sessions.get_sessions() or [])
            if all_sessions:
                target = all_sessions[0]
        if not target:
            return False

        if cmd == "play_pause":
            return bool(await target.try_toggle_play_pause_async())
        elif cmd == "next":
            return bool(await target.try_skip_next_async())
        elif cmd == "prev":
            return bool(await target.try_skip_previous_async())
        return False
    except Exception:
        return False


def _control_media(cmd, fallback_key):
    ok = False
    if HAS_WINSDK:
        try:
            ok = asyncio.run(_control_media_async(cmd))
        except Exception:
            ok = False
    if not ok:
        pyautogui.press(fallback_key)
    return True


@app.route("/api/action/<action>", methods=["POST"])
def do_action(action):
    try:
        if action == "mic_mute":
            muted = _toggle_endpoint_mute("DefaultCaptureDevice")
            if muted is not None:
                state["mic_muted"] = muted
            return jsonify({"ok": True, "muted": state["mic_muted"]})

        elif action == "vol_mute":
            muted = _toggle_endpoint_mute("DefaultRenderDevice")
            if muted is not None:
                state["speaker_muted"] = muted
            return jsonify({"ok": True, "muted": state["speaker_muted"]})

        elif action == "audio_output":
            device = _switch_audio_output()
            return jsonify({"ok": True, "device": device})

        elif action == "media_prev":
            _control_media("prev", "prevtrack")
            return jsonify({"ok": True})

        elif action == "media_play_pause":
            _control_media("play_pause", "playpause")
            return jsonify({"ok": True})

        elif action == "media_next":
            _control_media("next", "nexttrack")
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

        elif action == "open_stove":
            if _bring_window_to_front(["STOVE", "스토브"], process_names=["stove.exe"]):
                return jsonify({"ok": True, "already_running": True})
            if _is_process_running(["stove.exe"]):
                return jsonify({"ok": True, "already_running": True, "message": "STOVE가 이미 실행 중입니다 (트레이 확인)"})
            stove_path = _get_stove_path()
            if stove_path:
                try:
                    subprocess.Popen([stove_path], cwd=os.path.dirname(stove_path))
                except OSError as e:
                    if getattr(e, "winerror", None) == 740:
                        ret = ctypes.windll.shell32.ShellExecuteW(
                            None, "runas", stove_path, None, os.path.dirname(stove_path), 1
                        )
                        if ret <= 32:
                            return jsonify({"ok": False, "error": f"STOVE 관리자 권한 실행 실패 (코드 {ret})"}), 500
                    else:
                        raise
            else:
                return jsonify({"ok": False, "error": "STOVE 클라이언트를 찾을 수 없습니다"}), 404
            return jsonify({"ok": True})

        elif action == "open_loainven":
            webbrowser.open("https://lostark.inven.co.kr/")
            return jsonify({"ok": True})

        elif action == "open_loawa":
            webbrowser.open("https://loawa.com/")
            return jsonify({"ok": True})

        elif action == "open_lopec":
            webbrowser.open("https://lopec.kr/")
            return jsonify({"ok": True})

        elif action == "open_fconline":
            webbrowser.open("https://fconline.nexon.com/")
            return jsonify({"ok": True})

        elif action == "open_fifainven":
            webbrowser.open("https://fconline.inven.co.kr/")
            return jsonify({"ok": True})

        elif action == "open_fcinfo":
            webbrowser.open("https://fc-info.com/")
            return jsonify({"ok": True})

        elif action == "open_lol":
            if not _bring_window_to_front(["League of Legends", "Riot Client", "라이엇 클라이언트"]):
                riot_path = _get_riot_client_path()
                if riot_path:
                    args = ["--launch-product=league_of_legends", "--launch-patchline=live"]
                    try:
                        subprocess.Popen([riot_path] + args, cwd=os.path.dirname(riot_path))
                    except OSError as e:
                        if getattr(e, "winerror", None) == 740:
                            ret = ctypes.windll.shell32.ShellExecuteW(
                                None, "runas", riot_path, " ".join(args), os.path.dirname(riot_path), 1
                            )
                            if ret <= 32:
                                return jsonify({"ok": False, "error": f"라이엇 클라이언트 실행 실패 (코드 {ret})"}), 500
                        else:
                            raise
                else:
                    return jsonify({"ok": False, "error": "라이엇 클라이언트를 찾을 수 없습니다"}), 404
            return jsonify({"ok": True})

        elif action == "open_opgg":
            webbrowser.open("https://www.op.gg/")
            return jsonify({"ok": True})

        return jsonify({"ok": False, "error": "unknown action"}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


def _get_lol_champ_maps(port, token):
    """LCU에서 챔피언 ID -> (한국어 이름, OP.GG 영문 슬러그) 매핑 조회 후 캐시"""
    if _lol_champ_cache and _lol_champ_slug_cache:
        return _lol_champ_cache, _lol_champ_slug_cache
    try:
        items = _lcu_get(port, token, "/lol-game-data/assets/v1/champion-summary.json", timeout=4)
        if isinstance(items, list):
            for c in items:
                cid = c.get("id")
                name = c.get("name")
                alias = (c.get("alias") or "").strip()
                if cid is not None and cid != -1:
                    if name:
                        _lol_champ_cache[int(cid)] = name
                    if alias:
                        slug = alias.lower()
                        if slug == "monkeyking":
                            slug = "wukong"
                        _lol_champ_slug_cache[int(cid)] = slug
    except Exception:
        pass
    return _lol_champ_cache, _lol_champ_slug_cache


def _map_lcu_mode_to_opgg(game_mode, queue_id=0, queue_desc=""):
    gm = str(game_mode or "").upper()
    desc = str(queue_desc or "").lower()
    if gm == "CHERRY" or queue_id in (1700, 1710) or "arena" in desc or "아레나" in desc:
        return "arena", "아레나"
    if gm in ("KIWI", "ARAM_MAYHEM") or queue_id == 2400 or "mayhem" in desc or "아수라장" in desc:
        return "aram-mayhem", "칼바람: 아수라장"
    if gm == "ARAM" or queue_id == 450 or "aram" in desc or "칼바람" in desc:
        return "aram", "칼바람 나락"
    if gm == "URF" or "urf" in desc:
        return "urf", "우르프"
    return "classic", "소환사의 협곡"


def _fetch_opgg_rsc_text(url, timeout=10):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36",
            "Accept-Language": "ko-KR,ko;q=0.9",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        html = resp.read().decode("utf-8", "ignore")
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)', html)
    parts = []
    for c in chunks:
        try:
            parts.append(json.loads(f'"{c}"'))
        except Exception:
            parts.append(c)
    return "".join(parts)


def _extract_individual_items_from_items_page(txt):
    """OP.GG /items 페이지의 metaBuildItems JSON에서 개별 아이템별 선택률/승률 집계"""
    singles = {}
    agg = {}
    for m in re.finditer(
        r'\{"ids":\[([\d,]+)\],"pick_rate":([\d\.]+),"play":(\d+),"win_rate":([\d\.]+),"metaBuildItems":\[',
        txt,
    ):
        pick = float(m.group(2))
        play = int(m.group(3))
        win = float(m.group(4))
        end = txt.find("]}", m.end())
        if end == -1 or end - m.end() > 2500:
            continue
        arr_txt = "[" + txt[m.end() : end] + "]"
        items = re.findall(r'"name":"([^"]+)","image_url":"([^"]+)","id":(\d+)', arr_txt)
        if len(items) == 1:
            name, img, _ = items[0]
            if name not in singles or pick > singles[name]["pick_rate"]:
                singles[name] = {
                    "name": name,
                    "icon": img,
                    "pick_rate": round(pick, 1),
                    "win_rate": round(win, 1),
                }
        else:
            for name, img, _ in items:
                cur = agg.setdefault(
                    name,
                    {"name": name, "icon": img, "pick_sum": 0.0, "win_weighted": 0.0, "play_sum": 0},
                )
                cur["pick_sum"] += pick
                cur["win_weighted"] += win * max(play, 1)
                cur["play_sum"] += max(play, 1)

    if len(singles) >= 4:
        res = sorted(singles.values(), key=lambda x: x["pick_rate"], reverse=True)
    else:
        res = []
        for v in agg.values():
            res.append({
                "name": v["name"],
                "icon": v["icon"],
                "pick_rate": round(min(99.9, v["pick_sum"]), 1),
                "win_rate": round(v["win_weighted"] / max(v["play_sum"], 1), 1),
            })
        res.sort(key=lambda x: x["pick_rate"], reverse=True)
    return res[:8]


def _extract_individual_items_from_build_page(txt):
    """아레나 등 /items JSON이 없는 모드에서 /build 테이블 행의 개별 아이템 선택률/승률 추출"""
    agg = {}
    for prefix in ("prism_items", "core_items", "boots"):
        for idx in range(5):
            key = f'"{prefix}_{idx}"'
            pos = txt.find(key)
            if pos == -1:
                break
            end_candidates = [pos + 3200]
            for marker in (f'"{prefix}_{idx + 1}"', '["$","thead"', '["$","table"'):
                mp = txt.find(marker, pos + len(key))
                if mp != -1:
                    end_candidates.append(mp)
            seg = txt[pos : min(end_candidates)]
            items = re.findall(
                r'"src":"(https://opgg-static\.akamaized\.net/meta/images/lol/[^"]*/item/\d+\.png(?:\?[^"]*)?)"[^}]{0,140}"alt":"([^"]+)"',
                seg,
            )
            pcts = [float(x) for x in re.findall(r'"(\d+(?:\.\d+)?)%"', seg)]
            if not items or len(pcts) < 2:
                continue
            # 아레나/일반 행 뒤쪽 2개 퍼센트가 보통 픽률/승률(또는 승률/탑2)
            pick = pcts[-2]
            win = pcts[-1]
            for img, name in items:
                cur = agg.setdefault(name, {"name": name, "icon": img, "pick_rate": pick, "win_rate": win})
                if pick > cur["pick_rate"]:
                    cur["pick_rate"] = pick
                    cur["win_rate"] = win
    res = sorted(agg.values(), key=lambda x: x["pick_rate"], reverse=True)
    return res[:8]


def _fetch_opgg_build(slug, mode):
    """OP.GG 한국어 페이지에서 추천 증강(아이콘 포함) 및 개별 아이템 선택률/승률 파싱 (5분 캐시)"""
    slug = re.sub(r"[^a-z0-9]", "", str(slug or "").lower())
    if not slug:
        return None
    cache_key = (slug, mode)
    now = time.time()
    cached = _opgg_build_cache.get(cache_key)
    if cached and now - cached[0] < 300:
        return cached[1]

    base_paths = {
        "arena": f"https://op.gg/ko/lol/modes/arena/{slug}",
        "aram-mayhem": f"https://op.gg/ko/lol/modes/aram-mayhem/{slug}",
        "aram": f"https://op.gg/ko/lol/modes/aram/{slug}",
        "urf": f"https://op.gg/ko/lol/modes/urf/{slug}",
        "classic": f"https://op.gg/ko/lol/champions/{slug}",
    }
    base_url = base_paths.get(mode, base_paths["classic"])
    url = f"{base_url}/build"
    txt = _fetch_opgg_rsc_text(url, timeout=10)

    # 1) 추천 증강 (아이콘 + 이름 + 가능하면 픽률/승률, 최대 12개)
    augments = []
    seen_aug = set()

    def _collect_augs(src_txt):
        for m in re.finditer(
            r'"name":"([^"]+)"[^}]{0,120}"image_url":"(https://opgg-static\.akamaized\.net/meta/images/lol/[^"]*augment[^"]*\.png(?:\?[^"]*)?)"(?:[^}]{0,120}"pick_rate":([\d\.]+))?(?:[^}]{0,120}"win_rate":([\d\.]+))?',
            src_txt,
            re.I,
        ):
            alt, img = m.group(1), m.group(2)
            if alt not in seen_aug:
                seen_aug.add(alt)
                augments.append({
                    "name": alt,
                    "icon": img,
                    "pick_rate": round(float(m.group(3)), 1) if m.group(3) else None,
                    "win_rate": round(float(m.group(4)), 1) if m.group(4) else None,
                })
        for m in re.finditer(
            r'"src":"(https://opgg-static\.akamaized\.net/meta/images/lol/[^"]*augment[^"]*\.png(?:\?[^"]*)?)"[^}]{0,140}"alt":"([^"]+)"',
            src_txt,
            re.I,
        ):
            img, alt = m.group(1), m.group(2)
            if alt not in seen_aug:
                seen_aug.add(alt)
                augments.append({"name": alt, "icon": img, "pick_rate": None, "win_rate": None})

    _collect_augs(txt)
    if mode in ("arena", "aram-mayhem") and len(augments) < 12:
        try:
            aug_txt = _fetch_opgg_rsc_text(f"{base_url}/augments", timeout=8)
            _collect_augs(aug_txt)
        except Exception:
            pass

    # 2) 개별 아이템 선택률/승률 (/items 페이지 우선, 없으면 /build 폴백)
    items_list = []
    try:
        items_txt = _fetch_opgg_rsc_text(f"{base_url}/items", timeout=8)
        items_list = _extract_individual_items_from_items_page(items_txt)
    except Exception:
        items_list = []
    if not items_list:
        items_list = _extract_individual_items_from_build_page(txt)

    # 3) 챔피언 초상화 (해당 슬러그와 일치하는 이미지 우선)
    champ_img = None
    cm = re.search(
        rf'https://opgg-static\.akamaized\.net/meta/images/lol/[^"]*/champion/{re.escape(slug)}\.png',
        txt,
        re.I,
    )
    if cm:
        champ_img = cm.group(0)

    result = {
        "url": url,
        "champ_icon": champ_img,
        "augments": augments[:12],
        "items": items_list[:8],
    }
    _opgg_build_cache[cache_key] = (now, result)
    return result


@app.route("/api/lol/build", methods=["GET"])
def get_lol_build():
    """현재 플레이 중인 롤 게임 모드 + 내 챔피언을 LCU로 자동 감지해 OP.GG 추천 증강/아이템 반환"""
    manual_champ = (request.args.get("champ") or "").strip()
    manual_mode = (request.args.get("mode") or "").strip().lower()

    mode_labels = {
        "classic": "소환사의 협곡",
        "aram": "칼바람 나락",
        "aram-mayhem": "칼바람: 아수라장",
        "arena": "아레나",
        "urf": "우르프",
    }

    if manual_champ:
        mode = manual_mode if manual_mode in mode_labels else "classic"
        try:
            build = _fetch_opgg_build(manual_champ, mode)
            return jsonify({
                "ok": True,
                "status": "manual",
                "phase": "수동 조회",
                "mode": mode,
                "mode_label": mode_labels[mode],
                "champion": manual_champ.upper(),
                "slug": manual_champ.lower(),
                "build": build,
            })
        except Exception as e:
            return jsonify({"ok": False, "status": "error", "message": f"OP.GG 조회 실패: {e}"})

    port, token = _find_lcu_credentials()
    if not port or not token:
        return jsonify({
            "ok": False,
            "status": "not_running",
            "message": "롤 클라이언트가 실행 중이 아닙니다",
        })

    try:
        session = _lcu_get(port, token, "/lol-gameflow/v1/session", timeout=3)
    except Exception:
        return jsonify({
            "ok": False,
            "status": "not_running",
            "message": "롤 클라이언트가 실행 중이 아닙니다",
        })

    phase = session.get("phase") or ""
    game_data = session.get("gameData") or {}
    queue = game_data.get("queue") or {}
    game_mode = queue.get("gameMode") or (session.get("map") or {}).get("gameMode") or ""
    queue_id = int(queue.get("id") or 0)
    queue_desc = queue.get("description") or queue.get("name") or ""
    mode, mode_label = _map_lcu_mode_to_opgg(game_mode, queue_id, queue_desc)

    my_champ_id = None

    # 1) 챔피언 선택 단계
    if phase == "ChampSelect":
        try:
            cs = _lcu_get(port, token, "/lol-champ-select/v1/session", timeout=3)
            local_cell = cs.get("localPlayerCellId")
            for p in cs.get("myTeam") or []:
                if p.get("cellId") == local_cell:
                    cid = int(p.get("championId") or 0)
                    if cid > 0:
                        my_champ_id = cid
                    break
            if not my_champ_id:
                for group in cs.get("actions") or []:
                    for act in group:
                        if act.get("actorCellId") == local_cell and act.get("type") == "pick":
                            cid = int(act.get("championId") or 0)
                            if cid > 0:
                                my_champ_id = cid
        except Exception:
            pass

    # 2) 인게임 단계
    elif phase in ("InProgress", "GameStart", "Reconnect", "WaitingForStats", "PreEndOfGame"):
        my_puuid = None
        try:
            me = _lcu_get(port, token, "/lol-summoner/v1/current-summoner", timeout=2)
            my_puuid = me.get("puuid")
        except Exception:
            pass

        all_players = (game_data.get("teamOne") or []) + (game_data.get("teamTwo") or [])
        for p in all_players:
            puuid = p.get("puuid") or ""
            gname = (p.get("riotIdGameName") or p.get("gameName") or p.get("summonerName") or "").strip()
            tagline = (p.get("riotIdTagline") or p.get("tagLine") or "").strip()
            is_me = (my_puuid and puuid == my_puuid) or (
                gname.lower() == LOL_MY_GAME_NAME.lower()
                and (not tagline or tagline.lower() == LOL_MY_TAG_LINE.lower())
            )
            if is_me:
                cid = int(p.get("championId") or 0)
                if cid > 0:
                    my_champ_id = cid
                break

    if not my_champ_id:
        msg = "챔피언을 아직 선택하지 않았습니다" if phase == "ChampSelect" else "현재 진행 중인 게임이 없습니다"
        return jsonify({
            "ok": False,
            "status": "not_ingame",
            "phase": phase,
            "mode": mode,
            "mode_label": mode_label,
            "message": msg,
        })

    name_map, slug_map = _get_lol_champ_maps(port, token)
    champ_name = name_map.get(my_champ_id, f"챔피언 #{my_champ_id}")
    slug = slug_map.get(my_champ_id)
    if not slug:
        return jsonify({
            "ok": False,
            "status": "error",
            "message": f"챔피언 정보를 변환할 수 없습니다 (ID: {my_champ_id})",
        })

    try:
        build = _fetch_opgg_build(slug, mode)
    except Exception as e:
        return jsonify({
            "ok": False,
            "status": "error",
            "message": f"OP.GG 빌드 조회 실패: {e}",
        })

    return jsonify({
        "ok": True,
        "status": "ok",
        "phase": "챔피언 선택" if phase == "ChampSelect" else "인게임",
        "mode": mode,
        "mode_label": mode_label,
        "champion": champ_name,
        "slug": slug,
        "build": build,
    })


def _current_loa_week_key():
    """매주 수요일 오전 6시(KST) 기준 로스트아크 주간 키 반환"""
    kst = timezone(timedelta(hours=9))
    now = datetime.now(kst)
    shifted = now - timedelta(hours=6)
    days_since_wed = (shifted.weekday() - 2) % 7
    wed_start = (shifted - timedelta(days=days_since_wed)).date()
    return wed_start.isoformat()


def _current_loa_day_key():
    """매일 오전 6시(KST) 기준 로스트아크 일일 키 반환"""
    kst = timezone(timedelta(hours=9))
    now = datetime.now(kst)
    return (now - timedelta(hours=6)).date().isoformat()


def _assign_top2_raids(ilvl, cp):
    """최신 전투력 기준 (벨가르딘 / 세르카 / 지평의 성당) 상위 2개 레이드 자동 배정"""
    raid_tiers = [
        # (레이드 그룹, [(최소 전투력, 표시 이름), ... 높은 순])
        ("벨가르딘", [(8800, "벨가르딘 나메"), (5700, "벨가르딘 마스터"), (3400, "벨가르딘 하드"), (2000, "벨가르딘 노말")]),
        ("세르카", [(6900, "세르카 나메"), (4400, "세르카 마스터"), (2650, "세르카 하드"), (1250, "세르카 노말")]),
        ("성당", [(3900, "성당 마스터"), (2350, "성당 하드"), (1000, "성당 노말")]),
    ]
    eligible = []
    for _, tiers in raid_tiers:
        for min_cp, label in tiers:
            if cp >= min_cp:
                eligible.append((min_cp, label))
                break
    eligible.sort(key=lambda x: x[0], reverse=True)
    if len(eligible) >= 2:
        return eligible[0][1], eligible[1][1]
    if len(eligible) == 1:
        return eligible[0][1], "성당 노말"
    return "세르카 노말", "성당 노말"


def _fetch_single_loa_profile(char_name):
    url = f"https://lostark.game.onstove.com/Profile/Character/{urllib.parse.quote(char_name)}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36",
            "Accept-Language": "ko-KR,ko;q=0.9",
        },
    )
    html = urllib.request.urlopen(req, timeout=8).read().decode("utf-8", "ignore")

    m_ilvl = re.search(r'장착 아이템 레벨</span>\s*<span><small>Lv\.</small>([\d,]+)(?:<small>(\.\d+)</small>)?', html)
    ilvl = float((m_ilvl.group(1) + (m_ilvl.group(2) or "")).replace(",", "")) if m_ilvl else 0.0

    m_cp = re.search(r'전투력</span>\s*<span>([\d,]+)(?:<small>(\.\d+)</small>)?', html)
    cp = float((m_cp.group(1) + (m_cp.group(2) or "")).replace(",", "")) if m_cp else 0.0

    raid1, raid2 = _assign_top2_raids(ilvl, cp)
    return {
        "name": char_name,
        "ilvl": round(ilvl, 2),
        "cp": round(cp, 2),
        "raid1": raid1,
        "raid2": raid2,
    }


def _fetch_loa_top6_roster(main_char=LOA_MAIN_CHAR):
    """공식 로스트아크 전투정보실에서 원정대 캐릭터 조회 후 전투력 상위 6캐릭 반환"""
    url0 = f"https://lostark.game.onstove.com/Profile/Character/{urllib.parse.quote(main_char)}"
    req0 = urllib.request.Request(
        url0,
        headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "ko-KR,ko;q=0.9"},
    )
    html0 = urllib.request.urlopen(req0, timeout=8).read().decode("utf-8", "ignore")
    chars = list(dict.fromkeys(
        urllib.parse.unquote(c) for c in re.findall(r"location\.href='/Profile/Character/([^']+)'", html0)
    ))
    if main_char not in chars:
        chars.insert(0, main_char)

    with ThreadPoolExecutor(max_workers=6) as ex:
        profiles = list(ex.map(_fetch_single_loa_profile, chars))

    profiles.sort(key=lambda x: (x["cp"], x["ilvl"]), reverse=True)
    top6 = profiles[:6]
    payload = {
        "main_char": main_char,
        "updated_at": datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M"),
        "characters": top6,
    }
    try:
        with open(LOA_ROSTER_CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except Exception:
        pass
    return payload


def _is_daily_loa_key(key):
    """일일 숙제 (매일 오전 6시 초기화): 모험가 의뢰, 모험 섬만 해당 (필드보스 포함 나머지는 모두 주간)"""
    return key.endswith(":adventurer") or key == "daily:island"


def _load_loa_tasks_state():
    week_key = _current_loa_week_key()
    day_key = _current_loa_day_key()
    weekly_checks = {}
    daily_checks = {}
    changed = False

    try:
        if os.path.exists(LOA_TASKS_STATE_PATH):
            with open(LOA_TASKS_STATE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("week_key") == week_key:
                weekly_checks = data.get("weekly_checks") or {
                    k: v for k, v in (data.get("checks") or {}).items() if not _is_daily_loa_key(k)
                }
            else:
                changed = True

            if data.get("day_key") == day_key:
                daily_checks = data.get("daily_checks") or {
                    k: v for k, v in (data.get("checks") or {}).items() if _is_daily_loa_key(k)
                }
            else:
                changed = True
        else:
            changed = True
    except Exception:
        changed = True

    merged = {}
    merged.update(weekly_checks)
    merged.update(daily_checks)
    state_obj = {
        "week_key": week_key,
        "day_key": day_key,
        "weekly_checks": weekly_checks,
        "daily_checks": daily_checks,
        "checks": merged,
    }
    if changed:
        try:
            with open(LOA_TASKS_STATE_PATH, "w", encoding="utf-8") as f:
                json.dump(state_obj, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
    return state_obj


@app.route("/api/loa/homework", methods=["GET"])
def get_loa_homework():
    """제일님 원정대 전투력 상위 6캐릭 + 일일/주간 숙제 체크 상태 조회"""
    force_refresh = request.args.get("refresh") == "1"
    roster = None
    if not force_refresh and os.path.exists(LOA_ROSTER_CACHE_PATH):
        try:
            with open(LOA_ROSTER_CACHE_PATH, "r", encoding="utf-8") as f:
                roster = json.load(f)
        except Exception:
            roster = None

    if not roster or not roster.get("characters"):
        try:
            roster = _fetch_loa_top6_roster(LOA_MAIN_CHAR)
        except Exception as e:
            return jsonify({"ok": False, "error": f"원정대 조회 실패: {e}"}), 500
    else:
        # 최신 레이드 기준 자동 반영
        for c in roster.get("characters", []):
            r1, r2 = _assign_top2_raids(c.get("ilvl", 0), c.get("cp", 0))
            c["raid1"], c["raid2"] = r1, r2

    task_state = _load_loa_tasks_state()
    return jsonify({
        "ok": True,
        "week_key": task_state["week_key"],
        "day_key": task_state["day_key"],
        "updated_at": roster.get("updated_at"),
        "characters": roster.get("characters", []),
        "checks": task_state.get("checks", {}),
    })


@app.route("/api/loa/homework/toggle", methods=["POST"])
def toggle_loa_homework():
    """개별 체크 토글 또는 전체 초기화 저장 (일일 06시 / 주간 수요일 06시 분리 관리)"""
    try:
        body = request.get_json(silent=True) or {}
        task_state = _load_loa_tasks_state()
        if body.get("reset"):
            task_state["weekly_checks"] = {}
            task_state["daily_checks"] = {}
        elif isinstance(body.get("updates"), dict):
            for k, v in body["updates"].items():
                key = str(k or "")
                val = bool(v)
                if key:
                    if _is_daily_loa_key(key):
                        task_state["daily_checks"][key] = val
                    else:
                        task_state["weekly_checks"][key] = val
        else:
            key = str(body.get("key") or "")
            val = bool(body.get("done"))
            if key:
                if _is_daily_loa_key(key):
                    task_state["daily_checks"][key] = val
                else:
                    task_state["weekly_checks"][key] = val

        merged = {}
        merged.update(task_state["weekly_checks"])
        merged.update(task_state["daily_checks"])
        task_state["checks"] = merged

        with open(LOA_TASKS_STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(task_state, f, ensure_ascii=False, indent=2)
        return jsonify({
            "ok": True,
            "week_key": task_state["week_key"],
            "day_key": task_state["day_key"],
            "checks": merged,
        })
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
    threading.Thread(target=_temp_sync_loop, daemon=True).start()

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