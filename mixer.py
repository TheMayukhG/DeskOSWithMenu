import os
import sys
import time
import json
import threading
import subprocess
import webbrowser
import urllib.request
import urllib.parse
import logging
from pathlib import Path
import serial
import serial.tools.list_ports
import voicemeeterlib
from flask import Flask, request, jsonify, render_template_string

from PyQt6.QtWidgets import (QApplication, QWidget, QVBoxLayout, QHBoxLayout, 
                             QListWidget, QListWidgetItem, QLabel, QPushButton, 
                             QMenu, QFileDialog, QInputDialog, QAbstractItemView,
                             QLineEdit, QProgressBar)
from PyQt6.QtCore import Qt, pyqtSignal, QObject, QEvent, QSize, QTimer
from PyQt6.QtGui import QColor, QIcon, QPixmap, QFont, QCursor
from PyQt6.QtCore import QFileInfo
from PyQt6.QtWidgets import QFileIconProvider

# ================= Config & Globals =================
CONFIG_FILE = "mixer_config.json"
CACHE_DIR = Path(".icon_cache")
CACHE_DIR.mkdir(exist_ok=True)
BAUD_RATE = 115200

DEFAULT_CONFIG = {
    "vm_kind": "potato",
    "startup": False,
    "com_port": "Auto",
    "hardware": {"hold_time": 2000, "fade_time": 1000, "tolerance": 30, "scroll_sens": 250},
    "analog": {},
    "touch": {},
    "categories": [],
    "pc_macros": []
}

config = {}
shutdown_event = threading.Event()
ser = None
vmi = None
OVERLAY_ACTIVE = False

global last_raw_analog
last_raw_analog = {}
global current_hw_state
current_hw_state = {
    "analog": {"a0": 0, "a1": 0, "a2": 0, "a3": 0, "a4": 0},
    "digital": {"t1": 0, "t2": 0, "t3": 0, "t4": 0}
}

# ================= Helper Functions & Icon Engine =================
def load_config():
    global config
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r") as f:
                config = json.load(f)
        except Exception:
            config = {}
            
    for key, value in DEFAULT_CONFIG.items():
        if key not in config:
            config[key] = value
            
    save_config()

def save_config():
    with open(CONFIG_FILE, "w") as f:
        json.dump(config, f, indent=4)

def map_gain(val): return (val * 72.0 / 4095.0) - 60.0
def map_eq(val): return (val * 24.0 / 4095.0) - 12.0
MAP_FUNCS = {"gain": map_gain, "eq": map_eq}

def rgetattr(obj, attr):
    current = obj
    for part in attr.split('.'):
        if '[' in part and ']' in part:
            name, idx = part.split('[')
            idx = int(idx.rstrip(']'))
            current = getattr(current, name)[idx]
        else: current = getattr(current, part)
    return current

def rsetattr(obj, attr, val):
    pre, _, post = attr.rpartition('.')
    if not pre: setattr(obj, attr, val)
    else:
        target = rgetattr(obj, pre)
        setattr(target, post, val)

def get_app_icon(path):
    try:
        provider = QFileIconProvider()
        icon = provider.icon(QFileInfo(path))
        if not icon.isNull(): return icon
    except: pass
    return QIcon()

def get_web_icon(url):
    try:
        if not url.lower().startswith("http"): url = "https://" + url
        domain = urllib.parse.urlparse(url).netloc
        if not domain: return QIcon()
        cache_path = CACHE_DIR / f"{domain}.png"
        if not cache_path.exists():
            icon_url = f"https://www.google.com/s2/favicons?domain={domain}&sz=64"
            urllib.request.urlretrieve(icon_url, cache_path)
        return QIcon(str(cache_path))
    except: return QIcon()

def get_icon_for_item(item):
    i_type = item.get("type")
    if i_type == "Folder" or i_type == "VirtualFolder": return QIcon() 
    elif i_type == "App": return get_app_icon(item.get("target", ""))
    elif i_type == "URL": return get_web_icon(item.get("target", ""))
    return QIcon() 

def get_domain_name(url):
    try:
        if not url.lower().startswith("http"): url = "https://" + url
        netloc = urllib.parse.urlparse(url).netloc
        if netloc.startswith('www.'): netloc = netloc[4:]
        parts = netloc.split('.')
        if len(parts) >= 2: return parts[-2].capitalize()
        return netloc.capitalize()
    except: return "Web"

def launch_action(m_type, target, show_cmd):
    try:
        target = target.strip()
        if not target: return
        if m_type == "URL":
            if not target.lower().startswith("http"): target = "https://" + target
            webbrowser.open(target)
        elif m_type == "App":
            if hasattr(os, 'startfile'): os.startfile(target)
            else: subprocess.Popen(target, shell=True)
        elif m_type == "Command":
            flags = subprocess.CREATE_NEW_CONSOLE if show_cmd else 0x08000000
            subprocess.Popen(target, shell=True, creationflags=flags)
    except Exception as e: print(f"Launch failed: {e}")

# ================= PyQt6 UI Engines =================
class UISignals(QObject):
    toggle = pyqtSignal()
    hide = pyqtSignal()
    scroll = pyqtSignal(int)
    execute = pyqtSignal()
    back = pyqtSignal()
    show_volume = pyqtSignal(str, float)

ui_signals = UISignals()

class VolumeHUD(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool | Qt.WindowType.WindowTransparentForInput)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.resize(280, 60)
        
        sg = QApplication.primaryScreen().geometry()
        self.move((sg.width() - self.width()) // 2, sg.height() - 140)
        
        self.container = QWidget(self)
        self.container.setGeometry(0, 0, self.width(), self.height())
        self.container.setStyleSheet("""
            QWidget { background-color: rgba(15, 15, 18, 230); border-radius: 30px; border: 1px solid rgba(255,255,255,0.08); }
        """)
        
        layout = QHBoxLayout(self.container)
        layout.setContentsMargins(20, 0, 20, 0)
        
        self.lbl = QLabel("VOL")
        self.lbl.setStyleSheet("color: #a0a0a0; font-family: 'Segoe UI Variable Display'; font-weight: bold; font-size: 13px; border: none; background: transparent;")
        
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(6)
        self.bar.setStyleSheet("""
            QProgressBar { background: #222; border-radius: 3px; border: none; }
            QProgressBar::chunk { background: #60CDFF; border-radius: 3px; }
        """)
        
        layout.addWidget(self.lbl)
        layout.addWidget(self.bar)
        
        self.timer = QTimer()
        self.timer.timeout.connect(self.hide)

    def update_vol(self, label, pct):
        self.lbl.setText(label[:5].upper())
        self.bar.setValue(int(pct))
        self.show()
        self.timer.start(2500)

class FluentOverlay(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.resize(450, 600)
        
        screen_geo = QApplication.primaryScreen().geometry()
        self.move((screen_geo.width() - self.width()) // 2, (screen_geo.height() - self.height()) // 2)

        self.is_pinned = False

        self.container = QWidget(self)
        self.container.setStyleSheet("""
            QWidget { background-color: #121212; border-radius: 12px; border: 1px solid #2a2a2a; color: #ffffff; font-family: 'Segoe UI Variable Display', 'Segoe UI', sans-serif; }
            QLineEdit { background: #1e1e1e; border: 1px solid #333; border-radius: 8px; padding: 10px 15px; font-size: 15px; color: #fff; margin: 0px 20px 10px 20px;}
            QLineEdit:focus { border: 1px solid #60CDFF; }
            QListWidget { background: transparent; border: none; outline: none; }
            QListWidget::item { padding: 12px 15px; border-radius: 8px; margin: 2px 20px; font-size: 16px; font-weight: 500; }
            QListWidget::item:selected { background-color: #1e1e1e; border-left: 3px solid #60CDFF; color: #ffffff; }
            QPushButton { background: transparent; border: none; font-size: 18px; font-weight: bold; color: #888; border-radius: 6px; }
            QPushButton:hover { background: #222; color: #fff; }
        """)
        
        main_layout = QVBoxLayout(self)
        main_layout.addWidget(self.container)
        
        layout = QVBoxLayout(self.container)
        layout.setContentsMargins(0, 15, 0, 15)
        
        header_layout = QHBoxLayout()
        header_layout.setContentsMargins(20, 0, 20, 10)
        self.lbl_title = QLabel("Command Center")
        self.lbl_title.setStyleSheet("font-size: 18px; font-weight: bold; color: #aaa; border: none; background: transparent;")
        
        self.btn_pin = QPushButton("📍")
        self.btn_pin.setFixedSize(30, 30)
        self.btn_pin.clicked.connect(self.toggle_pin)

        self.btn_menu = QPushButton("⋮")
        self.btn_menu.setFixedSize(30, 30)
        self.btn_menu.clicked.connect(self.show_context_menu)
        
        header_layout.addWidget(self.lbl_title)
        header_layout.addStretch()
        header_layout.addWidget(self.btn_pin)
        header_layout.addWidget(self.btn_menu)
        layout.addLayout(header_layout)

        self.search_bar = QLineEdit()
        self.search_bar.setPlaceholderText("Type to search...")
        self.search_bar.textChanged.connect(self.filter_list)
        layout.addWidget(self.search_bar)

        self.list_widget = QListWidget()
        self.list_widget.setIconSize(QSize(24, 24))
        self.list_widget.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.list_widget.model().rowsMoved.connect(self.on_item_reordered)
        layout.addWidget(self.list_widget)

        self.current_folder = None
        self.view_data = [] 

        ui_signals.toggle.connect(self.toggle_overlay)
        ui_signals.hide.connect(self.hide_overlay)
        ui_signals.scroll.connect(self.handle_scroll)
        ui_signals.execute.connect(self.execute_selected)
        ui_signals.back.connect(self.navigate_back)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape: self.hide_overlay()
        elif event.key() in [Qt.Key.Key_Return, Qt.Key.Key_Enter]: self.execute_selected()
        super().keyPressEvent(event)

    def changeEvent(self, event):
        if event.type() == QEvent.Type.ActivationChange and not self.isActiveWindow() and not self.is_pinned:
            self.hide_overlay()
        super().changeEvent(event)

    def toggle_pin(self):
        self.is_pinned = not self.is_pinned
        self.btn_pin.setText("📌" if self.is_pinned else "📍")
        self.btn_pin.setStyleSheet("color: #60CDFF;" if self.is_pinned else "color: #888;")

    def build_view(self):
        self.list_widget.clear()
        self.view_data = []
        self.search_bar.clear()
        
        if self.current_folder:
            f_type, f_name = self.current_folder
            self.lbl_title.setText(f"📂 {f_name}")
            self.add_list_item(".. Go Back", QIcon(), {"type": "Back"})
            
            for item in config.get("pc_macros", []):
                if f_type == "Virtual" and item.get("type") == "URL" and not item.get("folder") and get_domain_name(item.get("target", "")) == f_name:
                    self.add_list_item(item.get("name", "Link"), get_icon_for_item(item), item)
                elif f_type == "Custom" and item.get("folder") == f_name:
                    self.add_list_item(item.get("name", "App"), get_icon_for_item(item), item)
        else:
            self.lbl_title.setText("Command Center")
            custom_folders = set()
            root_items = []
            
            domain_counts = {}
            for item in config.get("pc_macros", []):
                if item.get("type") == "URL" and not item.get("folder"):
                    dom = get_domain_name(item.get("target", ""))
                    domain_counts[dom] = domain_counts.get(dom, 0) + 1
            
            virtual_folders_added = set()

            for item in config.get("pc_macros", []):
                if item.get("folder"): 
                    custom_folders.add(item["folder"])
                else:
                    if item.get("type") == "URL":
                        dom = get_domain_name(item.get("target", ""))
                        if domain_counts[dom] > 1:
                            if dom not in virtual_folders_added:
                                virtual_folders_added.add(dom)
                        else:
                            root_items.append(item)
                    else:
                        root_items.append(item)
                        
            for cf in sorted(list(custom_folders)):
                self.add_list_item("📁 " + cf, QIcon(), {"type": "Folder", "f_type": "Custom", "name": cf})
            for vf in sorted(list(virtual_folders_added)):
                self.add_list_item("🌐 " + vf, QIcon(), {"type": "Folder", "f_type": "Virtual", "name": vf})
            for item in root_items:
                self.add_list_item(item.get("name", "App"), get_icon_for_item(item), item)
                    
        if self.list_widget.count() > 0: self.list_widget.setCurrentRow(0)

    def add_list_item(self, name, icon, data):
        display_name = f" ⠿   {name}" if data.get("type") not in ["Back", "Folder", "VirtualFolder"] else f"     {name}"
        item = QListWidgetItem(icon, display_name)
        self.list_widget.addItem(item)
        self.view_data.append(data)

    def filter_list(self, text):
        text = text.lower()
        for i in range(self.list_widget.count()):
            item = self.list_widget.item(i)
            item_data = self.view_data[i]
            if item_data.get("type") == "Back":
                item.setHidden(False)
                continue
            item.setHidden(text not in item.text().lower())
        self.handle_scroll(4095) 

    def on_item_reordered(self, parent, start, end, destination, row):
        if self.current_folder: return 
        
        visible_items = []
        for i in range(self.list_widget.count()):
            item_data = self.view_data[i]
            if item_data.get("type") not in ["Folder", "VirtualFolder", "Back"]:
                visible_items.append(item_data)
                
        new_macros = visible_items.copy()
        for item in config.get("pc_macros", []):
            if item not in visible_items:
                new_macros.append(item)
                
        config["pc_macros"] = new_macros
        save_config()

    def show_context_menu(self):
        menu = QMenu(self)
        menu.setStyleSheet("QMenu { background-color: #1a1a1a; color: white; border: 1px solid #333; } QMenu::item:selected { background-color: #60CDFF; color: black; }")
        menu.addAction("➕ Add App (.exe)", self.add_app)
        menu.addAction("🌐 Add Website", self.add_url)
        menu.addAction("📁 Assign to Folder", self.assign_folder)
        menu.exec(QCursor.pos())

    def add_app(self):
        path, _ = QFileDialog.getOpenFileName(self, "Select App", "", "Executables (*.exe);;Shortcuts (*.lnk)")
        if path:
            name = os.path.splitext(os.path.basename(path))[0].capitalize()
            f_name = self.current_folder[1] if self.current_folder and self.current_folder[0] == "Custom" else None
            config["pc_macros"].append({"name": name, "type": "App", "target": path, "folder": f_name})
            save_config(); self.build_view()

    def add_url(self):
        url, ok1 = QInputDialog.getText(self, "Add Website", "Enter URL (https://...):")
        if ok1 and url:
            name, ok2 = QInputDialog.getText(self, "Add Website", "Enter Name:")
            if ok2 and name:
                f_name = self.current_folder[1] if self.current_folder and self.current_folder[0] == "Custom" else None
                config["pc_macros"].append({"name": name, "type": "URL", "target": url, "folder": f_name})
                save_config(); self.build_view()

    def assign_folder(self):
        row = self.list_widget.currentRow()
        if row >= 0 and self.view_data[row].get("type") in ["App", "URL", "Command"]:
            folder, ok = QInputDialog.getText(self, "Assign Folder", "Enter folder name (leave blank to remove):")
            if ok:
                item_to_mod = self.view_data[row]
                for config_item in config.get("pc_macros", []):
                    if config_item == item_to_mod:
                        config_item["folder"] = folder if folder else None
                        break
                save_config(); self.build_view()

    def toggle_overlay(self):
        global OVERLAY_ACTIVE
        if self.isVisible(): self.hide_overlay()
        else:
            self.current_folder = None
            self.build_view()
            OVERLAY_ACTIVE = True
            self.show()
            self.activateWindow()
            self.search_bar.setFocus()

    def hide_overlay(self):
        global OVERLAY_ACTIVE
        if self.is_pinned: return
        OVERLAY_ACTIVE = False
        self.search_bar.clear()
        self.hide()

    def handle_scroll(self, analog_val):
        visible_items = [i for i in range(self.list_widget.count()) if not self.list_widget.item(i).isHidden()]
        if not visible_items: return
        
        # 1. Invert analog so UP on physical fader is UP on screen
        percentage = 1.0 - (analog_val / 4095.0)
        
        # 2. Multiply by the TOTAL number of items to get equal-sized physical buckets
        idx = int(percentage * len(visible_items))
        
        # 3. Catch the edge case where the fader is exactly at the extreme physical end
        if idx >= len(visible_items):
            idx = len(visible_items) - 1
            
        self.list_widget.setCurrentRow(visible_items[idx])

    def navigate_back(self):
        if self.current_folder: self.current_folder = None; self.build_view()
        else: self.hide_overlay()

    def execute_selected(self):
        row = self.list_widget.currentRow()
        if row < 0 or row >= len(self.view_data): return
        
        item = self.view_data[row]
        i_type = item.get("type")
        
        if i_type == "Back": self.navigate_back()
        elif i_type in ["Folder", "VirtualFolder"]:
            self.current_folder = (item.get("f_type"), item.get("name"))
            self.build_view()
        else:
            if not self.is_pinned: self.hide_overlay()
            threading.Thread(target=launch_action, args=(i_type, item.get("target", ""), item.get("show_cmd", False)), daemon=True).start()

# ================= Hardware Logic =================
def auto_connect_serial():
    global ser
    target_port = config.get("com_port", "Auto")
    ports = [p.device for p in serial.tools.list_ports.comports()]
    ports_to_try = [target_port] if (target_port in ports and target_port != "Auto") else ports
    
    for port in ports_to_try:
        try:
            temp_ser = serial.Serial(port, BAUD_RATE, timeout=0.5)
            temp_ser.setDTR(False)
            temp_ser.setRTS(False)
            time.sleep(2.5) # Crucial: ESP32 needs time to reset
            temp_ser.reset_input_buffer()
            
            connected = False
            # Wait for PING/PONG handshake correctly
            for _ in range(3):
                temp_ser.write(b"PING\n")
                time.sleep(0.2) 
                if b"PONG" in temp_ser.read_all():
                    connected = True
                    break
                    
            if connected:
                print(f"Connected to ESP32 on {port}")
                ser = temp_ser
                sync_device()
                return True
            else:
                temp_ser.close()
        except Exception as e: 
            print(f"Failed to connect on {port}: {e}")
            pass
    return False

def sync_device():
    if not ser or not ser.is_open: return
    local_epoch = int(time.mktime(time.localtime()))
    ser.write(f"TIME:{local_epoch}\n".encode())
    
    labels = [config.get("analog", {}).get(f"a{i}", {}).get("label", "") for i in range(5)]
    ser.write(("LBL:" + ";".join([f"{i}={lbl}" for i, lbl in enumerate(labels)]) + "\n").encode())
    
    hw = config.get("hardware", {})
    ser.write((f"CFG:hold={int(hw.get('hold_time', 2000))};fade={int(hw.get('fade_time', 1000))};tol={int(hw.get('tolerance', 30))};sens={int(hw.get('scroll_sens', 250))}\n").encode())

    cats = config.get("categories", [])[:4]
    cat_names = [c.get("name", "")[:14] for c in cats]
    if cat_names:
        ser.write(("CAT:" + ";".join([f"{i}={name}" for i, name in enumerate(cat_names)]) + "\n").encode())
        time.sleep(0.1) 
        for i, cat in enumerate(cats):
            mac_names = [m.get("name", "")[:14] for m in cat.get("macros", [])[:6]]
            if mac_names:
                ser.write((f"MAC:{i}=" + "|".join(mac_names) + "\n").encode())
                time.sleep(0.05)

def vm_manager_loop():
    """Runs Voicemeeter connection in a completely separate thread so it never blocks the hardware"""
    global vmi
    while not shutdown_event.is_set():
        if vmi is None:
            try:
                temp_vmi = voicemeeterlib.api(config.get("vm_kind", "potato"))
                temp_vmi.login()
                vmi = temp_vmi
                print("Voicemeeter Connected")
            except Exception:
                time.sleep(5)
        time.sleep(1)

def controller_loop():
    global ser, vmi
    while not shutdown_event.is_set():
        if not ser or not ser.is_open:
            if auto_connect_serial(): time.sleep(1)
            else: time.sleep(3)
            continue
            
        try:
            if ser.in_waiting > 0:
                raw = ser.readline().decode('utf-8', errors='ignore').strip()
                if raw == "CMD:toggle_overlay": ui_signals.toggle.emit()
                elif raw.startswith("ANALOG:"):
                    for p in raw[7:].split(';'):
                        if "=" not in p: continue
                        k, v = p.split("=")
                        val_int = int(v)
                        
                        prev_val = last_raw_analog.get(k, val_int)
                        diff = abs(val_int - prev_val)
                        last_raw_analog[k] = val_int
                        current_hw_state["analog"][k] = val_int
                        
                        if k == "a4" and OVERLAY_ACTIVE: 
                            if diff > 0: ui_signals.scroll.emit(val_int)
                            continue
                        
                        cfg = config.get("analog", {}).get(k)
                        if cfg and vmi:
                            try: 
                                rsetattr(vmi, cfg["target"], MAP_FUNCS.get(cfg.get("map_func", "gain"), map_gain)(val_int))
                                if diff > 15 and ("gain" in cfg.get("map_func", "gain") or "vol" in cfg.get("label", "").lower()):
                                    pct = (val_int / 4095.0) * 100
                                    ui_signals.show_volume.emit(cfg.get("label", f"Ch {k.upper()}"), pct)
                            except: pass
                elif raw.startswith("TOUCH:"):
                    for p in raw[6:].split(';'):
                        if "=" not in p: continue
                        k, v = p.split("=")
                        if int(v) == 1 and OVERLAY_ACTIVE:
                            if k == "t3": ui_signals.back.emit()
                            elif k == "t4": ui_signals.execute.emit()
        except: time.sleep(0.005)

# ================= Flask Setup =================
app = Flask(__name__)
log = logging.getLogger('werkzeug'); log.setLevel(logging.ERROR)
@app.route('/')
def index():
    try: return open('ui.html', 'r', encoding='utf-8').read()
    except: return "ui.html not found"
@app.route('/api/config', methods=['GET'])
def get_config(): return jsonify(config)
@app.route('/api/state', methods=['GET'])
def get_hw_state(): return jsonify(current_hw_state)

@app.route('/api/save', methods=['POST'])
def save_config_api():
    global config
    new_data = request.json
    
    config["categories"] = new_data.get("categories", [])
    config["pc_macros"] = new_data.get("pc_macros", [])
    
    if "analog" not in config: config["analog"] = {}
    for k, v in new_data.get("analog", {}).items():
        if k not in config["analog"]: config["analog"][k] = {}
        config["analog"][k]["label"] = v.get("label", "")
        config["analog"][k]["target"] = v.get("target", "")
        
    if "touch" not in config: config["touch"] = {}
    for k, v in new_data.get("touch", {}).items():
        if k not in config["touch"]: config["touch"][k] = {}
        config["touch"][k]["target"] = v.get("target", "")
        
    config["hardware"] = new_data.get("hardware", DEFAULT_CONFIG["hardware"])
    config["com_port"] = new_data.get("com_port", "Auto")
    
    save_config()
    sync_device()
    
    global ser
    if ser and ser.is_open and ser.port != config.get("com_port", "Auto") and config.get("com_port", "Auto") != "Auto":
        ser.close()
        ser = None
    return jsonify({"status": "success"})

if __name__ == "__main__":
    load_config()
    
    # Start all background operations
    threading.Thread(target=vm_manager_loop, daemon=True).start()
    threading.Thread(target=controller_loop, daemon=True).start()
    threading.Thread(target=lambda: app.run(port=5000, debug=False, use_reloader=False), daemon=True).start()
    
    print("Background service started. Go to http://localhost:5000")
    
    # Start main Qt GUI Loop
    qapp = QApplication(sys.argv)
    overlay = FluentOverlay()
    vol_hud = VolumeHUD()
    ui_signals.show_volume.connect(vol_hud.update_vol)
    
    sys.exit(qapp.exec())