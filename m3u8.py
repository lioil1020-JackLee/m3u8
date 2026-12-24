#!/usr/bin/env python3
"""M3U8 視頻下載器 - 簡化版本"""

import argparse
import os
import sys
import time
import subprocess
import re
import signal
import atexit
import locale
import ipaddress
import socket
from datetime import datetime, timezone
from typing import List
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading
import queue
import json
import base64
import binascii
import shutil
import tempfile
import contextlib
from urllib.parse import urljoin, urlparse

from playwright.sync_api import sync_playwright, Request
from tool_updater import (
    check_tool_updates,
    format_results as format_tool_update_results,
    resolve_tool_path,
    update_all_tools,
)

# 禁用 SSL 警告
import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


def hidden_subprocess_kwargs() -> dict:
    """Return subprocess options that prevent console windows on Windows."""
    if os.name != 'nt':
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    return {
        'startupinfo': startupinfo,
        'creationflags': subprocess.CREATE_NO_WINDOW,
    }


class QueueTextWriter:
    """Send redirected console output to a thread-safe GUI callback."""

    def __init__(self, emit_line):
        self.emit_line = emit_line
        self._buffer = ''
        self._lock = threading.Lock()

    @property
    def encoding(self):
        return 'utf-8'

    def write(self, text):
        if not text:
            return 0
        with self._lock:
            self._buffer += str(text)
            while '\n' in self._buffer:
                line, self._buffer = self._buffer.split('\n', 1)
                self.emit_line(line.rstrip('\r'))
        return len(text)

    def flush(self):
        with self._lock:
            if self._buffer:
                self.emit_line(self._buffer.rstrip('\r'))
                self._buffer = ''


def safe_print(*args, **kwargs):
    """安全的 Unicode 輸出"""
    try:
        print(*args, **kwargs)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, 'encoding', None) or 'utf-8'
        safe_args = []
        for a in args:
            s = str(a)
            try:
                s2 = s.encode(enc, errors='replace').decode(enc)
            except Exception:
                s2 = s.encode('utf-8', errors='replace').decode('utf-8')
            safe_args.append(s2)
        print(*safe_args, **kwargs)


def parse_episode_selection(selection_str: str, max_episodes: int) -> set:
    """解析集數選擇字符串，返回應下載的集數集合
    
    支持格式：
    - "." 或空字符串：從第1集到最後
    - "1": 僅下載第1集
    - "1,5,9,15": 僅下載這些集數
    - "1-10, 22-30": 下載 1-10 集和 22-30 集
    - 混合："1-5,8,10-12"
    """
    if not selection_str or selection_str.strip() == '.':
        # 默認：從第1集到最後
        return set(range(1, max_episodes + 1))
    
    selection_str = selection_str.strip()
    
    # 檢查是否是單個數字（只下載該集）
    if selection_str.isdigit():
        ep = int(selection_str)
        if 1 <= ep <= max_episodes:
            return {ep}
        raise ValueError(f'集數 {ep} 超出最大集數 {max_episodes}')
    
    selected = set()
    parts = selection_str.split(',')
    
    for part in parts:
        part = part.strip()
        if not part:
            continue
        
        if '-' in part:
            range_parts = part.split('-')
            if len(range_parts) != 2 or not all(p.strip().isdigit() for p in range_parts):
                raise ValueError(f'無效的集數範圍: {part}')
            start = int(range_parts[0].strip())
            end = int(range_parts[1].strip())
            if start < 1 or end < 1 or start > end:
                raise ValueError(f'無效的集數範圍: {part}')
            if end > max_episodes:
                raise ValueError(f'集數 {end} 超出最大集數 {max_episodes}')
            selected.update(range(start, end + 1))
        else:
            if not part.isdigit():
                raise ValueError(f'無效的集數: {part}')
            ep = int(part)
            if not 1 <= ep <= max_episodes:
                raise ValueError(f'集數 {ep} 超出最大集數 {max_episodes}')
            selected.add(ep)
    
    if not selected:
        raise ValueError('沒有有效的集數選擇')
    return selected


def format_episode_ranges(episode_nums: list) -> str:
    """將集數列表轉換為範圍格式 (e.g. 1-5,8,10-12)"""
    if not episode_nums:
        return ""
    
    sorted_eps = sorted(set(episode_nums))
    ranges = []
    start = sorted_eps[0]
    end = sorted_eps[0]
    
    for ep in sorted_eps[1:]:
        if ep == end + 1:
            end = ep
        else:
            if start == end:
                ranges.append(str(start))
            else:
                ranges.append(f'{start}-{end}')
            start = ep
            end = ep
    
    # 添加最後一個範圍
    if start == end:
        ranges.append(str(start))
    else:
        ranges.append(f'{start}-{end}')
    
    return ','.join(ranges)


def build_episode_identity(show_name: str, season: int, episode: int, suffix: str = '') -> tuple[str, str]:
    """建立唯一輸出檔名與報告顯示名稱。"""
    if season == 0:
        return f'{show_name}.S000.E{episode:03d}', f'E{episode:03d}'
    return (
        f'{show_name}.S{season:03d}.E{episode:03d}{suffix}',
        f'E{episode:03d}{suffix}',
    )


def normalize_show_name(raw_title: str) -> str:
    """Remove common streaming-site suffixes from a page title."""
    title = str(raw_title or '').strip()
    if not title:
        return 'Unknown'

    # Titles may be either "Show - site" or "Show全集線上看movieffm".
    title = title.split(' - ', 1)[0].strip()
    title = re.split(
        r'(?:全集線上看|線上看|線上觀看|在線觀看|movieffm(?:\.[A-Za-z0-9.-]+)?|mvffm(?:\.[A-Za-z0-9.-]+)?)',
        title,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0]
    title = re.sub(r'[\s\-_|·:：]+$', '', title).strip()
    title = re.sub(r'[\\/:*?"<>|]', '_', title).strip()
    return title or 'Unknown'


def normalize_m3u8_url(url: str) -> str:
    """正規化 m3u8 URL，用於去重比較"""
    if not url:
        return ''
    # 保留 query string。HLS CDN 常用 token、expiry 或簽名 query 區分不同集數，
    # 移除 query 會把合法且不同的播放網址誤判成同一集。
    return url.strip()


def pick_best_m3u8_url(urls: List[str], exclude_keys: set = None) -> str:
    """從候選 URL 中挑選最佳者，優先非 /play/hls/ 且未出現過"""
    if not urls:
        return ''

    exclude_keys = exclude_keys or set()

    # 反向遍歷，優先最新請求
    for candidate in reversed(urls):
        key = normalize_m3u8_url(candidate)
        if key and key not in exclude_keys and '/play/hls/' not in candidate:
            return candidate

    for candidate in reversed(urls):
        key = normalize_m3u8_url(candidate)
        if key and key not in exclude_keys:
            return candidate

    return urls[-1]


def normalize_input_url(url: str) -> str:
    """清理 URL 輸入，避免整段重複貼上造成無效網址"""
    if not url:
        return ''

    cleaned = url.strip()
    if not cleaned:
        return ''

    # 若整段網址被重複貼上兩次（A + A），自動還原為單次
    if len(cleaned) % 2 == 0:
        half = len(cleaned) // 2
        first = cleaned[:half]
        second = cleaned[half:]
        if first == second and first.startswith(('http://', 'https://')):
            cleaned = first

    return cleaned


def decode_embedded_video_url(value: str) -> str:
    """解碼新版播放器以 Base64/atob 儲存的影片網址。"""
    url = str(value or '').strip()
    if not url or url.startswith(('http://', 'https://')):
        return url

    if not re.fullmatch(r'[A-Za-z0-9+/=_-]+', url):
        return url

    try:
        padded = url + ('=' * ((4 - len(url) % 4) % 4))
        decoded = base64.b64decode(
            padded,
            altchars=b'-_',
            validate=True,
        ).decode('utf-8').strip()
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return url

    if decoded.startswith(('http://', 'https://')):
        return decoded
    return url


def extract_embedded_video_sources(html: str) -> List[dict]:
    """從新版播放器頁面擷取 videourls JSON 陣列。"""
    if not html:
        return []

    marker = 'videourls:'
    marker_index = html.find(marker)
    if marker_index < 0:
        return []

    array_start = html.find('[', marker_index + len(marker))
    if array_start < 0:
        return []

    depth = 0
    in_string = False
    escaped = False
    array_end = None

    for index in range(array_start, len(html)):
        char = html[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                in_string = False
            continue

        if char == '"':
            in_string = True
        elif char == '[':
            depth += 1
        elif char == ']':
            depth -= 1
            if depth == 0:
                array_end = index + 1
                break

    if array_end is None:
        return []

    try:
        raw_sources = json.loads(html[array_start:array_end])
    except (TypeError, ValueError, json.JSONDecodeError):
        return []

    sources = []

    def append_source(item, source_index=None, episode_index=0):
        if not isinstance(item, dict):
            return
        url = decode_embedded_video_url(item.get('url'))
        if not url:
            return
        try:
            source = int(item.get('source', source_index))
            episode = int(item.get('ep', episode_index))
        except (TypeError, ValueError):
            return

        episode_name = str(item.get('name') or '').strip()
        if 'ep' not in item and episode_name.isdigit():
            episode = max(0, int(episode_name) - 1)

        sources.append({
            'source': source,
            'episode': episode,
            'type': str(item.get('type') or '').lower(),
            'url': url,
        })

    for source_index, item in enumerate(raw_sources):
        if isinstance(item, list):
            for episode_index, episode_item in enumerate(item):
                append_source(episode_item, source_index, episode_index)
        elif isinstance(item, dict) and 'url' not in item:
            for episode_index, episode_item in enumerate(item.values()):
                append_source(episode_item, source_index, episode_index)
        else:
            append_source(item)

    return sources


def parse_args():
    p = argparse.ArgumentParser(description='M3U8 視頻下載器')
    p.add_argument('--url', default=None, help='目標頁面 URL')
    p.add_argument('--out-dir', default=None, help='輸出資料夾')
    p.add_argument('--flv-idx', type=int, default=1, help='FLV 來源索引')
    p.add_argument('--start-ep', default='.', help='集數選擇（. 為全部，1 為僅第1集，支持：1, 1-10, 1,5,9, 1-5,8,10-12）')
    p.add_argument('--max-downloads', type=int, default=3, help='最多並發下載')
    p.add_argument('--wait', type=float, default=2.0, help='M3U8 嗅探等待秒數')
    p.add_argument('--no-ui', action='store_true', help='不顯示 UI')
    p.add_argument('--tmp-root', default=None, help='臨時下載資料夾根目錄（省略時自動選擇）')
    p.add_argument('--ram-tmp', action='store_true', help='優先嘗試使用記憶體暫存（Linux: /dev/shm；或環境變數 M3U8_RAM_TMP）')
    p.add_argument('--no-ram-tmp', action='store_false', dest='ram_tmp', help='停用記憶體暫存優先')
    p.add_argument('--filter-resolution', action='store_true', help='過濾低分辨率視頻')
    p.add_argument('--no-filter-resolution', action='store_false', dest='filter_resolution', help='不過濾低分辨率視頻')
    p.add_argument('--sync-fix', action='store_true', help='啟用 FFmpeg 音訊同步修正（預設啟用）')
    p.add_argument('--no-sync-fix', action='store_false', dest='sync_fix', help='停用 FFmpeg 音訊同步修正（更快但可能不同步）')
    p.add_argument('--check-tools-update', action='store_true', help='檢查 N_m3u8DL-RE 與 FFmpeg 更新後結束')
    p.add_argument('--update-tools', action='store_true', help='更新 N_m3u8DL-RE、FFmpeg、ffprobe 後結束')
    p.set_defaults(filter_resolution=True)
    p.set_defaults(sync_fix=True)
    p.set_defaults(ram_tmp=True)
    p.set_defaults(fast=True)
    return p.parse_args()


def resolve_tmp_root(out_dir: str, args) -> tuple[str, str]:
    """解析臨時目錄根路徑，返回 (tmp_root, mode_desc)"""
    # 1) 使用者指定優先
    if getattr(args, 'tmp_root', None):
        return os.path.join(args.tmp_root, 'nm3_tmp'), 'custom'

    # 2) 記憶體暫存優先（若可用）
    if getattr(args, 'ram_tmp', True):
        candidates = []

        env_ram_tmp = os.environ.get('M3U8_RAM_TMP', '').strip()
        if env_ram_tmp:
            candidates.append((env_ram_tmp, 'ram-env'))

        if os.name != 'nt':
            candidates.append(('/dev/shm', 'ram-devshm'))

        for base, mode in candidates:
            try:
                if not base:
                    continue
                if not os.path.isdir(base):
                    continue
                test_dir = os.path.join(base, 'nm3_tmp')
                os.makedirs(test_dir, exist_ok=True)
                test_file = os.path.join(test_dir, '.write_test')
                with open(test_file, 'w', encoding='utf-8') as f:
                    f.write('ok')
                os.remove(test_file)
                return test_dir, mode
            except Exception:
                continue

    # 3) 使用作業系統暫存目錄，避免把下載暫存綁死在不存在的磁碟代號。
    # Windows 沒有跨機器通用的 RAM disk；若需要真正 RAM 暫存，請設定
    # M3U8_RAM_TMP 指向已掛載的 RAM disk。
    automatic_root = os.path.join(tempfile.gettempdir(), 'm3u8-downloader')
    return os.path.join(automatic_root, 'nm3_tmp'), 'os-temp'


def create_tmp_session(tmp_root: str) -> str:
    """建立本次執行專用暫存目錄，避免不同執行個體共用工作資料。"""
    session_id = f'{datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")}_{os.getpid()}'
    session_root = os.path.join(tmp_root, f'session_{session_id}')
    os.makedirs(session_root, exist_ok=False)
    return session_root


def cleanup_tmp_session(session_root: str) -> bool:
    """只清除本次執行建立的 session 目錄。"""
    if not session_root or not os.path.isdir(session_root):
        return False
    if not os.path.basename(os.path.normpath(session_root)).startswith('session_'):
        raise ValueError(f'拒絕清除非 session 暫存目錄: {session_root}')
    shutil.rmtree(session_root)
    return True


def show_start_ui(defaults=None, run_callback=None) -> tuple:
    """顯示 UI 讓用戶輸入參數"""
    defaults = defaults or {}
    default_url = normalize_input_url(defaults.get('url', '') or '')

    try:
        default_flv_idx = max(1, int(defaults.get('flv_idx', 1) or 1))
    except (TypeError, ValueError):
        default_flv_idx = 1

    try:
        default_max_downloads = min(16, max(1, int(defaults.get('max_downloads', 3) or 3)))
    except (TypeError, ValueError):
        default_max_downloads = 3

    default_out_dir = defaults.get('out_dir') or 'F:/tmp'
    default_start_ep = str(defaults.get('start_ep') or '.')
    default_filter_resolution = bool(defaults.get('filter_resolution', True))
    default_tmp_root = defaults.get('tmp_root') or ''

    try:
        import tkinter as tk
        from tkinter import filedialog
    except Exception:
        return (
            default_url if default_url else None,
            default_flv_idx,
            default_out_dir if default_out_dir else None,
            default_start_ep if default_start_ep else '1',
            default_filter_resolution,
            default_tmp_root if default_tmp_root else None,
            default_max_downloads,
        )

    root = tk.Tk()
    root.title('M3U8 下載器 - 設定')
    root.geometry('760x620')
    root.minsize(680, 520)
    
    # 設定視窗圖標
    try:
        # 優先檢查 _MEIPASS（打包 EXE 環境）
        icon_path = None
        if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS'):
            icon_path = os.path.join(sys._MEIPASS, 'lioil.ico')
        
        # 如果沒找到，檢查開發環境路徑
        if not icon_path or not os.path.exists(icon_path):
            script_dir = os.path.dirname(os.path.abspath(__file__))
            icon_path = os.path.join(script_dir, 'lioil.ico')
        
        if os.path.exists(icon_path):
            root.iconbitmap(icon_path)
    except Exception:
        pass
    
    # URL 標籤和輸入
    tk.Label(root, text='Target page URL:').pack(anchor='w', padx=8, pady=(8, 0))
    url_var = tk.StringVar(value=default_url)
    url_entry = tk.Entry(root, textvariable=url_var, width=92)
    url_entry.pack(padx=8)
    
    # 添加右鍵菜單
    def create_context_menu(widget):
        menu = tk.Menu(widget, tearoff=0)
        menu.add_command(label="貼上", command=lambda: paste_text(widget))

        def paste_text(w):
            try:
                text = root.clipboard_get()
                if w.selection_present():
                    w.delete('sel.first', 'sel.last')
                w.insert('insert', text)
            except Exception:
                try:
                    w.event_generate('<<Paste>>')
                except Exception:
                    pass
        
        def show_menu(event):
            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                try:
                    menu.grab_release()
                except Exception:
                    pass

        # Windows / 觸控板 / 部分滑鼠驅動的右鍵事件兼容
        widget.bind('<Button-3>', show_menu)
        widget.bind('<Control-Button-1>', show_menu)
    
    create_context_menu(url_entry)

    # FLV 和開始集數放在同一行
    flv_start_frm = tk.Frame(root)
    flv_start_frm.pack(anchor='w', padx=8, pady=(8, 0), fill='x')
    
    tk.Label(flv_start_frm, text='FLV source:').pack(side='left')
    flv_var = tk.StringVar(value=str(default_flv_idx))
    flv_entry = tk.Entry(flv_start_frm, textvariable=flv_var, width=5)
    flv_entry.pack(side='left', padx=(0, 30))
    create_context_menu(flv_entry)
    
    tk.Label(flv_start_frm, text='Episodes:').pack(side='left')
    start_ep_var = tk.StringVar(value=default_start_ep)
    start_ep_entry = tk.Entry(flv_start_frm, textvariable=start_ep_var, width=30)
    start_ep_entry.pack(side='left', padx=(0, 0))
    create_context_menu(start_ep_entry)
    
    tk.Label(flv_start_frm, text='(. 全部, 1 僅第1集, 1-10, 1,5,9, 1-5,8,10-12)').pack(side='left', padx=(4, 0))

    # 同時下載數
    concurrency_frm = tk.Frame(root)
    concurrency_frm.pack(anchor='w', padx=8, pady=(8, 0), fill='x')
    tk.Label(concurrency_frm, text='Concurrent downloads:').pack(side='left')
    max_downloads_var = tk.StringVar(value=str(default_max_downloads))
    max_downloads_spinbox = tk.Spinbox(
        concurrency_frm,
        from_=1,
        to=16,
        textvariable=max_downloads_var,
        width=5,
    )
    max_downloads_spinbox.pack(side='left', padx=(4, 0))
    create_context_menu(max_downloads_spinbox)

    # 輸出文件夾
    tk.Label(root, text='Output folder (for MP4):').pack(anchor='w', padx=8, pady=(8, 0))
    out_var = tk.StringVar(value=default_out_dir)
    out_frm = tk.Frame(root)
    out_frm.pack(padx=8, fill='x')
    entry_out = tk.Entry(out_frm, textvariable=out_var)
    entry_out.pack(side='left', fill='x', expand=True)
    
    def browse_out():
        d = filedialog.askdirectory(title='Select output folder')
        if d:
            out_var.set(d)
    
    tk.Button(out_frm, text='Browse', command=browse_out).pack(side='left', padx=(4, 0))
    create_context_menu(entry_out)

    # 暫存文件夾（選填；留空時自動選擇作業系統暫存目錄）
    tk.Label(root, text='Temp folder (optional):').pack(anchor='w', padx=8, pady=(8, 0))
    tmp_var = tk.StringVar(value=default_tmp_root)
    tmp_frm = tk.Frame(root)
    tmp_frm.pack(padx=8, fill='x')
    entry_tmp = tk.Entry(tmp_frm, textvariable=tmp_var)
    entry_tmp.pack(side='left', fill='x', expand=True)

    def browse_tmp():
        d = filedialog.askdirectory(title='Select temp folder')
        if d:
            tmp_var.set(d)

    tk.Button(tmp_frm, text='Browse', command=browse_tmp).pack(side='left', padx=(4, 0))
    create_context_menu(entry_tmp)

    # 狀態與工作訊息顯示在視窗下方，讓無主控台打包版仍能回報進度。
    status_var = tk.StringVar(value='就緒')
    tk.Label(root, textvariable=status_var, anchor='w').pack(
        anchor='w', padx=10, pady=(8, 2), fill='x'
    )
    log_frame = tk.Frame(root)
    log_frame.pack(padx=8, pady=(2, 8), fill='both', expand=True)
    log_text = tk.Text(log_frame, height=14, wrap='word', state='disabled')
    log_scroll = tk.Scrollbar(log_frame, orient='vertical', command=log_text.yview)
    log_text.configure(yscrollcommand=log_scroll.set)
    log_text.pack(side='left', fill='both', expand=True)
    log_scroll.pack(side='right', fill='y')

    def append_log(message):
        log_text.config(state='normal')
        log_text.insert('end', str(message) + '\n')
        log_text.see('end')
        log_text.config(state='disabled')

    result = {'ok': False, 'closed': False, 'started': False}
    events = queue.Queue()
    worker_running = {'value': False}

    def collect_settings():
        val = normalize_input_url(url_var.get())
        try:
            selected_flv = max(1, int(flv_var.get().strip()))
        except ValueError:
            selected_flv = 1
        try:
            selected_downloads = min(16, max(1, int(max_downloads_var.get().strip())))
        except ValueError:
            selected_downloads = 3
        return {
            'url': val,
            'flv_idx': selected_flv,
            'out_dir': out_var.get().strip() or None,
            'start_ep': start_ep_var.get().strip() or '1',
            'filter_resolution': filter_var.get(),
            'tmp_root': tmp_var.get().strip() or None,
            'max_downloads': selected_downloads,
        }

    def poll_events():
        try:
            while True:
                kind, value = events.get_nowait()
                if kind == 'line':
                    append_log(value)
                elif kind == 'done':
                    worker_running['value'] = False
                    status_var.set('下載流程結束')
                    start_button.config(state='normal')
                    close_button.config(state='normal')
                    if value.get('need_redownload_eps'):
                        pending = format_episode_ranges(value['need_redownload_eps'])
                        start_ep_var.set(pending)
                        status_var.set('有未完成集數，可修改設定後按「開始下載」')
                        append_log(
                            '需要重新下載的集數：' + pending
                        )
                        append_log('請先修改 FLV source 或其他設定，再按「開始下載」。')
                elif kind == 'error':
                    worker_running['value'] = False
                    status_var.set('執行失敗')
                    append_log(f'錯誤：{value}')
                    start_button.config(state='normal')
                    close_button.config(state='normal')
        except queue.Empty:
            pass
        if root.winfo_exists():
            root.after(100, poll_events)

    def run_in_background(settings):
        def emit_line(line):
            events.put(('line', line))

        def worker():
            try:
                value = run_callback(settings, emit_line)
                events.put(('done', value or {}))
            except Exception as exc:
                events.put(('error', str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def on_start():
        if run_callback:
            if worker_running['value']:
                return
            settings = collect_settings()
            if not settings['url']:
                from tkinter import messagebox
                messagebox.showerror('M3U8 下載器', '請輸入目標頁面 URL。', parent=root)
                return
            worker_running['value'] = True
            result['started'] = True
            status_var.set('正在執行')
            start_button.config(state='disabled')
            close_button.config(state='disabled')
            append_log('=' * 60)
            run_in_background(settings)
            return
        result['ok'] = True
        root.destroy()

    def on_cancel():
        if worker_running['value']:
            status_var.set('工作仍在執行，請等待完成後關閉視窗')
            return
        result['closed'] = True
        root.destroy()

    def on_update_tools():
        from tkinter import messagebox

        update_button.config(state='disabled')
        root.update_idletasks()
        try:
            results = update_all_tools(progress=lambda message: append_log(f'[工具更新] {message}'))
            message = format_tool_update_results(results)
            if any(item.status == 'failed' for item in results):
                messagebox.showwarning('工具更新', message, parent=root)
            else:
                messagebox.showinfo('工具更新', message, parent=root)
        except Exception as exc:
            messagebox.showerror('工具更新', f'更新失敗：{exc}', parent=root)
        finally:
            update_button.config(state='normal')

    root.protocol('WM_DELETE_WINDOW', on_cancel)

    btn_frm = tk.Frame(root)
    btn_frm.pack(pady=12)
    
    # 添加分辨率過濾 checkbox
    filter_var = tk.BooleanVar(value=default_filter_resolution)
    tk.Checkbutton(btn_frm, text='過濾低分辨率 (<1920寬)', variable=filter_var).pack(side='left', padx=(0, 8))
    
    start_button = tk.Button(btn_frm, text='開始下載', command=on_start, width=12)
    start_button.pack(side='left', padx=8)
    close_button = tk.Button(btn_frm, text='關閉', command=on_cancel, width=12)
    close_button.pack(side='left')
    update_button = tk.Button(
        btn_frm,
        text='更新工具',
        command=on_update_tools,
        width=12,
    )
    update_button.pack(side='left', padx=(8, 0))

    # Windows 下有些終端/滑鼠環境會誤觸發 SIGINT，導致 GUI 被 KeyboardInterrupt 中斷
    old_sigint_handler = None
    try:
        if os.name == 'nt':
            old_sigint_handler = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, signal.SIG_IGN)
    except Exception:
        old_sigint_handler = None

    try:
        if run_callback:
            root.after(100, poll_events)
        root.mainloop()
    finally:
        try:
            if os.name == 'nt' and old_sigint_handler is not None:
                signal.signal(signal.SIGINT, old_sigint_handler)
        except Exception:
            pass

    if result.get('started'):
        return result
    if result.get('ok'):
        val = normalize_input_url(url_var.get())
        flv_idx_str = flv_var.get().strip()
        out = out_var.get().strip()
        tmp_root = tmp_var.get().strip()
        start_ep_str = start_ep_var.get().strip()
        filter_resolution = filter_var.get()
        try:
            flv_idx = max(1, int(flv_idx_str))
        except ValueError:
            flv_idx = 1
        try:
            max_downloads = min(16, max(1, int(max_downloads_var.get().strip())))
        except ValueError:
            max_downloads = 3
        # start_ep_str 直接保留為字符串，在後面解析
        return (
            val if val else None,
            flv_idx,
            out if out else None,
            start_ep_str if start_ep_str else '1',
            filter_resolution,
            tmp_root if tmp_root else None,
            max_downloads,
        )
    return (None, 1, None, '1', True, None, 3)


def sniff_m3u8(page, episode_el, wait_seconds: float = 1.5, max_retries: int = 2, exclude_urls: set = None) -> List[str]:
    """快速嗅探 M3U8 URL - 支持重試與去重"""
    exclude_urls = exclude_urls or set()
    exclude_keys = {normalize_m3u8_url(u) for u in exclude_urls if u}
    for attempt in range(max_retries):
        collected = []
        collected_keys = set()
        handler_registered = [False]
        last_new_url_time = [0.0]

        def on_request(req):
            try:
                url = req.url
                if '.m3u8' in url:
                    key = normalize_m3u8_url(url)
                    if key in collected_keys:
                        return
                    collected.append(url)
                    collected_keys.add(key)
                    last_new_url_time[0] = time.time()
            except Exception:
                pass

        # 在點擊前就註冊監聽器（避免遺漏）
        page.on('request', on_request)
        handler_registered[0] = True

        try:
            # 立即點擊集數按鈕
            try:
                try:
                    page.evaluate('(el) => el.scrollIntoView({block: "center"})', episode_el)
                except Exception:
                    pass
                episode_el.click()
            except Exception:
                try:
                    page.evaluate('(el) => el.click()', episode_el)
                except:
                    pass

            # 等待集數按鈕進入 active，避免抓到上一集殘留請求
            active_wait_start = time.time()
            while time.time() - active_wait_start < 2.0:
                try:
                    is_active = page.evaluate('(el) => el.classList && el.classList.contains("active")', episode_el)
                    if is_active:
                        break
                except Exception:
                    pass
                time.sleep(0.03)

            # 快速等待 M3U8 URL（通常會立即返回）
            start = time.time()
            current_wait = wait_seconds + (attempt * 1.0)
            min_collect_time = min(1.2, current_wait)
            quiet_window = 0.6
            while time.time() - start < current_wait:
                elapsed = time.time() - start
                if collected and elapsed >= min_collect_time:
                    # 當一段時間沒有新 URL，視為本次點擊穩定
                    if last_new_url_time[0] and (time.time() - last_new_url_time[0]) >= quiet_window:
                        break
                if elapsed >= min_collect_time and not collected:
                    # 最短等待時間後仍無結果，提前結束當次嘗試
                    break
                time.sleep(0.01)  # 更頻繁地檢查
            
        except Exception:
            pass
        finally:
            # 移除監聽器
            if handler_registered[0]:
                try:
                    page.remove_listener('request', on_request)
                except:
                    pass
        
        # 優先返回未出現過的新 URL
        if collected:
            new_urls = [u for u in collected if normalize_m3u8_url(u) not in exclude_keys]
            if new_urls:
                return new_urls
        
        # 如果沒找到且還有重試機會，等待後重試
        if attempt < max_retries - 1:
            time.sleep(0.2)
    
    return []


def check_m3u8_source_health(url: str, max_depth: int = 3) -> tuple[str, str]:
    """檢查 m3u8 首片段，返回 (ok|blocked|warning, 說明)。"""
    if not url:
        return 'blocked', '來源 URL 為空'

    current_url = url
    http = urllib3.PoolManager(
        timeout=urllib3.Timeout(connect=5.0, read=8.0),
        retries=False,
    )
    headers = {'User-Agent': 'Mozilla/5.0'}

    try:
        for _ in range(max_depth):
            response = http.request('GET', current_url, headers=headers)
            if response.status < 200 or response.status >= 300:
                return 'blocked', f'm3u8 回傳 HTTP {response.status}: {current_url}'

            text = response.data.decode('utf-8-sig', errors='replace')
            media_paths = [
                line.strip()
                for line in text.splitlines()
                if line.strip() and not line.lstrip().startswith('#')
            ]
            if not media_paths:
                return 'blocked', f'm3u8 沒有可下載的媒體項目: {current_url}'

            media_url = urljoin(current_url, media_paths[0])
            if '.m3u8' in urlparse(media_url).path.lower():
                current_url = media_url
                continue

            parsed = urlparse(media_url)
            host = parsed.hostname
            if not host:
                return 'blocked', f'片段 URL 缺少主機名稱: {media_url}'

            port = parsed.port or (443 if parsed.scheme == 'https' else 80)
            addresses = {
                result[4][0]
                for result in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            }
            if addresses and all(ipaddress.ip_address(address).is_loopback for address in addresses):
                return (
                    'blocked',
                    f'來源片段網域 {host}:{port} 被 DNS 導向本機 '
                    f'({", ".join(sorted(addresses))})，請更換 FLV source',
                )

            segment_response = http.request(
                'GET',
                media_url,
                headers={**headers, 'Range': 'bytes=0-0'},
                preload_content=False,
            )
            try:
                if segment_response.status not in (200, 206):
                    return (
                        'blocked',
                        f'第一片段回傳 HTTP {segment_response.status}: {media_url}',
                    )
                segment_response.read(1)
            finally:
                segment_response.release_conn()

            return 'ok', f'首片段可連線: {host}:{port}'

        return 'warning', f'm3u8 巢狀層級超過 {max_depth}，交由下載器繼續嘗試'
    except (urllib3.exceptions.HTTPError, OSError, ValueError) as exc:
        return 'warning', f'來源預檢暫時失敗，交由下載器重試: {exc}'


def run_downloader(url: str, out_dir: str, save_name: str, tmp_root: str) -> str:
    """執行下載器，返回 tmp_dir 路徑或 None"""
    downloader = resolve_tool_path('N_m3u8DL-RE.exe')
    tool_dir = os.path.dirname(downloader)

    if not os.path.exists(downloader):
        safe_print(f'  ❌ 下載器不存在')
        return None

    timestamp = datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')
    tmp_dir = os.path.join(tmp_root, f"nm3_tmp_{save_name}_{timestamp}")
    os.makedirs(tmp_dir, exist_ok=True)
    os.makedirs(out_dir, exist_ok=True)

    cmd = [downloader, url, '--save-dir', out_dir, '--save-name', save_name,
           '--skip-merge', '--tmp-dir', tmp_dir, '--no-log']

    try:
        # 新版 N_m3u8DL-RE 會從目前目錄/PATH 尋找 ffmpeg。
        # 將隨程式附帶的工具目錄放入 PATH，並以該目錄啟動，兼容舊版與新版。
        env = os.environ.copy()
        # N_m3u8DL-RE 會自行尋找 FFmpeg；下載器、FFmpeg、ffprobe
        # 可能分別位於持久化工具目錄與打包內建目錄，因此全部加入 PATH。
        tool_dirs = [tool_dir]
        for filename in ('ffmpeg.exe', 'ffprobe.exe'):
            resolved = resolve_tool_path(filename)
            if os.path.isfile(resolved):
                resolved_dir = os.path.dirname(resolved)
                if resolved_dir not in tool_dirs:
                    tool_dirs.append(resolved_dir)
        env['PATH'] = os.pathsep.join(tool_dirs + [env.get('PATH', '')])
        proc = subprocess.run(cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, cwd=tool_dir, env=env,
                            encoding='utf-8', errors='replace', timeout=600,
                            **hidden_subprocess_kwargs())
        if proc.returncode == 0:
            return tmp_dir
        else:
            safe_print(f'  ❌ 下載器返回錯誤代碼 {proc.returncode}')
            if proc.stdout:
                safe_print(f'  輸出: {proc.stdout.strip()}')
            return None
    except Exception as e:
        safe_print(f'  ❌ 執行失敗: {e}')
        return None


def merge_ts_to_mp4(tmp_dir: str, out_mp4: str, ffmpeg_path: str = None, clean: bool = True, sync_fix: bool = True) -> bool:
    """合併 TS 為 MP4"""
    if not ffmpeg_path:
        ffmpeg_path = resolve_tool_path('ffmpeg.exe')

    if not os.path.exists(ffmpeg_path):
        return False

    try:
        # 尋找 raw.m3u8 或 index.m3u8
        raw_m3u8 = None
        for cand in ('raw.m3u8', 'index.m3u8'):
            p = os.path.join(tmp_dir, cand)
            if os.path.exists(p):
                raw_m3u8 = p
                break

        if raw_m3u8:
            if sync_fix:
                cmd = [
                    ffmpeg_path,
                    '-fflags', '+genpts',
                    '-allowed_extensions', 'ALL',
                    '-i', raw_m3u8,
                    '-map', '0:v:0',
                    '-map', '0:a:0?',
                    '-c:v', 'copy',
                    '-c:a', 'aac',
                    '-af', 'aresample=async=1:first_pts=0',
                    '-max_interleave_delta', '0',
                    '-movflags', '+faststart',
                    '-y', out_mp4
                ]
            else:
                cmd = [ffmpeg_path, '-allowed_extensions', 'ALL', '-i', raw_m3u8, '-c', 'copy',
                       '-bsf:a', 'aac_adtstoasc', '-y', out_mp4]
            proc = subprocess.run(cmd, cwd=tmp_dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, encoding='utf-8', errors='replace', timeout=300,
                                **hidden_subprocess_kwargs())
            ok = proc.returncode == 0
        else:
            # 掃描 .ts 檔建立 concat.txt
            seg_dir = os.path.join(tmp_dir, '0____')
            if os.path.isdir(seg_dir):
                ts_files = sorted([f for f in os.listdir(seg_dir) if f.endswith('.ts')])
                if not ts_files:
                    return False
                concat_path = os.path.join(tmp_dir, 'concat.txt')
                with open(concat_path, 'w', encoding='ascii') as f:
                    for t in ts_files:
                        f.write(f"file '0____/{t}'\n")
                if sync_fix:
                    cmd = [
                        ffmpeg_path,
                        '-fflags', '+genpts',
                        '-f', 'concat', '-safe', '0', '-i', 'concat.txt',
                        '-map', '0:v:0',
                        '-map', '0:a:0?',
                        '-c:v', 'copy',
                        '-c:a', 'aac',
                        '-af', 'aresample=async=1:first_pts=0',
                        '-max_interleave_delta', '0',
                        '-movflags', '+faststart',
                        '-y', out_mp4
                    ]
                else:
                    cmd = [ffmpeg_path, '-f', 'concat', '-safe', '0', '-i', 'concat.txt', '-c', 'copy',
                           '-bsf:a', 'aac_adtstoasc', '-y', out_mp4]
            else:
                segs = sorted([os.path.join(dp, f) for dp, dn, filenames in os.walk(tmp_dir)
                             for f in filenames if f.endswith('.ts')])
                if not segs:
                    return False
                concat_path = os.path.join(tmp_dir, 'concat.txt')
                with open(concat_path, 'w', encoding='utf-8') as f:
                    for s in segs:
                        f.write(f"file '{s.replace(chr(92), '/')}'\n")
                if sync_fix:
                    cmd = [
                        ffmpeg_path,
                        '-fflags', '+genpts',
                        '-f', 'concat', '-safe', '0', '-i', concat_path,
                        '-map', '0:v:0',
                        '-map', '0:a:0?',
                        '-c:v', 'copy',
                        '-c:a', 'aac',
                        '-af', 'aresample=async=1:first_pts=0',
                        '-max_interleave_delta', '0',
                        '-movflags', '+faststart',
                        '-y', out_mp4
                    ]
                else:
                    cmd = [ffmpeg_path, '-f', 'concat', '-safe', '0', '-i', concat_path, '-c', 'copy',
                           '-bsf:a', 'aac_adtstoasc', '-y', out_mp4]

            proc = subprocess.run(cmd, cwd=tmp_dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, encoding='utf-8', errors='replace', timeout=300,
                                **hidden_subprocess_kwargs())
            ok = proc.returncode == 0

        if not ok:
            output = (proc.stdout or '').strip()
            detail = output[-2000:] if output else f'回傳碼 {proc.returncode}'
            safe_print(f'  FFmpeg 合併失敗：{detail}')

        if ok and clean:
            try:
                import shutil
                shutil.rmtree(tmp_dir)
            except:
                pass
        return ok
    except subprocess.TimeoutExpired:
        safe_print('  FFmpeg 合併逾時（超過 300 秒）')
        return False
    except OSError as exc:
        safe_print(f'  FFmpeg 無法啟動：{exc}')
        return False
    except Exception as exc:
        safe_print(f'  FFmpeg 合併發生未預期錯誤：{exc}')
        return False


def check_video_resolution(mp4_path: str, ffprobe_path: str = None, max_retries: int = 3) -> dict:
    """檢查視頻分辨率和信息，支持重試"""
    
    # 等待文件完全寫入（最多等3秒）
    for i in range(10):
        if os.path.exists(mp4_path) and os.path.getsize(mp4_path) > 1000:  # 至少 1KB
            break
        time.sleep(0.3)
    
    if not os.path.exists(mp4_path):
        return {'resolution': 'Unknown', 'width': 0, 'height': 0}
    
    # 優先嘗試 ffprobe（更準確）
    if not ffprobe_path:
        ffprobe_path = resolve_tool_path('ffprobe.exe')
    
    if os.path.exists(ffprobe_path):
        try:
            proc = subprocess.run(
                [ffprobe_path, '-v', 'error', '-select_streams', 'v:0',
                 '-show_entries', 'stream=width,height', '-of', 'csv=p=0', mp4_path],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL, encoding='utf-8', errors='replace', timeout=10,
                **hidden_subprocess_kwargs()
            )
            
            if proc.returncode == 0 and proc.stdout.strip():
                parts = proc.stdout.strip().split(',')
                if len(parts) >= 2:
                    try:
                        width = int(parts[0])
                        height = int(parts[1])
                        if width > 0 and height > 0:
                            return {
                                'resolution': f'{width}x{height}',
                                'width': width,
                                'height': height
                            }
                    except ValueError:
                        pass
        except Exception:
            pass
    
    # 後備方案：用 ffmpeg -i
    ffmpeg_path = resolve_tool_path('ffmpeg.exe')
    if not os.path.exists(ffmpeg_path):
        return {'resolution': 'Unknown', 'width': 0, 'height': 0}
    
    for attempt in range(max_retries):
        try:
            proc = subprocess.run(
                [ffmpeg_path, '-i', mp4_path],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, encoding='utf-8', errors='replace', timeout=10,
                **hidden_subprocess_kwargs()
            )
            output = proc.stdout
            
            # 尋找 Video: 行
            for line in output.split('\n'):
                if 'Video:' in line:
                    match = re.search(r'(\d{3,4})x(\d{3,4})', line)
                    if match:
                        width = int(match.group(1))
                        height = int(match.group(2))
                        if width > 100 and height > 100:  # 基本合理檢查
                            return {
                                'resolution': f'{width}x{height}',
                                'width': width,
                                'height': height
                            }
        except Exception:
            if attempt < max_retries - 1:
                time.sleep(0.5)  # 重試前等待
            continue
    
    return {'resolution': 'Unknown', 'width': 0, 'height': 0}


def main(prefill_settings=None, force_ui=False, skip_ui=False):
    # 設置繁體中文 locale
    try:
        locale.setlocale(locale.LC_ALL, 'zh_TW.UTF-8')
    except locale.Error:
        try:
            # Windows 備用
            locale.setlocale(locale.LC_ALL, 'Chinese (Traditional)_Taiwan.950')
        except locale.Error:
            pass  # 使用默認 locale
    
    args = parse_args()
    if args.check_tools_update:
        safe_print('正在檢查 N_m3u8DL-RE 與 FFmpeg 更新...')
        results = check_tool_updates()
        safe_print(format_tool_update_results(results))
        return {
            'aborted': True,
            'exit_code': 1 if any(item.status == 'failed' for item in results) else 0,
            'need_redownload_eps': [],
            'settings': prefill_settings,
        }
    if args.update_tools:
        safe_print('正在更新 N_m3u8DL-RE、FFmpeg 與 ffprobe...')
        results = update_all_tools(progress=safe_print)
        safe_print(format_tool_update_results(results))
        return {
            'aborted': True,
            'exit_code': 1 if any(item.status == 'failed' for item in results) else 0,
            'need_redownload_eps': [],
            'settings': prefill_settings,
        }
    prefill_settings = prefill_settings or {}
    use_ui = not skip_ui and (force_ui or (not args.no_ui and not args.url))

    # 取得參數
    if use_ui:
        def run_gui_job(settings, emit_line):
            writer = QueueTextWriter(emit_line)
            with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
                return main(prefill_settings=settings, skip_ui=True)

        ui_result = show_start_ui(prefill_settings, run_callback=run_gui_job)
        if isinstance(ui_result, dict) and ui_result.get('started'):
            return {
                'aborted': True,
                'need_redownload_eps': [],
                'settings': prefill_settings,
            }
        url, flv_idx, out_dir, start_ep, filter_resolution, tmp_root, max_downloads = ui_result
        if not url:
            # GUI 關閉或異常時，回退到終端輸入，避免直接退出
            try:
                safe_print('GUI 未取得 URL，改用終端輸入模式。')
                manual_url = input('請輸入目標 URL（留空退出）: ').strip()
            except Exception:
                manual_url = ''

            if not manual_url:
                safe_print('未提供 URL，程式退出。')
                return {
                    'aborted': True,
                    'need_redownload_eps': [],
                    'settings': prefill_settings,
                }

            args.url = manual_url
            args.flv_idx = flv_idx
            if out_dir:
                args.out_dir = out_dir
            if tmp_root:
                args.tmp_root = tmp_root
            args.start_ep = start_ep
            args.filter_resolution = filter_resolution
            args.max_downloads = max_downloads
        else:
            args.url = url
            args.flv_idx = flv_idx
            if out_dir:
                args.out_dir = out_dir
            if tmp_root:
                args.tmp_root = tmp_root
            args.start_ep = start_ep
            args.filter_resolution = filter_resolution
            args.max_downloads = max_downloads
    elif skip_ui:
        settings = prefill_settings or {}
        args.url = settings.get('url')
        args.flv_idx = settings.get('flv_idx', args.flv_idx)
        args.out_dir = settings.get('out_dir') or args.out_dir
        args.start_ep = settings.get('start_ep') or '1'
        args.filter_resolution = settings.get('filter_resolution', True)
        args.tmp_root = settings.get('tmp_root')
        args.max_downloads = settings.get('max_downloads', args.max_downloads)
    else:
        args.start_ep = args.start_ep or 1
        # 確保 filter_resolution 有預設值
        if not hasattr(args, 'filter_resolution'):
            args.filter_resolution = True

    try:
        args.max_downloads = min(16, max(1, int(args.max_downloads)))
    except (TypeError, ValueError):
        args.max_downloads = 3

    out_dir = args.out_dir or os.path.abspath('.')
    os.makedirs(out_dir, exist_ok=True)
    tmp_root, tmp_mode = resolve_tmp_root(out_dir, args)
    tmp_session_root = create_tmp_session(tmp_root)

    run_settings = {
        'url': args.url,
        'flv_idx': args.flv_idx,
        'out_dir': out_dir,
        'tmp_root': getattr(args, 'tmp_root', None),
        'start_ep': str(args.start_ep),
        'filter_resolution': bool(getattr(args, 'filter_resolution', True)),
        'max_downloads': int(getattr(args, 'max_downloads', 3)),
    }

    safe_print('=' * 60)
    safe_print(f'URL: {args.url}')
    safe_print(f'FLV 來源: {args.flv_idx}')
    safe_print(f'開始集: {args.start_ep}')
    safe_print(f'同時下載數: {args.max_downloads}')
    safe_print(f'暫存路徑: {tmp_session_root} ({tmp_mode})')
    ffprobe_path = resolve_tool_path('ffprobe.exe')
    if not os.path.exists(ffprobe_path):
        safe_print('提示: 未找到 ffprobe.exe，解析度檢查將使用 ffmpeg 後備模式。')
    safe_print('=' * 60)

    try:
        # 設置 Playwright 瀏覽器路徑（支持 PyInstaller 打包）
        # PyInstaller 將資源放在 _internal 目錄下
        if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS'):
            # 打包的 EXE 環境
            base_path = sys._MEIPASS
        else:
            # 開發環境
            base_path = os.path.dirname(os.path.abspath(__file__))
        
        browsers_path = os.path.join(base_path, 'browsers')
        if os.path.exists(browsers_path):
            os.environ['PLAYWRIGHT_BROWSERS_PATH'] = browsers_path
        chromium_executable = os.path.join(
            browsers_path,
            'chromium-1208',
            'chrome-win64',
            'chrome.exe',
        )
        
        safe_print('\n[1/3] 初始化 Playwright...')
        safe_print('  ⏳ 正在啟動瀏覽器驅動...')
        playwright_instance = sync_playwright().start()

        safe_print('[2/3] 啟動瀏覽器和加載頁面...')
        safe_print('  ⏳ 正在啟動 Chromium...')
        launch_kwargs = {'headless': True}
        if os.path.isfile(chromium_executable):
            launch_kwargs['executable_path'] = chromium_executable
        browser = playwright_instance.chromium.launch(**launch_kwargs)
        page = browser.new_page()

        # 阻擋資源
        page.route('**/*', lambda route, request: route.abort() if request.resource_type in
                   ('image', 'stylesheet', 'font', 'media') else route.continue_())

        safe_print('  ⏳ 正在載入頁面...')
        page.goto(args.url, wait_until='domcontentloaded')
        safe_print('  ✓ 頁面載入完成')
        time.sleep(1)

        safe_print('[3/3] 分析 FLV 來源...')
        safe_print('  ⏳ 正在尋找容器...')

        embedded_sources = extract_embedded_video_sources(page.content())
        selected_embedded_sources = [
            source for source in embedded_sources
            if source['source'] == args.flv_idx - 1
            and (source['type'] == 'hls' or '.m3u8' in source['url'].lower())
        ]
        direct_source_mode = bool(selected_embedded_sources)
        
        # 獲取所有 FLV 容器
        containers = page.query_selector_all('.jujiepisodios')
        safe_print(f'  ✓ 發現 {len(containers)} 個容器')
        
        if direct_source_mode:
            safe_print(f'  ✓ 新版播放器：發現 {len(embedded_sources)} 筆來源資料')
            safe_print(f'  ✓ FLV {args.flv_idx} 對應 {len(selected_embedded_sources)} 筆 HLS 影片')
        elif embedded_sources:
            available_sources = sorted({source['source'] + 1 for source in embedded_sources})
            safe_print(f'  ❌ FLV {args.flv_idx} 沒有可下載的 HLS 來源')
            safe_print(f'  可用來源: {available_sources}')
            browser.close()
            playwright_instance.stop()
            return {
                'aborted': True,
                'need_redownload_eps': [],
                'settings': run_settings,
            }
        elif len(containers) == 0:
            safe_print('  ⚠️  提示：未找到容器，頁面選擇器可能已改變')
            safe_print('  💡 請確認：')
            safe_print('     • URL 是否正確')
            safe_print('     • 頁面是否完全載入')
            safe_print('     • 瀏覽器視窗是否顯示')
        
        # 記錄每個容器的集數數量
        container_episodes = {}
        for i, cont in enumerate(containers):
            count = page.evaluate('(e) => e.querySelectorAll(":scope > a").length', cont)
            container_episodes[i] = count
        
        safe_print(f'  容器分佈: {sorted(set(container_episodes.values()))}')
        
        # 找到對應 FLV 索引的 FLV 按鈕並點擊
        flv_idx = args.flv_idx
        if direct_source_mode:
            flv_buttons = []
            safe_print('  ✓ 新版播放器來源不需點擊')
        else:
            safe_print('  ⏳ 正在尋找 FLV 按鈕...')
            flv_buttons = page.locator('//a[contains(text(), "FLV")]').all()
            safe_print(f'  ✓ 找到 {len(flv_buttons)} 個 FLV 按鈕')
        
        flv_container_idx = None
        try:
            # FLV 按鈕的索引應該對應容器的索引
            if not direct_source_mode and flv_idx - 1 < len(flv_buttons):
                flv_button = flv_buttons[flv_idx - 1]
                flv_text = flv_button.inner_text().strip()
                safe_print(f'  FLV {flv_idx}: {flv_text}')
                
                # 點擊選擇這個 FLV
                flv_button.click()
                time.sleep(2)
                
                # FLV 按鈕索引對應容器索引
                flv_container_idx = flv_idx - 1
                if flv_container_idx in container_episodes:
                    ep_count = container_episodes[flv_container_idx]
                    safe_print(f'  ✓ FLV {flv_idx} 對應容器 [{flv_container_idx}]，有 {ep_count} 個集數\n')
        except Exception as e:
            safe_print(f'  ⚠ 無法處理 FLV {flv_idx}: {e}')
        
        # 使用對應的容器
        if direct_source_mode:
            container = None
        elif flv_container_idx is not None and flv_container_idx < len(containers):
            container = containers[flv_container_idx]
        else:
            container = page.query_selector('.jujiepisodios')
            
        if not direct_source_mode and not container:
            safe_print('❌ 找不到集數容器')
            browser.close()
            playwright_instance.stop()
            return {
                'aborted': True,
                'need_redownload_eps': [],
                'settings': run_settings,
            }

        episode_elements = [] if direct_source_mode else container.query_selector_all('a')
        if direct_source_mode:
            safe_print(f'✓ 直接解析 {len(selected_embedded_sources)} 個影片項目\n')
        else:
            safe_print(f'✓ 獲取 {len(episode_elements)} 個集數按鈕\n')

        # 取得標題
        try:
            raw_title = page.title() or ''
            show_name = normalize_show_name(raw_title)
        except:
            show_name = 'Unknown'

        # 提取集數資訊（文本、季號、集號）
        safe_print('分析集數資訊...')
        episode_info = []  # 列表存 (index, ep_text, season, episode, suffix)
        ep_text_count = {}  # 用於統計重複集數
        
        if direct_source_mode:
            selected_embedded_sources.sort(key=lambda source: source['episode'])
            for idx, source in enumerate(selected_embedded_sources):
                ep_num = source['episode'] + 1
                episode_info.append((idx, str(ep_num), 1, ep_num, ''))
        else:
            for idx, el in enumerate(episode_elements):
                try:
                    ep_text = page.evaluate('(e) => e.innerText', el).strip()
                    ep_text_count[ep_text] = ep_text_count.get(ep_text, 0) + 1
                    episode_info.append((idx, ep_text, None, None, None))
                except:
                    pass
        
        safe_print(f'共 {len(episode_info)} 個集數，其中重複: {[k for k,v in ep_text_count.items() if v > 1]}')
        
        # 處理集數編碼
        special_ep_counter = 0  # 用於 S000 的計數
        repeat_counters = {}    # 用於統計重複集數
        
        for i, (idx, ep_text, _, _, _) in enumerate(episode_info):
            if direct_source_mode:
                continue
            # 判斷是否是數字集數
            if ep_text.isdigit():
                ep_num = int(ep_text)
                season = 1
                
                # 檢查重複
                if ep_text_count[ep_text] > 1:
                    repeat_counters[ep_text] = repeat_counters.get(ep_text, 0) + 1
                    suffix = f'-{repeat_counters[ep_text]}' if repeat_counters[ep_text] > 1 else ''
                else:
                    suffix = ''
                
                episode_info[i] = (idx, ep_text, season, ep_num, suffix)
            else:
                # 特殊集數（總篇上、總篇下等）
                season = 0
                special_ep_counter += 1
                episode_info[i] = (idx, ep_text, season, special_ep_counter, '')

        # 流水線處理：邊掃描邊下載邊合併邊檢查
        safe_print(f'\n========== 流水線處理 (邊掃描邊下載邊合併) ==========\n')
        seen_m3u8_urls = set()
        seen_m3u8_keys = set()
        
        # 流水線隊列和狀態跟蹤
        task_queue = queue.Queue()
        results_lock = threading.Lock()
        
        # 為每個集數跟蹤詳細狀態
        episodes_status = {}  # {save_name: {'episode_num': ..., 'status': ..., ...}}
        max_episode_num = len(episode_info)  # 獲取最大集數
        
        def update_status(status_key: str, ep_num: int, status_text: str, display_name: str = None):
            """更新並打印集數狀態"""
            with results_lock:
                if status_key not in episodes_status:
                    episodes_status[status_key] = {
                        'episode_num': ep_num,
                        'display_name': display_name or f'E{ep_num:03d}',
                        'status': '',
                        'resolution': '',
                        'error': '',
                    }
                elif display_name:
                    episodes_status[status_key]['display_name'] = display_name
                
                episodes_status[status_key]['status'] = status_text
                safe_print(f'[E{ep_num:03d}/{max_episode_num}] {status_text}', flush=True)
        
        # 消費者線程：處理下載→合併→檢查
        def worker(worker_id: int):
            while True:
                try:
                    task = task_queue.get(timeout=2)
                except queue.Empty:
                    continue
                
                if task is None:  # 哨兵值，表示結束
                    break
                
                status_key, episode_num, m3u8_url, save_name, display_name = task
                
                try:
                    # 下載
                    update_status(status_key, episode_num, '掃描完成...下載中')
                    tmp_dir = run_downloader(m3u8_url, out_dir, save_name, tmp_session_root)
                    
                    if not tmp_dir:
                        update_status(status_key, episode_num, '掃描完成...✗ 下載失敗')
                        with results_lock:
                            episodes_status[status_key]['error'] = '下載失敗'
                        continue
                    
                    update_status(status_key, episode_num, '掃描完成...下載完成...合併中')
                    
                    # 合併
                    out_mp4 = os.path.join(out_dir, f'{save_name}.mp4')
                    if not merge_ts_to_mp4(tmp_dir, out_mp4, sync_fix=getattr(args, 'sync_fix', True)):
                        update_status(status_key, episode_num, '掃描完成...下載完成...✗ 合併失敗')
                        with results_lock:
                            episodes_status[status_key]['error'] = '合併失敗'
                        continue
                    
                    update_status(status_key, episode_num, '掃描完成...下載完成...合併完成...檢查中')
                    
                    # 檢查分辨率
                    res_info = check_video_resolution(out_mp4)
                    resolution = res_info.get('resolution', 'Unknown')
                    width = res_info.get('width', 0)
                    height = res_info.get('height', 0)
                    
                    update_status(status_key, episode_num, f'掃描完成...下載完成...合併完成...✓ {resolution}')
                    with results_lock:
                        episodes_status[status_key]['resolution'] = resolution
                        episodes_status[status_key]['width'] = width
                        episodes_status[status_key]['height'] = height
                        episodes_status[status_key]['save_name'] = save_name
                        episodes_status[status_key]['display_name'] = display_name
                        
                except Exception as e:
                    error_msg = str(e)[:30]
                    update_status(status_key, episode_num, f'掃描完成...下載完成...✗ {error_msg}')
                    with results_lock:
                        episodes_status[status_key]['error'] = error_msg
                finally:
                    task_queue.task_done()
        
        num_workers = args.max_downloads
        workers = []
        
        # 解析集數選擇
        selected_episodes = parse_episode_selection(args.start_ep, len(episode_info))
        
        # 檢查是否輸入的集數超出範圍
        max_episode = len(episode_info)
        invalid_episodes = [ep for ep in selected_episodes if ep > max_episode]
        
        if invalid_episodes:
            safe_print('\n' + '=' * 70)
            safe_print(f'❌ 錯誤：輸入的集數超出範圍')
            safe_print(f'   找到的集數: 1-{max_episode}')
            safe_print(f'   無效的集數: {sorted(invalid_episodes)}')
            safe_print('=' * 70)
            
            # 清理：終止消費者線程
            for _ in range(num_workers):
                task_queue.put(None)
            for t in workers:
                t.join(timeout=1)
            
            browser.close()
            playwright_instance.stop()
            
            raise ValueError(f'集數 {min(invalid_episodes)} 超出最大集數 {max_episode}')

        if direct_source_mode:
            probe_source = next(
                (
                    source for source in selected_embedded_sources
                    if source['episode'] + 1 in selected_episodes
                ),
                None,
            )
            if probe_source:
                probe_episode = probe_source['episode'] + 1
                safe_print(f'  ⏳ 正在檢查 FLV {args.flv_idx} 的來源健康狀態（E{probe_episode:03d}）...')
                health_status, health_message = check_m3u8_source_health(probe_source['url'])
                if health_status == 'blocked':
                    safe_print(f'  ❌ {health_message}')
                    browser.close()
                    playwright_instance.stop()
                    return {
                        'aborted': False,
                        'need_redownload_eps': sorted(selected_episodes),
                        'settings': run_settings,
                    }
                if health_status == 'warning':
                    safe_print(f'  ⚠ {health_message}')
                else:
                    safe_print(f'  ✓ {health_message}')

        # 啟動消費者線程
        for i in range(num_workers):
            t = threading.Thread(target=worker, args=(i,), daemon=False)
            t.start()
            workers.append(t)
        
        # 生產者（主線程）：邊掃描邊提交任務
        total_episodes = sum(
            1 for _, _, _, episode, _ in episode_info
            if episode in selected_episodes
        )
        scanned_count = 0
        
        safe_print(f'\n========== 流水線處理 (掃描 {total_episodes} 集) ==========\n')
        
        for ep_idx, (el_idx, ep_text, season, episode, suffix) in enumerate(episode_info):
            # 檢查是否在選擇的集數範圍內
            if season == 1 and episode not in selected_episodes:
                continue
            if season == 0 and episode not in selected_episodes:
                continue
            
            # 生成集數顯示名稱和保存名稱
            save_name, display_name = build_episode_identity(
                show_name,
                season,
                episode,
                suffix,
            )
            status_key = save_name
            
            scanned_count += 1
            safe_print(f'⏳ 掃描進度: [{scanned_count}/{total_episodes}] E{episode:03d}...', end='', flush=True)
            update_status(status_key, episode, '掃描中...', display_name)
            
            try:
                if direct_source_mode:
                    m3u8_list = [selected_embedded_sources[el_idx]['url']]
                    el = None
                else:
                    # 重新查詢集數元素
                    if flv_container_idx is not None and flv_container_idx < len(containers):
                        container = containers[flv_container_idx]
                    else:
                        container = page.query_selector('.jujiepisodios')
                    
                    if not container:
                        update_status(status_key, episode, '✗ 容器消失', display_name)
                        break
                    
                    current_episodes = container.query_selector_all('a')
                    if el_idx >= len(current_episodes):
                        update_status(status_key, episode, '✗ 索引越界', display_name)
                        continue

                    el = current_episodes[el_idx]
                    m3u8_list = sniff_m3u8(
                        page,
                        el,
                        wait_seconds=max(0.5, float(args.wait)),
                        max_retries=3,
                        exclude_urls=seen_m3u8_urls,
                    )

                try:
                    if m3u8_list:
                        url_m3u8 = pick_best_m3u8_url(m3u8_list, exclude_keys=seen_m3u8_keys)
                        url_key = normalize_m3u8_url(url_m3u8)

                        if not direct_source_mode and (not url_m3u8 or url_key in seen_m3u8_keys):
                            # 再嘗試一次，避免抓到上一集的 URL
                            retry_list = sniff_m3u8(
                                page,
                                el,
                                wait_seconds=max(1.0, float(args.wait) + 1.0),
                                max_retries=2,
                                exclude_urls=seen_m3u8_urls,
                            )
                            if retry_list:
                                url_m3u8 = pick_best_m3u8_url(retry_list, exclude_keys=seen_m3u8_keys)
                                url_key = normalize_m3u8_url(url_m3u8)

                        if not url_m3u8 or url_key in seen_m3u8_keys:
                            print()  # 新行
                            update_status(status_key, episode, '✗ URL 重複（已跳過）', display_name)
                            with results_lock:
                                episodes_status[status_key]['error'] = 'URL 重複，疑似嗅探失敗'
                            continue

                        seen_m3u8_urls.add(url_m3u8)
                        seen_m3u8_keys.add(url_key)
                        print()  # 新行，分隔掃描進度和狀態輸出
                        update_status(status_key, episode, '掃描完成...排隊中', display_name)
                        # 立即提交到隊列，讓消費者開始處理
                        task_queue.put((status_key, episode, url_m3u8, save_name, display_name))
                    else:
                        print()  # 新行
                        update_status(status_key, episode, '✗ 掃描失敗', display_name)
                except Exception as e:
                    update_status(status_key, episode, '✗ 掃描異常', display_name)
                    
            except Exception as e:
                update_status(status_key, episode, '✗ 異常', display_name)
        
        # 等待所有任務完成
        task_queue.join()
        
        # 發送哨兵值終止消費者線程
        for _ in range(num_workers):
            task_queue.put(None)
        
        # 等待所有消費者線程結束
        for t in workers:
            t.join(timeout=5)

        browser.close()
        playwright_instance.stop()

        # 等待所有狀態更新完成
        time.sleep(1)
        
        # 結果統計和報告（只顯示解析度）
        safe_print('\n' + '=' * 70)
        success_count = sum(1 for status in episodes_status.values() if status.get('resolution'))
        total_count = len(episodes_status)
        safe_print(f'完成: {success_count}/{total_count} 集')
        safe_print('=' * 70)
        
        # 生成報告內容（同時寫入文件）
        report_lines = []
        report_lines.append('=' * 70)
        report_lines.append(f'完成: {success_count}/{total_count} 集')
        report_lines.append('=' * 70)

        need_redownload_eps = []
        sorted_statuses = sorted(
            episodes_status.values(),
            key=lambda item: (item.get('episode_num', 0), item.get('display_name', '')),
        )
        
        # 詳細報告（按集數排序）
        if episodes_status:
            safe_print('\n【解析度報告】')
            report_lines.append('')
            report_lines.append('【解析度報告】')
            safe_print('-' * 70)
            report_lines.append('-' * 70)
            safe_print(f'{'集數':<15} {'解析度':<20}')
            report_lines.append(f'{'集數':<15} {'解析度':<20}')
            safe_print('-' * 70)
            report_lines.append('-' * 70)
            
            for status_info in sorted_statuses:
                ep_num = status_info.get('episode_num', 0)
                display_name = status_info.get('display_name') or f'E{ep_num:03d}'
                resolution = status_info.get('resolution', '-')
                if not resolution:
                    error = status_info.get('error', '未知錯誤')
                    resolution = f'✗ {error}'
                    # 失敗的集數也加入需要重新下載的列表
                    need_redownload_eps.append(ep_num)
                else:
                    # 檢查寬度是否 < 1920（只有在啟用過濾時才加入重新下載列表）
                    if getattr(args, 'filter_resolution', True):
                        try:
                            width = status_info.get('width', 0)
                            if width > 0 and width < 1920:
                                need_redownload_eps.append(ep_num)
                        except:
                            pass
                
                line = f'{display_name:<15} {resolution}'
                safe_print(line)
                report_lines.append(line)
            
            safe_print('-' * 70)
            report_lines.append('-' * 70)
            
            # 添加需要重新下載的集數列表
            if need_redownload_eps:
                if getattr(args, 'filter_resolution', True):
                    safe_print('\n【需要重新下載的集數】（失敗 + 寬度 < 1920）')
                    report_lines.append('')
                    report_lines.append('【需要重新下載的集數】（失敗 + 寬度 < 1920）')
                else:
                    safe_print('\n【需要重新下載的集數】（失敗的集數）')
                    report_lines.append('')
                    report_lines.append('【需要重新下載的集數】（失敗的集數）')
                redownload_formatted = format_episode_ranges(need_redownload_eps)
                safe_print(redownload_formatted)
                report_lines.append(redownload_formatted)
        
        # 寫入文件
        safe_print('\n正在產生報告檔案...')
        try:
            report_path = os.path.join(out_dir, '重新下載.txt')
            with open(report_path, 'w', encoding='utf-8') as f:
                f.write('\n'.join(report_lines))
            safe_print(f'✓ 報告已保存: {report_path}')
        except Exception as e:
            safe_print(f'⚠️  無法保存報告: {e}')
        
        # 刪除寬度 < 1920 的視頻文件（如果啟用過濾）
        if getattr(args, 'filter_resolution', True):
            safe_print('\n清理低分辨率視頻...')
            deleted_count = 0
            try:
                for status_info in sorted_statuses:
                    ep_num = status_info.get('episode_num', 0)
                    display_name = status_info.get('display_name') or f'E{ep_num:03d}'
                    width = status_info.get('width', 0)
                    save_name = status_info.get('save_name', '')
                    
                    # 調試信息
                    safe_print(f'  [檢查] {display_name}: width={width}, save_name={save_name}', flush=True)
                    
                    # 只刪除成功下載但寬度 < 1920 的視頻
                    if width > 0 and width < 1920 and save_name:
                        mp4_file = os.path.join(out_dir, f'{save_name}.mp4')
                        if os.path.exists(mp4_file):
                            try:
                                os.remove(mp4_file)
                                safe_print(f'  ✓ 已刪除: {save_name}.mp4')
                                deleted_count += 1
                            except Exception as e:
                                safe_print(f'  ⚠️  無法刪除 {save_name}.mp4: {e}')
                        else:
                            safe_print(f'  ⚠️  找不到: {save_name}.mp4')
                
                safe_print(f'\n✓ 已刪除 {deleted_count} 個低分辨率視頻')
            except Exception as e:
                safe_print(f'⚠️  清理視頻時出錯: {e}')
        else:
            safe_print('\n跳過低分辨率視頻清理（過濾已禁用）')
        
        # 清理臨時文件夾
        safe_print('\n清理臨時文件...')
        try:
            if cleanup_tmp_session(tmp_session_root):
                safe_print('✓ 本次執行的臨時文件夾已刪除')
        except Exception as e:
            safe_print(f'⚠️  無法刪除臨時文件夾: {e}')
        
        # 最後顯示需要重新下載的資訊
        if need_redownload_eps:
            safe_print('\n' + '=' * 70)
            safe_print('【需要重新下載的集數】（失敗 + 寬度 < 1920）')
            safe_print(format_episode_ranges(need_redownload_eps))
            safe_print('=' * 70)

        return {
            'aborted': False,
            'need_redownload_eps': sorted(need_redownload_eps),
            'settings': run_settings,
        }

    except Exception as e:
        safe_print(f'❌ 錯誤: {e}')
        import traceback
        traceback.print_exc()
        
        # 即使出錯也嘗試清理
        try:
            if 'tmp_session_root' in locals():
                cleanup_tmp_session(tmp_session_root)
        except:
            pass
        
        # 清理 N_m3u8DL-RE 生成的 logs 資料夾
        try:
            if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS'):
                logs_dir = os.path.join(sys._MEIPASS, 'exe', 'logs')
                if os.path.exists(logs_dir):
                    import shutil
                    shutil.rmtree(logs_dir)
        except Exception as e:
            safe_print(f'清理 logs 資料夾失敗: {e}')

        return {
            'aborted': True,
            'need_redownload_eps': [],
            'settings': run_settings if 'run_settings' in locals() else prefill_settings,
        }
    finally:
        try:
            if 'tmp_session_root' in locals():
                cleanup_tmp_session(tmp_session_root)
        except Exception:
            pass


def attach_parent_console():
    """Attach CLI invocations to their existing terminal without allocating one."""
    if os.name != 'nt' or sys.stdout is not None:
        return
    try:
        import ctypes
        if ctypes.windll.kernel32.AttachConsole(0xFFFFFFFF):
            sys.stdin = open('CONIN$', 'r', encoding='utf-8', errors='replace')
            sys.stdout = open('CONOUT$', 'w', encoding='utf-8', errors='replace')
            sys.stderr = sys.stdout
    except OSError:
        pass


if __name__ == '__main__':
    if len(sys.argv) > 1:
        attach_parent_console()
    cleaned_up = [False]

    def cleanup_runtime(verbose: bool = False):
        """清理臨時資源（可重入）"""
        if cleaned_up[0]:
            return
        cleaned_up[0] = True

        # 清理臨時文件
        try:
            import tempfile
            temp_dir = os.path.join(tempfile.gettempdir(), 'nm3_tmp')
            if os.path.exists(temp_dir):
                import shutil
                shutil.rmtree(temp_dir)
        except Exception:
            pass

        # 清理 N_m3u8DL-RE 生成的 logs 資料夾
        try:
            if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS'):
                logs_dir = os.path.join(sys._MEIPASS, 'exe', 'logs')
                if os.path.exists(logs_dir):
                    import shutil
                    shutil.rmtree(logs_dir)
                    if verbose:
                        safe_print(f'已清理 logs 資料夾: {logs_dir}')
        except Exception as e:
            if verbose:
                safe_print(f'清理 logs 資料夾失敗: {e}')

    # 強制結束處理器
    def force_exit(signum=None, frame=None):
        """強制退出程式"""
        if signum is not None:
            safe_print(f'\n[終止] 程式被強制關閉 (signal={signum})')
        else:
            safe_print('\n[終止] 程式被強制關閉')
        cleanup_runtime(verbose=True)
        sys.exit(0)
    
    # 註冊信號處理
    # Windows 終端有時會誤觸發 SIGINT，導致 GUI 被強制關閉；
    # 因此在 Windows 不註冊 signal handler，改由 KeyboardInterrupt 正常處理。
    if os.name != 'nt':
        try:
            signal.signal(signal.SIGINT, force_exit)  # Ctrl+C
            signal.signal(signal.SIGTERM, force_exit)  # 終止信號
        except Exception:
            pass
    
    # 程式正常結束時只做清理，不觸發強制退出訊息/例外
    atexit.register(cleanup_runtime)
    
    try:
        prefill_settings = None
        force_ui = False

        while True:
            run_result = main(prefill_settings=prefill_settings, force_ui=force_ui)
            prefill_settings = None
            force_ui = False

            if not isinstance(run_result, dict):
                break

            if run_result.get('aborted'):
                if 'exit_code' in run_result:
                    raise SystemExit(int(run_result['exit_code']))
                break

            need_redownload_eps = run_result.get('need_redownload_eps') or []
            last_settings = run_result.get('settings') or {}

            # 全部成功時直接結束，讓終端自動關閉
            if not need_redownload_eps:
                break

            prefill_settings = dict(last_settings)
            prefill_settings['start_ep'] = format_episode_ranges(need_redownload_eps) or '.'
            force_ui = True
            safe_print(
                f'已回到設定畫面（Episodes 已帶入: {prefill_settings["start_ep"]}），'
                '可修改 FLV source 後按「開始下載」。'
            )
    except KeyboardInterrupt:
        safe_print('\n[中止] 用戶停止')
    finally:
        cleanup_runtime(verbose=False)



