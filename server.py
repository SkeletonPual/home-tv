#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
家庭影院 · 局域网片库 + 弹幕
纯 Python 标准库实现，零第三方依赖。

用法:
    python server.py                        # 读同目录 config.json
    python server.py --root "E:\\电影" --port 8000
    python server.py --ddp-id xxx --ddp-secret yyy

电视/手机在同一 WiFi 下，浏览器打开 http://<本机IP>:8000 即可。
"""

import argparse
import base64
import hashlib
import json
import mimetypes
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VIDEO_EXT = {'.mp4', '.mkv', '.avi', '.mov', '.m4v', '.ts', '.flv',
             '.webm', '.wmv', '.mpg', '.mpeg', '.rmvb'}
HERE = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(HERE, 'web')
CACHE_DIR = os.path.join(HERE, 'cache')
MEDIA_ROOT = ''
CHUNK = 1024 * 256

# 弹弹play 开放平台
DDP_API = 'https://api.dandanplay.net'
DDP_ID = ''
DDP_SECRET = ''


# ==================== 配置 ====================
def load_config():
    cfg_path = os.path.join(HERE, 'config.json')
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            print(f"[警告] config.json 读取失败: {e}")
    return {}


# ==================== 工具 ====================
def natural_key(name):
    """自然排序：第2集 排在 第10集 前面"""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r'(\d+)', name)]


def resolve(rel):
    """把 URL 里的相对路径解析成绝对路径，并挡住 ../ 越界"""
    rel = urllib.parse.unquote(rel or '')
    rel = rel.replace('/', os.sep).replace('\\', os.sep).lstrip(os.sep)
    full = os.path.normpath(os.path.join(MEDIA_ROOT, rel))
    root = os.path.normpath(MEDIA_ROOT)
    try:
        if os.path.commonpath([root.lower(), full.lower()]) != root.lower():
            raise PermissionError
    except ValueError:
        raise PermissionError
    return full


def to_rel(full):
    rel = os.path.relpath(full, MEDIA_ROOT)
    return '' if rel == '.' else rel.replace(os.sep, '/')


def humansize(n):
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == 'B' else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


# ==================== 弹幕: 本地 xml ====================
def load_local_danmaku(video_full):
    """读取同目录同名的 .xml 弹幕文件（弹弹play / B站旧版格式）"""
    base, _ = os.path.splitext(video_full)
    xml_path = base + '.xml'
    if not os.path.exists(xml_path):
        return []
    out = []
    try:
        for d in ET.parse(xml_path).getroot():
            parts = (d.get('p') or '').split(',')
            if len(parts) < 4:
                continue
            try:
                t = float(parts[0])
                mode = int(parts[1])
                color = int(parts[3])
            except ValueError:
                continue
            text = (d.text or '').strip()
            if not text:
                continue
            out.append({'time': t, 'mode': mode,
                        'color': '#%06x' % (color & 0xFFFFFF), 'text': text})
    except Exception as e:
        print(f"[弹幕] 解析失败 {xml_path}: {e}")
    out.sort(key=lambda x: x['time'])
    return out


# ==================== 弹幕: 弹弹play ====================
def ddp_enabled():
    return bool(DDP_ID and DDP_SECRET)


def ddp_headers():
    """弹弹play 开放平台用两个自定义请求头鉴权"""
    return {
        'X-AppId': DDP_ID,
        'X-AppSecret': DDP_SECRET,
        'User-Agent': 'HomeTV/1.1 (personal media center)',
        'Accept': 'application/json',
    }


def ddp_request(path, params=None, body=None, timeout=8):
    url = DDP_API + path
    if params:
        url += '?' + urllib.parse.urlencode(params)
    headers = ddp_headers()
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method='POST' if data else 'GET')
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8'))


def compute_file_hash(full_path):
    """弹弹play 文件特征：文件前 16MB 的 32 位 MD5（十六进制小写）"""
    h = hashlib.md5()
    with open(full_path, 'rb') as f:
        h.update(f.read(16 * 1024 * 1024))
    return h.hexdigest()


def cache_key(rel_path):
    return hashlib.md5(rel_path.encode('utf-8')).hexdigest()


def read_cache(rel_path):
    p = os.path.join(CACHE_DIR, cache_key(rel_path) + '.json')
    if not os.path.isfile(p):
        return None
    try:
        with open(p, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


def write_cache(rel_path, obj):
    os.makedirs(CACHE_DIR, exist_ok=True)
    p = os.path.join(CACHE_DIR, cache_key(rel_path) + '.json')
    with open(p, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False)


def ddp_match(full_path):
    """把本地文件交给弹弹play 匹配，返回 match 结果或 None"""
    # 接口要求 fileName 不含文件夹名和扩展名
    name = os.path.splitext(os.path.basename(full_path))[0]
    body = [{
        'fileName': name,
        'fileHash': compute_file_hash(full_path),
        'fileSize': os.path.getsize(full_path),
        'videoDuration': 0,
        'matchMode': 'hashAndFileName',
    }]
    try:
        r = ddp_request('/api/v2/match', body=body)
    except urllib.error.HTTPError as e:
        msg = e.headers.get('X-Error-Message', '')
        print(f"[弹幕] match 失败 {e.code} {msg}")
        return None
    except Exception as e:
        print(f"[弹幕] match 异常: {e}")
        return None

    if not r.get('success'):
        print(f"[弹幕] match 未成功: {r.get('errorMessage')}")
        return None
    if not r.get('isMatched') or not r.get('matches'):
        return None
    return r['matches'][0]


def ddp_comments(episode_id):
    """拉某一集的弹幕"""
    try:
        r = ddp_request(f'/api/v2/comment/{episode_id}',
                        params={'withRelated': 'true', 'chConvert': '0'}, timeout=12)
    except urllib.error.HTTPError as e:
        print(f"[弹幕] comment 失败 {e.code} {e.headers.get('X-Error-Message','')}")
        return []
    except Exception as e:
        print(f"[弹幕] comment 异常: {e}")
        return []

    out = []
    for c in r.get('comments') or []:
        p = (c.get('p') or '').split(',')
        if len(p) < 4:
            continue
        try:
            t = float(p[0])
            mode = int(p[1])
            color = int(p[2])
        except ValueError:
            continue
        text = (c.get('m') or '').strip()
        if not text:
            continue
        out.append({'time': t, 'mode': mode,
                    'color': '#%06x' % (color & 0xFFFFFF), 'text': text})
    out.sort(key=lambda x: x['time'])
    return out


def ddp_search(keyword):
    """关键词搜索番剧，用于匹配错了手动换一个"""
    try:
        r = ddp_request('/api/v2/search/episodes', params={'anime': keyword}, timeout=10)
    except Exception as e:
        print(f"[弹幕] 搜索失败: {e}")
        return []
    result = []
    for a in r.get('animes') or []:
        for ep in a.get('episodes') or []:
            result.append({
                'animeTitle': a.get('animeTitle'),
                'animeId': a.get('animeId'),
                'episodeId': ep.get('episodeId'),
                'episodeTitle': ep.get('episodeTitle'),
            })
    return result[:40]


def get_danmaku(rel_path, full_path, force=False):
    """
    取弹幕的统一入口，优先级：
      1. 同目录同名 xml（用户自己放的，最高优先）
      2. 本地缓存
      3. 调弹弹play 匹配 + 拉取，成功后写缓存
    """
    local = load_local_danmaku(full_path)
    if local:
        return {'source': 'local', 'items': local, 'info': None}

    if not force:
        cached = read_cache(rel_path)
        if cached and cached.get('items'):
            return {'source': 'cache',
                    'items': cached['items'],
                    'info': cached.get('info')}

    if not ddp_enabled():
        return {'source': 'none', 'items': [],
                'info': {'reason': '未配置弹弹play 的 AppId/AppSecret'}}

    m = ddp_match(full_path)
    if not m:
        return {'source': 'none', 'items': [],
                'info': {'reason': '没有匹配到番剧，可以在手机上手动搜索'}}

    items = ddp_comments(m['episodeId'])

    # 官方返回的 shift：弹幕应整体推迟/提前的秒数，直接用来自动对齐
    shift = float(m.get('shift') or 0)
    if shift:
        adjusted = []
        for it in items:
            t = round(it['time'] + shift, 3)
            if t >= 0:
                it['time'] = t
                adjusted.append(it)
        items = adjusted

    info = {
        'episodeId': m.get('episodeId'),
        'animeTitle': m.get('animeTitle'),
        'episodeTitle': m.get('episodeTitle'),
        'matchMode': m.get('matchMode'),
        'shift': shift,
        'count': len(items),
    }
    write_cache(rel_path, {'info': info, 'items': items, 'time': int(time.time())})
    return {'source': 'dandanplay', 'items': items, 'info': info}


# ==================== HTTP ====================
class Handler(BaseHTTPRequestHandler):
    server_version = 'HomeTV/1.1'

    def log_message(self, fmt, *args):
        sys.stdout.write("  %s - %s\n" % (self.address_string(), fmt % args))

    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, code, msg):
        self.send_json({'error': msg}, code)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        q = urllib.parse.parse_qs(parsed.query)

        try:
            if path in ('/', '/index.html'):
                return self.serve_static('index.html')
            if path == '/api/list':
                return self.api_list(q.get('path', [''])[0])
            if path == '/api/stream':
                return self.api_stream(q.get('path', [''])[0], q.get('dl', ['0'])[0] == '1')
            if path == '/api/danmaku':
                return self.api_danmaku(q.get('path', [''])[0], q.get('force', ['0'])[0] == '1')
            if path == '/api/search':
                return self.api_search(q.get('kw', [''])[0])
            if path == '/api/pick':
                return self.api_pick(q.get('path', [''])[0], q.get('episodeId', [''])[0])
            if path == '/api/info':
                return self.api_info()
            self.send_error_json(404, 'Not Found')
        except PermissionError:
            self.send_error_json(403, '路径不合法')
        except FileNotFoundError:
            self.send_error_json(404, '文件或目录不存在')
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self.send_error_json(500, f'{type(e).__name__}: {e}')

    # ---------- 静态 ----------
    def serve_static(self, name):
        full = os.path.join(WEB_DIR, name)
        if not os.path.isfile(full):
            return self.send_error_json(500, f'缺少页面文件: {full}')
        with open(full, 'rb') as f:
            data = f.read()
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)

    def api_info(self):
        self.send_json({'root': MEDIA_ROOT, 'version': self.server_version,
                        'danmakuAuto': ddp_enabled()})

    # ---------- 目录 ----------
    def api_list(self, rel):
        full = resolve(rel)
        if not os.path.isdir(full):
            return self.send_error_json(404, '不是目录')

        dirs, files = [], []
        with os.scandir(full) as it:
            for e in it:
                if e.name.startswith('.') or e.name.startswith('$'):
                    continue
                try:
                    if e.is_dir():
                        dirs.append({'name': e.name, 'type': 'dir', 'path': to_rel(e.path)})
                    elif e.is_file() and os.path.splitext(e.name)[1].lower() in VIDEO_EXT:
                        st = e.stat()
                        files.append({'name': e.name, 'type': 'file', 'path': to_rel(e.path),
                                      'size': st.st_size, 'sizeText': humansize(st.st_size)})
                except OSError:
                    continue

        dirs.sort(key=lambda x: natural_key(x['name']))
        files.sort(key=lambda x: natural_key(x['name']))

        crumbs = [{'name': '片库', 'path': ''}]
        cur = to_rel(full)
        if cur:
            acc = ''
            for part in cur.split('/'):
                acc = f'{acc}/{part}' if acc else part
                crumbs.append({'name': part, 'path': acc})

        self.send_json({'path': cur,
                        'parent': '/'.join(cur.split('/')[:-1]) if cur else None,
                        'crumbs': crumbs,
                        'items': dirs + files})

    # ---------- 弹幕 ----------
    def api_danmaku(self, rel, force):
        full = resolve(rel)
        d = get_danmaku(rel, full, force=force)
        self.send_json({'path': rel, 'source': d['source'],
                        'count': len(d['items']), 'info': d['info'],
                        'items': d['items']})

    def api_search(self, kw):
        if not ddp_enabled():
            return self.send_json({'error': '未配置 AppId/AppSecret', 'items': []}, 400)
        if not kw.strip():
            return self.send_json({'error': '关键词为空', 'items': []}, 400)
        self.send_json({'keyword': kw, 'items': ddp_search(kw)})

    def api_pick(self, rel, episode_id):
        """手动指定某一集，覆盖自动匹配结果"""
        if not ddp_enabled():
            return self.send_json({'error': '未配置 AppId/AppSecret'}, 400)
        try:
            eid = int(episode_id)
        except ValueError:
            return self.send_error_json(400, 'episodeId 不合法')
        items = ddp_comments(eid)
        info = {'episodeId': eid, 'manual': True, 'count': len(items)}
        write_cache(rel, {'info': info, 'items': items, 'time': int(time.time())})
        self.send_json({'ok': True, 'count': len(items), 'info': info})

    # ---------- 视频流 ----------
    def api_stream(self, rel, as_download):
        full = resolve(rel)
        if not os.path.isfile(full):
            return self.send_error_json(404, '文件不存在')

        size = os.path.getsize(full)
        ctype = mimetypes.guess_type(full)[0] or 'application/octet-stream'
        filename = os.path.basename(full)

        rng = self.headers.get('Range')
        start, end = 0, size - 1
        partial = False
        if rng:
            m = re.match(r'bytes=(\d*)-(\d*)', rng.strip())
            if m:
                if m.group(1):
                    start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header('Content-Range', f'bytes */{size}')
                    self.end_headers()
                    return
                partial = True

        length = end - start + 1
        self.send_response(206 if partial else 200)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(length))
        self.send_header('Accept-Ranges', 'bytes')
        if partial:
            self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
        if as_download:
            self.send_header('Content-Disposition',
                             "attachment; filename*=UTF-8''" + urllib.parse.quote(filename))
        self.end_headers()

        with open(full, 'rb') as f:
            f.seek(start)
            remain = length
            while remain > 0:
                buf = f.read(min(CHUNK, remain))
                if not buf:
                    break
                self.wfile.write(buf)
                remain -= len(buf)


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('223.5.5.5', 80))
        return s.getsockname()[0]
    except Exception:
        return '127.0.0.1'
    finally:
        s.close()


def main():
    global MEDIA_ROOT, DDP_ID, DDP_SECRET

    cfg = load_config()
    ap = argparse.ArgumentParser()
    ap.add_argument('--root', default=cfg.get('root') or r'D:\Media')
    ap.add_argument('--port', type=int, default=int(cfg.get('port') or 8000))
    ap.add_argument('--host', default='0.0.0.0')
    ap.add_argument('--ddp-id', default=(cfg.get('dandanplay') or {}).get('appId', ''))
    ap.add_argument('--ddp-secret', default=(cfg.get('dandanplay') or {}).get('appSecret', ''))
    args = ap.parse_args()

    MEDIA_ROOT = os.path.abspath(args.root)
    DDP_ID = (args.ddp_id or '').strip()
    DDP_SECRET = (args.ddp_secret or '').strip()

    if not os.path.isdir(MEDIA_ROOT):
        print(f"[错误] 片库目录不存在: {MEDIA_ROOT}")
        print("       请用 --root 指定，或在 config.json 里改 root")
        input("按回车退出...")
        return

    ip = lan_ip()
    print()
    print("=" * 60)
    print("  家庭影院 已启动")
    print("=" * 60)
    print(f"  片库目录 : {MEDIA_ROOT}")
    print(f"  本机访问 : http://127.0.0.1:{args.port}")
    print(f"  电视访问 : http://{ip}:{args.port}")
    print(f"  弹幕自动 : {'已开启（弹弹play）' if ddp_enabled() else '未配置 —— 只会读本地同名 xml'}")
    print("=" * 60)
    print("  保持本窗口开着。关闭窗口 = 停止服务。")
    print("=" * 60)
    print()

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")


if __name__ == '__main__':
    main()
