# -*- coding: utf-8 -*-
"""
班级管理系统 - Flask Web Application
新能源班学生管理、考勤、成绩、实训、课表综合管理系统
"""

import os
import io
import csv
import re
import json
import random
import sys
import time
import hashlib
import threading
import calendar
import uuid
from datetime import datetime, date, timedelta

# fnOS: 将 py_packages 加入 Python 路径（install_callback 安装到此目录）
_fn_pkg = os.path.join(os.path.abspath(os.path.dirname(__file__)), 'py_packages')
if os.path.exists(_fn_pkg):
    sys.path.insert(0, _fn_pkg)

from flask import (Flask, render_template, request, redirect, url_for,
                   flash, send_file, jsonify, session, Response, g)
from flask_sqlalchemy import SQLAlchemy

from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from functools import wraps
from cryptography.fernet import Fernet
from base64 import urlsafe_b64encode

# ── App配置 ──
app = Flask(__name__)
import os
# 数据库路径：fnOS 上使用 TRIM_PKGVAR（持久化数据目录），否则用默认 instance/
trim_pkgvar = os.environ.get('TRIM_PKGVAR', '')
if trim_pkgvar:
    db_path = os.path.join(trim_pkgvar, 'class_manager.db')
    app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{db_path}'
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
else:
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///master.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16MB
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 365 * 24 * 3600  # 静态文件缓存1年
# 会话 Cookie 安全（内网 HTTP 不能开 Secure，否则登录态丢失）
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_HTTPONLY'] = True

# ── 多用户独立数据库 ──
BASE_DIR = os.path.abspath(os.path.dirname(__file__))
MASTER_DB_URI = 'sqlite:///master.db'
# fnOS 部署时数据库存在 TRIM_PKGVAR（@appdata）下，避免升级/重装清空 @appcenter 导致账号丢失
_trim_pkgvar = os.environ.get('TRIM_PKGVAR', '')
if _trim_pkgvar:
    MASTER_DB_PATH = os.path.join(_trim_pkgvar, 'master.db')
else:
    MASTER_DB_PATH = os.path.join(BASE_DIR, 'instance', 'master.db')
# v1.1.1 兼容：旧版 master.db 在 @appcenter/instance/，首次运行自动迁移到 @appdata
_legacy_master = os.path.join(BASE_DIR, 'instance', 'master.db')
if _trim_pkgvar and os.path.exists(_legacy_master) and not os.path.exists(MASTER_DB_PATH):
    try:
        import shutil
        shutil.copy2(_legacy_master, MASTER_DB_PATH)
    except Exception:
        pass
if _trim_pkgvar:
    USER_DB_DIR = os.path.join(_trim_pkgvar, 'users')
else:
    USER_DB_DIR = os.path.join(BASE_DIR, 'instance', 'users')

# ── secret_key 持久化：重启后会话保持（fnOS 存 TRIM_PKGVAR，本地存 instance/）──
_secret_dir = _trim_pkgvar if _trim_pkgvar else os.path.join(BASE_DIR, 'instance')
try:
    os.makedirs(_secret_dir, exist_ok=True)
    try:
        os.chmod(_secret_dir, 0o700)  # M4：防其他用户读 master.db / secret_key
    except Exception:
        pass
    _secret_key = os.environ.get('SECRET_KEY', '')
    if not _secret_key:
        _secret_file = os.path.join(_secret_dir, 'secret_key')
        try:
            _secret_key = open(_secret_file).read().strip()
        except Exception:
            _secret_key = os.urandom(24).hex()
            try:
                with open(_secret_file, 'w') as f:
                    f.write(_secret_key)
                try:
                    os.chmod(_secret_file, 0o600)
                except Exception:
                    pass
            except Exception:
                pass
    app.secret_key = _secret_key
except Exception:
    app.secret_key = os.urandom(24).hex()

# 安全响应头
# ⚠️ 不要加 X-Frame-Options: DENY——fnOS 桌面图标用 iframe 内嵌本应用，DENY 会导致图标打不开（v1.1.1 实测踩坑）
@app.after_request
def security_headers(response):
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('Referrer-Policy', 'same-origin')
    return response

# gzip 压缩（跳过文件下载）
@app.after_request
def gzip_response(response):
    try:
        if response.headers.get('Content-Encoding'):
            return response  # 已有编码（如 send_file 压缩流），跳过
        cl = response.content_length or 0
        if cl > 1000 and cl < 50 * 1024 * 1024:
            accept = request.headers.get('Accept-Encoding', '')
            if 'gzip' in accept:
                ct = (response.headers.get('Content-Type', '') or '')
                if 'application/octet-stream' not in ct and 'image/' not in ct:
                    import gzip as gz
                    response.direct_passthrough = False
                    data = response.get_data()
                    if isinstance(data, str):
                        data = data.encode('utf-8')
                    response.set_data(gz.compress(data))
                    response.headers['Content-Encoding'] = 'gzip'
                    response.headers['Vary'] = 'Accept-Encoding'
    except Exception:
        pass
    return response

import json as json_module
@app.template_filter('from_json')
def from_json_filter(s):
    try: return json_module.loads(s) if s else []
    except Exception: return []

def popcount(n):
    return bin(n).count('1') if n else 0

def add_date(d, days):
    from datetime import timedelta
    return d + timedelta(days=days)

app.jinja_env.globals['now'] = lambda: datetime.now()
app.jinja_env.filters['popcount'] = popcount

UPLOAD_FOLDER = os.path.join(BASE_DIR, 'static', 'uploads')
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# 数据库切换锁：waitress 多线程下串行化"切换引擎+请求执行"，防止跨用户串库
_db_lock = threading.RLock()


def _safe_remove(base_dir, rel_path):
    """仅删除 realpath 落在 base_dir 内的文件，防路径穿越/任意文件删除（S2）"""
    if not rel_path:
        return
    try:
        base = os.path.realpath(base_dir)
        target = os.path.realpath(os.path.join(base_dir, rel_path))
        if target.startswith(base + os.sep) and os.path.exists(target):
            os.remove(target)
    except Exception:
        pass


def _safe_err(e):
    """M9：异常消息脱敏 — 替换绝对路径、截断长度，避免泄露服务器内部结构"""
    msg = str(e)
    msg = msg.replace(BASE_DIR, '.')
    msg = re.sub(r'(/[A-Za-z0-9_\-./]+)+\.(py|db)', '<内部路径>', msg)
    return msg[:150]


def _cell_str(v):
    """单元格值安全转 str：float 整数转 int（防身份证/电话科学计数法截断）"""
    try:
        if v is None:
            return ''
        if isinstance(v, float) and v == int(v):
            return str(int(v))
        return str(v).strip()
    except Exception:
        return ''


def _xlrd_cell_str(sheet, r, c):
    """xlrd 单元格安全转 str（H3：数字一律 float 的修复）"""
    try:
        v = sheet.cell_value(r, c)
        if sheet.cell_type(r, c) == 2 and v == int(v):  # XL_CELL_NUMBER
            return str(int(v))
        return str(v).strip()
    except Exception:
        return ''


# ── CSRF 防护（自实现，无 Flask-WTF 依赖）──
def _get_csrf_token():
    if '_csrf_token' not in session:
        session['_csrf_token'] = os.urandom(32).hex()
    return session['_csrf_token']


app.jinja_env.globals['csrf_token'] = _get_csrf_token


@app.before_request
def csrf_protect():
    if request.method == 'POST' and request.endpoint not in ('static',):
        token = session.get('_csrf_token', '')
        sent = request.form.get('_csrf', '') or request.headers.get('X-CSRF-Token', '')
        if not token or sent != token:
            if request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({'ok': False, 'error': '页面已过期，请刷新后重试'}), 400
            flash('页面已过期，请刷新后重试')
            return redirect(request.referrer or url_for('index'))


# 登录失败限流（M3：内存计数，进程内生效；v1.1.4 加锁保证多线程下计数原子性）
_login_attempts = {}
_login_attempts_lock = threading.Lock()


def _login_throttled(ip):
    now = time.time()
    with _login_attempts_lock:
        rec = _login_attempts.get(ip)
        if rec and rec['count'] >= 5 and now - rec['first'] < 300:
            return True
    return False


def _login_fail(ip):
    now = time.time()
    with _login_attempts_lock:
        rec = _login_attempts.get(ip)
        if not rec or now - rec['first'] > 300:
            _login_attempts[ip] = {'count': 1, 'first': now}
        else:
            rec['count'] += 1


def _login_ok(ip):
    with _login_attempts_lock:
        _login_attempts.pop(ip, None)

ALLOWED_IMAGE_EXTENSIONS = {'jpg', 'jpeg', 'png', 'gif', 'webp'}
ALLOWED_EXCEL_EXTENSIONS = {'xls', 'xlsx'}
ALLOWED_SCHEDULE_IMAGE_EXTENSIONS = ALLOWED_IMAGE_EXTENSIONS | {'heic', 'heif'}
# 沟通记录附件白名单：图片 + 录音/音频 + 常见文档
ALLOWED_AUDIO_EXTENSIONS = {'mp3', 'wav', 'm4a', 'ogg', 'amr', 'aac', 'webm'}
ALLOWED_COMM_EXTENSIONS = ALLOWED_IMAGE_EXTENSIONS | ALLOWED_AUDIO_EXTENSIONS | {'pdf', 'doc', 'docx', 'xls', 'xlsx'}

def _safe_upload_ext(filename, allowed, default=''):
    """Return a trusted lowercase extension from an uploaded filename.
    Extracts only the extension part (always ASCII like xls/jpg/png),
    avoiding secure_filename's CJK-safe dot-stripping issue."""
    orig = (filename or '').rsplit('.', 1)
    if len(orig) > 1:
        ext = orig[-1].lower()
        return ext if ext in allowed else default
    return default


def _upload_image(file, prefix='up'):
    """H15：图片上传统一保存 — 扩展名白名单 + 魔数校验(PIL verify) + uuid 文件名。
    返回 'uploads/xxx.ext' 相对路径；非法文件返回 None。"""
    if not file or not file.filename:
        return None
    ext = _safe_upload_ext(file.filename, ALLOWED_IMAGE_EXTENSIONS)
    if not ext:
        return None
    try:
        from PIL import Image
        img = Image.open(file)
        img.verify()
        file.seek(0)
    except Exception:
        return None
    name = f'{prefix}_{uuid.uuid4().hex[:12]}.{ext}'
    path = os.path.join(UPLOAD_FOLDER, name)
    file.save(path)
    return f'uploads/{name}'

# ── 登录验证装饰器 ──
def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            flash('请先登录')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated


# 全局登录检查（白名单路由除外）
PUBLIC_ROUTES = {'login', 'register', 'logout', 'change_password', 'static'}

@app.before_request
def check_login():
    if request.endpoint == 'static':
        # v1.1.4：uploads 内为上传附件（考勤图/处分图/班费凭据/沟通附件/课表图），
        # 要求登录才能访问，防止多用户环境下敏感附件被未登录者直接下载；
        # CSS/JS/字体等静态资源仍免登录（fnOS iframe 内嵌依赖）
        if request.path.startswith('/static/uploads/'):
            if 'user_id' not in session:
                flash('请先登录')
                return redirect(url_for('login'))
        return
    # 整个请求生命周期持有数据库切换锁（除静态资源外），
    # 确保多线程 waitress 下每个请求独占数据库引擎，杜绝跨用户串库
    _db_lock.acquire()
    g._db_lock_held = True
    if request.endpoint and request.endpoint not in PUBLIC_ROUTES and 'user_id' not in session:
        flash('请先登录')
        return redirect(url_for('login'))
    # 每次请求开始时，确保使用正确的数据库
    if request.endpoint and 'user_id' in session and request.endpoint not in PUBLIC_ROUTES:
        # 已登录用户 → 切换到用户自己的业务数据库
        switch_to_user_db(session['user_id'])
    elif request.endpoint and request.endpoint in PUBLIC_ROUTES:
        # 公开页面 → 确保连接主数据库
        if not is_on_master_db():
            switch_db(MASTER_DB_URI)


@app.teardown_request
def _release_db_lock(exc):
    if getattr(g, '_db_lock_held', False):
        try:
            _db_lock.release()
            g._db_lock_held = False
        except Exception:
            pass


def get_current_semester_id():
    """获取当前选中的学期ID
    如果 session['semester_id'] 指向的学期已被删除，自动清空并回退
    无学期时自动选择第一个可用学期
    """
    sem_id = session.get('semester_id')
    if sem_id:
        s = db.session.get(Semester, sem_id)
        if s:
            return sem_id
        session.pop('semester_id', None)
    # 无选中学期：尝试取 is_current 学期
    current = Semester.query.filter_by(is_current=True).first()
    if current:
        session['semester_id'] = current.id
        return current.id
    # 尝试取第一个学期
    first = Semester.query.order_by(Semester.id).first()
    if first:
        session['semester_id'] = first.id
        return first.id
    return None


def get_semester_students():
    """获取当前学期的学生列表（不含 TCH_ 任课记录）"""
    sem_id = get_current_semester_id()
    q = Student.query
    if sem_id:
        q = q.filter_by(semester_id=sem_id)
    return q.filter(~Student.student_id.startswith('TCH_')).order_by(Student.id).all()


def get_semester_projects():
    """获取当前学期的实训项目"""
    sem_id = get_current_semester_id()
    q = TrainingProject.query
    if sem_id:
        q = q.filter_by(semester_id=sem_id)
    return q.order_by(TrainingProject.id).all()


def get_semester_schedule():
    """获取当前学期的课表"""
    sem_id = get_current_semester_id()
    q = Schedule.query
    if sem_id:
        q = q.filter_by(semester_id=sem_id)
    return q.all()


def get_semester_subject_objects():
    """获取当前学期的Subject对象列表（仅成绩管理的科目）"""
    sem_id = get_current_semester_id()
    q = Subject.query.filter_by(source='grade')
    if sem_id:
        q = q.filter_by(semester_id=sem_id)
    return q.order_by(Subject.id).all()


# 学期上下文注入
@app.context_processor
def inject_semester():
    if request.endpoint in PUBLIC_ROUTES:
        return dict(semesters=[], current_semester=None)
    semesters = Semester.query.order_by(Semester.start_date.desc()).all()
    # v1.1.2：附加可继承学生数（不含流失），供新建学期继承下拉展示
    for s in semesters:
        s.student_count = Student.query.filter(
            Student.semester_id == s.id,
            Student.status != 'withdrawn').count()
    current = Semester.query.filter_by(is_current=True).first()
    if not current and semesters:
        current = semesters[0]
    sem_id = session.get('semester_id')
    selected = None
    if sem_id:
        selected = db.session.get(Semester, sem_id)
        if not selected:
            # 学期已被删除，清空 session
            session.pop('semester_id', None)
    if not selected:
        selected = current
    return dict(semesters=semesters, current_semester=selected)


TRUANCY_WARN_HOURS = 80  # 旷课预警阈值

db = SQLAlchemy(app)

# ── 多用户独立数据库函数（实际实现） ──
_engine_cache = {}

def switch_db(database_uri):
    """切换Flask-SQLAlchemy到指定的数据库URI（关闭旧连接，重新创建引擎）"""
    with _db_lock:
        _switch_db_locked(database_uri)


def _switch_db_locked(database_uri):
    abs_uri = _resolve_db_uri(database_uri)
    # 检查当前引擎是否已经指向这个URI
    ext = app.extensions['sqlalchemy']
    for ref in list(ext._app_engines.data.keys()):
        if ref() is app:
            try:
                current_url = str(ext._app_engines.data[ref][None].url)
                if current_url == abs_uri:
                    return  # 相同URI，不需要切换
            except Exception:
                pass
            break
    db.session.remove()
    app.config['SQLALCHEMY_DATABASE_URI'] = database_uri
    # 重新初始化引擎（使用缓存避免重复创建）
    from sqlalchemy import create_engine
    if abs_uri not in _engine_cache:
        _engine_cache[abs_uri] = create_engine(abs_uri)
    new_engine = _engine_cache[abs_uri]
    try:
        ext = app.extensions['sqlalchemy']
        for ref in list(ext._app_engines.data.keys()):
            if ref() is app:
                old = ext._app_engines.data[ref][None]
                old.dispose()
                ext._app_engines.data[ref][None] = new_engine
                break
    except Exception:
        pass
    # 应用所有迁移
    _run_db_migrations()
    db.create_all()


def _resolve_db_uri(uri):
    """将相对路径的sqlite URI转为绝对路径"""
    if uri == MASTER_DB_URI:
        return f'sqlite:///{MASTER_DB_PATH}'
    if uri.startswith('sqlite:///') and not uri.startswith('sqlite:////'):
        rel = uri[10:]
        path = os.path.join(BASE_DIR, 'instance', rel)
        return f'sqlite:///{path}'
    return uri

def _run_db_migrations():
    """对新创建的数据库执行ALTER TABLE迁移（委托给 _run_alter_migrations）"""
    _run_alter_migrations(_get_db_path())


def _migrate_user_db_from_old_location(user_id):
    """从旧路径（v1.0.5 及以前）迁移用户数据库到新路径"""
    old_dir = os.path.join(BASE_DIR, 'instance', 'users')
    new_path = os.path.join(USER_DB_DIR, f'u{user_id}.db')
    old_path = os.path.join(old_dir, f'u{user_id}.db')
    # 旧数据库存在且新位置没有 → 复制迁移
    if os.path.exists(old_path) and not os.path.exists(new_path):
        os.makedirs(USER_DB_DIR, exist_ok=True)
        import shutil
        shutil.copy2(old_path, new_path)
        try:
            os.remove(old_path)  # 迁移后删除旧文件避免混淆
        except Exception:
            pass

def switch_to_user_db(user_id):
    """切换到指定用户的独立业务数据库，如不存在则自动创建表"""
    os.makedirs(USER_DB_DIR, exist_ok=True)
    db_path = os.path.join(USER_DB_DIR, f'u{user_id}.db')
    # 升级兼容：检查旧路径（BASE_DIR/instance/users/）是否有数据
    _migrate_user_db_from_old_location(user_id)
    switch_db(f'sqlite:///{db_path}')

def is_on_master_db():
    """判断当前是否连接的是主数据库"""
    uri = app.config.get('SQLALCHEMY_DATABASE_URI', '')
    return MASTER_DB_URI in uri or MASTER_DB_PATH in uri

# ── 常数 ──
DAY_NAMES = ['周一', '周二', '周三', '周四', '周五']
SCORE_TYPES = ['课堂表现', '作业质量', '课堂笔记', '考试成绩']
SCORE_WEIGHTS = [0.2, 0.2, 0.2, 0.4]  # 各项权重

def _add_months(d, n):
    """日期加 n 个月，月末自动 clamp（1月31日 +1月 → 2月28/29日）"""
    m = d.month - 1 + n
    y = d.year + m // 12
    m = m % 12 + 1
    day = min(d.day, calendar.monthrange(y, m)[1])
    return date(y, m, day)


def calc_expiry(incident_date):
    """根据预设计算处分到期日"""
    from datetime import timedelta
    preset = request.form.get('expiry_preset', '')
    custom = request.form.get('expiry_date', '')
    if preset == 'custom' and custom:
        try: return date.fromisoformat(custom)
        except Exception: return None
    elif preset == '1m':
        return _add_months(incident_date, 1)
    elif preset == '3m':
        return _add_months(incident_date, 3)
    elif preset == '6m':
        return _add_months(incident_date, 6)
    elif preset == '1y':
        return _add_months(incident_date, 12)
    return None


# 科目管理辅助函数
def get_subjects():
    """获取当前学期的科目列表（仅成绩管理的科目）"""
    sem_id = get_current_semester_id()
    q = Subject.query.filter_by(source='grade')
    if sem_id:
        q = q.filter_by(semester_id=sem_id)
    return [s.name for s in q.order_by(Subject.id).all()]


class MasterUser(db.Model):
    """主数据库用户模型 — 仅存于 master.db，只保存登录凭据"""
    __tablename__ = 'master_user'
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(32), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    db_name = db.Column(db.String(64), default='')  # 对应的用户数据库文件名
    backup_key = db.Column(db.String(128), default='')  # H1：独立备份密钥（改密不影响旧备份）
    created_at = db.Column(db.DateTime, default=datetime.now)

    def set_password(self, pw):
        self.password_hash = generate_password_hash(pw, method='pbkdf2:sha256')

    def check_password(self, pw):
        return check_password_hash(self.password_hash, pw)


class Semester(db.Model):
    __tablename__ = 'semester'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(64), nullable=False)
    start_date = db.Column(db.Date, nullable=False)
    end_date = db.Column(db.Date, nullable=False)
    is_current = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.now)


ATTENDANCE_STATUS_NAMES = {
    'present': '出勤', 'late': '迟到', 'sick': '病假',
    'personal': '事假', 'truant': '旷课'
}
MAX_PERIOD = 7  # 每天最多7节课
PERIOD_TIMES = {
    1: '8:10-8:55', 2: '9:05-9:50', 3: '10:20-11:05',
    4: '11:15-12:00', 5: '14:25-15:10', 6: '15:20-16:05', 7: '17:00-17:45',
    8: '夜自习1', 9: '夜自习2', 10: '夜自习3'
}


# ══════════════════════════════════════════════
# 模型定义
# ══════════════════════════════════════════════

class Student(db.Model):
    __tablename__ = 'student'
    id = db.Column(db.Integer, primary_key=True)
    semester_id = db.Column(db.Integer, db.ForeignKey('semester.id'), nullable=True)
    name = db.Column(db.String(64), nullable=False)
    student_id = db.Column(db.String(20), unique=False, nullable=False)
    class_name = db.Column(db.String(64), default='')
    gender = db.Column(db.String(8), default='')
    id_card = db.Column(db.String(32), default='')
    phone = db.Column(db.String(32), default='')
    parent_name = db.Column(db.String(64), default='')
    parent_phone = db.Column(db.String(32), default='')
    parent_relation = db.Column(db.String(16), default='')
    ethnic = db.Column(db.String(16), default='')
    political_status = db.Column(db.String(16), default='')
    graduate_school = db.Column(db.String(128), default='')
    residence_type = db.Column(db.String(32), default='')
    live_mode = db.Column(db.String(16), default='')
    poverty_status = db.Column(db.String(16), default='')
    address = db.Column(db.String(256), default='')
    major = db.Column(db.String(64), default='')
    notes = db.Column(db.Text, default='')
    dormitory = db.Column(db.String(32), default='')
    special_family = db.Column(db.String(64), default='')
    special_family_note = db.Column(db.Text, default='')
    special_physical = db.Column(db.String(8), default='')
    special_physical_note = db.Column(db.Text, default='')
    remark = db.Column(db.Text, default='')
    status = db.Column(db.String(16), default='active')  # active / withdrawn
    withdrawn_reason = db.Column(db.Text, default='')
    created_at = db.Column(db.DateTime, default=datetime.now)

    def to_dict(self):
        return {c.name: getattr(self, c.name) for c in self.__table__.columns}


class Attendance(db.Model):
    __tablename__ = 'attendance'
    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False)
    date = db.Column(db.Date, nullable=False)
    status = db.Column(db.String(16), default='present')
    reason = db.Column(db.String(256), default='')
    course_name = db.Column(db.String(64), default='')
    period = db.Column(db.Integer, default=1)
    image_path = db.Column(db.String(256), default='')
    semester_id = db.Column(db.Integer, db.ForeignKey('semester.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.now)

    student = db.relationship('Student', backref=db.backref('attendance_records', lazy='dynamic'))


class Grade(db.Model):
    __tablename__ = 'grade'
    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False)
    subject = db.Column(db.String(64), nullable=False)  # 科目名称
    performance_score = db.Column(db.Float, default=0)  # 课堂表现
    homework_score = db.Column(db.Float, default=0)    # 作业质量
    notes_score = db.Column(db.Float, default=0)       # 课堂笔记
    exam_score = db.Column(db.Float, default=0)         # 考试成绩
    comprehensive_score = db.Column(db.Float, default=0)
    overall_score = db.Column(db.Float, default=0)
    semester_id = db.Column(db.Integer, db.ForeignKey('semester.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.now)
    student = db.relationship('Student', backref=db.backref('grades', lazy='dynamic'))

    def calc_comprehensive(self):
        """计算学科综合成绩 = 课堂表现×20% + 作业质量×20% + 课堂笔记×20% + 考试成绩×40%"""
        self.comprehensive_score = round(
            self.performance_score * 0.2 +
            self.homework_score * 0.2 +
            self.notes_score * 0.2 +
            self.exam_score * 0.4, 1)
        return self.comprehensive_score


class Subject(db.Model):
    __tablename__ = 'subject'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(64), unique=False, nullable=False)
    teacher = db.Column(db.String(32), default='')
    class_name = db.Column(db.String(64), default='')  # 班级名称
    semester_id = db.Column(db.Integer, db.ForeignKey('semester.id'), nullable=True)
    source = db.Column(db.String(16), default='grade')  # 'grade'=成绩管理 / 'teaching'=任课管理
    created_at = db.Column(db.DateTime, default=datetime.now)


class CourseStudent(db.Model):
    """任课管理 - 科目下的学生名单（独立于学生管理中的Student表）"""
    __tablename__ = 'course_student'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(64), nullable=False)
    course_id = db.Column(db.Integer, db.ForeignKey('subject.id'), nullable=False)
    semester_id = db.Column(db.Integer, db.ForeignKey('semester.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.now)

    course = db.relationship('Subject', backref=db.backref('course_students', lazy='dynamic'))


class TeachingGrade(db.Model):
    """任课管理 - 成绩（独立于主成绩表，不与 Student 表关联）"""
    __tablename__ = 'teaching_grade'
    id = db.Column(db.Integer, primary_key=True)
    course_student_id = db.Column(db.Integer, db.ForeignKey('course_student.id'), nullable=False)
    course_id = db.Column(db.Integer, db.ForeignKey('subject.id'), nullable=False)
    performance_score = db.Column(db.Float, default=0)
    homework_score = db.Column(db.Float, default=0)
    notes_score = db.Column(db.Float, default=0)
    exam_score = db.Column(db.Float, default=0)
    comprehensive_score = db.Column(db.Float, default=0)
    semester_id = db.Column(db.Integer, db.ForeignKey('semester.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.now)

    course_student = db.relationship('CourseStudent', backref=db.backref('teaching_grades', lazy='dynamic'))

    def calc_comprehensive(self):
        self.comprehensive_score = round(
            self.performance_score * 0.2 +
            self.homework_score * 0.2 +
            self.notes_score * 0.2 +
            self.exam_score * 0.4, 1)
        return self.comprehensive_score


class Discipline(db.Model):
    __tablename__ = 'discipline'
    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False)
    incident_date = db.Column(db.Date, nullable=False, default=date.today)  # 何时
    location = db.Column(db.String(128), default='')  # 何地
    reason = db.Column(db.Text, default='')  # 何事
    punishment = db.Column(db.String(128), default='')  # 何种处分
    expiry_date = db.Column(db.Date, nullable=True)  # 处分期限
    notes = db.Column(db.Text, default='')
    image_notification = db.Column(db.Text, default='')  # JSON数组
    image_letter = db.Column(db.Text, default='')  # JSON数组
    semester_id = db.Column(db.Integer, db.ForeignKey('semester.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.now)
    student = db.relationship('Student', backref=db.backref('disciplines', lazy='dynamic'))


class ViolationRecord(db.Model):
    __tablename__ = 'violation_record'
    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False)
    date = db.Column(db.Date, nullable=False, default=date.today)
    reason = db.Column(db.Text, default='')
    reflection_days = db.Column(db.Integer, default=1)
    reflection_start = db.Column(db.Date, nullable=True)
    reflection_end = db.Column(db.Date, nullable=True)
    notes = db.Column(db.Text, default='')
    semester_id = db.Column(db.Integer, db.ForeignKey('semester.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.now)
    student = db.relationship('Student', backref=db.backref('violations', lazy='dynamic'))


class ClassFund(db.Model):
    __tablename__ = 'class_fund'
    id = db.Column(db.Integer, primary_key=True)
    date = db.Column(db.Date, nullable=False, default=date.today)
    type = db.Column(db.String(8), nullable=False)  # income / expense
    amount = db.Column(db.Float, nullable=False, default=0)
    reason = db.Column(db.Text, default='')
    voucher = db.Column(db.String(256), default='')  # 凭据图片路径
    notes = db.Column(db.Text, default='')
    semester_id = db.Column(db.Integer, db.ForeignKey('semester.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.now)


class TrainingProject(db.Model):
    __tablename__ = 'training_project'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(128), nullable=False)
    description = db.Column(db.Text, default='')
    max_score = db.Column(db.Float, default=100)
    category = db.Column(db.String(64), default='')
    semester_id = db.Column(db.Integer, db.ForeignKey('semester.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.now)


# 实训分组-学生 多对多关联表
training_group_student = db.Table('training_group_student',
    db.Column('group_id', db.Integer, db.ForeignKey('training_group.id'), primary_key=True),
    db.Column('student_id', db.Integer, db.ForeignKey('student.id'), primary_key=True)
)


class TrainingGroup(db.Model):
    __tablename__ = 'training_group'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(128), nullable=False)
    semester_id = db.Column(db.Integer, db.ForeignKey('semester.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.now)

    students = db.relationship('Student', secondary=training_group_student,
                               backref=db.backref('training_groups', lazy='dynamic'),
                               lazy='dynamic')
    records = db.relationship('TrainingRecord', backref=db.backref('group', lazy='joined'),
                              lazy='dynamic')


class TrainingRecord(db.Model):
    __tablename__ = 'training_record'
    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False)
    project_id = db.Column(db.Integer, db.ForeignKey('training_project.id'), nullable=False)
    group_id = db.Column(db.Integer, db.ForeignKey('training_group.id'), nullable=True)
    score = db.Column(db.Float, default=0)
    quality_notes = db.Column(db.String(64), default='')
    completion_date = db.Column(db.Date, nullable=True)
    instructor_notes = db.Column(db.Text, default='')
    semester_id = db.Column(db.Integer, db.ForeignKey('semester.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.now)

    student = db.relationship('Student', backref=db.backref('training_records', lazy='dynamic'))
    project = db.relationship('TrainingProject', backref=db.backref('records', lazy='dynamic'))


class Schedule(db.Model):
    __tablename__ = 'schedule'
    id = db.Column(db.Integer, primary_key=True)
    day_of_week = db.Column(db.Integer, nullable=False)  # 0=周一 ... 4=周五
    period = db.Column(db.Integer, nullable=False)       # 1-8
    course_name = db.Column(db.String(128), nullable=False)
    teacher = db.Column(db.String(64), default='')
    location = db.Column(db.String(128), default='')
    is_training = db.Column(db.Boolean, default=False)
    semester_id = db.Column(db.Integer, db.ForeignKey('semester.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.now)


class ScheduleImage(db.Model):
    __tablename__ = 'schedule_image'
    id = db.Column(db.Integer, primary_key=True)
    image_path = db.Column(db.String(256), nullable=False)
    raw_text = db.Column(db.Text, default='')
    ocr_result = db.Column(db.Text, default='')  # JSON string
    semester_id = db.Column(db.Integer, db.ForeignKey('semester.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.now)


class TeacherSchedule(db.Model):
    """教师课表：按教师上传同格式xlsx解析为课表（与班级课表结构一致），也可附图片存档"""
    __tablename__ = 'teacher_schedule'
    id = db.Column(db.Integer, primary_key=True)
    teacher_name = db.Column(db.String(64), default='')   # 教师姓名
    image_path = db.Column(db.String(256), default='')    # 课表图片（可选）uploads/xxx
    courses_json = db.Column(db.Text, default='[]')       # 解析后的课程 JSON [{day_of_week, period, course_name, teacher, location, is_training}]
    semester_id = db.Column(db.Integer, db.ForeignKey('semester.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.now)


class Seat(db.Model):
    __tablename__ = 'seat'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(64), nullable=False)  # 座位名称如"第1排第1列"
    row_num = db.Column(db.Integer, nullable=False)
    col_num = db.Column(db.Integer, nullable=False)
    semester_id = db.Column(db.Integer, db.ForeignKey('semester.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.now)


class SeatAssignment(db.Model):
    __tablename__ = 'seat_assignment'
    id = db.Column(db.Integer, primary_key=True)
    seat_id = db.Column(db.Integer, db.ForeignKey('seat.id'), nullable=False)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False)
    semester_id = db.Column(db.Integer, db.ForeignKey('semester.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.now)

    seat = db.relationship('Seat', backref=db.backref('assignments', lazy='dynamic'))
    student = db.relationship('Student', backref=db.backref('seat_assignments', lazy='dynamic'))


class CommunicationRecord(db.Model):
    """沟通记录：家访 / 家校沟通 / 学生谈话（附件支持图片、录音、文档）"""
    __tablename__ = 'communication_record'
    id = db.Column(db.Integer, primary_key=True)
    comm_type = db.Column(db.String(16), nullable=False, default='visit')  # visit家访 / home_school家校沟通 / talk学生谈话
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=True)  # 可空：集体沟通不指定学生
    title = db.Column(db.String(128), default='')      # 沟通主题
    content = db.Column(db.Text, default='')           # 沟通详情（家访=备注）
    comm_date = db.Column(db.Date, nullable=False, default=date.today)  # 沟通日期（家访=家访时间）
    location = db.Column(db.String(128), default='')   # 地点/方式（家访=家庭住址）
    attachments = db.Column(db.Text, default='')       # JSON数组：[{name, path, kind}]
    semester_id = db.Column(db.Integer, db.ForeignKey('semester.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.now)

    # ── 家访专属字段（仅 comm_type='visit' 使用，对应"家访信息收集表"模板）──
    visit_form = db.Column(db.String(32), default='')           # 家访形式：入户/电话/网络
    visit_companion = db.Column(db.String(64), default='')      # 家访陪同人员
    visit_category = db.Column(db.String(64), default='')       # 类型：留守儿童/经济困难/学业问题/心理困境等
    visit_summary = db.Column(db.String(200), default='')       # 学生情况（客观陈述，统计表用）
    visit_family_members = db.Column(db.Text, default='')       # JSON: [{relation,name,age,occupation,love}]
    visit_parent_relation = db.Column(db.String(32), default='')  # 父母关系
    visit_atmosphere = db.Column(db.String(32), default='')     # 家庭气氛
    visit_living_together = db.Column(db.String(8), default='')   # 是否和父母生活：是/否
    visit_generation_foster = db.Column(db.String(8), default='')  # 是否隔代抚养：是/否
    visit_physiology = db.Column(db.Text, default='')           # 疾病史-生理方面
    visit_psychology = db.Column(db.Text, default='')           # 疾病史-心理方面
    visit_study_attitude = db.Column(db.Text, default='')       # 学习态度
    visit_study_habit = db.Column(db.Text, default='')          # 学习习惯
    visit_academic_level = db.Column(db.Text, default='')       # 近期学业水平
    visit_strengths = db.Column(db.Text, default='')            # 优点评估
    visit_problems = db.Column(db.Text, default='')             # 问题评估
    visit_parenting_style = db.Column(db.Text, default='')      # 家长的教育方式
    visit_parent_needs = db.Column(db.Text, default='')         # 家长的需求和建议
    visit_teacher_advice = db.Column(db.Text, default='')       # 教师对家长的建议

    student = db.relationship('Student', backref=db.backref('communication_records', lazy='dynamic'))


# 创建所有表（初始化为主数据库 - master.db）
with app.app_context():
    # 仅初始化 master.db 的 master_user 表（路径跟随 MASTER_DB_PATH：fnOS 在 @appdata）
    import sqlite3
    master_db_dir = os.path.dirname(MASTER_DB_PATH)
    os.makedirs(master_db_dir, exist_ok=True)
    master_db_path = MASTER_DB_PATH
    master_conn = sqlite3.connect(master_db_path)
    master_c = master_conn.cursor()
    master_c.execute('''CREATE TABLE IF NOT EXISTS master_user (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username VARCHAR(32) UNIQUE NOT NULL,
        password_hash VARCHAR(256) NOT NULL,
        db_name VARCHAR(64) DEFAULT '',
        backup_key VARCHAR(128) DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )''')
    # H1：旧库补 backup_key 列（独立备份密钥，改密不影响旧备份解密）
    try:
        cols = [r[1] for r in master_c.execute('PRAGMA table_info(master_user)').fetchall()]
        if 'backup_key' not in cols:
            master_c.execute('ALTER TABLE master_user ADD COLUMN backup_key VARCHAR(128) DEFAULT ""')
    except Exception:
        pass
    master_conn.commit()
    master_conn.close()
    # 设置当前数据库连接为master.db
    db.session.remove()
    app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///master.db'
    if db.engine:
        db.engine.dispose()


# ══════════════════════════════════════════════
# 辅助函数
# ══════════════════════════════════════════════

def generate_student_id():
    """自动生成学号 STU001, STU002 ..."""
    last = Student.query.filter(~Student.student_id.startswith('TCH_')).order_by(Student.id.desc()).first()
    if last and last.student_id and last.student_id.startswith('STU'):
        try:
            num = int(last.student_id[3:]) + 1
            return f'STU{num:03d}'
        except ValueError:
            pass
    return 'STU001'


def get_age(birth_id_card):
    """从身份证号推算年龄"""
    if not birth_id_card or len(birth_id_card) < 18:
        return None
    try:
        birth_year = int(birth_id_card[6:10])
        birth_month = int(birth_id_card[10:12])
        birth_day = int(birth_id_card[12:14])
        today = date.today()
        age = today.year - birth_year
        if (today.month, today.day) < (birth_month, birth_day):
            age -= 1
        return age
    except (ValueError, IndexError):
        return None


def get_region_from_idcard(id_card):
    """从身份证号提取省市代码"""
    if not id_card or len(id_card) < 6:
        return None
    code = id_card[:6]
    # 常见甘肃代码映射
    region_map = {
        '6201': '兰州', '6202': '嘉峪关', '6203': '金昌', '6204': '白银',
        '6205': '天水', '6206': '武威', '6207': '张掖', '6208': '平凉',
        '6209': '酒泉', '6210': '庆阳', '6211': '定西', '6212': '陇南',
        '6229': '临夏', '6230': '甘南',
        '620121': '永登', '620122': '皋兰', '620123': '榆中',
    }
    # 先匹配最长
    for c in sorted(region_map.keys(), key=len, reverse=True):
        if code.startswith(c):
            return region_map[c]
    return '其他'


def parse_excel_schedule(file_path, sheet_name=None):
    """从Excel课表直接读取内容"""
    courses = []
    try:
        if file_path.endswith('.xls'):
            import xlrd
            wb = xlrd.open_workbook(file_path)
            sheet = wb.sheet_by_name(sheet_name) if sheet_name else wb.sheet_by_index(0)
            rows = [[str(sheet.cell_value(r, c)).strip() for c in range(sheet.ncols)] for r in range(sheet.nrows)]
        else:
            from openpyxl import load_workbook
            wb = load_workbook(file_path, read_only=True, data_only=True)
            ws = wb[sheet_name] if sheet_name else wb.active
            rows = []
            for row in ws.iter_rows(values_only=True):
                rows.append([str(c).strip() if c is not None else '' for c in row])
            wb.close()
        
        # 找表头行：包含"星期一"或"周一"
        header_idx = None
        for idx, row in enumerate(rows):
            text = '|'.join(row)
            if '星期一' in text or '星期' in text:
                header_idx = idx
                break
        
        if header_idx is None:
            flash('未找到课表表头，请检查Excel是否有"星期一~星期五"列')
            return courses
        
        # 映射星期列
        day_names = [('星期一',0),('星期二',1),('星期三',2),('星期四',3),('星期五',4),('周一',0),('周二',1),('周三',2),('周四',3),('周五',4)]
        day_col = {}
        header = rows[header_idx]
        for ci, cell in enumerate(header):
            for kw, di in day_names:
                if kw in cell:
                    day_col[di] = ci
                    break
        
        if not day_col:
            # 默认列1-5
            day_col = {i: i+1 for i in range(5)}
        
        # 数据从表头下一行开始
        for ri in range(header_idx + 1, len(rows)):
            row = rows[ri]
            if not row or not row[0]:
                continue
            first = row[0].strip()
            
            # 跳过底部备注行（如"2026年2月23日"）
            if '年' in first and '月' in first:
                continue
            if '班主任' in first:
                continue
            
            # 提取节次号："上午1"→1、"下午2"→6 等
            period = None
            am_match = re.search(r'上午(\d+)', first)
            pm_match = re.search(r'下午(\d+)', first)
            if am_match:
                period = int(am_match.group(1))
            elif pm_match:
                period = int(pm_match.group(1)) + 4  # 下午1→5, 下午2→6, 下午3→7
            else:
                m = re.search(r'(\d+)', first)
                if m:
                    period = int(m.group(1))
                else:
                    continue
            if period is None or period < 1 or period > MAX_PERIOD:
                continue
            
            for di, ci in day_col.items():
                if ci < len(row):
                    cell = row[ci].strip()
                    if cell and cell not in ('-', '—', '–', '', 'None', '/', '\\'):
                        # 单元格格式："课程名\\n教师名" 或 "课程名"
                        parts = cell.split('\n')
                        course_name = parts[0].strip()
                        teacher = parts[1].strip() if len(parts) >= 2 else ''
                        if not course_name:
                            continue
                        courses.append({
                            'day_of_week': di,
                            'period': period,
                            'course_name': course_name[:64],
                            'teacher': teacher[:32],
                            'location': '',
                            'is_training': any(kw in course_name for kw in ['检修', '构造', '驱动', '电气', '实训'])
                        })
        
        if not courses:
            flash('未能从Excel中解析到课程。确认第1列有节次号（如"上午1"、"1"），第2-6列为星期一~星期五')
        return courses
        
    except Exception as e:
        flash(f'Excel解析失败: {_safe_err(e)}')
        return courses
# ══════════════════════════════════════════════
# ── 认证管理 ──
# ══════════════════════════════════════════════

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        client_ip = request.remote_addr or 'unknown'
        if _login_throttled(client_ip):
            flash('登录尝试过于频繁，请 5 分钟后再试')
            return render_template('login.html')
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        # 切换到主数据库验证用户身份
        if not is_on_master_db():
            switch_db(MASTER_DB_URI)
        user = MasterUser.query.filter_by(username=username).first()
        if user and user.check_password(password):
            _login_ok(client_ip)
            session['user_id'] = user.id
            session['username'] = user.username
            # 登录成功后切换到用户自己的业务数据库
            switch_to_user_db(user.id)
            flash(f'欢迎回来，{user.username}')
            # v1.1.4：默认管理员弱口令提醒（默认密码 admin123 为用户要求保留，仅提示改密）
            if user.username == 'admin' and user.check_password('admin123'):
                flash('⚠️ 您仍在使用默认管理员密码 admin123，请尽快点击左下角"修改密码"进行更改')
            return redirect(url_for('index'))
        _login_fail(client_ip)
        flash('用户名或密码错误')
    return render_template('login.html')


@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        if not username or not password:
            flash('请填写所有字段')
            return render_template('register.html')
        if not re.match(r'^[A-Za-z0-9_\u4e00-\u9fa5]{2,20}$', username):
            flash('用户名需为 2-20 位字母、数字、下划线或中文')
            return render_template('register.html')
        if len(password) < 8:
            flash('密码至少8位')
            return render_template('register.html')
        # 切换到主数据库检查是否已存在
        if not is_on_master_db():
            switch_db(MASTER_DB_URI)
        if MasterUser.query.filter_by(username=username).first():
            flash('用户名已存在')
            return render_template('register.html')
        # 在主数据库创建用户
        user = MasterUser(username=username)
        user.set_password(password)
        db.session.add(user)
        db.session.commit()
        # 为新用户创建独立的业务数据库并初始化
        switch_to_user_db(user.id)
        # 创建默认学期
        from datetime import date
        now_year = date.today().year
        s = Semester(name=f'{now_year}-{now_year+1}学年度第1学期', start_date=date(now_year, 9, 1),
                     end_date=date(now_year+1, 1, 15), is_current=True)
        db.session.add(s)
        db.session.commit()
        session['semester_id'] = s.id
        flash(f'注册成功，请登录')
        return redirect(url_for('login'))
    return render_template('register.html')


@app.route('/logout', methods=['POST'])
def logout():
    session.clear()
    flash('已退出登录')
    return redirect(url_for('login'))


# Pro 审查（2026-08-26）：用户名不存在时执行一次同等耗时哈希比对，抹平枚举时序差
_DUMMY_HASH = generate_password_hash('dummy-pw', method='pbkdf2:sha256')


@app.route('/change-password', methods=['GET', 'POST'])
def change_password():
    """修改密码 — 双模式：
    - 未登录（登录页入口）：验证 用户名 + 当前密码，防用户名枚举，共用登录限流
    - 已登录（侧边栏左下角入口）：验证当前密码，改密后清空会话强制重新登录
    """
    logged_in = 'user_id' in session

    def _render(**extra):
        ctx = {'logged_in': logged_in, 'username': session.get('username', '')}
        ctx.update(extra)
        return render_template('change_password.html', **ctx)

    if request.method == 'POST':
        client_ip = request.remote_addr or 'unknown'
        # 与登录共用限流：防爆破当前密码（IP 级，5 次 / 5 分钟）
        if _login_throttled(client_ip):
            flash('尝试过于频繁，请 5 分钟后再试')
            return _render()
        old_pw = request.form.get('old_password', '')
        new_pw = request.form.get('new_password', '')
        confirm_pw = request.form.get('confirm_password', '')
        if new_pw != confirm_pw:
            flash('两次输入的新密码不一致')
            return _render()
        if len(new_pw) < 8:
            flash('新密码至少8位')
            return _render()
        if not is_on_master_db():
            switch_db(MASTER_DB_URI)
        user = None
        if logged_in:
            user = db.session.get(MasterUser, session['user_id'])
        else:
            username = request.form.get('username', '').strip()
            user = MasterUser.query.filter_by(username=username).first()
        # Pro 审查建议：用户名不存在时也执行一次哈希比对，抹平时序侧信道（防用户名枚举）
        if not user:
            check_password_hash(_DUMMY_HASH, old_pw)
            _login_fail(client_ip)
            flash('用户名或当前密码错误')
            return _render()
        # 统一错误提示（不区分"密码错误"），防用户名枚举
        if not user.check_password(old_pw):
            _login_fail(client_ip)
            flash('用户名或当前密码错误')
            return _render()
        if user.check_password(new_pw):
            flash('新密码不能与当前密码相同')
            return _render()
        user.set_password(new_pw)
        if not user.backup_key:
            # H1：确保有独立备份密钥，改密不影响 .cmb 备份解密
            user.backup_key = urlsafe_b64encode(os.urandom(32)).decode()
        db.session.commit()
        _login_ok(client_ip)
        if logged_in:
            # 改密后清空会话强制重新登录，使所有旧会话立即失效
            session.clear()
            flash('密码修改成功，请使用新密码重新登录')
        else:
            flash('密码修改成功，请使用新密码登录')
        return redirect(url_for('login'))
    return _render()


@app.route('/semester/set', methods=['POST'])
def semester_set():
    sem_id = request.form.get('semester_id', type=int)
    if sem_id and db.session.get(Semester, sem_id):
        session['semester_id'] = sem_id
        # v1.1.4：记住本次选择，下次登录默认进入该学期
        try:
            Semester.query.update({Semester.is_current: False})
            db.session.get(Semester, sem_id).is_current = True
            db.session.commit()
        except Exception:
            db.session.rollback()
    return redirect(request.referrer or url_for('index'))


@app.route('/semester/add', methods=['POST'])
def semester_add():
    start_year = request.form.get('start_year', '').strip()
    sem_num = request.form.get('semester_num', '1')
    start = request.form.get('start_date', '')
    end = request.form.get('end_date', '')
    if start_year and start and end:
        try:
            end_year = int(start_year) + 1
            name = f'{start_year}-{end_year}学年度第{sem_num}学期'
            s = Semester(name=name, start_date=date.fromisoformat(start),
                         end_date=date.fromisoformat(end), is_current=True)
            db.session.add(s)
            db.session.commit()
            # v1.1.4：记住本次选择，新学期的 is_current 唯一置真（其余学期清除）
            try:
                Semester.query.filter(Semester.id != s.id).update({Semester.is_current: False})
                db.session.commit()
            except Exception:
                db.session.rollback()
            session['semester_id'] = s.id
            # ── v1.1.2：继承学期学生（仅复制 Student 表，源学期数据不受影响）──
            # 独立 try：继承失败不影响学期创建结果提示
            if request.form.get('inherit_students') == '1':
                try:
                    src_id = request.form.get('inherit_from', type=int)
                    if not src_id:
                        # 默认取最近的有学生的学期（跳过空学期）
                        prev = Student.query.with_entities(Student.semester_id).filter(
                            Student.semester_id != s.id,
                            Student.semester_id.isnot(None),
                            Student.status != 'withdrawn').order_by(Student.semester_id.desc()).first()
                        src_id = prev[0] if prev else None
                    if src_id:
                        from_sem = db.session.get(Semester, src_id)
                        copied = skipped = 0
                        for old in Student.query.filter_by(semester_id=src_id).all():
                            if old.status == 'withdrawn':
                                continue  # 流失学生不继承
                            if old.student_id and old.student_id.startswith('TCH_'):
                                continue  # 任课历史遗留记录不继承
                            # 新学期内查重：同名+同身份证（与导入逻辑一致）
                            dup = Student.query.filter_by(
                                name=old.name, id_card=old.id_card or '', semester_id=s.id).first()
                            if dup:
                                skipped += 1
                                continue
                            new = Student()
                            for col in Student.__table__.columns:
                                if col.name in ('id', 'semester_id', 'created_at'):
                                    continue
                                setattr(new, col.name, getattr(old, col.name))
                            new.semester_id = s.id
                            db.session.add(new)
                            copied += 1
                        db.session.commit()
                        if from_sem:
                            flash(f'已从「{from_sem.name}」继承 {copied} 名学生'
                                  + (f'，跳过 {skipped} 名重复' if skipped else ''))
                except Exception as e:
                    db.session.rollback()
                    flash(f'继承学生失败: {_safe_err(e)}')
            flash(f'学期「{name}」已创建')
        except Exception:
            flash('日期格式错误')
    else:
        flash('请填写完整信息')
    return redirect(url_for('index'))


@app.route('/students/quick-edit', methods=['POST'])
@login_required
def student_quick_edit():
    """快速编辑学生字段（下拉切换）"""
    sid = request.form.get('id', type=int)
    field = request.form.get('field', '')
    value = request.form.get('value', '')
    student = db.get_or_404(Student, sid)
    # v1.1.4：校验学生属于当前学期（防跨学期修改）
    sem_id = get_current_semester_id()
    if sem_id and student.semester_id != sem_id:
        return jsonify({'ok': False, 'error': '学生不属于当前学期'})
    ALLOWED_FIELDS = {'live_mode', 'poverty_status', 'dormitory', 'ethnic', 'residence_type', 'phone', 'parent_phone'}
    if field not in ALLOWED_FIELDS:
        return jsonify({'ok': False, 'error': '不允许修改该字段'})
    if hasattr(student, field):
        setattr(student, field, value)
        db.session.commit()
        return {'ok': True, 'value': value}
    return {'ok': False}, 400


@app.route('/students/batch-delete', methods=['POST'])
@login_required
def student_batch_delete():
    """批量删除学生"""
    ids = request.form.getlist('student_ids')
    if not ids:
        flash('未选择学生')
        return redirect(url_for('student_list'))
    count = 0
    action = request.form.get('action', 'delete')
    if action == 'withdraw':
        for sid in ids:
            s = db.session.get(Student, int(sid))
            reason = request.form.get(f'reason_{sid}', '').strip()
            if s and s.status != 'withdrawn' and reason:
                s.status = 'withdrawn'
                s.withdrawn_reason = reason
                db.session.add(s)
                count += 1
        db.session.commit()
        flash(f'已将 {count} 名学生标记为流失')
    else:
        for sid in ids:
            s = db.session.get(Student, int(sid))
            if s:
                # M6：清理该学生的物理图片文件
                for d in Discipline.query.filter_by(student_id=s.id).all():
                    for key in ('image_notification', 'image_letter'):
                        for p in json.loads(getattr(d, key) or '[]'):
                            _safe_remove(os.path.join(BASE_DIR, 'static'), p)
                for a in Attendance.query.filter_by(student_id=s.id).all():
                    _safe_remove(os.path.join(BASE_DIR, 'static'), a.image_path)
                Attendance.query.filter_by(student_id=s.id).delete()
                Grade.query.filter_by(student_id=s.id).delete()
                # v1.1.4：先删 CourseStudent 关联的 TeachingGrade，防孤儿数据
                cs_ids = [cs.id for cs in CourseStudent.query.filter_by(name=s.name, semester_id=get_current_semester_id()).all()]
                if cs_ids:
                    TeachingGrade.query.filter(TeachingGrade.course_student_id.in_(cs_ids)).delete(synchronize_session=False)
                CourseStudent.query.filter_by(name=s.name, semester_id=get_current_semester_id()).delete()
                TrainingRecord.query.filter_by(student_id=s.id).delete()
                Discipline.query.filter_by(student_id=s.id).delete()
                ViolationRecord.query.filter_by(student_id=s.id).delete()
                SeatAssignment.query.filter_by(student_id=s.id).delete()
                for cr in CommunicationRecord.query.filter_by(student_id=s.id).all():
                    communication_delete_files(cr.attachments)
                CommunicationRecord.query.filter_by(student_id=s.id).delete()
                try:
                    db.session.execute(db.text('DELETE FROM training_group_student WHERE student_id = :sid'), {'sid': s.id})
                except Exception:
                    pass
                db.session.flush()
                db.session.delete(s)
                count += 1
        db.session.commit()
        flash(f'已删除 {count} 名学生')
    return redirect(url_for('student_list'))


@app.route('/students/withdraw', methods=['POST'])
@login_required
def student_batch_withdraw():
    """批量标记学生为流失"""
    ids = request.form.getlist('ids')
    if not ids:
        flash('未选择学生')
        return redirect(url_for('student_list'))
    count = 0
    for sid in ids:
        s = db.session.get(Student, int(sid))
        reason = request.form.get(f'reason_{sid}', '').strip()
        if s and s.status != 'withdrawn':
            s.status = 'withdrawn'
            s.withdrawn_reason = reason
            db.session.add(s)
            count += 1
    db.session.commit()
    flash(f'已将 {count} 名学生标记为流失')
    return redirect(url_for('student_list'))


@app.route('/semester/<int:id>/rename', methods=['POST'])
@login_required
def semester_rename(id):
    sem = db.get_or_404(Semester, id)
    name = request.form.get('name', '').strip()
    if name:
        sem.name = name
        db.session.commit()
        flash(f'学期已重命名为「{name}」')
    return redirect(request.referrer or url_for('index'))


@app.route('/semester/<int:id>/delete', methods=['POST'])
@login_required
def semester_delete(id):
    sem = db.get_or_404(Semester, id)
    name = sem.name
    # 删除物理文件（处分图/考勤图/班费凭据/课表图/沟通附件）— 全部经 _safe_remove 防路径穿越
    for d in Discipline.query.filter_by(semester_id=id).all():
        for key in ('image_notification', 'image_letter'):
            for p in json.loads(getattr(d, key) or '[]'):
                _safe_remove(os.path.join(BASE_DIR, 'static'), p)
    for a in Attendance.query.filter_by(semester_id=id).all():
        _safe_remove(os.path.join(BASE_DIR, 'static'), a.image_path)
    for f in ClassFund.query.filter_by(semester_id=id).all():
        _safe_remove(UPLOAD_FOLDER, f.voucher)
    for si in ScheduleImage.query.filter_by(semester_id=id).all():
        _safe_remove(os.path.join(BASE_DIR, 'static'), si.image_path)
    for ts in TeacherSchedule.query.filter_by(semester_id=id).all():
        _safe_remove(os.path.join(BASE_DIR, 'static'), ts.image_path)
    # 删除关联数据
    Attendance.query.filter_by(semester_id=id).delete()
    Discipline.query.filter_by(semester_id=id).delete()
    Grade.query.filter_by(semester_id=id).delete()
    TrainingRecord.query.filter_by(semester_id=id).delete()
    ViolationRecord.query.filter_by(semester_id=id).delete()
    ClassFund.query.filter_by(semester_id=id).delete()
    CourseStudent.query.filter_by(semester_id=id).delete()
    Subject.query.filter_by(semester_id=id).delete()
    TrainingProject.query.filter_by(semester_id=id).delete()
    # H7：先清多对多关联表，再删分组（顺序反了会残留孤儿行）
    db.session.execute(db.text('DELETE FROM training_group_student WHERE group_id IN (SELECT id FROM training_group WHERE semester_id = :sid)'), {'sid': id})
    TrainingGroup.query.filter_by(semester_id=id).delete()
    SeatAssignment.query.filter_by(semester_id=id).delete()
    Seat.query.filter_by(semester_id=id).delete()
    Schedule.query.filter_by(semester_id=id).delete()
    ScheduleImage.query.filter_by(semester_id=id).delete()
    TeacherSchedule.query.filter_by(semester_id=id).delete()
    # 沟通记录：先删附件文件再删记录
    for cr in CommunicationRecord.query.filter_by(semester_id=id).all():
        communication_delete_files(cr.attachments)
    CommunicationRecord.query.filter_by(semester_id=id).delete()
    # P1-2：补删孤儿 Student 与 TeachingGrade（先删其外键依赖）
    Student.query.filter_by(semester_id=id).delete()
    TeachingGrade.query.filter_by(semester_id=id).delete()
    db.session.delete(sem)
    db.session.commit()
    if session.get('semester_id') == id:
        session.pop('semester_id', None)
    flash(f'学期「{name}」及关联数据已删除')
    return redirect(url_for('index'))


# ── 首页 - 仪表盘 ──
# ══════════════════════════════════════════════

@app.route('/')
@login_required
def index():
    all_students = get_semester_students()
    total_students = len([s for s in all_students if s.status != 'withdrawn'])
    today = date.today()
    sem_id = get_current_semester_id()

    # 今日考勤统计
    today_attendance = Attendance.query.filter_by(date=today).all()
    if sem_id:
        today_attendance = [a for a in today_attendance if a.semester_id == sem_id]
    today_late = sum(1 for a in today_attendance if a.status == 'late')
    today_sick = sum(1 for a in today_attendance if a.status == 'sick')
    today_personal = sum(1 for a in today_attendance if a.status == 'personal')
    today_truant = sum(1 for a in today_attendance if a.status == 'truant')

    # 本月旷课统计
    month_start = date(today.year, today.month, 1)
    month_q = Attendance.query.filter(Attendance.date >= month_start, Attendance.status == 'truant')
    if sem_id:
        month_q = month_q.filter_by(semester_id=sem_id)
    month_truancy = month_q.count()

    # 旷课预警
    warn_students = []
    all_truancy = []
    all_students = get_semester_students()
    for s in all_students:
        q = Attendance.query.filter_by(student_id=s.id, status='truant')
        if sem_id:
            q = q.filter_by(semester_id=sem_id)
        truant_count = sum(popcount(r.period) for r in q.all())
        if truant_count >= TRUANCY_WARN_HOURS:
            warn_students.append({
                'name': s.name,
                'student_id': s.student_id,
                'hours': truant_count
            })
        if truant_count > 0:
            all_truancy.append({
                'name': s.name,
                'hours': truant_count
            })
    # 按旷课节数降序排列
    all_truancy.sort(key=lambda x: x['hours'], reverse=True)

    # 即将到期处分（30天内）
    soon = date.today() + timedelta(days=30)
    expiring = Discipline.query.filter(
        Discipline.expiry_date.isnot(None),
        Discipline.expiry_date <= soon,
        Discipline.expiry_date >= date.today()
    )
    if sem_id:
        expiring = expiring.filter_by(semester_id=sem_id)
    expiring = expiring.order_by(Discipline.expiry_date).all()
    
    # 最近5条处分记录
    rq = Discipline.query
    if sem_id:
        rq = rq.filter_by(semester_id=sem_id)
    recent_disciplines = rq.order_by(Discipline.incident_date.desc()).limit(5).all()

    stats = {
        'total_students': total_students,
        'today': today,
        'today_late': today_late,
        'today_sick': today_sick,
        'today_personal': today_personal,
        'today_truant': today_truant,
        'month_truancy': month_truancy,
        'truancy_warn_students': warn_students,
    }
    return render_template('index.html', stats=stats, warn_hours=TRUANCY_WARN_HOURS, all_truancy=all_truancy,
                          expiring_disciplines=expiring, recent_disciplines=recent_disciplines)


# ══════════════════════════════════════════════
# 学生管理
# ══════════════════════════════════════════════

@app.route('/students')
def student_list():
    filter_type = request.args.get('filter', '')
    filter_value = request.args.get('value', '')
    sem_id = get_current_semester_id()
    students_query = Student.query.order_by(Student.id)
    if sem_id:
        students_query = students_query.filter_by(semester_id=sem_id)
    # 排除任课管理历史遗留的 TCH_ 记录
    students_query = students_query.filter(~Student.student_id.startswith('TCH_'))
    if filter_type == 'poverty':
        students_query = students_query.filter(Student.poverty_status.in_(['贫困户', '是']))
    elif filter_type == 'boarding':
        students_query = students_query.filter(Student.live_mode == '住校')
    elif filter_type == 'day':
        students_query = students_query.filter(Student.live_mode == '走读')
    elif filter_type == 'minority':
        students_query = students_query.filter(Student.ethnic.notin_(['', '汉族']))
    elif filter_type == 'agricultural':
        students_query = students_query.filter(Student.residence_type == '农业户口')
    elif filter_type == 'non_agricultural':
        students_query = students_query.filter(Student.residence_type == '非农业户口')
    elif filter_type == 'special_family':
        students_query = students_query.filter(Student.special_family != '', Student.special_family.isnot(None))
    elif filter_type == 'special_physical':
        students_query = students_query.filter(Student.special_physical == '是')
    elif filter_type == 'withdrawn':
        students_query = students_query.filter(Student.status == 'withdrawn')
    elif filter_type == 'age_range':
        all_s = students_query.all()  # H9：复用带学期过滤的查询，防跨学期混入
        filtered = []
        for s in all_s:
            age = get_age(s.id_card)
            if age is None:
                continue
            if filter_value == '15以下' and age < 16:
                filtered.append(s)
            elif filter_value == '16-17' and age in (16, 17):
                filtered.append(s)
            elif filter_value == '18-19' and age in (18, 19):
                filtered.append(s)
            elif filter_value == '20以上' and age >= 20:
                filtered.append(s)
        students_query = filtered if filtered else Student.query.filter_by(id=0)
    elif filter_type == 'region':
        all_s = students_query.all()  # H9：复用带学期过滤的查询
        filtered = [s for s in all_s if get_region_from_idcard(s.id_card) == filter_value]
        students_query = filtered if filtered else Student.query.filter_by(id=0)
    elif filter_type == 'dorm':
        # v1.1.4：按宿舍号筛选住校生
        students_query = students_query.filter(Student.live_mode == '住校',
                                               Student.dormitory == filter_value)

    if isinstance(students_query, list):
        students = students_query
        display_count = len(students)
        total = len([s for s in get_semester_students() if s.status != 'withdrawn'])
    else:
        # 非过滤模式排除流失学生
        if filter_type != 'withdrawn':
            students_query = students_query.filter(Student.status != 'withdrawn')
        students = students_query.all()
        display_count = len(students)
        total = len([s for s in get_semester_students() if s.status != 'withdrawn'])

    # 统计（排除流失学生）
    all_students = [s for s in get_semester_students() if s.status != 'withdrawn']
    poverty_count = sum(1 for s in all_students if s.poverty_status in ('贫困户', '是'))
    boarding_count = sum(1 for s in all_students if s.live_mode == '住校')
    day_count = sum(1 for s in all_students if s.live_mode == '走读')
    minority_count = sum(1 for s in all_students if s.ethnic not in ('', '汉族'))
    agri_count = sum(1 for s in all_students if s.residence_type == '农业户口')
    non_agri_count = sum(1 for s in all_students if s.residence_type == '非农业户口')
    special_family_count = sum(1 for s in all_students if s.special_family)
    special_family_types = {}
    for s in all_students:
        if s.special_family:
            for t in s.special_family.split(','):
                t = t.strip()
                if t:
                    if t not in special_family_types:
                        special_family_types[t] = []
                    special_family_types[t].append(s.name)
    special_physical_count = sum(1 for s in all_students if s.special_physical == '是')
    special_physical_notes = [{'name': s.name, 'note': s.special_physical_note} for s in all_students if s.special_physical == '是' and s.special_physical_note]
    withdrawn_count = sum(1 for s in Student.query.filter_by(semester_id=sem_id) if s.status == 'withdrawn')
    # P1-4：从全量学生中筛流失（all_students 已排除流失，不能用它）
    withdrawn_students = [s for s in Student.query.filter_by(semester_id=sem_id) if s.status == 'withdrawn']

    # 总人数排除流失
    active_students = [s for s in all_students if s.status != 'withdrawn']

    # 年龄分布
    ages = [get_age(s.id_card) for s in all_students if get_age(s.id_card) is not None]
    age_ranges = {'15岁以下': 0, '16-17岁': 0, '18-19岁': 0, '20岁以上': 0}
    for a in ages:
        if a < 16:
            age_ranges['15岁以下'] += 1
        elif a in (16, 17):
            age_ranges['16-17岁'] += 1
        elif a in (18, 19):
            age_ranges['18-19岁'] += 1
        else:
            age_ranges['20岁以上'] += 1

    avg_age = round(sum(ages) / len(ages), 1) if ages else 0
    max_age = max(ages) if ages else 0
    min_age = min(ages) if ages else 0

    # 户籍地区域
    region_counts = {}
    for s in all_students:
        r = get_region_from_idcard(s.id_card)
        if r:
            region_counts[r] = region_counts.get(r, 0) + 1
    regions = sorted(region_counts.items(), key=lambda x: -x[1])[:10]
    regions = [(name, name, count) for name, count in regions]

    # v1.1.4：宿舍号统计（住校生按宿舍号分组，走读=通校生）
    dorm_counts = {}
    for s in all_students:
        if s.live_mode == '住校' and s.dormitory and s.dormitory.strip():
            dorm = s.dormitory.strip()
            dorm_counts[dorm] = dorm_counts.get(dorm, 0) + 1
    dormitories = sorted(dorm_counts.items(), key=lambda x: (-x[1], x[0]))

    stats = {
        'total': total,
        'display_count': display_count,
        'poverty_count': poverty_count,
        'boarding_count': boarding_count,
        'day_count': day_count,
        'minority_count': minority_count,
        'agri_count': agri_count,
        'non_agri_count': non_agri_count,
        'special_family_count': special_family_count,
        'special_family_types': special_family_types,
        'special_physical_count': special_physical_count,
        'special_physical_notes': special_physical_notes,
        'withdrawn_count': withdrawn_count,
        'withdrawn_students': withdrawn_students,
        'active_count': len(active_students),
        'age_ranges': age_ranges,
        'avg_age': avg_age,
        'max_age': max_age,
        'min_age': min_age,
        'regions': regions,
        'dormitories': dormitories,
    }

    return render_template('students.html', students=students, stats=stats,
                          filter_type=filter_type, filter_value=filter_value)


@app.route('/students/add', methods=['GET', 'POST'])
def student_add():
    if request.method == 'POST':
        student = Student(
            name=request.form.get('name', '').strip(),
            student_id=generate_student_id(),
            class_name=request.form.get('class_name', ''),
            gender=request.form.get('gender', ''),
            id_card=request.form.get('id_card', ''),
            phone=request.form.get('phone', ''),
            parent_name=request.form.get('parent_name', ''),
            parent_phone=request.form.get('parent_phone', ''),
            parent_relation=request.form.get('parent_relation', ''),
            ethnic=request.form.get('ethnic', ''),
            political_status=request.form.get('political_status', ''),
            graduate_school=request.form.get('graduate_school', ''),
            residence_type=request.form.get('residence_type', ''),
            live_mode=request.form.get('live_mode', ''),
            poverty_status=request.form.get('poverty_status', ''),
            address=request.form.get('address', ''),
            major=request.form.get('major', ''),
            notes=request.form.get('notes', ''),
            dormitory=request.form.get('dormitory', ''),
            special_family=','.join(request.form.getlist('special_family')),
            special_family_note=request.form.get('special_family_note', ''),
            special_physical=request.form.get('special_physical', '否'),
            special_physical_note=request.form.get('special_physical_note', ''),
            remark=request.form.get('remark', ''),
            semester_id=get_current_semester_id(),
        )
        db.session.add(student)
        db.session.commit()
        flash(f'学生 {student.name} 添加成功，学号 {student.student_id}')
        return redirect(url_for('student_list'))
    return render_template('student_form.html', student=None)


@app.route('/students/<int:id>/edit', methods=['GET', 'POST'])
@login_required
def student_edit(id):
    student = db.get_or_404(Student, id)
    if request.method == 'POST':
        student.name = request.form.get('name', '').strip()
        student.class_name = request.form.get('class_name', '')
        student.gender = request.form.get('gender', '')
        student.id_card = request.form.get('id_card', '')
        student.phone = request.form.get('phone', '')
        student.parent_name = request.form.get('parent_name', '')
        student.parent_phone = request.form.get('parent_phone', '')
        student.parent_relation = request.form.get('parent_relation', '')
        student.ethnic = request.form.get('ethnic', '')
        student.political_status = request.form.get('political_status', '')
        student.graduate_school = request.form.get('graduate_school', '')
        student.residence_type = request.form.get('residence_type', '')
        student.live_mode = request.form.get('live_mode', '')
        student.poverty_status = request.form.get('poverty_status', '')
        student.address = request.form.get('address', '')
        student.major = request.form.get('major', '')
        student.notes = request.form.get('notes', '')
        student.dormitory = request.form.get('dormitory', '')
        student.special_family = ','.join(request.form.getlist('special_family'))
        student.special_family_note = request.form.get('special_family_note', '')
        student.special_physical = request.form.get('special_physical', '否')
        student.special_physical_note = request.form.get('special_physical_note', '')
        student.remark = request.form.get('remark', '')
        db.session.commit()
        flash(f'学生 {student.name} 信息已更新')
        return redirect(url_for('student_list'))
    return render_template('student_form.html', student=student)


@app.route('/students/<int:id>/delete', methods=['POST'])
@login_required
def student_delete(id):
    student = db.get_or_404(Student, id)
    name = student.name
    try:
        # M6/H13：先清理该学生的物理图片文件（处分图/考勤图），再删记录
        for d in Discipline.query.filter_by(student_id=id).all():
            for key in ('image_notification', 'image_letter'):
                for p in json.loads(getattr(d, key) or '[]'):
                    _safe_remove(os.path.join(BASE_DIR, 'static'), p)
        for a in Attendance.query.filter_by(student_id=id).all():
            _safe_remove(os.path.join(BASE_DIR, 'static'), a.image_path)
        # 删除关联记录
        Attendance.query.filter_by(student_id=id).delete()
        Grade.query.filter_by(student_id=id).delete()
        TrainingRecord.query.filter_by(student_id=id).delete()
        Discipline.query.filter_by(student_id=id).delete()
        ViolationRecord.query.filter_by(student_id=id).delete()
        SeatAssignment.query.filter_by(student_id=id).delete()
        # v1.1.4：先删 CourseStudent 关联的 TeachingGrade，防孤儿数据
        cs_ids = [cs.id for cs in CourseStudent.query.filter_by(name=name, semester_id=get_current_semester_id()).all()]
        if cs_ids:
            TeachingGrade.query.filter(TeachingGrade.course_student_id.in_(cs_ids)).delete(synchronize_session=False)
        CourseStudent.query.filter_by(name=name, semester_id=get_current_semester_id()).delete()
        # 沟通记录：先删附件文件再删记录
        for cr in CommunicationRecord.query.filter_by(student_id=id).all():
            communication_delete_files(cr.attachments)
        CommunicationRecord.query.filter_by(student_id=id).delete()
        # 清理实训分组多对多关联
        try:
            db.session.execute(db.text('DELETE FROM training_group_student WHERE student_id = :sid'), {'sid': id})
        except Exception:
            pass
        # flush确保session同步后再删主记录，避免级联NOT NULL冲突
        db.session.flush()
        db.session.delete(student)
        db.session.commit()
        flash(f'学生 {name} 已删除')
    except Exception as e:
        db.session.rollback()
        flash(f'删除失败: {_safe_err(e)}')
    return redirect(url_for('student_list'))


@app.route('/students/import', methods=['POST'])
@login_required
def student_import():
    file = request.files.get('file')
    if not file:
        flash('请选择文件')
        return redirect(url_for('student_list'))

    # 确保有选中学期
    sem_id = get_current_semester_id()
    if not sem_id:
        # 自动创建默认学期
        now_year = datetime.now().year
        sem = Semester(name=f'{now_year}-{now_year+1}学年度第1学期',
                       start_date=date(now_year, 9, 1),
                       end_date=date(now_year+1, 1, 15),
                       is_current=True)
        db.session.add(sem)
        db.session.commit()
        session['semester_id'] = sem.id
        sem_id = sem.id
        flash(f'已自动创建学期「{sem.name}」')

    ext = _safe_upload_ext(file.filename, ALLOWED_EXCEL_EXTENSIONS)
    if not ext:
        flash('仅支持 .xls 和 .xlsx 格式')
        return redirect(url_for('student_list'))

    # 修复：临时文件名必须保留扩展名（secure_filename 会吃掉中文文件名的点号，
    # 导致 openpyxl 按扩展名选 reader 时报 "does not support file format"）
    temp_path = os.path.join(UPLOAD_FOLDER, f'_import_{random.randint(1000,9999)}.{ext}')
    file.save(temp_path)

    try:
        imported = 0
        if ext == 'xls':
            import xlrd
            wb = xlrd.open_workbook(temp_path)
            sheet = wb.sheet_by_index(0)
            for r in range(sheet.nrows):
                if r < 2:
                    continue
                row = [str(sheet.cell_value(r, c)).strip() for c in range(min(sheet.ncols, 31))]
                if not row or len(row) < 2 or not row[1]:
                    continue
                name = row[1]
                if not name or len(name) > 20:
                    continue
                stu_id = _xlrd_cell_str(sheet, r, 30) if sheet.ncols > 30 else ''
                if not stu_id:
                    stu_id = _xlrd_cell_str(sheet, r, 3).upper()
                # 当前学期内查重：同名+同身份证
                dup = Student.query.filter_by(name=name, id_card=stu_id, semester_id=sem_id).first()
                if dup:
                    continue
                student = Student(
                    name=name, student_id=generate_student_id(),
                    class_name=row[11] if len(row) > 11 else '',
                    gender=row[2] if len(row) > 2 else '',
                    id_card=stu_id,
                    parent_name=row[12] if len(row) > 12 else '',
                    parent_phone=_xlrd_cell_str(sheet, r, 15) if sheet.ncols > 15 else '',
                    parent_relation=row[14] if len(row) > 14 else '',
                    graduate_school=row[16] if len(row) > 16 else '',
                    live_mode=row[17] if len(row) > 17 else '',
                    poverty_status=row[18] if len(row) > 18 else '',
                    residence_type=row[5] if len(row) > 5 else '',
                    address=row[25] if len(row) > 25 else '',
                    ethnic=row[4] if len(row) > 4 else '',
                    semester_id=get_current_semester_id(),
                )
                db.session.add(student)
                imported += 1
            db.session.commit()
            flash(f'成功导入 {imported} 名学生')
        else:
            from openpyxl import load_workbook
            wb = load_workbook(temp_path, read_only=True, data_only=True)
            sheet = wb.active
            for r, row in enumerate(sheet.iter_rows(values_only=True)):
                if r < 2:
                    continue
                if not row or len(row) < 2 or not row[1]:
                    continue
                name = str(row[1]).strip()
                if not name or len(name) > 20:
                    continue
                stu_id = ''
                if len(row) > 30 and row[30]:
                    stu_id = _cell_str(row[30])
                elif len(row) > 3 and row[3]:
                    stu_id = _cell_str(row[3]).upper()
                if Student.query.filter_by(name=name, id_card=stu_id, semester_id=sem_id).first():
                    continue
                student = Student(
                    name=name, student_id=generate_student_id(),
                    class_name=str(row[11]).strip() if len(row) > 11 and row[11] else '',
                    gender=str(row[2]).strip() if len(row) > 2 and row[2] else '',
                    id_card=stu_id,
                    parent_name=str(row[12]).strip() if len(row) > 12 and row[12] else '',
                    parent_phone=_cell_str(row[15]) if len(row) > 15 and row[15] else '',
                    parent_relation=str(row[14]).strip() if len(row) > 14 and row[14] else '',
                    graduate_school=str(row[16]).strip() if len(row) > 16 and row[16] else '',
                    live_mode=str(row[17]).strip() if len(row) > 17 and row[17] else '',
                    poverty_status=str(row[18]).strip() if len(row) > 18 and row[18] else '',
                    residence_type=str(row[5]).strip() if len(row) > 5 and row[5] else '',
                    address=str(row[25]).strip() if len(row) > 25 and row[25] else '',
                    ethnic=str(row[4]).strip() if len(row) > 4 and row[4] else '',
                    semester_id=get_current_semester_id(),
                )
                db.session.add(student)
                imported += 1
            wb.close()
            db.session.commit()
            flash(f'成功导入 {imported} 名学生')
    except Exception as e:
        flash(f'导入失败: {_safe_err(e)}')
    finally:
        try:
            os.remove(temp_path)
        except Exception:
            pass
    return redirect(url_for('student_list'))

# ── 处分管理 ──
# ══════════════════════════════════════════════

def discipline_save_image(file, student_id, tag):
    """保存处分相关图片（H15：魔数校验 + uuid 文件名）"""
    if not file or not file.filename:
        return ''
    rel = _upload_image(file, f'discipline_{student_id}_{tag}')
    return rel or ''

@app.route('/discipline')
def discipline_list():
    sem_id = get_current_semester_id()
    q = Discipline.query
    if sem_id:
        q = q.filter_by(semester_id=sem_id)
    records = q.order_by(Discipline.incident_date.desc()).all()
    students = get_semester_students()
    return render_template('discipline.html', records=records, students=students, now=datetime.now())


@app.route('/discipline/add', methods=['POST'])
def discipline_add():
    student_id = request.form.get('student_id', type=int)
    if not student_id or not db.session.get(Student, student_id):
        flash('请选择学生')
        return redirect(url_for('discipline_list'))
    try:
        incident_date = date.fromisoformat(request.form['incident_date'])
    except Exception:
        incident_date = date.today()
    
    # 处理上传图片（支持多图）
    notif_files = request.files.getlist('image_notification')
    letter_files = request.files.getlist('image_letter')
    notif_paths = []
    for f in notif_files:
        p = discipline_save_image(f, student_id, 'notif')
        if p: notif_paths.append(p)
    letter_paths = []
    for f in letter_files:
        p = discipline_save_image(f, student_id, 'letter')
        if p: letter_paths.append(p)
    
    db.session.add(Discipline(
        student_id=student_id, incident_date=incident_date,
        location=request.form.get('location', ''),
        reason=request.form.get('reason', ''),
        punishment=request.form.get('punishment', ''),
        expiry_date=calc_expiry(incident_date),
        image_notification=json.dumps(notif_paths, ensure_ascii=False),
        image_letter=json.dumps(letter_paths, ensure_ascii=False),
        notes=request.form.get('notes', ''),
        semester_id=get_current_semester_id()
    ))
    db.session.commit()
    flash('处分记录已添加')
    return redirect(url_for('discipline_list'))


@app.route('/discipline/edit', methods=['POST'])
def discipline_edit_form():
    id = request.form.get('id', type=int)
    if not id:
        flash('参数错误')
        return redirect(url_for('discipline_list'))
    d = db.get_or_404(Discipline, id)
    try:
        d.incident_date = date.fromisoformat(request.form['incident_date'])
    except Exception:
        pass
    d.location = request.form.get('location', '')
    d.reason = request.form.get('reason', '')
    d.punishment = request.form.get('punishment', '')
    d.notes = request.form.get('notes', '')
    notif_files = request.files.getlist('image_notification')
    letter_files = request.files.getlist('image_letter')
    new_notif = [discipline_save_image(f, d.student_id, 'notif') for f in notif_files if f.filename]
    new_letter = [discipline_save_image(f, d.student_id, 'letter') for f in letter_files if f.filename]
    if new_notif:
        existing = json.loads(d.image_notification) if d.image_notification else []
        d.image_notification = json.dumps(existing + new_notif, ensure_ascii=False)
    if new_letter:
        existing = json.loads(d.image_letter) if d.image_letter else []
        d.image_letter = json.dumps(existing + new_letter, ensure_ascii=False)
    expiry = calc_expiry(d.incident_date)
    if expiry:
        d.expiry_date = expiry
    db.session.commit()
    flash('处分记录已更新')
    return redirect(url_for('discipline_list'))


@app.route('/discipline/<int:id>/delete', methods=['POST'])
def discipline_delete(id):
    d = db.get_or_404(Discipline, id)
    # v1.1.4：删除前清理处分图片物理文件（与 student_delete/semester_delete 一致，防磁盘孤儿）
    for key in ('image_notification', 'image_letter'):
        for p in json.loads(getattr(d, key) or '[]'):
            _safe_remove(os.path.join(BASE_DIR, 'static'), p)
    db.session.delete(d)
    db.session.commit()
    flash('处分记录已删除')
    return redirect(url_for('discipline_list'))


# ── 沟通记录（家访 / 家校沟通 / 学生谈话）──
# ══════════════════════════════════════════════

COMM_TYPE_LABELS = {'visit': '家访', 'home_school': '家校沟通', 'talk': '学生谈话'}
COMM_TYPE_ICONS = {'visit': 'fas fa-home', 'home_school': 'fas fa-handshake', 'talk': 'fas fa-comments'}
COMM_TYPE_COLORS = {'visit': 'primary', 'home_school': 'success', 'talk': 'warning'}


def communication_save_file(file, prefix):
    """保存沟通附件，返回 {name, path, kind}；非法文件返回 None（H15：图片走魔数校验+uuid）"""
    if not file or not file.filename:
        return None
    ext = _safe_upload_ext(file.filename, ALLOWED_COMM_EXTENSIONS)
    if not ext:
        return None
    if ext in ALLOWED_IMAGE_EXTENSIONS:
        # 图片：PIL 魔数校验 + uuid 文件名
        rel = _upload_image(file, f'comm_{prefix}')
        if not rel:
            return None
        name = rel.rsplit('/', 1)[-1]
        return {'name': file.filename or name, 'path': rel, 'kind': 'image'}
    name = f'comm_{prefix}_{uuid.uuid4().hex[:12]}.{ext}'
    path = os.path.join(UPLOAD_FOLDER, name)
    file.save(path)
    if ext in ALLOWED_AUDIO_EXTENSIONS:
        kind = 'audio'
    else:
        kind = 'other'
    return {'name': file.filename or name, 'path': f'uploads/{name}', 'kind': kind}


def communication_parse_attachments(attachments_json):
    """解析附件JSON，返回附件列表"""
    try:
        atts = json.loads(attachments_json or '[]')
        return atts if isinstance(atts, list) else []
    except Exception:
        return []


def communication_delete_files(attachments_json):
    """删除记录关联的附件物理文件（校验路径防穿越）"""
    real_upload = os.path.realpath(UPLOAD_FOLDER) + os.sep
    for a in communication_parse_attachments(attachments_json):
        try:
            rel = a.get('path', '')
            if not rel.startswith('uploads/'):
                continue
            p = os.path.realpath(os.path.join(BASE_DIR, 'static', rel))
            if not p.startswith(real_upload):
                continue
            if os.path.exists(p):
                os.remove(p)
        except Exception:
            pass


@app.route('/communication')
@login_required
def communication_list():
    comm_type = request.args.get('type', '')
    if comm_type not in COMM_TYPE_LABELS:
        comm_type = ''
    sem_id = get_current_semester_id()
    q = CommunicationRecord.query
    if sem_id:
        q = q.filter_by(semester_id=sem_id)
    if comm_type:
        q = q.filter_by(comm_type=comm_type)
    records = q.order_by(CommunicationRecord.comm_date.desc(), CommunicationRecord.id.desc()).all()
    students = [s for s in get_semester_students() if s.status != 'withdrawn']
    student_map = {s.id: s.name for s in students}
    parsed = [{'record': r, 'attachments': communication_parse_attachments(r.attachments)} for r in records]
    # 各板块计数（用于tab徽章）
    counts = {}
    base_q = CommunicationRecord.query
    if sem_id:
        base_q = base_q.filter_by(semester_id=sem_id)
    for r in base_q.all():
        counts[r.comm_type] = counts.get(r.comm_type, 0) + 1
    counts['all'] = len(counts) and sum(counts.values()) or 0
    return render_template('communication.html', records=parsed, students=students,
                           student_map=student_map, current_type=comm_type,
                           type_labels=COMM_TYPE_LABELS, type_icons=COMM_TYPE_ICONS,
                           type_colors=COMM_TYPE_COLORS, counts=counts, now=datetime.now())


@app.route('/communication/add', methods=['POST'])
@login_required
def communication_add():
    comm_type = request.form.get('comm_type', '')
    if comm_type not in COMM_TYPE_LABELS:
        flash('请选择沟通类型')
        return redirect(url_for('communication_list'))
    try:
        comm_date = date.fromisoformat(request.form.get('comm_date', ''))
    except Exception:
        comm_date = date.today()
    student_id = request.form.get('student_id', type=int)
    if student_id:
        stu = db.session.get(Student, student_id)
        cur_sem = get_current_semester_id()
        if not stu or (cur_sem and stu.semester_id != cur_sem):
            student_id = None  # 学生不存在或不属于当前学期 → 视为不指定

    attachments = []
    ts = datetime.now().strftime('%Y%m%d%H%M%S')
    for key, prefix in (('images', 'img'), ('audios', 'aud'), ('docs', 'doc')):
        for f in request.files.getlist(key):
            item = communication_save_file(f, f'{prefix}_{ts}')
            if item:
                attachments.append(item)

    rec = CommunicationRecord(
        comm_type=comm_type, student_id=student_id,
        title=request.form.get('title', '').strip(),
        content=request.form.get('content', '').strip(),
        comm_date=comm_date,
        location=request.form.get('location', '').strip(),
        # 家访专属字段
        visit_form=request.form.get('visit_form', '').strip(),
        visit_companion=request.form.get('visit_companion', '').strip(),
        visit_category=request.form.get('visit_category', '').strip(),
        visit_summary=request.form.get('visit_summary', '').strip(),
        visit_family_members=request.form.get('visit_family_members', '[]') or '[]',
        visit_parent_relation=request.form.get('visit_parent_relation', '').strip(),
        visit_atmosphere=request.form.get('visit_atmosphere', '').strip(),
        visit_living_together=request.form.get('visit_living_together', '').strip(),
        visit_generation_foster=request.form.get('visit_generation_foster', '').strip(),
        visit_physiology=request.form.get('visit_physiology', '').strip(),
        visit_psychology=request.form.get('visit_psychology', '').strip(),
        visit_study_attitude=request.form.get('visit_study_attitude', '').strip(),
        visit_study_habit=request.form.get('visit_study_habit', '').strip(),
        visit_academic_level=request.form.get('visit_academic_level', '').strip(),
        visit_strengths=request.form.get('visit_strengths', '').strip(),
        visit_problems=request.form.get('visit_problems', '').strip(),
        visit_parenting_style=request.form.get('visit_parenting_style', '').strip(),
        visit_parent_needs=request.form.get('visit_parent_needs', '').strip(),
        visit_teacher_advice=request.form.get('visit_teacher_advice', '').strip(),
        attachments=json.dumps(attachments, ensure_ascii=False),
        semester_id=get_current_semester_id()
    )
    db.session.add(rec)
    db.session.commit()
    flash(f'{COMM_TYPE_LABELS[comm_type]}记录已添加（附件 {len(attachments)} 个）')
    return redirect(url_for('communication_list', type=comm_type))


@app.route('/communication/<int:id>/delete', methods=['POST'])
@login_required
def communication_delete(id):
    rec = db.get_or_404(CommunicationRecord, id)
    communication_delete_files(rec.attachments)
    db.session.delete(rec)
    db.session.commit()
    flash('沟通记录已删除')
    return redirect(request.referrer or url_for('communication_list'))


# ── 家访导出（Word 信息收集表 + Excel 统计表，格式复刻学校模板）──

VISIT_RELATION_OPTIONS = ['婚内同居', '婚内分居', '离异', '再婚', '丧偶']
VISIT_ATMOSPHERE_OPTIONS = ['和睦', '一般', '欠和睦', '沉闷', '紧张']
VISIT_LOVE_OPTIONS = ['喜爱', '较喜爱', '一般', '不喜爱', '讨厌']


def _visit_checkline(value, options):
    """生成勾选文本：☑选中 ☐未选"""
    return ' '.join(('☑' if value == o else '☐') + o for o in options)


def _visit_parse_family(family_json):
    try:
        arr = json.loads(family_json or '[]')
        return arr if isinstance(arr, list) else []
    except Exception:
        return []


def _visit_student_of(rec, stu_map):
    return stu_map.get(rec.student_id)


# ─────────────────────────────────────────────────────────────
# 家访信息收集表 Word 精确复刻（逐 cell 对齐原模板：页面/表格/单元格段落格式/字号/合并结构）
# ─────────────────────────────────────────────────────────────

COL_TWIPS = [975, 758, 1304, 732, 1144, 284, 83, 720, 920, 246, 654, 1000, 600]  # 13列总宽9420
ROW_HEIGHTS = [640, 640, 660, 420, 480, 620, 600, 580, 620, 680,
               780, 760, 740, 740, 720, 720, 795, 795,
               795, 795, 795, 795, 795, 794, 795, 795, 795, 6205]

# 单元格段落格式预设 (line, rule, jc, sz)
_F_LBL23 = dict(line=300, rule='atLeast', jc='center', sz=23)     # 标签 居中 atLeast 11.5pt
_F_VAL23 = dict(line=300, rule='exact', jc='both', sz=23)         # 内容 两端 exact 11.5pt
_F_LBL23E = dict(line=300, rule='exact', jc='both', sz=23)        # 家访时间/班级 标签
_F_C23 = dict(line=300, rule='exact', jc='center', sz=23)         # 家访陪同人员 标签
_F_LBL21 = dict(line=280, rule='atLeast', jc='center', sz=21)     # 优点评估等标签 10.5pt
_F_VAL21 = dict(line=280, rule='exact', jc='both', sz=21)         # 优点评估等内容 10.5pt
_F_LBL21_300 = dict(line=300, rule='atLeast', jc='center', sz=21)  # 家长的教育方式 标签
_F_PSY = dict(line=320, rule='atLeast', jc='both', sz=23)         # 心理勾选项
_F_LEFT23 = dict(line=300, rule='atLeast', jc='left', sz=23)      # 重大疾病/心理疾病


def _visit_para(text, f, indL=0, nosp=False, bold=False):
    """构造 w:p 元素（pPr + 一个宋体 run）。nosp=True 时只保留 jc（无 spacing/ind）。"""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    p = OxmlElement('w:p')
    pPr = OxmlElement('w:pPr')
    if not nosp:
        sp = OxmlElement('w:spacing')
        sp.set(qn('w:before'), '0'); sp.set(qn('w:after'), '0')
        sp.set(qn('w:line'), str(f['line'])); sp.set(qn('w:lineRule'), f['rule'])
        pPr.append(sp)
        ind = OxmlElement('w:ind')
        ind.set(qn('w:left'), str(indL)); ind.set(qn('w:right'), '0')
        pPr.append(ind)
    j = OxmlElement('w:jc'); j.set(qn('w:val'), f['jc']); pPr.append(j)
    p.append(pPr)
    r = OxmlElement('w:r')
    rPr = OxmlElement('w:rPr')
    rf = OxmlElement('w:rFonts')
    for a in ('ascii', 'hAnsi', 'eastAsia', 'cs'):
        rf.set(qn('w:' + a), '宋体')
    rPr.append(rf)
    if bold:
        rPr.append(OxmlElement('w:b'))
        rPr.append(OxmlElement('w:bCs'))
    else:
        b = OxmlElement('w:b'); b.set(qn('w:val'), '0'); rPr.append(b)
    i = OxmlElement('w:i'); i.set(qn('w:val'), '0'); rPr.append(i)
    st = OxmlElement('w:strike'); st.set(qn('w:val'), '0'); rPr.append(st)
    color = OxmlElement('w:color'); color.set(qn('w:val'), '000000'); rPr.append(color)
    s = OxmlElement('w:sz'); s.set(qn('w:val'), str(f['sz'])); rPr.append(s)
    r.append(rPr)
    t = OxmlElement('w:t'); t.set(qn('xml:space'), 'preserve'); t.text = text
    r.append(t)
    p.append(r)
    return p


def _visit_empty_p():
    from docx.oxml import OxmlElement
    return OxmlElement('w:p')


def _visit_inject_photos(doc, rec):
    """佐证材料：把上传的照片嵌入表格最后一行内容格（2列并排，宽5.5cm）。
    无照片时保留原有文件名文字；音频/文档附件以文件名列出。"""
    from docx.shared import Cm, Pt
    from docx.oxml.ns import qn
    attachments = rec.get('attachments') or []
    images = [a for a in attachments if isinstance(a, dict) and a.get('kind') == 'image']
    others = [a for a in attachments if isinstance(a, dict) and a.get('kind') != 'image']
    try:
        tbl = doc.tables[-1]
        last_row = len(tbl.rows) - 1
        cell = tbl.cell(last_row, 1)  # 佐证材料内容格（gridSpan=12）
        # 保留第一个段落作为容器（w:tc 必须至少有一个 w:p），清空其余段落和 run
        paras = cell.paragraphs
        for p in paras[1:]:
            p._p.getparent().remove(p._p)
        first = paras[0]
        for r in list(first.runs):
            r._r.getparent().remove(r._r)
        if images:
            import math
            sub = cell.add_table(rows=math.ceil(len(images) / 2), cols=2)
            for i, img in enumerate(images):
                r, c = divmod(i, 2)
                p = sub.cell(r, c).paragraphs[0]
                p.alignment = 1  # center
                abs_path = img.get('abs_path', '')
                try:
                    if abs_path and os.path.exists(abs_path):
                        run = p.add_run()
                        run.add_picture(abs_path, width=Cm(5.5))
                    else:
                        p.add_run(f'[图片缺失] {img.get("name", "")}')
                except Exception:
                    p.add_run(f'[无法嵌入] {img.get("name", "")}')
        if others:
            run = first.add_run('；'.join(a.get('name', '') for a in others))
            run.font.size = Pt(10.5)
            run.font.name = '宋体'
            run._element.rPr.rFonts.set(qn('w:eastAsia'), '宋体')
    except Exception:
        pass


def _visit_cell(paras, w, span=None, vmerge=None):
    """构造 w:tc 元素。paras: list of w:p。"""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    tc = OxmlElement('w:tc')
    tcPr = OxmlElement('w:tcPr')
    tw = OxmlElement('w:tcW'); tw.set(qn('w:w'), str(w)); tw.set(qn('w:type'), 'dxa')
    tcPr.append(tw)
    if span:
        gs = OxmlElement('w:gridSpan'); gs.set(qn('w:val'), str(span)); tcPr.append(gs)
    if vmerge:
        vm = OxmlElement('w:vMerge')
        if vmerge == 'restart':
            vm.set(qn('w:val'), 'restart')
        tcPr.append(vm)
    va = OxmlElement('w:vAlign'); va.set(qn('w:val'), 'center'); tcPr.append(va)
    tc.append(tcPr)
    for p in paras:
        tc.append(p)
    return tc


def _visit_tr(cells, height):
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    tr = OxmlElement('w:tr')
    trPr = OxmlElement('w:trPr')
    th = OxmlElement('w:trHeight'); th.set(qn('w:val'), str(height)); th.set(qn('w:hRule'), 'atLeast')
    trPr.append(th)
    tr.append(trPr)
    for c in cells:
        tr.append(c)
    return tr


def _visit_sum_cols(c0, span):
    return sum(COL_TWIPS[c0:c0 + span])


def _visit_body_append(doc, element):
    from docx.oxml.ns import qn
    sectPr = doc.element.body.find(qn('w:sectPr'))
    sectPr.addprevious(element)


def _visit_page_break():
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    p = OxmlElement('w:p')
    r = OxmlElement('w:r')
    br = OxmlElement('w:br'); br.set(qn('w:type'), 'page')
    r.append(br)
    p.append(r)
    return p


def _visit_build_table(rec):
    """构造家访收集表 w:tbl 元素。rec: dict。"""
    fam = rec.get('family') or []
    data_rows = max(5, len(fam))

    # 行高：前10行固定，多余家庭成员行高600插在第10行(索引9)之后
    heights = ROW_HEIGHTS[:10] + [600] * (data_rows - 5) + ROW_HEIGHTS[10:]

    def cell(paras, c0, span=1, vmerge=None, zero=False):
        w = 0 if zero else _visit_sum_cols(c0, span)
        return _visit_cell(paras, w, span if span > 1 else None, vmerge)

    def P(text, f, indL=0, nosp=False):
        return _visit_para(text, f, indL=indL, nosp=nosp)

    def V(text, f=_F_VAL23):
        """内容单元格：有值填值，无值填空格占位（对齐模板空白格）"""
        return P(text if text not in (None, '') else ' ', f)

    rows = []

    # ── R0 学生姓名 / 班级 ──
    rows.append(_visit_tr([
        cell([P('学生姓名', _F_LBL23)], 0),
        cell([V(rec.get('student_name'), _F_LBL23)], 1, 3),
        cell([P('班级', _F_LBL23E)], 4, 3),
        cell([V(rec.get('class_name'), _F_VAL23)], 7, 6),
    ], heights[0]))

    # ── R1 家访时间 / 陪同人员 ──
    rows.append(_visit_tr([
        cell([P('家访时间', _F_LBL23E)], 0),
        cell([V(rec.get('visit_time'), _F_VAL23)], 1, 3),
        cell([P('家访陪同人员', _F_C23)], 4, 3),
        cell([V(rec.get('companion'), _F_VAL23)], 7, 6),
    ], heights[1]))

    # ── R2 家庭住址 / 家访形式 ──
    rows.append(_visit_tr([
        cell([P('家庭住址', _F_LBL23)], 0),
        cell([V(rec.get('address'), _F_VAL23)], 1, 6),
        cell([P('家访形式', _F_LBL23)], 7, 2),
        cell([V(rec.get('visit_form'), _F_VAL23)], 9, 4),
    ], heights[2]))

    # ── R3 家庭成员表头1（col0-4 竖合并至表头2）──
    rows.append(_visit_tr([
        cell([P('家庭成员', _F_LBL23)], 0, 1, 'restart'),
        cell([P('关系', _F_LBL23)], 1, 1, 'restart'),
        cell([P('姓名', _F_LBL23)], 2, 1, 'restart'),
        cell([P('年龄', _F_LBL23)], 3, 1, 'restart'),
        cell([P('职业', _F_LBL23)], 4, 3, 'restart'),
        cell([P('学生对他(她)的喜爱度', _F_LBL23)], 7, 5),
        cell([P(' ', _F_VAL23)], 12),
    ], heights[3]))

    # ── R4 家庭成员表头2（喜爱度细分）──
    rows.append(_visit_tr([
        cell([_visit_empty_p()], 0, 1, 'continue'),
        cell([_visit_empty_p()], 1, 1, 'continue'),
        cell([_visit_empty_p()], 2, 1, 'continue'),
        cell([_visit_empty_p()], 3, 1, 'continue'),
        cell([_visit_empty_p()], 4, 3, 'continue'),
        cell([P('喜爱', _F_LBL23)], 7),
        cell([P('较喜爱', _F_LBL23)], 8),
        cell([P('一般', _F_LBL23)], 9, 2),
        cell([P('不喜爱', _F_LBL23)], 11),
        cell([P('讨厌', _F_LBL23)], 12),
    ], heights[4]))

    # ── R5.. 家庭成员数据行 ──
    love_cols = [(7, '喜爱'), (8, '较喜爱'), (9, '一般'), (11, '不喜爱'), (12, '讨厌')]
    for i in range(data_rows):
        m = fam[i] if i < len(fam) and isinstance(fam[i], dict) else {}
        love = m.get('love', '')
        cells = [cell([_visit_empty_p()], 0, 1, 'continue')]
        cells.append(cell([V(m.get('relation'))], 1))
        cells.append(cell([V(m.get('name'))], 2))
        cells.append(cell([V(m.get('age'))], 3))
        cells.append(cell([V(m.get('occupation'))], 4, 3))
        for cidx, lname in love_cols:
            mark = '√' if love == lname else ''
            if cidx == 9:
                cells.append(cell([V(mark)], cidx, 2))
            else:
                cells.append(cell([V(mark)], cidx))
        rows.append(_visit_tr(cells, heights[5 + i]))

    r = 5 + data_rows  # 当前行索引

    # ── 父母关系 ──
    rows.append(_visit_tr([
        cell([P('父母关系', _F_LBL23)], 0),
        cell([P(_visit_checkline(rec.get('parent_relation'), VISIT_RELATION_OPTIONS), _F_LBL23)], 1, 12),
    ], heights[r]))

    # ── 家庭气氛 ──
    rows.append(_visit_tr([
        cell([P('家庭气氛', _F_LBL23)], 0),
        cell([P(_visit_checkline(rec.get('atmosphere'), VISIT_ATMOSPHERE_OPTIONS), _F_LBL23)], 1, 12),
    ], heights[r + 1]))

    # ── 家庭抚养 ──
    live_mark = '☑' if rec.get('living_together') == '是' else '☐'
    foster_mark = '☑' if rec.get('generation_foster') == '是' else '☐'
    rows.append(_visit_tr([
        cell([P('家庭抚养', _F_LBL23)], 0),
        cell([P(f'孩子出生到现在是否和父母生活在一起? {live_mark}是 ☐否孩子', _F_LBL23)], 1, 5),
        cell([P(f'是否隔代抚养? {foster_mark}是 ☐否', _F_LBL23)], 6, 7),
    ], heights[r + 2]))

    r += 3  # 疾病史起始行

    # ── 疾病史 R+0 生理方面 ──
    rows.append(_visit_tr([
        cell([P('疾病史', _F_LBL23)], 0, 1, 'restart'),
        cell([P('生理方面', _F_LBL23)], 1, 12),
    ], heights[r]))

    # ── 疾病史 R+1 生理内容 ──
    phys = rec.get('physiology') or ''
    phys_ok = ('健康' in phys) or (not phys)
    phys_mark = '☑' if phys_ok else '☐'
    disease = phys if phys and '健康' not in phys else ''
    rows.append(_visit_tr([
        cell([_visit_empty_p()], 0, 1, 'continue'),
        cell([P(f'{phys_mark}身体健康，', _F_LBL23, nosp=True), P('无相关疾病', _F_LBL23, nosp=True)], 1, 2),
        cell([P(f'重大疾病：{disease}', _F_LEFT23)], 3, 10),
    ], heights[r + 1]))

    # ── 疾病史 R+2 心理方面 ──
    rows.append(_visit_tr([
        cell([_visit_empty_p()], 0, 1, 'continue'),
        cell([P('心理方面', _F_C23), P(' ', _F_VAL23)], 1, 12),
    ], heights[r + 2]))

    # ── 疾病史 R+3 心理内容 ──
    psych = rec.get('psychology') or ''
    psych_ok = ('健康' in psych) or (not psych)
    pm = '☑' if psych_ok else '☐'

    def mark(key):
        return '☑' if key in psych else '☐'

    rows.append(_visit_tr([
        cell([_visit_empty_p()], 0, 1, 'continue'),
        cell([P(f'{pm}心理健康，无相关疾病', _F_LBL23)], 1, 2),
        cell([P(f'{mark("情绪状态")}情绪状态', _F_PSY, indL=420), P('(孩子是否有较大的情绪起伏等', _F_PSY, indL=160)], 3, 2),
        cell([P(f'{mark("行为表现")}行为表现', _F_PSY, indL=420), P('(孩子是否有自我伤害等行为)现象)', _F_PSY, indL=160)], 5, 5),
        cell([P(f'{mark("语言表现")}语言表现', _F_PSY, indL=420), P('(孩子是否说过“生活无趣”之类的话?)', _F_PSY, indL=160)], 10, 3),
    ], heights[r + 3]))

    # ── 疾病史 R+4 心理疾病 ──
    psych_disease = psych if (psych and '健康' not in psych) else ''
    rows.append(_visit_tr([
        cell([_visit_empty_p()], 0, 1, 'continue'),
        cell([P('心理疾病：', _F_LBL23)], 1, 2),
        cell([P(psych_disease if psych_disease else ' ', _F_LEFT23)], 3, 10),
    ], heights[r + 4]))

    r += 5  # 学习情况起始行

    # ── 学习情况（col0 竖合并3行）──
    rows.append(_visit_tr([
        cell([P('学习情况', _F_LBL23), _visit_empty_p()], 0, 1, 'restart'),
        cell([P('学习态度', _F_LBL23)], 1, 2),
        cell([V(rec.get('study_attitude'))], 3, 10),
    ], heights[r]))
    rows.append(_visit_tr([
        cell([_visit_empty_p()], 0, 1, 'continue'),
        cell([P('学习习惯', _F_LBL23)], 1, 2),
        cell([V(rec.get('study_habit'))], 3, 10),
    ], heights[r + 1]))
    rows.append(_visit_tr([
        cell([_visit_empty_p()], 0, 1, 'continue'),
        cell([P('近期学业水平', _F_LBL23), P('情况', _F_LBL23)], 1, 2),
        cell([V(rec.get('academic_level'))], 3, 10),
    ], heights[r + 2]))

    r += 3  # 评估区起始行

    # ── 优点评估（sz21）──
    rows.append(_visit_tr([
        cell([P('优点评估', _F_LBL21)], 0),
        cell([V(rec.get('strengths'), _F_VAL21)], 1, 12),
    ], heights[r]))
    # ── 问题评估（tcW=0，与原模板一致）──
    rows.append(_visit_tr([
        cell([P('问题评估', _F_LBL21)], 0, 1, None, zero=True),
        cell([V(rec.get('problems'), _F_VAL21)], 1, 12, None, zero=True),
    ], heights[r + 1]))
    # ── 家长的教育方式（两段，line=300）──
    rows.append(_visit_tr([
        cell([P('家长的教', _F_LBL21_300), P('育方式', _F_LBL21_300)], 0, 1, None, zero=True),
        cell([V(rec.get('parenting_style'), _F_VAL21)], 1, 12, None, zero=True),
    ], heights[r + 2]))
    # ── 家长的需求和建议 ──
    rows.append(_visit_tr([
        cell([P('家长的需求和建议', _F_LBL21)], 0, 1, None, zero=True),
        cell([V(rec.get('parent_needs'), _F_VAL21)], 1, 12, None, zero=True),
    ], heights[r + 3]))
    # ── 教师对家长的建议 ──
    rows.append(_visit_tr([
        cell([P('教师对家长的建议', _F_LBL21)], 0, 1, None, zero=True),
        cell([V(rec.get('teacher_advice'), _F_VAL21)], 1, 12, None, zero=True),
    ], heights[r + 4]))
    # ── 备注 ──
    rows.append(_visit_tr([
        cell([P('备注', _F_LBL21)], 0, 1, None, zero=True),
        cell([V(rec.get('note'), _F_VAL21)], 1, 12, None, zero=True),
    ], heights[r + 5]))
    # ── 佐证材料 ──
    att_line = '；'.join(a.get('name', '') for a in (rec.get('attachments') or []) if isinstance(a, dict))
    rows.append(_visit_tr([
        cell([P('佐证材料', _F_LBL21)], 0, 1, None, zero=True),
        cell([V(att_line, _F_VAL21)], 1, 12, None, zero=True),
    ], heights[r + 6]))

    # ── 组装 tbl ──
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    tbl = OxmlElement('w:tbl')
    tblPr = OxmlElement('w:tblPr')
    ts = OxmlElement('w:tblStyle'); ts.set(qn('w:val'), '2'); tblPr.append(ts)
    tw = OxmlElement('w:tblW'); tw.set(qn('w:w'), '9420'); tw.set(qn('w:type'), 'dxa'); tblPr.append(tw)
    jc = OxmlElement('w:jc'); jc.set(qn('w:val'), 'center'); tblPr.append(jc)
    borders = OxmlElement('w:tblBorders')
    for edge in ('top', 'left', 'bottom', 'right', 'insideH', 'insideV'):
        e = OxmlElement('w:' + edge)
        e.set(qn('w:val'), 'single'); e.set(qn('w:color'), 'auto')
        e.set(qn('w:sz'), '2'); e.set(qn('w:space'), '0')
        borders.append(e)
    tblPr.append(borders)
    layout = OxmlElement('w:tblLayout'); layout.set(qn('w:type'), 'fixed'); tblPr.append(layout)
    mar = OxmlElement('w:tblCellMar')
    for edge in ('top', 'left', 'bottom', 'right'):
        e = OxmlElement('w:' + edge); e.set(qn('w:w'), '0'); e.set(qn('w:type'), 'dxa')
        mar.append(e)
    tblPr.append(mar)
    tbl.append(tblPr)

    grid = OxmlElement('w:tblGrid')
    for w in COL_TWIPS:
        gc = OxmlElement('w:gridCol'); gc.set(qn('w:w'), str(w)); grid.append(gc)
    tbl.append(grid)

    for tr in rows:
        tbl.append(tr)

    return tbl


def build_visit_docx(records):
    """records: list of dict。返回 Document（纯函数，无 Flask/ORM 依赖）。"""
    try:
        from docx import Document
        from docx.shared import Pt, Twips
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn
    except ImportError:
        raise ValueError('缺少 python-docx 组件：请先 pip install python-docx')

    doc = Document()
    # 页面设置（与原模板 sectPr 一致：A4，边距 top/bottom 1440，left/right 1800）
    sec = doc.sections[0]
    sec.page_width = Twips(11906)
    sec.page_height = Twips(16838)
    sec.top_margin = Twips(1440)
    sec.bottom_margin = Twips(1440)
    sec.left_margin = Twips(1800)
    sec.right_margin = Twips(1800)
    sec.header_distance = Twips(851)
    sec.footer_distance = Twips(992)
    sectPr = sec._sectPr
    old = sectPr.find(qn('w:docGrid'))
    if old is not None:
        sectPr.remove(old)
    dg = OxmlElement('w:docGrid')
    dg.set(qn('w:type'), 'lines'); dg.set(qn('w:linePitch'), '312'); dg.set(qn('w:charSpace'), '0')
    sectPr.append(dg)

    normal = doc.styles['Normal']
    normal.font.size = Pt(10.5)

    for ri, rec in enumerate(records):
        if ri > 0:
            _visit_body_append(doc, _visit_page_break())
        _visit_body_append(doc, _visit_para('附件2：', dict(line=580, rule='atLeast', jc='left', sz=28), bold=True))
        _visit_body_append(doc, _visit_para('榆中师范学校家访信息收集表', dict(line=580, rule='atLeast', jc='center', sz=42), bold=True))
        _visit_body_append(doc, _visit_build_table(rec))
        _visit_inject_photos(doc, rec)
        _visit_body_append(doc, _visit_empty_p())

    return doc


@app.route('/communication/export/visit-docx')
@login_required
def communication_export_visit_docx():
    """导出家访信息收集表（Word，逐 cell 复刻学校原模板）"""
    import io

    sem_id = get_current_semester_id()
    q = CommunicationRecord.query.filter_by(comm_type='visit')
    if sem_id:
        q = q.filter_by(semester_id=sem_id)
    records = q.order_by(CommunicationRecord.comm_date.desc(), CommunicationRecord.id.desc()).all()
    if not records:
        flash('当前学期暂无家访记录，无法导出')
        return redirect(url_for('communication_list', type='visit'))
    students = [s for s in get_semester_students() if s.status != 'withdrawn']
    stu_map = {s.id: s for s in students}

    data = []
    for rec in records:
        stu = stu_map.get(rec.student_id)
        data.append({
            'student_name': stu.name if stu else '',
            'class_name': stu.class_name if stu else '',
            'visit_time': rec.comm_date.strftime('%Y年%m月%d日') if rec.comm_date else '',
            'companion': rec.visit_companion or '',
            'address': rec.location or '',
            'visit_form': rec.visit_form or '',
            'family': _visit_parse_family(rec.visit_family_members),
            'parent_relation': rec.visit_parent_relation or '',
            'atmosphere': rec.visit_atmosphere or '',
            'living_together': rec.visit_living_together or '',
            'generation_foster': rec.visit_generation_foster or '',
            'physiology': rec.visit_physiology or '',
            'psychology': rec.visit_psychology or '',
            'study_attitude': rec.visit_study_attitude or '',
            'study_habit': rec.visit_study_habit or '',
            'academic_level': rec.visit_academic_level or '',
            'strengths': rec.visit_strengths or '',
            'problems': rec.visit_problems or '',
            'parenting_style': rec.visit_parenting_style or '',
            'parent_needs': rec.visit_parent_needs or '',
            'teacher_advice': rec.visit_teacher_advice or '',
            'note': rec.content or '',
            'attachments': [dict(a, abs_path=os.path.join(BASE_DIR, 'static', a.get('path', '')))
                             for a in communication_parse_attachments(rec.attachments)],
        })
    try:
        doc = build_visit_docx(data)
    except ValueError as e:
        flash(str(e))
        return redirect(url_for('communication_list', type='visit'))
    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)
    fname = f'家访信息收集表_{date.today().strftime("%Y%m%d")}.docx'
    return send_file(buf, as_attachment=True, download_name=fname,
                     mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document')



@app.route('/communication/export/visit-xlsx')
@login_required
def communication_export_visit_xlsx():
    """导出大家访情况统计表（Excel，格式复刻学校模板）"""
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, Border, Side
    import io

    sem_id = get_current_semester_id()
    q = CommunicationRecord.query.filter_by(comm_type='visit')
    if sem_id:
        q = q.filter_by(semester_id=sem_id)
    records = q.order_by(CommunicationRecord.comm_date.desc(), CommunicationRecord.id.desc()).all()
    if not records:
        flash('当前学期暂无家访记录，无法导出')
        return redirect(url_for('communication_list', type='visit'))
    students = [s for s in get_semester_students() if s.status != 'withdrawn']
    stu_map = {s.id: s for s in students}

    wb = Workbook()
    ws = wb.active
    ws.title = '家访统计'

    thin = Side(style='thin', color='000000')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal='center', vertical='center', wrap_text=True)
    left_wrap = Alignment(horizontal='left', vertical='center', wrap_text=True)

    year = date.today().year
    # 班级/班主任/电话
    class_name = ''
    for rec in records:
        stu = _visit_student_of(rec, stu_map)
        if stu and stu.class_name:
            class_name = stu.class_name
            break
    teacher = session.get('username', '')
    phone = ''

    # 标题（A1:J1）
    ws.merge_cells('A1:J1')
    ws['A1'] = f'{year}年榆中师范学校秋季学期开学大家访情况统计表'
    ws['A1'].font = Font(name='宋体', size=16, bold=True)
    ws['A1'].alignment = center
    ws.row_dimensions[1].height = 30

    # 第二行：班级/班主任/联系电话
    ws.merge_cells('A2:C2'); ws['A2'] = f'班级：{class_name}'
    ws.merge_cells('E2:G2'); ws['E2'] = f'班主任：{teacher}'
    ws.merge_cells('I2:J2'); ws['I2'] = f'联系电话：{phone}'
    for c in ('A2', 'E2', 'I2'):
        ws[c].font = Font(name='宋体', size=12)
        ws[c].alignment = Alignment(horizontal='left', vertical='center')
    ws.row_dimensions[2].height = 37

    # 表头（第3行）
    headers = ['序号', '学校', '班级', '国网学籍号', '学生\n姓名', '学生\n性别', '学生\n年龄',
               '家访形式（电话、网络、入户）', '类型\n（如：留守儿童/经济困难/\n学业问题/心理困境等）',
               '学生情况\n（客观陈述，50字以内）']
    for ci, h in enumerate(headers, 1):
        cell = ws.cell(row=3, column=ci, value=h)
        cell.font = Font(name='宋体', size=11, bold=True)
        cell.alignment = center
        cell.border = border
    ws.row_dimensions[3].height = 40

    # 数据行
    for ri, rec in enumerate(records):
        r = 4 + ri
        stu = _visit_student_of(rec, stu_map)
        age = ''
        if stu and stu.id_card and len(stu.id_card) >= 18:
            try:
                birth = stu.id_card[6:14]
                age = str(date.today().year - int(birth[:4]))
            except Exception:
                age = ''
        row_vals = [
            ri + 1,
            '榆中师范学校',
            stu.class_name if stu else '',
            stu.student_id if stu else '',
            stu.name if stu else '',
            stu.gender if stu else '',
            age,
            rec.visit_form or '',
            rec.visit_category or '',
            (rec.visit_summary or '')[:50],
        ]
        for ci, v in enumerate(row_vals, 1):
            cell = ws.cell(row=r, column=ci, value=v)
            cell.font = Font(name='宋体', size=11)
            cell.alignment = left_wrap if ci == 10 else center
            cell.border = border
        ws.row_dimensions[r].height = 42

    # 列宽（复刻模板）
    col_widths = {'A': 5.4, 'B': 27.1, 'C': 11.5, 'D': 21.5, 'E': 9.6, 'F': 9.6, 'G': 9.6,
                  'H': 15.8, 'I': 22.6, 'J': 35.8}
    for col, w in col_widths.items():
        ws.column_dimensions[col].width = w

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    fname = f'大家访情况统计表_{date.today().strftime("%Y%m%d")}.xlsx'
    return send_file(buf, as_attachment=True, download_name=fname,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@app.route('/export/discipline')
def export_discipline():
    fmt = request.args.get('format', 'excel')
    filter_student = request.args.get('student', '').strip()
    filter_start = request.args.get('start', '')
    filter_end = request.args.get('end', '')
    
    query = Discipline.query
    _sem_id = get_current_semester_id()
    if _sem_id:  # H10：导出限定当前学期，防混入其他学期
        query = query.filter_by(semester_id=_sem_id)
    if filter_start:
        try: query = query.filter(Discipline.incident_date >= date.fromisoformat(filter_start))
        except Exception: pass
    if filter_end:
        try: query = query.filter(Discipline.incident_date <= date.fromisoformat(filter_end))
        except Exception: pass
    if filter_student:
        qs = Student.query.filter(Student.name.contains(filter_student))
        qs = qs.filter_by(semester_id=get_current_semester_id())
        students = qs.all()
        if students:
            query = query.filter(Discipline.student_id.in_([s.id for s in students]))
    
    records = query.order_by(Discipline.incident_date.desc()).all()
    
    if fmt == 'pdf':
        return _export_discipline_pdf(records)
    else:
        return _export_discipline_excel(records)


def _export_discipline_pdf(records):
    """处分PDF导出（含图片，每页最多2张）"""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import (SimpleDocTemplate, Paragraph, Spacer, Image as RLImage,
                                    PageBreak, Table, TableStyle)
    from reportlab.lib import colors
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    
    chinese_font = 'Helvetica'
    for fp in ['/System/Library/Fonts/PingFang.ttc', '/System/Library/Fonts/STHeiti Light.ttc']:
        if os.path.exists(fp):
            try:
                pdfmetrics.registerFont(TTFont('CnFont', fp)); chinese_font = 'CnFont'; break
            except Exception: continue
    
    output = io.BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4,
                           topMargin=15*mm, bottomMargin=15*mm,
                           leftMargin=15*mm, rightMargin=15*mm)
    style = ParagraphStyle('N', fontName=chinese_font, fontSize=10, leading=14)
    
    elements = []
    for r in records:
        elements.append(Paragraph(
            f'<b>{r.student.name}</b> {r.incident_date} | {r.location or "-"}<br/>'
            f'事由：{r.reason}<br/>处分：{r.punishment} | 到期：{r.expiry_date or "无"}',
            style))
        elements.append(Spacer(1, 6))
        
        # 显示通知照片
        if r.image_notification:
            imgs = json.loads(r.image_notification)
            for img_path in imgs[:2]:  # 每页最多2张
                full = os.path.join(BASE_DIR, 'static', img_path)
                if os.path.exists(full):
                    try:
                        elements.append(RLImage(full, width=400, height=300, kind='proportional'))
                        elements.append(Spacer(1, 4))
                    except Exception:
                        elements.append(Paragraph(f'[图片]', style))
        # 显示告知书照片
        if r.image_letter:
            imgs = json.loads(r.image_letter)
            for img_path in imgs[:2]:
                full = os.path.join(BASE_DIR, 'static', img_path)
                if os.path.exists(full):
                    try:
                        elements.append(RLImage(full, width=400, height=300, kind='proportional'))
                        elements.append(Spacer(1, 4))
                    except Exception:
                        elements.append(Paragraph(f'[图片]', style))
        elements.append(PageBreak())
    
    doc.build(elements)
    output.seek(0)
    return send_file(output, mimetype='application/pdf', as_attachment=True,
                    download_name=f'处分记录_{date.today().isoformat()}.pdf')


def _export_discipline_excel(records):
    """处分Excel导出（含嵌入图片）"""
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image as XLImage
    from openpyxl.styles import Font, Alignment, Border, Side
    
    wb = Workbook()
    ws = wb.active
    ws.title = '处分记录'
    
    headers = ['姓名', '性别', '日期', '地点', '事由', '处分', '到期日', '备注']
    hf = Font(bold=True, size=11)
    thin = Border(left=Side('thin'), right=Side('thin'), top=Side('thin'), bottom=Side('thin'))
    align = Alignment(horizontal='center', vertical='center', wrap_text=True)
    
    for ci, h in enumerate(headers, 1):
        c = ws.cell(row=1, column=ci, value=h)
        c.font = hf; c.border = thin; c.alignment = align
    
    for ri, r in enumerate(records, 2):
        ws.cell(row=ri, column=1, value=r.student.name).border = thin
        ws.cell(row=ri, column=2, value=r.student.gender or '').border = thin
        ws.cell(row=ri, column=3, value=str(r.incident_date)).border = thin
        ws.cell(row=ri, column=4, value=r.location or '').border = thin
        ws.cell(row=ri, column=5, value=r.reason).border = thin
        ws.cell(row=ri, column=6, value=r.punishment).border = thin
        ws.cell(row=ri, column=7, value=str(r.expiry_date or '')).border = thin
        ws.cell(row=ri, column=8, value=r.notes or '').border = thin
        
        row_imgs = []
        if r.image_notification:
            row_imgs.extend(json.loads(r.image_notification))
        if r.image_letter:
            row_imgs.extend(json.loads(r.image_letter))
        
        col = 9
        for img_path in row_imgs:
            full = os.path.join(BASE_DIR, 'static', img_path)
            if os.path.exists(full):
                try:
                    img = XLImage(full)
                    aspect = img.width / img.height if img.height else 1
                    img.width = min(300, img.width)
                    img.height = img.width / aspect
                    ws.add_image(img, f'{chr(64+col)}{ri}')
                    ws.column_dimensions[chr(64+col)].width = max(20, img.width * 0.15)
                    col += 1
                except Exception:
                    pass
        ws.row_dimensions[ri].height = max(80, 150)
    
    for ci, w in enumerate([12, 8, 12, 14, 30, 12, 12, 20], 1):
        ws.column_dimensions[chr(64 + ci)].width = w
    
    buf = io.BytesIO(); wb.save(buf); buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f'处分记录_{date.today().isoformat()}.xlsx')


# ── 考勤管理 ──

@app.route('/attendance', methods=['GET', 'POST'])
def attendance():
    students = [s for s in get_semester_students() if s.status != 'withdrawn']
    today = date.today()
    query_date_str = request.args.get('date', today.isoformat())

    try:
        query_date = date.fromisoformat(query_date_str)
    except ValueError:
        query_date = today

    if request.method == 'POST':
        form_date_str = request.form.get('date', query_date_str)
        try:
            form_date = date.fromisoformat(form_date_str)
        except ValueError:
            form_date = today

        try:
            for s in students:
                status = request.form.get(f'status_{s.id}', 'present')
                reason = request.form.get(f'reason_{s.id}', '')
                image_file = request.files.get(f'image_{s.id}')
                
                row_period = int(request.form.get(f'period_sum_{s.id}', 2047))
                row_period = max(0, min(2047, row_period))

                # 每人每天一条记录，按日期查找（必须带学期，防跨学期污染）
                existing = Attendance.query.filter_by(
                    student_id=s.id, date=form_date,
                    semester_id=get_current_semester_id()
                ).first()

                if existing:
                    existing.status = status
                    existing.reason = reason
                    existing.period = row_period
                    existing.semester_id = get_current_semester_id()
                    if image_file and image_file.filename:
                        rel = _upload_image(image_file, f'att_{s.id}_{form_date_str.replace("-","")}_{row_period}')
                        if rel:
                            existing.image_path = rel
                else:
                    image_path = ''
                    if image_file and image_file.filename:
                        rel = _upload_image(image_file, f'att_{s.id}_{form_date_str.replace("-","")}_{row_period}')
                        if rel:
                            image_path = rel
                    db.session.add(Attendance(
                        student_id=s.id, date=form_date, status=status,
                        reason=reason, period=row_period,
                        image_path=image_path,
                        semester_id=get_current_semester_id()
                    ))
            db.session.commit()
            flash(f'{form_date_str} 考勤已保存')
            return redirect(url_for('attendance', date=form_date_str))
        except Exception:
            db.session.rollback()
            flash('考勤保存失败，请重试')
            return redirect(url_for('attendance', date=form_date_str))

    # GET: 加载该日期的所有记录
    sem_id = get_current_semester_id()
    records = Attendance.query.filter_by(date=query_date).all()
    if sem_id:
        records = [r for r in records if r.semester_id == sem_id]
    existing_map = {r.student_id: r for r in records}
    return render_template('attendance.html', students=students, records=records,
                          existing_map=existing_map, query_date=query_date_str)


@app.route('/attendance/stats')
def attendance_stats():
    sem_id = get_current_semester_id()
    students = [s for s in get_semester_students() if s.status != 'withdrawn']
    stats_data = []
    for s in students:
        q = Attendance.query.filter_by(student_id=s.id)
        if sem_id:
            q = q.filter_by(semester_id=sem_id)
        records = q.all()
        sick_hours = sum(popcount(r.period) for r in records if r.status == 'sick')
        personal_hours = sum(popcount(r.period) for r in records if r.status == 'personal')
        truant_hours = sum(popcount(r.period) for r in records if r.status == 'truant')
        late_count = sum(1 for r in records if r.status == 'late')
        total_absent = sick_hours + personal_hours + truant_hours
        stats_data.append({
            'student': s,
            'sick_hours': sick_hours,
            'personal_hours': personal_hours,
            'truant_hours': truant_hours,
            'late_count': late_count,
            'total_absent': total_absent,
        })
    
    # 最近15天每日缺勤统计（用于图表）
    today = date.today()
    chart_dates = []
    chart_truant = []
    chart_sick = []
    chart_personal = []
    for i in range(14, -1, -1):
        d = today - timedelta(days=i)
        chart_dates.append(d.strftime('%m-%d'))
        day_records = Attendance.query.filter_by(date=d).all()
        if sem_id:
            day_records = [r for r in day_records if r.semester_id == sem_id]
        chart_truant.append(sum(popcount(r.period) for r in day_records if r.status == 'truant'))
        chart_sick.append(sum(popcount(r.period) for r in day_records if r.status == 'sick'))
        chart_personal.append(sum(popcount(r.period) for r in day_records if r.status == 'personal'))
    
    total_students = len([s for s in get_semester_students() if s.status != 'withdrawn'])
    
    return render_template('attendance_stats.html',
                          students=stats_data,
                          warn_hours=TRUANCY_WARN_HOURS,
                          chart_dates=chart_dates, chart_truant=chart_truant,
                          chart_sick=chart_sick, chart_personal=chart_personal,
                          total_students=total_students)


def _is_spring_semester(sem):
    """判断春季学期（第2学期）：优先看名称，名称无法识别时按开学月份（1-6月=春季）"""
    name = sem.name or ''
    return '第2学期' in name or ('第1学期' not in name and sem.start_date.month <= 6)


def _week_label(monday, sunday, semesters):
    """考勤周视图周标签：
    周与某学期时间重叠 → 该学期第N周（开学那周=第1周）；
    不在任何学期内 → 按最近的前一个学期判断假期（第1学期后=寒假/前=暑假，第2学期反之）
    """
    if not semesters:
        return f'第{monday.isocalendar()[1]}周'  # 无学期：ISO 周兜底
    for sem in semesters:  # 按 start_date 升序，取第一个与当前周重叠的学期
        if sunday >= sem.start_date and monday <= sem.end_date:
            sem_monday = sem.start_date - timedelta(days=sem.start_date.weekday())
            return f'第{(monday - sem_monday).days // 7 + 1}周'
    prev = None
    for sem in semesters:
        if sem.end_date < monday:
            prev = sem
    if prev:
        return '暑假' if _is_spring_semester(prev) else '寒假'
    # 在所有学期之前：由第一个学期决定
    return '寒假' if _is_spring_semester(semesters[0]) else '暑假'


@app.route('/attendance/weekly')
def attendance_weekly():
    today = date.today()
    week_offset = request.args.get('offset', 0, type=int)
    monday = today - timedelta(days=today.weekday()) + timedelta(weeks=week_offset)
    sunday = monday + timedelta(days=6)
    sem_id = get_current_semester_id()

    # 周标签：基于全部学期匹配（不只看当前选中的学期）
    semesters = Semester.query.order_by(Semester.start_date).all()
    week_label = _week_label(monday, sunday, semesters)

    week_dates = [monday + timedelta(days=i) for i in range(7)]
    week_names = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']
    
    students = [s for s in get_semester_students() if s.status != 'withdrawn']
    week_data = []
    for s in students:
        day_records = {}
        for d in week_dates:
            r = Attendance.query.filter_by(student_id=s.id, date=d).first()
            if r and sem_id and r.semester_id != sem_id:
                r = None
            day_records[d.isoformat()] = r
        week_data.append({'student': s, 'records': day_records})
    
    return render_template('attendance_weekly.html', students=week_data,
                          week_dates=week_dates, week_names=week_names,
                          monday=monday, sunday=sunday, week_offset=week_offset,
                          week_label=week_label)

# ══════════════════════════════════════════════
# 违纪记录
# ══════════════════════════════════════════════

@app.route('/violation')
@login_required
def violation_list():
    sem_id = get_current_semester_id()
    q = ViolationRecord.query
    if sem_id: q = q.filter_by(semester_id=sem_id)
    records = q.order_by(ViolationRecord.date.desc()).all()
    students = Student.query.order_by(Student.name).all()
    if sem_id: students = [s for s in students if s.semester_id == sem_id]
    days_dist = {}
    for r in records: days_dist[r.reflection_days] = days_dist.get(r.reflection_days, 0) + 1
    return render_template('violation.html', records=records, students=students, stats={'total':len(records),'days_dist':days_dist})

@app.route('/violation/add', methods=['POST'])
@login_required
def violation_add():
    sid = request.form.get('student_id', type=int)
    # v1.1.4：校验学生存在且属于当前学期（防 NOT NULL 500 与跨学期写入）
    sem_id = get_current_semester_id()
    stu = db.session.get(Student, sid) if sid else None
    if not stu or (sem_id and stu.semester_id != sem_id):
        flash('请选择当前学期的学生')
        return redirect(url_for('violation_list'))
    d = date.today()
    try: d = datetime.strptime(request.form.get('date',''), '%Y-%m-%d').date()
    except Exception: pass
    rd = min(15, max(1, request.form.get('reflection_days', type=int, default=1)))
    v = ViolationRecord(student_id=sid, date=d, reason=request.form.get('reason',''),
                        reflection_days=rd, reflection_start=d, reflection_end=add_date(d, rd),
                        notes=request.form.get('notes',''), semester_id=sem_id)
    db.session.add(v); db.session.commit()
    flash('违纪记录已添加'); return redirect(url_for('violation_list'))

@app.route('/violation/<int:id>/edit', methods=['GET','POST'])
@login_required
def violation_edit(id):
    v = db.get_or_404(ViolationRecord, id)
    if request.method == 'POST':
        v.student_id = request.form.get('student_id', type=int)
        try: v.date = datetime.strptime(request.form.get('date',''), '%Y-%m-%d').date()
        except Exception: pass
        v.reason = request.form.get('reason','')
        v.reflection_days = min(15, max(1, request.form.get('reflection_days', type=int, default=1)))
        v.reflection_start = v.date; v.reflection_end = add_date(v.date, v.reflection_days)
        v.notes = request.form.get('notes','')
        db.session.commit(); flash('已更新'); return redirect(url_for('violation_list'))
    students = Student.query.order_by(Student.name).all()
    return render_template('violation_edit.html', v=v, students=students)

@app.route('/violation/<int:id>/delete', methods=['POST'])
@login_required
def violation_delete(id):
    v = db.get_or_404(ViolationRecord, id); db.session.delete(v); db.session.commit()
    flash('已删除'); return redirect(url_for('violation_list'))


@app.route('/export/special-family')
@login_required
def export_special_family():
    from openpyxl import Workbook, styles; import io
    sem_id=get_current_semester_id()
    all_students = get_semester_students()
    students=[s for s in all_students if s.special_family]
    wb=Workbook();ws=wb.active;ws.title='特殊家庭台账'
    thin=styles.Side(style='thin');bd=styles.Border(left=thin,right=thin,top=thin,bottom=thin)
    hf=styles.Font(name='黑体',size=10,bold=True);df=styles.Font(name='宋体',size=10)
    ca=styles.Alignment(horizontal='center',vertical='center',wrap_text=True)
    ws.merge_cells('A1:S1')
    ws['A1']='榆中县特殊家庭学生信息台账';ws['A1'].font=styles.Font(name='黑体',size=14,bold=True);ws['A1'].alignment=ca
    ws.merge_cells('A2:S2')
    ws['A2']='学校（盖章）：榆中县职业教育中心';ws['A2'].font=styles.Font(name='宋体',size=10);ws['A2'].alignment=ca
    headers=['序号','学生姓名','性别','民族','出生年月','所在学校','班级','家庭详细地址','家长姓名','联系电话','单亲','留守','离异','孤儿','残疾','贫困','其他','特殊情况说明','备注']
    for i,h in enumerate(headers,1):
        c=ws.cell(row=3,column=i,value=h);c.font=hf;c.border=bd;c.alignment=ca
    for idx,s in enumerate(students,1):
        r=idx+3;sf=s.special_family.split(',') if s.special_family else []
        vals=[idx,s.name,s.gender,s.ethnic,'','榆中县职业教育中心',s.class_name,s.address,s.parent_name,s.parent_phone]
        for ft in ['单亲','留守','离异','孤儿','残疾','贫困','其他']: vals.append('√' if ft in sf else '')
        vals.append(s.special_family_note or '');vals.append(s.remark or '')
        if s.id_card and len(s.id_card)>=10: vals[4]=s.id_card[6:10]+'-'+s.id_card[10:12]+'-'+s.id_card[12:14]
        for ci,v in enumerate(vals,1):
            c=ws.cell(row=r,column=ci,value=v);c.border=bd;c.font=df;c.alignment=ca
    for i,w in enumerate([6,8,6,6,12,18,12,30,8,14,5,5,5,5,5,5,5,20,20],1):
        ws.column_dimensions[chr(64+i) if i<=26 else 'A'].width=w
    buf=io.BytesIO();wb.save(buf);buf.seek(0)
    return send_file(buf,as_attachment=True,download_name='特殊家庭学生信息台账.xlsx',mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@app.route('/export/dormitory')
@login_required
def export_dormitory():
    from openpyxl import Workbook, styles; import io
    sem_id=get_current_semester_id()
    students=Student.query.order_by(Student.dormitory,Student.name).all()
    if sem_id: students=[s for s in students if s.semester_id==sem_id and s.dormitory]
    wb=Workbook();ws=wb.active;ws.title='宿舍名单'
    thin=styles.Side(style='thin');bd=styles.Border(left=thin,right=thin,top=thin,bottom=thin)
    hf=styles.Font(name='黑体',size=11,bold=True);df=styles.Font(name='宋体',size=10)
    ca=styles.Alignment(horizontal='center',vertical='center',wrap_text=True)
    ws.merge_cells('A1:D1')
    ws['A1']='学生宿舍名单';ws['A1'].font=styles.Font(name='黑体',size=14,bold=True);ws['A1'].alignment=ca
    for i,h in enumerate(['宿舍号','姓名','班级','性别'],1):
        ws.cell(row=2,column=i,value=h).font=hf;ws.cell(row=2,column=i).alignment=ca;ws.cell(row=2,column=i).border=bd
    for idx,s in enumerate(students,3):
        ws.cell(row=idx,column=1,value=s.dormitory).border=bd;ws.cell(row=idx,column=1).font=df
        ws.cell(row=idx,column=2,value=s.name).border=bd;ws.cell(row=idx,column=2).font=df
        ws.cell(row=idx,column=3,value=s.class_name).border=bd;ws.cell(row=idx,column=3).font=df
        ws.cell(row=idx,column=4,value=s.gender).border=bd;ws.cell(row=idx,column=4).font=df
        for c in range(1,5): ws.cell(row=idx,column=c).alignment=ca
    ws.column_dimensions['A'].width=12;ws.column_dimensions['B'].width=10
    ws.column_dimensions['C'].width=22;ws.column_dimensions['D'].width=8
    buf=io.BytesIO();wb.save(buf);buf.seek(0)
    return send_file(buf,as_attachment=True,download_name='宿舍名单.xlsx',mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@app.route('/export/violations')
@login_required
def export_violations():
    from openpyxl import Workbook, styles; import io
    sem_id = get_current_semester_id()
    q = ViolationRecord.query
    if sem_id: q = q.filter_by(semester_id=sem_id)
    records = q.order_by(ViolationRecord.date.desc()).all()
    wb = Workbook(); ws = wb.active; ws.title = '违纪记录'
    thin = styles.Side(style='thin'); bd = styles.Border(left=thin,right=thin,top=thin,bottom=thin)
    hf = styles.Font(name='黑体', size=10, bold=True); df = styles.Font(name='宋体', size=10)
    ca = styles.Alignment(horizontal='center', vertical='center', wrap_text=True)
    for i,h in enumerate(['序号','姓名','日期','违纪事由','反省天数','反省起止','备注'],1):
        c=ws.cell(row=1,column=i,value=h);c.font=hf;c.border=bd;c.alignment=ca
    for idx,r in enumerate(records,1):
        row=idx+1
        vals=[idx,r.student.name,r.date.isoformat(),r.reason,f'{r.reflection_days}天',f'{r.reflection_start}~{r.reflection_end}',r.notes]
        for ci,v in enumerate(vals,1):
            c=ws.cell(row=row,column=ci,value=v);c.border=bd;c.font=df;c.alignment=ca
    for i,w in enumerate([6,10,12,30,10,28,20],1): ws.column_dimensions[chr(64+i) if i<=26 else 'A'].width=w
    buf=io.BytesIO();wb.save(buf);buf.seek(0)
    return send_file(buf,as_attachment=True,download_name='违纪记录.xlsx',mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

@app.route('/export/violation-stats')
@login_required
def export_violation_stats():
    from openpyxl import Workbook, styles; import io
    sem_id = get_current_semester_id()
    q = ViolationRecord.query
    if sem_id: q = q.filter_by(semester_id=sem_id)
    records = q.all()
    wb = Workbook(); ws = wb.active; ws.title = '违纪统计'
    thin = styles.Side(style='thin'); bd = styles.Border(left=thin,right=thin,top=thin,bottom=thin)
    hf = styles.Font(name='黑体', size=10, bold=True); df = styles.Font(name='宋体', size=10)
    ca = styles.Alignment(horizontal='center', vertical='center', wrap_text=True)
    ws.merge_cells('A1:C1'); ws['A1']='违纪统计汇总'
    ws['A1'].font=styles.Font(name='黑体', size=14, bold=True); ws['A1'].alignment=ca
    for i,h in enumerate(['反省天数','记录数','占比'],1):
        c=ws.cell(row=2,column=i,value=h);c.font=hf;c.border=bd;c.alignment=ca
    total=len(records); dist={}
    for r in records: dist[r.reflection_days]=dist.get(r.reflection_days,0)+1
    row=3
    for d in sorted(dist):
        ws.cell(row=row,column=1,value=f'{d}天').border=bd;ws.cell(row=row,column=1).font=df
        ws.cell(row=row,column=1).alignment=ca
        ws.cell(row=row,column=2,value=dist[d]).border=bd;ws.cell(row=row,column=2).font=df
        ws.cell(row=row,column=2).alignment=ca
        ws.cell(row=row,column=3,value=f'{dist[d]/total*100:.1f}%' if total else '0%').border=bd
        ws.cell(row=row,column=3).font=df;ws.cell(row=row,column=3).alignment=ca
        row+=1
    ws.column_dimensions['A'].width=12;ws.column_dimensions['B'].width=10;ws.column_dimensions['C'].width=10
    buf=io.BytesIO();wb.save(buf);buf.seek(0)
    return send_file(buf,as_attachment=True,download_name='违纪统计.xlsx',mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


# ══════════════════════════════════════════════
# 班费管理
# ══════════════════════════════════════════════

@app.route('/fund')
@login_required
def fund_list():
    sem_id = get_current_semester_id()
    q = ClassFund.query
    if sem_id: q = q.filter_by(semester_id=sem_id)
    records = q.order_by(ClassFund.date.desc()).all()
    income = sum(r.amount for r in records if r.type == 'income')
    expense = sum(r.amount for r in records if r.type == 'expense')
    return render_template('fund.html', records=records, income=income, expense=expense, balance=income-expense)

@app.route('/fund/add', methods=['POST'])
@login_required
def fund_add():
    d = date.today()
    try: d = datetime.strptime(request.form.get('date',''), '%Y-%m-%d').date()
    except Exception: pass
    ft = request.form.get('type', 'income')
    if ft not in ('income', 'expense'):
        ft = 'income'
    amount = request.form.get('amount', type=float, default=0)
    f = ClassFund(date=d, type=ft, amount=abs(amount), reason=request.form.get('reason',''),
                  notes=request.form.get('notes',''), semester_id=get_current_semester_id())
    # 处理凭据图片（H15：魔数校验 + uuid 文件名）
    if 'voucher' in request.files:
        file = request.files['voucher']
        if file and file.filename:
            rel = _upload_image(file, 'fund')
            if not rel:
                flash('凭据仅支持 jpg、jpeg、png、gif、webp 图片')
                return redirect(url_for('fund_list'))
            f.voucher = rel.rsplit('/', 1)[-1]
    db.session.add(f); db.session.commit()
    flash(f'{"收入" if ft=="income" else "支出"} {amount:.2f} 元已记录'); return redirect(url_for('fund_list'))

@app.route('/fund/<int:id>/delete', methods=['POST'])
@login_required
def fund_delete(id):
    f = db.get_or_404(ClassFund, id)
    _safe_remove(UPLOAD_FOLDER, f.voucher)
    db.session.delete(f); db.session.commit(); flash('已删除'); return redirect(url_for('fund_list'))

@app.route('/export/fund-xlsx')
@login_required
def export_fund_xlsx():
    """导出班费明细Excel"""
    from openpyxl import Workbook, styles
    from PIL import Image as PILImage
    import io
    sem_id = get_current_semester_id()
    q = ClassFund.query
    if sem_id: q = q.filter_by(semester_id=sem_id)
    records = q.order_by(ClassFund.date.desc()).all()
    
    wb = Workbook(); ws = wb.active; ws.title = '班费明细'
    thin = styles.Side(style='thin'); bd = styles.Border(left=thin,right=thin,top=thin,bottom=thin)
    hf = styles.Font(name='黑体', size=10, bold=True); df = styles.Font(name='宋体', size=10)
    ca = styles.Alignment(horizontal='center', vertical='center', wrap_text=True)
    
    for i, h in enumerate(['日期','类型','金额','事由','凭据','备注'], 1):
        c = ws.cell(row=1, column=i, value=h); c.font = hf; c.border = bd; c.alignment = ca
    
    income = sum(r.amount for r in records if r.type == 'income')
    expense = sum(r.amount for r in records if r.type == 'expense')
    ws.cell(row=2, column=1, value='总收入').font = hf; ws.cell(row=2, column=1).border = bd
    ws.merge_cells('A2:B2')
    ws.cell(row=2, column=3, value=income).border = bd; ws.cell(row=2, column=3).font = df
    ws.cell(row=3, column=1, value='总支出').font = hf; ws.cell(row=3, column=1).border = bd
    ws.merge_cells('A3:B3')
    ws.cell(row=3, column=3, value=expense).border = bd; ws.cell(row=3, column=3).font = df
    ws.cell(row=4, column=1, value='结余').font = hf; ws.cell(row=4, column=1).border = bd
    ws.merge_cells('A4:B4')
    ws.cell(row=4, column=3, value=income-expense).border = bd; ws.cell(row=4, column=3).font = df
    
    row = 5
    ws.cell(row=row, column=1, value='--- 明细 ---').font = hf; ws.merge_cells(f'A{row}:F{row}')
    row += 1
    for r in records:
        ws.cell(row=row, column=1, value=r.date.isoformat()).border = bd; ws.cell(row=row, column=1).font = df
        ws.cell(row=row, column=1).alignment = ca
        ws.cell(row=row, column=2, value='收入' if r.type=='income' else '支出').border = bd
        ws.cell(row=row, column=2).font = df; ws.cell(row=row, column=2).alignment = ca
        ws.cell(row=row, column=3, value=r.amount).border = bd; ws.cell(row=row, column=3).font = df
        ws.cell(row=row, column=4, value=r.reason).border = bd; ws.cell(row=row, column=4).font = df
        if r.voucher:
            vpath = os.path.join(UPLOAD_FOLDER, r.voucher)
            if os.path.exists(vpath):
                from openpyxl.drawing.image import Image as XLImage
                try:
                    img = XLImage(vpath)
                    img.width = min(200, img.width)
                    img.height = img.width * PILImage.open(vpath).size[1] / PILImage.open(vpath).size[0]
                    ws.add_image(img, f'E{row}')
                except Exception: pass
            ws.cell(row=row, column=5, value='有凭据').border = bd
        ws.cell(row=row, column=6, value=r.notes).border = bd; ws.cell(row=row, column=6).font = df
        row += 1
    
    ws.column_dimensions['A'].width = 12; ws.column_dimensions['B'].width = 8
    ws.column_dimensions['C'].width = 10; ws.column_dimensions['D'].width = 30
    ws.column_dimensions['E'].width = 12; ws.column_dimensions['F'].width = 20
    
    buf = io.BytesIO(); wb.save(buf); buf.seek(0)
    return send_file(buf, as_attachment=True, download_name='班费明细.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


# ══════════════════════════════════════════════
# 成绩管理（综合评价）
# ══════════════════════════════════════════════

@app.route('/grades')
def grades():
    sem_id = get_current_semester_id()
    students = get_semester_students()
    subjects = get_subjects()
    if not subjects:
        return render_template('grades.html', students=[], subjects=[],
                              current_subject='', avg=0)
    current_subject = request.args.get('subject', subjects[0])
    if current_subject not in subjects:
        current_subject = subjects[0]
    
    data = []
    total_comp = 0
    sub_count = 0
    for s in students:
        q = Grade.query.filter_by(student_id=s.id, subject=current_subject)
        if sem_id:
            q = q.filter_by(semester_id=sem_id)
        g = q.first()
        data.append({'student': s, 'grade': g})
        if g and g.comprehensive_score:
            total_comp += g.comprehensive_score
            sub_count += 1
    avg = round(total_comp / sub_count, 1) if sub_count > 0 else 0
    
    return render_template('grades.html', students=data, subjects=subjects,
                          current_subject=current_subject, avg=avg,
                          subject_objects=get_semester_subject_objects())


@app.route('/grades/save', methods=['POST'])
def grade_save():
    """保存当前科目的所有成绩"""
    subject = request.form.get('subject', '')
    if subject not in get_subjects():
        flash('科目无效')
        return redirect(url_for('grades'))
    
    for key, val in request.form.items():
        if key.startswith('perf_'):
            sid = int(key.split('_')[1])
            perf = float(val or 0)
            hw = float(request.form.get(f'hw_{sid}', 0) or 0)
            notes = float(request.form.get(f'notes_{sid}', 0) or 0)
            exam = float(request.form.get(f'exam_{sid}', 0) or 0)
            if perf == 0 and hw == 0 and notes == 0 and exam == 0:
                pass  # H11：全 0 也继续执行更新（允许清零），不能 continue 跳过
            g = Grade.query.filter_by(student_id=sid, subject=subject, semester_id=get_current_semester_id()).first()
            if not g:
                g = Grade(student_id=sid, subject=subject, semester_id=get_current_semester_id())
                db.session.add(g)
            g.performance_score = perf
            g.homework_score = hw
            g.notes_score = notes
            g.exam_score = exam
            g.calc_comprehensive()
    
    db.session.commit()
    flash(f'「{subject}」成绩已保存')
    return redirect(url_for('grades', subject=subject))


@app.route('/grades/import', methods=['POST'])
def grade_import():
    file = request.files.get('file')
    if not file:
        flash('请选择文件')
        return redirect(url_for('grades'))
    try:
        import openpyxl
        wb = openpyxl.load_workbook(file, data_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        if len(rows) < 5:
            flash('文件格式错误：数据行不足')
            return redirect(url_for('grades'))
        
        # 解析表头获取科目和列映射
        # R3: 科目名称行 (C3, C8, C13, ...)
        # R4: 评分类型行
        col_map = []  # [(col_idx, subject)]
        for c in range(2, min(len(rows[2] or []), 44)):
            cell = str(rows[2][c] or '').strip()
            if '科目：' in cell:
                sub = cell.replace('科目：', '').split('任课')[0].strip()
                col_map.append((c, sub))
        
        imported = 0
        for r in range(4, len(rows)):
            row = rows[r]
            if not row or not row[1]:
                continue
            name = str(row[1]).strip()
            student = Student.query.filter_by(name=name, semester_id=get_current_semester_id()).first()
            if not student:
                continue
            
            overall = 0
            sub_count = 0
            for ci, sub in col_map:
                if ci + 3 < len(row):
                    perf = float(row[ci] or 0) if row[ci] else 0
                    hw = float(row[ci+1] or 0) if ci+1 < len(row) and row[ci+1] else 0
                    notes = float(row[ci+2] or 0) if ci+2 < len(row) and row[ci+2] else 0
                    exam = float(row[ci+3] or 0) if ci+3 < len(row) and row[ci+3] else 0
                    if perf == 0 and hw == 0 and notes == 0 and exam == 0:
                        continue
                    g = Grade.query.filter_by(student_id=student.id, subject=sub, semester_id=get_current_semester_id()).first()
                    if not g:
                        g = Grade(student_id=student.id, subject=sub, semester_id=get_current_semester_id())
                        db.session.add(g)
                    g.performance_score = perf
                    g.homework_score = hw
                    g.notes_score = notes
                    g.exam_score = exam
                    g.calc_comprehensive()
                    overall += g.comprehensive_score
                    sub_count += 1
                    imported += 1
            
            if sub_count > 0:
                g_all = Grade.query.filter_by(student_id=student.id, subject='', semester_id=get_current_semester_id()).first()
                if not g_all:
                    g_all = Grade(student_id=student.id, subject='', semester_id=get_current_semester_id())
                    db.session.add(g_all)
                g_all.overall_score = round(overall / sub_count, 1)
        
        db.session.commit()
        flash(f'成功导入 {imported} 条成绩记录')
    except Exception as e:
        flash(f'导入失败: {_safe_err(e)}')
    return redirect(url_for('grades'))


@app.route('/grades/analysis')
def grade_analysis():
    sem_id = get_current_semester_id()
    subjects = get_subjects()
    averages = {}
    for sub in subjects:
        q = Grade.query.filter_by(subject=sub)
        if sem_id:
            q = q.filter_by(semester_id=sem_id)
        scores = [g.comprehensive_score for g in q.all() if g.comprehensive_score]
        averages[sub] = round(sum(scores) / len(scores), 1) if scores else 0
    gq = Grade.query.filter(Grade.overall_score > 0)
    if sem_id:
        gq = gq.filter_by(semester_id=sem_id)
    overs = [g.overall_score for g in gq.all()]
    avg_overall = round(sum(overs) / len(overs), 1) if overs else 0
    return render_template('grade_analysis.html', averages=averages, subjects=subjects, avg_overall=avg_overall)


# ══════════════════════════════════════════════
# 实训管理
# ══════════════════════════════════════════════

@app.route('/training')
def training():
    sem_id = get_current_semester_id()
    projects = get_semester_projects()
    students = get_semester_students()
    q = TrainingRecord.query
    if sem_id:
        q = q.filter_by(semester_id=sem_id)
    recent_records = q.order_by(TrainingRecord.created_at.desc()).limit(30).all()

    # latest_map: {student_id_project_id: record}
    latest_map = {}
    for s in students:
        for p in projects:
            rq = TrainingRecord.query.filter_by(student_id=s.id, project_id=p.id)
            if sem_id:
                rq = rq.filter_by(semester_id=sem_id)
            record = rq.order_by(TrainingRecord.created_at.desc()).first()
            if record:
                key = f'{s.id}_{p.id}'
                latest_map[key] = record

    gq = TrainingGroup.query
    if sem_id:
        gq = gq.filter_by(semester_id=sem_id)
    groups = gq.order_by(TrainingGroup.id).all()

    return render_template('training.html',
                          projects=projects,
                          students=students,
                          groups=groups,
                          recent_records=recent_records,
                          latest_map=latest_map,
                          now=datetime.now())


@app.route('/training/project/add', methods=['POST'])
def training_project_add():
    name = request.form.get('name', '').strip()
    if not name:
        flash('请输入项目名称')
        return redirect(url_for('training'))
    description = request.form.get('description', '')
    category = request.form.get('category', '')
    max_score = request.form.get('max_score', '100')
    try:
        max_score = float(max_score)
    except ValueError:
        max_score = 100

    project = TrainingProject(name=name, description=description,
                              max_score=max_score, category=category,
                              semester_id=get_current_semester_id())
    db.session.add(project)
    db.session.commit()
    flash(f'实训项目 {name} 已添加')
    return redirect(url_for('training'))


@app.route('/training/project/<int:id>/delete', methods=['POST'])
def training_project_delete(id):
    project = db.get_or_404(TrainingProject, id)
    TrainingRecord.query.filter_by(project_id=id).delete()
    name = project.name
    db.session.delete(project)
    db.session.commit()
    flash(f'实训项目 {name} 已删除')
    return redirect(url_for('training'))


@app.route('/training/record', methods=['POST'])
def training_record_add():
    group_id = request.form.get('group_id')
    student_id = request.form.get('student_id')
    project_id = request.form.get('project_id')
    score = request.form.get('score', '0')
    quality_notes = request.form.get('quality_notes', '')
    completion_date_str = request.form.get('completion_date', '')
    instructor_notes = request.form.get('instructor_notes', '')

    try:
        project_id = int(project_id)
        score = float(score)
    except (ValueError, TypeError):
        flash('参数错误')
        return redirect(url_for('training'))

    try:
        completion_date = date.fromisoformat(completion_date_str) if completion_date_str else None
    except ValueError:
        completion_date = None

    sem_id = get_current_semester_id()

    # 如果选择了分组，为组内所有学生创建实训记录
    if group_id:
        try:
            group_id = int(group_id)
        except (ValueError, TypeError):
            flash('参数错误')
            return redirect(url_for('training'))
        group = db.session.get(TrainingGroup, group_id)
        if not group:
            flash('分组不存在')
            return redirect(url_for('training'))
        students = group.students.all()
        if not students:
            flash('该分组没有成员')
            return redirect(url_for('training'))
        count = 0
        for s in students:
            record = TrainingRecord(
                student_id=s.id, project_id=project_id, score=score,
                quality_notes=quality_notes, completion_date=completion_date,
                instructor_notes=instructor_notes,
                group_id=group_id, semester_id=sem_id
            )
            db.session.add(record)
            count += 1
        db.session.commit()
        flash(f'已为分组 "{group.name}" 的 {count} 名学生添加实训记录')
    else:
        # 传统方式：为单个学生添加记录
        try:
            student_id = int(student_id)
        except (ValueError, TypeError):
            flash('请选择学生或分组')
            return redirect(url_for('training'))
        record = TrainingRecord(
            student_id=student_id, project_id=project_id, score=score,
            quality_notes=quality_notes, completion_date=completion_date,
            instructor_notes=instructor_notes,
            semester_id=sem_id
        )
        db.session.add(record)
        db.session.commit()
        flash('实训记录已添加')
    return redirect(url_for('training'))


# ══════════════════════════════════════════════
# 实训分组管理
# ══════════════════════════════════════════════

@app.route('/training/groups')
def training_groups():
    sem_id = get_current_semester_id()
    groups = TrainingGroup.query.filter_by(semester_id=sem_id).order_by(TrainingGroup.id).all()
    all_students = get_semester_students()
    # 已分配到任何分组的学生ID集合
    assigned_ids = set()
    for g in groups:
        for s in g.students:
            assigned_ids.add(s.id)
    # 未分配的学生（未被任何分组选中的学生）
    students = [s for s in all_students if s.id not in assigned_ids and s.status != 'withdrawn']
    return render_template('training_groups.html', groups=groups, students=students)


@app.route('/training/groups/add', methods=['POST'])
def training_group_add():
    name = request.form.get('name', '').strip()
    if not name:
        flash('请输入分组名称')
        return redirect(url_for('training_groups'))
    sem_id = get_current_semester_id()
    group = TrainingGroup(name=name, semester_id=sem_id)
    db.session.add(group)
    db.session.commit()
    flash(f'实训分组 "{name}" 已创建')
    return redirect(url_for('training_groups'))


@app.route('/training/groups/<int:id>/delete', methods=['POST'])
def training_group_delete(id):
    group = db.get_or_404(TrainingGroup, id)
    name = group.name
    # 清理多对多关联
    db.session.execute(db.text('DELETE FROM training_group_student WHERE group_id = :gid'), {'gid': id})
    # 不删除组内学生的历史实训记录，只删除分组本身
    db.session.delete(group)
    db.session.commit()
    flash(f'实训分组 "{name}" 已删除')
    return redirect(url_for('training_groups'))


@app.route('/training/groups/<int:id>/students', methods=['POST'])
def training_group_students(id):
    group = db.get_or_404(TrainingGroup, id)
    student_ids = request.form.getlist('student_ids')
    # 清空原有成员，重新添加
    group.students = []
    for sid in student_ids:
        try:
            s = db.session.get(Student, int(sid))
            if s:
                group.students.append(s)
        except (ValueError, TypeError):
            pass
    db.session.commit()
    flash(f'已为 "{group.name}" 更新成员（共 {len(student_ids)} 人）')
    return redirect(url_for('training_groups'))


@app.route('/training/stats')
def training_stats():
    sem_id = get_current_semester_id()
    projects = get_semester_projects()
    students = get_semester_students()
    data = []
    for s in students:
        rq = TrainingRecord.query.filter_by(student_id=s.id)
        if sem_id:
            rq = rq.filter_by(semester_id=sem_id)
        records = rq.all()
        project_stats = {}
        for p in projects:
            project_records = [r for r in records if r.project_id == p.id]
            if project_records:
                avg_score = round(sum(r.score for r in project_records) / len(project_records), 1)
                project_stats[p.name] = {
                    'avg_score': avg_score,
                    'count': len(project_records)
                }
        data.append({
            'student': s,
            'records': project_stats,
        })
    return render_template('training_stats.html',
                          students=data, projects=projects)


# ══════════════════════════════════════════════
# 座位管理
# ══════════════════════════════════════════════


@app.route('/seat')
def seat_view():
    """座位管理主页面"""
    sem_id = get_current_semester_id()
    seats = Seat.query
    if sem_id:
        seats = seats.filter_by(semester_id=sem_id)
    seats = seats.order_by(Seat.row_num, Seat.col_num).all()

    assignments = {}
    assign_q = SeatAssignment.query
    if sem_id:
        assign_q = assign_q.filter_by(semester_id=sem_id)
    for a in assign_q.all():
        assignments[a.seat_id] = a

    students = get_semester_students()

    # 获取未安排的学生
    assigned_student_ids = {a.student_id for a in assignments.values()}
    unassigned_students = [s for s in students if s.id not in assigned_student_ids]

    # 获取行数和列数
    max_rows = max((s.row_num for s in seats), default=0)
    max_cols = max((s.col_num for s in seats), default=0)

    # 构建网格
    grid = []
    for r in range(1, max_rows + 1):
        row = []
        for c in range(1, max_cols + 1):
            seat = next((s for s in seats if s.row_num == r and s.col_num == c), None)
            if seat:
                assignment = assignments.get(seat.id)
                row.append({
                    'seat': seat,
                    'assignment': assignment,
                    'student': assignment.student if assignment else None,
                })
            else:
                row.append(None)
        grid.append(row)

    return render_template('seat.html',
                          grid=grid,
                          max_rows=max_rows,
                          max_cols=max_cols,
                          unassigned_students=unassigned_students,
                          seats=seats)


@app.route('/seat/setup', methods=['POST'])
def seat_setup():
    """初始化座位：批量创建Seat记录"""
    sem_id = get_current_semester_id()
    if not sem_id:
        flash('请先选择学期')
        return redirect(url_for('seat_view'))

    try:
        rows = int(request.form.get('rows', 0))
        cols = int(request.form.get('cols', 0))
    except (ValueError, TypeError):
        flash('请输入有效的行数和列数')
        return redirect(url_for('seat_view'))

    if rows < 1 or cols < 1 or rows > 50 or cols > 50:
        flash('行数和列数应在1-50之间')
        return redirect(url_for('seat_view'))

    # 删除当前学期的所有座位及安排
    SeatAssignment.query.filter_by(semester_id=sem_id).delete()
    Seat.query.filter_by(semester_id=sem_id).delete()
    db.session.commit()

    # 批量创建座位
    for r in range(1, rows + 1):
        for c in range(1, cols + 1):
            seat = Seat(
                name=f'第{r}排第{c}列',
                row_num=r,
                col_num=c,
                semester_id=sem_id
            )
            db.session.add(seat)

    db.session.commit()
    flash(f'已创建 {rows}x{cols} = {rows * cols} 个座位')
    return redirect(url_for('seat_view'))


@app.route('/seat/assign', methods=['POST'])
def seat_assign():
    """安排学生入座"""
    sem_id = get_current_semester_id()
    if not sem_id:
        return jsonify({'ok': False, 'error': '请先选择学期'})

    seat_id = request.form.get('seat_id', type=int)
    student_id = request.form.get('student_id', type=int)

    if not seat_id or not student_id:
        return jsonify({'ok': False, 'error': '参数不完整'})

    # 验证座位属于当前学期
    seat = db.session.get(Seat, seat_id)
    if not seat or (sem_id and seat.semester_id != sem_id):
        return jsonify({'ok': False, 'error': '座位不存在'})

    # 验证学生属于当前学期
    student = db.session.get(Student, student_id)
    if not student or (sem_id and student.semester_id != sem_id):
        return jsonify({'ok': False, 'error': '学生不存在'})

    # 清除该学生的其他座位安排（一学生一座）
    SeatAssignment.query.filter_by(student_id=student_id, semester_id=sem_id).delete()

    # 清除该座位的旧安排
    SeatAssignment.query.filter_by(seat_id=seat_id, semester_id=sem_id).delete()

    # 创建新安排
    assignment = SeatAssignment(
        seat_id=seat_id,
        student_id=student_id,
        semester_id=sem_id
    )
    db.session.add(assignment)
    db.session.commit()

    return jsonify({'ok': True, 'student_name': student.name})


@app.route('/seat/swap', methods=['POST'])
def seat_swap():
    """拖动交换座位"""
    sem_id = get_current_semester_id()
    if not sem_id:
        return jsonify({'ok': False, 'error': '请先选择学期'})

    data = request.get_json()
    if not data:
        return jsonify({'ok': False, 'error': '无数据'})

    seat_id_1 = data.get('seat_id_1')
    seat_id_2 = data.get('seat_id_2')

    if not seat_id_1 or not seat_id_2:
        return jsonify({'ok': False, 'error': '参数不完整'})

    # v1.1.4：统一 int 化并校验两个座位存在且属于当前学期（防跨学期污染）
    try:
        seat_id_1 = int(seat_id_1)
        seat_id_2 = int(seat_id_2)
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': '参数无效'})

    if seat_id_1 == seat_id_2:
        return jsonify({'ok': False, 'error': '不能与自己交换'})

    seat1 = db.session.get(Seat, seat_id_1)
    seat2 = db.session.get(Seat, seat_id_2)
    if not seat1 or not seat2:
        return jsonify({'ok': False, 'error': '座位不存在'})
    if seat1.semester_id != sem_id or seat2.semester_id != sem_id:
        return jsonify({'ok': False, 'error': '座位不属于当前学期'})

    # 获取两个座位的当前安排
    a1 = SeatAssignment.query.filter_by(seat_id=seat_id_1, semester_id=sem_id).first()
    a2 = SeatAssignment.query.filter_by(seat_id=seat_id_2, semester_id=sem_id).first()

    if not a1 and not a2:
        return jsonify({'ok': True, 'swapped': False, 'message': '两个座位均空'})

    if a1 and a2:
        # 互换学生
        temp_student_id = a1.student_id
        a1.student_id = a2.student_id
        a2.student_id = temp_student_id
        db.session.commit()
        return jsonify({
            'ok': True, 'swapped': True,
            'student1_name': a1.student.name if a1.student else None,
            'student2_name': a2.student.name if a2.student else None,
        })
    elif a1 and not a2:
        # 座位2空 → 把座位1的学生移到座位2，清空座位1
        a2 = SeatAssignment(seat_id=seat_id_2, student_id=a1.student_id, semester_id=sem_id)
        db.session.add(a2)
        db.session.delete(a1)
        db.session.commit()
        return jsonify({
            'ok': True, 'swapped': False,
            'student_name': a2.student.name if a2.student else None,
            'from_seat': seat_id_1, 'to_seat': seat_id_2,
        })
    else:
        # 座位1空，座位2有人 → 移到座位1
        a1 = SeatAssignment(seat_id=seat_id_1, student_id=a2.student_id, semester_id=sem_id)
        db.session.add(a1)
        db.session.delete(a2)
        db.session.commit()
        return jsonify({
            'ok': True, 'swapped': False,
            'student_name': a1.student.name if a1.student else None,
            'from_seat': seat_id_2, 'to_seat': seat_id_1,
        })


@app.route('/seat/clear', methods=['POST'])
def seat_clear():
    """清空所有座位安排"""
    sem_id = get_current_semester_id()
    if sem_id:
        SeatAssignment.query.filter_by(semester_id=sem_id).delete()
        db.session.commit()
        flash('所有座位安排已清空')
    return redirect(url_for('seat_view'))


@app.route('/seat/auto', methods=['POST'])
def seat_auto():
    """自动排座：随机安排所有未安排的学生"""
    sem_id = get_current_semester_id()
    if not sem_id:
        flash('请先选择学期')
        return redirect(url_for('seat_view'))

    # 获取所有空座位
    seats = Seat.query.filter_by(semester_id=sem_id).order_by(Seat.row_num, Seat.col_num).all()
    assigned_seat_ids = {a.seat_id for a in SeatAssignment.query.filter_by(semester_id=sem_id).all()}
    empty_seats = [s for s in seats if s.id not in assigned_seat_ids]

    if not empty_seats:
        flash('没有空座位可供安排')
        return redirect(url_for('seat_view'))

    # 获取所有未安排的学生
    students = get_semester_students()
    assigned_student_ids = {a.student_id for a in SeatAssignment.query.filter_by(semester_id=sem_id).all()}
    unassigned = [s for s in students if s.id not in assigned_student_ids]

    if not unassigned:
        flash('所有学生已安排座位')
        return redirect(url_for('seat_view'))

    # 随机打乱并分配
    random.shuffle(unassigned)
    random.shuffle(empty_seats)

    count = 0
    for student, seat in zip(unassigned, empty_seats):
        assignment = SeatAssignment(
            seat_id=seat.id,
            student_id=student.id,
            semester_id=sem_id
        )
        db.session.add(assignment)
        count += 1

    db.session.commit()
    flash(f'自动排座完成：已安排 {count} 名学生')
    return redirect(url_for('seat_view'))


# ══════════════════════════════════════════════
# 课表管理
# ══════════════════════════════════════════════

@app.route('/schedule')
def schedule_view():
    schedule_data = get_semester_schedule()
    week = {d: [] for d in range(5)}
    for s in schedule_data:
        if s.day_of_week in week:
            week[s.day_of_week].append(s)
    schedule_images = ScheduleImage.query.order_by(ScheduleImage.created_at.desc()).limit(10).all()
    sem_id_img = get_current_semester_id()
    # P2-18：先按学期过滤再取最新10张（原逻辑先 limit 后过滤会漏图/串图）
    if sem_id_img:
        q_img = ScheduleImage.query.filter(
            (ScheduleImage.semester_id == sem_id_img) | (ScheduleImage.semester_id.is_(None))
        ).order_by(ScheduleImage.created_at.desc()).limit(10).all()
        if q_img:
            schedule_images = q_img
        else:
            schedule_images = [si for si in schedule_images if si.semester_id == sem_id_img or si.semester_id is None]

    # 每门课程分配唯一颜色
    all_courses = list(set(s.course_name for s in schedule_data))
    palette = [
        '#e6f7ff', '#f6ffed', '#fff7e6', '#fce4ec', '#f3e5f5',
        '#e0f2f1', '#fff8e1', '#fbe9e7', '#e8eaf6', '#f1f8e9',
        '#e0f7fa', '#fff3e0', '#fce4ec', '#e8eaf6', '#fff9c4',
        '#e0f2f1', '#fff8e1', '#fbe9e7', '#f1f8e9', '#e0f7fa',
        '#ffecb3', '#c8e6c9', '#bbdefb', '#f8bbd0', '#d1c4e9',
        '#b2dfdb', '#ffe0b2', '#ffccbc', '#c5cae9', '#dcedc8',
        '#b2ebf2', '#ffe0b2', '#f8bbd0', '#d1c4e9', '#b2dfdb',
    ]
    course_color = {}
    for i, c in enumerate(sorted(set(all_courses))):
        course_color[c] = palette[i % len(palette)]
    
    schedule_ocr = []
    for img in schedule_images:
        if img.ocr_result:
            try:
                schedule_ocr.append(json.loads(img.ocr_result))
            except (json.JSONDecodeError, TypeError):
                schedule_ocr.append({})
        else:
            schedule_ocr.append({})

    return render_template('schedule.html',
                          week=week, day_names=DAY_NAMES, max_period=MAX_PERIOD,
                          schedule_images=schedule_images,
                          schedule_ocr=schedule_ocr,
                          period_times=PERIOD_TIMES,
                          course_color=course_color)


@app.route('/schedule/add', methods=['POST'])
def schedule_add():
    day_of_week = request.form.get('day_of_week', '0')
    period = request.form.get('period', '1')
    course_name = request.form.get('course_name', '').strip()
    teacher = request.form.get('teacher', '').strip()
    location = request.form.get('location', '').strip()
    is_training = request.form.get('is_training') == 'on'

    if not course_name:
        flash('请输入课程名称')
        return redirect(url_for('schedule_view'))

    try:
        day_of_week = int(day_of_week)
        period = int(period)
    except ValueError:
        flash('参数错误')
        return redirect(url_for('schedule_view'))

    # P2-8：范围校验，防 DAY_NAMES 越界 500
    if not (0 <= day_of_week <= 4 and 1 <= period <= MAX_PERIOD):
        flash('节次或星期参数超出范围')
        return redirect(url_for('schedule_view'))

    # 检查是否有冲突
    existing = Schedule.query.filter_by(day_of_week=day_of_week, period=period, semester_id=get_current_semester_id()).first()
    if existing:
        flash(f'{DAY_NAMES[day_of_week]} 第{period}节已有课程: {existing.course_name}')
        return redirect(url_for('schedule_view'))

    s = Schedule(
        day_of_week=day_of_week, period=period,
        course_name=course_name, teacher=teacher,
        location=location, is_training=is_training,
        semester_id=get_current_semester_id()
    )
    db.session.add(s)
    db.session.commit()
    flash(f'已添加: {DAY_NAMES[day_of_week]} 第{period}节 {course_name}')
    return redirect(url_for('schedule_view'))


@app.route('/schedule/<int:id>/delete', methods=['POST'])
def schedule_delete(id):
    s = db.get_or_404(Schedule, id)
    db.session.delete(s)
    db.session.commit()
    flash('课程已删除')
    return redirect(url_for('schedule_view'))


@app.route('/schedule/move', methods=['POST'])
def schedule_move():
    """拖拽调课 - 与目标位置交换（如果目标已占用）"""
    data = request.get_json()
    if not data:
        return jsonify({'ok': False, 'error': '无数据'})

    schedule_id = data.get('id')
    new_day = data.get('day_of_week')
    new_period = data.get('period')

    if not all([schedule_id, new_day is not None, new_period]):
        return jsonify({'ok': False, 'error': '参数不完整'})

    s = db.session.get(Schedule, schedule_id)
    if not s:
        return jsonify({'ok': False, 'error': '课程不存在'})

    old_day = s.day_of_week
    old_period = s.period

    # 如果目标位置已有课程，交换
    target = Schedule.query.filter_by(day_of_week=new_day, period=new_period, semester_id=get_current_semester_id()).first()
    if target and target.id != s.id:
        target.day_of_week = old_day
        target.period = old_period

    s.day_of_week = new_day
    s.period = new_period
    db.session.commit()
    return jsonify({'ok': True})


@app.route('/schedule/upload', methods=['POST'])
def schedule_upload():
    """上传课表图片（OCR识别）或Excel文件"""
    file = request.files.get('schedule_image')
    if not file:
        flash('请选择文件')
        return redirect(url_for('schedule_view'))

    ext = _safe_upload_ext(file.filename, ALLOWED_EXCEL_EXTENSIONS | ALLOWED_SCHEDULE_IMAGE_EXTENSIONS)
    if not ext:
        flash('仅支持 Excel 或 jpg、jpeg、png、gif、webp、heic 图片')
        return redirect(url_for('schedule_view'))
    is_excel = ext in ALLOWED_EXCEL_EXTENSIONS
    is_heic = ext in {'heic', 'heif'}

    if is_excel:
        # Excel处理
        temp_path = os.path.join(UPLOAD_FOLDER, f'_schedule_excel_{random.randint(1000,9999)}.{ext}')
        file.save(temp_path)

        try:
            # 先获取所有sheet名称
            sheets = []
            if ext == 'xls':
                import xlrd
                wb = xlrd.open_workbook(temp_path)
                sheets = wb.sheet_names()
            else:
                from openpyxl import load_workbook
                wb = load_workbook(temp_path, read_only=True)
                sheets = wb.sheetnames

            # 如果是多sheet，引导用户选择
            if len(sheets) > 1:
                final_path = os.path.join(UPLOAD_FOLDER, f'schedule_excel_{datetime.now().strftime("%Y%m%d%H%M%S")}_{random.randint(1000,9999)}.{ext}')
                os.rename(temp_path, final_path)
                # 保存到session用于后续解析
                session['excel_path'] = final_path
                return render_template('schedule_sheets.html',
                                      sheets=sheets,
                                      file_path=final_path,
                                      now=datetime.now())
            else:
                # 直接解析
                courses = parse_excel_schedule(temp_path, sheets[0])
                added = 0
                for c in courses:
                    existing = Schedule.query.filter_by(
                        day_of_week=c['day_of_week'], period=c['period'],
                        semester_id=get_current_semester_id()
                    ).first()
                    if not existing:
                        db.session.add(Schedule(
                            day_of_week=c['day_of_week'],
                            period=c['period'],
                            course_name=c['course_name'],
                            teacher=c.get('teacher', ''),
                            location=c.get('location', ''),
                            is_training=c.get('is_training', False),
                            semester_id=get_current_semester_id()
                        ))
                        added += 1
                db.session.commit()
                flash(f'已从Excel解析并添加 {added} 条课程')
                try:
                    os.remove(temp_path)
                except Exception:
                    pass
                return redirect(url_for('schedule_view'))
        except Exception as e:
            flash(f'Excel解析失败: {_safe_err(e)}')
            try:
                os.remove(temp_path)
            except Exception:
                pass
            return redirect(url_for('schedule_view'))

    # ── 图片处理 ──
    safe_name = f'schedule_{datetime.now().strftime("%Y%m%d%H%M%S")}_{random.randint(1000,9999)}.{ext}'
    save_path = os.path.join(UPLOAD_FOLDER, safe_name)
    file.save(save_path)

    # HEIC格式 → 转成JPEG
    if is_heic:
        try:
            from pillow_heif import register_heif_opener
            register_heif_opener()
            from PIL import Image
            img = Image.open(save_path)
            jpg_name = safe_name.rsplit('.', 1)[0] + '.jpg'
            jpg_path = os.path.join(UPLOAD_FOLDER, jpg_name)
            img.convert('RGB').save(jpg_path, 'JPEG', quality=90)
            os.remove(save_path)
            save_path = jpg_path
            image_path = f'uploads/{jpg_name}'
        except ImportError:
            flash('请安装 pillow-heif 以支持HEIC格式')
            try:
                os.remove(save_path)
            except Exception:
                pass
            return redirect(url_for('schedule_view'))
    else:
        image_path = f'uploads/{safe_name}'

    # ── OCR识别 ──
    try:
        import pytesseract
    except ImportError:
        flash('OCR识别组件缺失：请安装 pytesseract 及系统 tesseract（含 chi_sim 语言包）')
        return redirect(url_for('schedule_view'))
    from PIL import Image, ImageOps

    img = Image.open(save_path)

    try:
        img = ImageOps.exif_transpose(img)
    except Exception:
        pass

    if img.mode != 'RGB':
        img = img.convert('RGB')

    raw_text = pytesseract.image_to_string(img, lang='chi_sim+eng')
    lines = [l.strip() for l in raw_text.split('\n') if l.strip()]

    course_pattern = re.compile(r'[\u4e00-\u9fff]{2,}')
    courses_found = []
    teachers_found = []
    time_slots = []

    for line in lines:
        chinese_phrases = course_pattern.findall(line)
        for phrase in chinese_phrases:
            if len(phrase) >= 4:
                course_kw = ['汽车', '新能源', '构造', '检修', '原理', '驱动', '电气', '底盘', '发动机',
                            '变速箱', '电路', '诊断', '维护', '保养', '检测', '故障', '维修',
                            '语文', '数学', '英语', '体育', '政治', '历史', '物理', '化学', '生物',
                            '音乐', '美术', '心理', '职业', '德育', '实训', '机械', '电子', '编程']
                if any(kw in phrase for kw in course_kw) and len(phrase) <= 30:
                    cleaned = phrase.replace(' ', '')
                    if cleaned not in courses_found:
                        courses_found.append(cleaned)
                elif phrase not in courses_found:
                    common_words = {'新能源汽车', '电气系统', '混合动力', '驱动系统', '工作原理'}
                    if phrase not in common_words:
                        teachers_found.append(phrase)
            elif len(phrase) >= 2 and phrase not in courses_found and phrase not in teachers_found:
                skip_words = {'上午', '下午', '中午', '早上', '晚上', '星期', '周一', '周二', '周三', '周四', '周五',
                            '教室', '班级', '课程', '时间'}
                if phrase not in skip_words and len(phrase) <= 4:
                    teachers_found.append(phrase)

        time_match = re.search(r'(\d{1,2}):(\d{2})\s*[-—–]\s*(\d{1,2}):(\d{2})', line)
        if time_match:
            time_slots.append(f'{time_match.group(1)}:{time_match.group(2)}-{time_match.group(3)}:{time_match.group(4)}')

    ocr_result = json.dumps({
        'courses': courses_found[:20],
        'teachers': list(set(t for t in teachers_found if t not in courses_found))[:10],
        'time_slots': list(set(time_slots))[:10]
    }, ensure_ascii=False)

    img_record = ScheduleImage(image_path=image_path, raw_text=raw_text, ocr_result=ocr_result,
                               semester_id=get_current_semester_id())
    db.session.add(img_record)

    # 自动填入课表
    added = 0
    period_order = [(d, p) for d in range(5) for p in range(1, MAX_PERIOD + 1)]
    idx = 0
    for c in courses_found:
        skip_keywords = ['榆中县', '职业技术学校', '课程表', '教室', '新能源班']
        if any(kw in c for kw in skip_keywords) or len(c) < 4:
            continue
        if idx < len(period_order):
            d, p = period_order[idx]
            existing = Schedule.query.filter_by(day_of_week=d, period=p, semester_id=get_current_semester_id()).first()
            if not existing:
                db.session.add(Schedule(day_of_week=d, period=p, course_name=c,
                                       semester_id=get_current_semester_id()))
                added += 1
            idx += 1

    db.session.commit()

    msg = f'课表图片已上传'
    if added > 0:
        msg += f'，自动识别并填入 {added} 条课程'
    if courses_found:
        msg += f' 识别到 {len(courses_found)} 门课程'
    if teachers_found:
        msg += f'、{len(set(teachers_found))} 位教师'
    flash(msg)

    return redirect(url_for('schedule_view'))


@app.route('/schedule/parse_sheet', methods=['POST'])
def schedule_parse_sheet():
    """解析指定sheet的Excel课表"""
    file_path = session.get('excel_path', '')  # 只信任 session（防任意文件删除）
    sheet_name = request.form.get('sheet_name', '')

    if not file_path or not os.path.exists(file_path):
        flash('文件不存在或已过期，请重新上传')
        session.pop('excel_path', None)
        return redirect(url_for('schedule_view'))

    try:
        # H12：先解析（纯读取），成功后才清空旧课表，失败时原数据完好
        courses = parse_excel_schedule(file_path, sheet_name)
        sem_id = get_current_semester_id()
        Schedule.query.filter_by(semester_id=sem_id).delete() if sem_id else None
        added = 0
        for c in courses:
            db.session.add(Schedule(
                day_of_week=c['day_of_week'],
                period=c['period'],
                course_name=c['course_name'],
                teacher=c.get('teacher', ''),
                location=c.get('location', ''),
                is_training=c.get('is_training', False),
                semester_id=sem_id
            ))
            added += 1
        db.session.commit()
        flash(f'已从「{sheet_name}」导入 {added} 条课程')
    except Exception as e:
        flash(f'解析失败: {_safe_err(e)}')
    finally:
        # 纵深防御：仅删除 UPLOAD_FOLDER 内的文件
        try:
            real_upload = os.path.realpath(UPLOAD_FOLDER) + os.sep
            if os.path.realpath(file_path).startswith(real_upload):
                os.remove(file_path)
        except Exception:
            pass

    return redirect(url_for('schedule_view'))


# ── 教师课表（课表管理-第二部分）──
# ══════════════════════════════════════════════

@app.route('/schedule/teachers')
@login_required
def schedule_teachers():
    sem_id = get_current_semester_id()
    q = TeacherSchedule.query
    if sem_id:
        q = q.filter_by(semester_id=sem_id)
    records = q.order_by(TeacherSchedule.id.desc()).all()
    # 选中教师（?id= 或默认第一个）
    sel_id = request.args.get('id', type=int)
    selected = None
    for r in records:
        if r.id == sel_id:
            selected = r
            break
    if selected is None and records:
        selected = records[0]
    # 解析课程 → week 结构 {day: {period: [课程]}}
    week = {d: {} for d in range(5)}
    try:
        courses = json.loads(selected.courses_json or '[]') if selected else []
    except Exception:
        courses = []
    if not isinstance(courses, list):
        courses = []
    for c in courses:
        d = c.get('day_of_week')
        p = c.get('period')
        if d in week and p:
            week[d].setdefault(p, []).append(c)
    # 课程配色（与班级课表一致）
    palette = ['#e6f7ff', '#f6ffed', '#fff7e6', '#fce4ec', '#f3e5f5',
               '#e0f2f1', '#fff8e1', '#fbe9e7', '#e8eaf6', '#f1f8e9']
    course_color = {}
    all_courses = list({c.get('course_name', '') for c in courses if c.get('course_name')})
    for i, cn in enumerate(all_courses):
        course_color[cn] = palette[i % len(palette)]
    return render_template('teachers_schedule.html', records=records, selected=selected,
                           week=week, course_color=course_color,
                           day_names=DAY_NAMES, max_period=MAX_PERIOD,
                           period_times=PERIOD_TIMES if 'PERIOD_TIMES' in globals() else {},
                           now=datetime.now())


@app.route('/schedule/teachers/add', methods=['POST'])
@login_required
def schedule_teacher_add():
    teacher_name = request.form.get('teacher_name', '').strip()
    file = request.files.get('teacher_image')
    if not teacher_name:
        flash('请填写教师姓名')
        return redirect(url_for('schedule_teachers'))
    if not file or not file.filename:
        flash('请选择课表文件（xlsx 或图片）')
        return redirect(url_for('schedule_teachers'))
    ext = _safe_upload_ext(file.filename, ALLOWED_SCHEDULE_IMAGE_EXTENSIONS | ALLOWED_EXCEL_EXTENSIONS)
    if not ext:
        flash('仅支持 xls/xlsx 或 jpg/png/gif/webp/heic/heif 图片')
        return redirect(url_for('schedule_teachers'))
    name = f'tsched_{datetime.now().strftime("%Y%m%d%H%M%S")}_{random.randint(1000,9999)}.{ext}'
    save_path = os.path.join(UPLOAD_FOLDER, name)
    file.save(save_path)
    courses_json = '[]'
    image_path = ''
    if ext in ALLOWED_EXCEL_EXTENSIONS:
        # xlsx：先列出 sheet 页（与班级课表一致），多 sheet 时引导选择
        try:
            sheets = []
            if ext == 'xls':
                import xlrd
                wb = xlrd.open_workbook(save_path)
                sheets = wb.sheet_names()
            else:
                from openpyxl import load_workbook
                wb = load_workbook(save_path, read_only=True)
                sheets = wb.sheetnames
            if len(sheets) > 1:
                session['teacher_excel_path'] = save_path
                session['teacher_name'] = teacher_name
                return render_template('teachers_schedule_sheets.html',
                                       sheets=sheets, file_path=save_path,
                                       teacher_name=teacher_name, now=datetime.now())
            sheet_name = sheets[0] if sheets else None
            courses = parse_excel_schedule(save_path, sheet_name)
            courses_json = json.dumps(courses, ensure_ascii=False)
            try:
                os.remove(save_path)
            except Exception:
                pass
        except Exception as e:
            flash(f'课表解析失败: {_safe_err(e)}')
            try:
                os.remove(save_path)
            except Exception:
                pass
            return redirect(url_for('schedule_teachers'))
    else:
        image_path = f'uploads/{name}'
    rec = TeacherSchedule(teacher_name=teacher_name, image_path=image_path,
                          courses_json=courses_json,
                          semester_id=get_current_semester_id())
    db.session.add(rec)
    db.session.commit()
    flash(f'教师「{teacher_name}」课表已添加')
    return redirect(url_for('schedule_teachers', id=rec.id))


@app.route('/schedule/teachers/parse_sheet', methods=['POST'])
@login_required
def schedule_teacher_parse_sheet():
    """教师课表：解析指定 sheet 的 Excel 课表（多 sheet 文件选择后调用）"""
    file_path = session.get('teacher_excel_path', '')  # 只信任 session（防任意文件删除）
    sheet_name = request.form.get('sheet_name', '')
    teacher_name = session.get('teacher_name', '').strip() or request.form.get('teacher_name', '').strip()

    if not file_path or not os.path.exists(file_path):
        flash('文件不存在或已过期，请重新上传')
        session.pop('teacher_excel_path', None)
        session.pop('teacher_name', None)
        return redirect(url_for('schedule_teachers'))
    if not teacher_name:
        flash('教师姓名丢失，请重新上传')
        return redirect(url_for('schedule_teachers'))

    rec = None
    try:
        courses = parse_excel_schedule(file_path, sheet_name)
        rec = TeacherSchedule(teacher_name=teacher_name,
                              courses_json=json.dumps(courses, ensure_ascii=False),
                              semester_id=get_current_semester_id())
        db.session.add(rec)
        db.session.commit()
        flash(f'教师「{teacher_name}」课表已从「{sheet_name}」导入 {len(courses)} 条课程')
    except Exception as e:
        flash(f'解析失败: {_safe_err(e)}')
    finally:
        # 纵深防御：仅删除 UPLOAD_FOLDER 内的文件
        try:
            real_upload = os.path.realpath(UPLOAD_FOLDER) + os.sep
            if os.path.realpath(file_path).startswith(real_upload):
                os.remove(file_path)
        except Exception:
            pass
        session.pop('teacher_excel_path', None)
        session.pop('teacher_name', None)

    return redirect(url_for('schedule_teachers', id=rec.id if rec else None))


@app.route('/schedule/teachers/<int:id>/delete', methods=['POST'])
@login_required
def schedule_teacher_delete(id):
    rec = db.get_or_404(TeacherSchedule, id)
    _safe_remove(os.path.join(BASE_DIR, 'static'), rec.image_path)
    db.session.delete(rec)
    db.session.commit()
    flash('教师课表已删除')
    return redirect(url_for('schedule_teachers'))


# ══════════════════════════════════════════════
# 导出功能
# ══════════════════════════════════════════════

def _export_excel_generic(headers, rows, filename):
    """通用Excel导出"""
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, Border, Side, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = 'Sheet1'

    # 表头
    header_font = Font(bold=True, size=11)
    header_fill = PatternFill(start_color='4472C4', end_color='4472C4', fill_type='solid')
    header_font_white = Font(bold=True, size=11, color='FFFFFF')
    thin_border = Border(
        left=Side(style='thin'),
        right=Side(style='thin'),
        top=Side(style='thin'),
        bottom=Side(style='thin')
    )

    for ci, h in enumerate(headers, 1):
        cell = ws.cell(row=1, column=ci, value=h)
        cell.font = header_font_white
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.border = thin_border

    # 数据
    for ri, row in enumerate(rows, 2):
        for ci, val in enumerate(row, 1):
            cell = ws.cell(row=ri, column=ci, value=val)
            cell.border = thin_border
            cell.alignment = Alignment(horizontal='center', vertical='center')

    # 列宽自适应
    for col in ws.columns:
        max_length = 0
        col_letter = col[0].column_letter
        for cell in col:
            try:
                if cell.value:
                    max_length = max(max_length, len(str(cell.value)))
            except Exception:
                pass
        ws.column_dimensions[col_letter].width = min(max(max_length + 2, 8), 40)

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    return send_file(output, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                    as_attachment=True, download_name=filename, max_age=0)


def _export_pdf_generic(title, headers, rows, filename):
    """通用PDF导出（支持中文）"""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import (SimpleDocTemplate, Table, TableStyle,
                                     Paragraph, Spacer, PageBreak)
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    # 注册中文字体
    chinese_font = None
    for font_path in [
        '/System/Library/Fonts/PingFang.ttc',  # macOS PingFang
        '/System/Library/Fonts/STHeiti Light.ttc',
        '/System/Library/Fonts/Helvetica.ttc',
        '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',  # Linux
        '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
    ]:
        if os.path.exists(font_path):
            try:
                pdfmetrics.registerFont(TTFont('ChineseFont', font_path))
                chinese_font = 'ChineseFont'
                break
            except Exception:
                continue
    
    # 若找不到中文字体，fallback 到 Helvetica
    font_name = chinese_font if chinese_font else 'Helvetica'
    font_bold = chinese_font if chinese_font else 'Helvetica-Bold'

    output = io.BytesIO()
    doc = SimpleDocTemplate(output, pagesize=landscape(A4),
                           topMargin=15*mm, bottomMargin=15*mm,
                           leftMargin=10*mm, rightMargin=10*mm)

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle('Title2', parent=styles['Title'],
                                 fontSize=16, leading=20, spaceAfter=10,
                                 fontName=font_name)

    elements = []
    elements.append(Paragraph(title, title_style))
    elements.append(Spacer(1, 10))

    # 准备数据
    table_data = [headers]
    for row in rows:
        table_data.append([str(v) if v is not None else '' for v in row])

    col_count = len(headers)
    page_width = landscape(A4)[0] - 20*mm
    col_width = max(40, page_width / col_count)

    table = Table(table_data, colWidths=[col_width] * col_count, repeatRows=1)
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#4472C4')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('FONTNAME', (0, 0), (-1, 0), font_bold),
        ('FONTSIZE', (0, 0), (-1, 0), 9),
        ('FONTSIZE', (0, 1), (-1, -1), 8),
        ('FONTNAME', (0, 1), (-1, -1), font_name),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F2F7FB')]),
    ]))
    elements.append(table)
    doc.build(elements)
    output.seek(0)
    return send_file(output, mimetype='application/pdf',
                    as_attachment=True, download_name=filename, max_age=0)


@app.route('/export/attendance')
def export_attendance():
    fmt = request.args.get('format', 'excel')
    detail = request.args.get('detail', '')
    filter_student = request.args.get('student', '').strip()
    filter_start = request.args.get('start', '')
    filter_end = request.args.get('end', '')
    
    # 构建基础查询
    base_query = Attendance.query
    _sem_id = get_current_semester_id()
    if _sem_id:  # H10：导出限定当前学期，防混入其他学期
        base_query = base_query.filter_by(semester_id=_sem_id)
    if filter_start:
        try: base_query = base_query.filter(Attendance.date >= date.fromisoformat(filter_start))
        except Exception: pass
    if filter_end:
        try: base_query = base_query.filter(Attendance.date <= date.fromisoformat(filter_end))
        except Exception: pass
    
    if filter_student:
        qs = Student.query.filter(Student.name.contains(filter_student))
        qs = qs.filter_by(semester_id=get_current_semester_id())
        students = qs.all()
        if students:
            ids = [s.id for s in students]
            base_query = base_query.filter(Attendance.student_id.in_(ids))
        else:
            students = []
    else:
        students = get_semester_students()
    
    if detail:
        headers = ['日期', '姓名', '状态', '原因', '课程', '课时', '凭证图片']
        status_names = {'present': '出勤', 'late': '迟到', 'sick': '病假', 'personal': '事假', 'truant': '旷课'}
        rows = []
        for s in students:
            records = base_query.filter_by(student_id=s.id).order_by(Attendance.date).all()
            for r in records:
                if r.status == 'present':
                    continue
                rows.append([r.date.isoformat(), s.name, status_names.get(r.status, r.status),
                            r.reason or '', r.course_name or '', popcount(r.period) or 1, r.image_path or ''])
    else:
        headers = ['姓名', '病假(节)', '事假(节)', '旷课(节)', '迟到(次)', '总缺勤', '原因摘要', '凭证数']
        rows = []
        for s in students:
            records = base_query.filter_by(student_id=s.id).all()
            sick = sum(popcount(r.period) for r in records if r.status == 'sick')
            personal = sum(popcount(r.period) for r in records if r.status == 'personal')
            truant = sum(popcount(r.period) for r in records if r.status == 'truant')
            late = sum(1 for r in records if r.status == 'late')
            total = sick + personal + truant
            reasons = '; '.join(set(r.reason for r in records if r.status != 'present' and r.reason))[:100]
            images = len([r for r in records if r.image_path])
            rows.append([s.name, sick, personal, truant, late, total, reasons, images])

    if fmt == 'pdf':
        if detail:
            # 带图片的PDF导出
            buf = _export_attendance_detail_pdf(rows, headers)
        else:
            buf = _export_pdf_generic('考勤统计报表', headers, rows, '考勤统计.pdf')
    else:
        if detail:
            buf = _export_attendance_detail_excel(rows, headers)
        else:
            buf = _export_excel_generic(headers, rows, '考勤统计.xlsx')
    return buf


def _export_attendance_detail_pdf(rows, headers):
    """考勤明细PDF导出（含图片，每页最多2张）"""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import (SimpleDocTemplate, Paragraph, Spacer, Image as RLImage,
                                    Table, TableStyle, PageBreak)
    from reportlab.lib import colors
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    
    chinese_font = 'Helvetica'
    for fp in ['/System/Library/Fonts/PingFang.ttc', '/System/Library/Fonts/STHeiti Light.ttc']:
        if os.path.exists(fp):
            try:
                pdfmetrics.registerFont(TTFont('CnFont', fp))
                chinese_font = 'CnFont'
                break
            except Exception:
                continue
    
    output = io.BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4,
                           topMargin=15*mm, bottomMargin=15*mm,
                           leftMargin=15*mm, rightMargin=15*mm)
    
    style = ParagraphStyle('N', fontName=chinese_font, fontSize=10, leading=14)
    
    elements = []
    img_count = 0
    for row in rows:
        date_str, name, status, reason, course, period, img_path = row[:7]
        elements.append(Paragraph(
            f'<b>{date_str}</b> {name} | {status} | {course or "-"} 课时{period} | {reason or ""}',
            style))
        elements.append(Spacer(1, 4))
        
        if img_path:
            full_path = os.path.join(BASE_DIR, 'static', img_path)
            if os.path.exists(full_path):
                try:
                    img = RLImage(full_path, width=400, height=300, kind='proportional')
                    elements.append(img)
                    img_count += 1
                except Exception:
                    elements.append(Paragraph(f'[图片: {img_path}]', style))
            elements.append(Spacer(1, 4))
        
        if img_count >= 2:
            elements.append(PageBreak())
            img_count = 0
    
    doc.build(elements)
    output.seek(0)
    return send_file(output, mimetype='application/pdf', as_attachment=True,
                    download_name=f'考勤明细_{date.today().isoformat()}.pdf')


def _export_attendance_detail_excel(rows, headers):
    """考勤明细Excel导出（含嵌入图片，格式同处分导出）"""
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image as XLImage
    from openpyxl.styles import Font, Alignment, Border, Side
    
    wb = Workbook()
    ws = wb.active
    ws.title = '考勤明细'
    
    headers = ['日期', '姓名', '状态', '原因', '课程', '课时', '图片']
    hf = Font(bold=True, size=11)
    thin = Border(left=Side('thin'), right=Side('thin'), top=Side('thin'), bottom=Side('thin'))
    align = Alignment(horizontal='center', vertical='center', wrap_text=True)
    
    for ci, h in enumerate(headers, 1):
        c = ws.cell(row=1, column=ci, value=h)
        c.font = hf; c.border = thin; c.alignment = align
    
    for ri, row in enumerate(rows, 2):
        date_str, name, status, reason, course, period, img_path = row[:7]
        ws.cell(row=ri, column=1, value=date_str).border = thin
        ws.cell(row=ri, column=2, value=name).border = thin
        ws.cell(row=ri, column=3, value=status).border = thin
        ws.cell(row=ri, column=4, value=reason).border = thin
        ws.cell(row=ri, column=5, value=course or '').border = thin
        ws.cell(row=ri, column=6, value=period).border = thin
        
        if img_path:
            full = os.path.join(BASE_DIR, 'static', img_path)
            if os.path.exists(full):
                try:
                    img = XLImage(full)
                    aspect = img.width / img.height if img.height else 1
                    img.width = min(300, img.width)
                    img.height = img.width / aspect
                    ws.add_image(img, f'G{ri}')
                    ws.column_dimensions['G'].width = max(25, img.width * 0.15)
                except Exception:
                    pass
        ws.row_dimensions[ri].height = max(60, 130)
    
    for ci, w in enumerate([14, 12, 10, 22, 16, 8], 1):
        ws.column_dimensions[chr(64 + ci)].width = w
    ws.column_dimensions['G'].width = 30
    
    buf = io.BytesIO(); wb.save(buf); buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f'考勤明细_{date.today().isoformat()}.xlsx')


@app.route('/export/grades')
def export_grades():
    fmt = request.args.get('format', 'excel')
    subject = request.args.get('subject', '')
    current_subject = subject if subject else request.form.get('subject', '')
    subjects = get_subjects()
    if not current_subject or current_subject not in subjects:
        current_subject = subjects[0] if subjects else ''
    
    students = get_semester_students()
    
    # 按模板格式导出：标题行 → 学期行 → 科目行 → 评分类型行 → 数据行
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, Border, Side, PatternFill
    wb = Workbook()
    ws = wb.active
    ws.title = f'{current_subject}评价'
    
    # 样式
    title_font = Font(name='黑体', size=16, bold=True)
    header_font = Font(name='黑体', size=11, bold=True)
    normal_font = Font(name='仿宋', size=10)
    center = Alignment(horizontal='center', vertical='center', wrap_text=True)
    thin = Border(left=Side('thin'), right=Side('thin'), top=Side('thin'), bottom=Side('thin'))
    header_fill = PatternFill(start_color='D9E1F2', end_color='D9E1F2', fill_type='solid')
    
    # 标题行
    ws.merge_cells('A1:F1')
    ws.cell(row=1, column=1, value='榆中县职业技术学校学生学习综合评价表').font = title_font
    ws.cell(row=1, column=1).alignment = center
    ws.row_dimensions[1].height = 35
    
    # 学期行
    ws.merge_cells('A2:F2')
    _sem = db.session.get(Semester, get_current_semester_id()) if get_current_semester_id() else None
    ws.cell(row=2, column=1, value=f'{_sem.name if _sem else "当前"} 学期').font = Font(name='黑体', size=12)
    ws.cell(row=2, column=1).alignment = center
    ws.row_dimensions[2].height = 22
    
    # 科目行
    ws.merge_cells('A3:F3')
    ws.cell(row=3, column=1, value=f'科目：{current_subject}').font = header_font
    ws.cell(row=3, column=1).alignment = center
    
    # 评分类型行
    score_headers = ['序号', '姓名', '课堂表现', '作业质量', '课堂笔记', '考试成绩', '学科综合成绩']
    for ci, h in enumerate(score_headers, 1):
        c = ws.cell(row=4, column=ci, value=h)
        c.font = header_font; c.fill = header_fill; c.alignment = center; c.border = thin
    
    # 数据行
    for ri, s in enumerate(students, 5):
        g = Grade.query.filter_by(student_id=s.id, subject=current_subject, semester_id=get_current_semester_id()).first()
        ws.cell(row=ri, column=1, value=ri-4).font = normal_font
        ws.cell(row=ri, column=1).alignment = center
        ws.cell(row=ri, column=1).border = thin
        ws.cell(row=ri, column=2, value=s.name).font = normal_font
        ws.cell(row=ri, column=2).alignment = center
        ws.cell(row=ri, column=2).border = thin
        if g:
            for ci, val in enumerate([g.performance_score, g.homework_score, g.notes_score, g.exam_score, g.comprehensive_score], 3):
                c = ws.cell(row=ri, column=ci, value=val)
                c.font = normal_font; c.alignment = center; c.border = thin
        else:
            for ci in range(3, 8):
                ws.cell(row=ri, column=ci).border = thin
    
    # 列宽
    for ci, w in enumerate([8, 12, 12, 12, 12, 12, 14], 1):
        ws.column_dimensions[chr(64 + ci) if ci < 27 else 'A'].width = w
    
    buf = io.BytesIO(); wb.save(buf); buf.seek(0)
    
    if fmt == 'pdf':
        def _g(sid):
            # H10：PDF 分支同样限定当前学期
            g = Grade.query.filter_by(student_id=sid, subject=current_subject, semester_id=get_current_semester_id()).first()
            return g
        buf = _export_pdf_generic(f'{current_subject}综合评价', score_headers,
                                 [[ri-4, s.name,
                                   (_g(s.id).performance_score if _g(s.id) else 0),
                                   (_g(s.id).homework_score if _g(s.id) else 0),
                                   (_g(s.id).notes_score if _g(s.id) else 0),
                                   (_g(s.id).exam_score if _g(s.id) else 0),
                                   (_g(s.id).comprehensive_score if _g(s.id) else '')]
                                  for ri, s in enumerate(students, 5)], f'{current_subject}_评价.pdf')
    
    return send_file(buf, as_attachment=True, download_name=f'{current_subject}_综合评价_{date.today().isoformat()}.xlsx')


# ── 任课管理 ──
# ══════════════════════════════════════════════

@app.route('/teaching')
@login_required
def teaching():
    """任课管理主页面：显示当前学期的科目列表（卡片式）"""
    sem_id = get_current_semester_id()
    q = Subject.query.filter_by(source='teaching')
    if sem_id:
        q = q.filter_by(semester_id=sem_id)
    subjects = q.order_by(Subject.id).all()
    # 每个科目统计学生人数
    subject_data = []
    for sub in subjects:
        count_q = CourseStudent.query.filter_by(course_id=sub.id)
        if sem_id:
            count_q = count_q.filter_by(semester_id=sem_id)
        student_count = count_q.count()
        subject_data.append({
            'subject': sub,
            'student_count': student_count
        })
    return render_template('teaching.html', subject_data=subject_data)


@app.route('/teaching/<int:course_id>/students')
@login_required
def teaching_students(course_id):
    """查看某科目的学生列表（含成绩管理）"""
    sem_id = get_current_semester_id()
    subject = db.get_or_404(Subject, course_id)
    q = CourseStudent.query.filter_by(course_id=course_id)
    if sem_id:
        q = q.filter_by(semester_id=sem_id)
    students = q.order_by(CourseStudent.id).all()
    # 查询每个学生的成绩（从独立的 TeachingGrade 表，不操作主 Student/Grade）
    grade_data = {}
    for cs in students:
        g = TeachingGrade.query.filter_by(course_student_id=cs.id, course_id=course_id, semester_id=sem_id).first()
        grade_data[cs.id] = {'grade': g}
    return render_template('teaching.html', subject=subject, students=students, grade_data=grade_data)


@app.route('/teaching/<int:course_id>/grades/save', methods=['POST'])
@login_required
def teaching_grades_save(course_id):
    """保存任课科目下所有学生的成绩（独立 TeachingGrade 表，不操作主 Student/Grade）"""
    sem_id = get_current_semester_id()
    subject = db.get_or_404(Subject, course_id)
    for key, val in request.form.items():
        if key.startswith('perf_'):
            cs_id = int(key.split('_')[1])
            cs = db.session.get(CourseStudent, cs_id)
            if not cs:
                continue
            perf = float(val or 0)
            hw = float(request.form.get(f'hw_{cs_id}', 0) or 0)
            notes = float(request.form.get(f'notes_{cs_id}', 0) or 0)
            exam = float(request.form.get(f'exam_{cs_id}', 0) or 0)
            if perf == 0 and hw == 0 and notes == 0 and exam == 0:
                continue
            g = TeachingGrade.query.filter_by(course_student_id=cs_id, course_id=course_id, semester_id=sem_id).first()
            if not g:
                g = TeachingGrade(course_student_id=cs_id, course_id=course_id, semester_id=sem_id)
                db.session.add(g)
            g.performance_score = perf
            g.homework_score = hw
            g.notes_score = notes
            g.exam_score = exam
            g.calc_comprehensive()
    db.session.commit()
    flash(f'「{subject.name}」成绩已保存')
    return redirect(url_for('teaching_students', course_id=course_id))


@app.route('/teaching/<int:course_id>/import', methods=['POST'])
@login_required
def teaching_import(course_id):
    """导入学生：文本批量输入 或 Excel导入"""
    sem_id = get_current_semester_id()
    subject = db.get_or_404(Subject, course_id)
    count = 0

    # 方式1：文本框批量导入（每行一个姓名）
    names_text = request.form.get('names', '').strip()
    if names_text:
        names = [n.strip() for n in names_text.split('\n') if n.strip()]
        for name in names:
            # 检查是否已存在该学生
            existing = CourseStudent.query.filter_by(
                name=name, course_id=course_id, semester_id=sem_id
            ).first()
            if not existing:
                cs = CourseStudent(name=name, course_id=course_id,
                                   semester_id=sem_id)
                db.session.add(cs)
                count += 1
        if count:
            db.session.commit()
            flash(f'成功导入 {count} 名学生到「{subject.name}」')
        else:
            flash('未导入任何学生（可能已全部存在）')
        return redirect(url_for('teaching_students', course_id=course_id))

    # 方式2：Excel导入
    file = request.files.get('file')
    if file and file.filename:
        ext = _safe_upload_ext(file.filename, ALLOWED_EXCEL_EXTENSIONS)
        if not ext:
            flash('请上传Excel文件 (.xls/.xlsx)')
            return redirect(url_for('teaching_students', course_id=course_id))

        import tempfile
        import os
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=f'.{ext}')
        file.save(tmp.name)
        tmp.close()
        try:
            names = []
            if ext == 'xls':
                import xlrd
                wb = xlrd.open_workbook(tmp.name)
                sheet = wb.sheet_by_index(0)
                for r in range(sheet.nrows):
                    val = str(sheet.cell_value(r, 0)).strip()
                    if val:
                        names.append(val)
            else:
                from openpyxl import load_workbook
                wb = load_workbook(tmp.name, read_only=True, data_only=True)
                ws = wb.active
                for row in ws.iter_rows(values_only=True):
                    if row[0] is not None:
                        val = str(row[0]).strip()
                        if val:
                            names.append(val)
                wb.close()
            for name in names:
                existing = CourseStudent.query.filter_by(
                    name=name, course_id=course_id, semester_id=sem_id
                ).first()
                if not existing:
                    cs = CourseStudent(name=name, course_id=course_id,
                                       semester_id=sem_id)
                    db.session.add(cs)
                    count += 1
            if count:
                db.session.commit()
                flash(f'从Excel成功导入 {count} 名学生到「{subject.name}」')
            else:
                flash('Excel中未找到有效学生数据或已全部存在')
        except Exception as e:
            flash(f'Excel解析失败: {_safe_err(e)}')
        finally:
            os.unlink(tmp.name)
        return redirect(url_for('teaching_students', course_id=course_id))

    flash('请提供学生姓名（文本框输入）或上传Excel文件')
    return redirect(url_for('teaching_students', course_id=course_id))


@app.route('/teaching/<int:course_id>/student/<int:id>/delete', methods=['POST'])
@login_required
def teaching_student_delete(course_id, id):
    """删除任课科目下的某个学生"""
    cs = db.get_or_404(CourseStudent, id)
    # v1.1.4：先删关联的 TeachingGrade，防孤儿数据
    TeachingGrade.query.filter_by(course_student_id=id).delete()
    db.session.delete(cs)
    db.session.commit()
    flash('已删除该学生')
    return redirect(url_for('teaching_students', course_id=course_id))


@app.route('/teaching/add-course', methods=['POST'])
@login_required
def teaching_add_course():
    """添加任课科目（名称+教师）"""
    name = request.form.get('name', '').strip()
    teacher = request.form.get('teacher', '').strip()
    class_name = request.form.get('class_name', '').strip()
    if not name:
        flash('请输入科目名称')
        return redirect(url_for('teaching'))
    # 检查当前学期是否已存在同名科目
    sem_id = get_current_semester_id()
    existing = Subject.query.filter_by(name=name, source='teaching', semester_id=sem_id).first()
    if existing:
        flash(f'科目「{name}」已存在')
        return redirect(url_for('teaching'))
    subject = Subject(name=name, teacher=teacher, semester_id=sem_id, source='teaching')
    db.session.add(subject)
    db.session.commit()
    flash(f'科目「{name}」已添加，教师: {teacher or "未设置"}')
    return redirect(url_for('teaching'))


@app.route('/teaching/<int:id>/delete-course', methods=['POST'])
@login_required
def teaching_delete_course(id):
    """删除科目及关联学生"""
    subject = db.get_or_404(Subject, id)
    name = subject.name
    # v1.1.4：先删该科目 CourseStudent 关联的 TeachingGrade，防孤儿数据
    cs_ids = [cs.id for cs in CourseStudent.query.filter_by(course_id=id).all()]
    if cs_ids:
        TeachingGrade.query.filter(TeachingGrade.course_student_id.in_(cs_ids)).delete(synchronize_session=False)
    # 删除关联的CourseStudent
    CourseStudent.query.filter_by(course_id=id).delete()
    # 也清理成绩表中的该科目记录（H8：必须限定当前学期，防跨学期误删同名科目成绩）
    grade_q = Grade.query.filter_by(subject=name)
    sem_id = get_current_semester_id()
    if sem_id:
        grade_q = grade_q.filter_by(semester_id=sem_id)
    grade_q.delete()
    db.session.delete(subject)
    db.session.commit()
    flash(f'科目「{name}」及其关联学生已删除')
    return redirect(url_for('teaching'))


# ══════════════════════════════════════════════
# ── 科目管理 ──
# ══════════════════════════════════════════════
@app.route('/subject/add', methods=['POST'])
def subject_add():
    name = request.form.get('name', '').strip()
    if not name:
        flash('请输入科目名称')
    elif Subject.query.filter_by(name=name, source='grade', semester_id=get_current_semester_id()).first():
        flash(f'科目「{name}」已存在')
    else:
        db.session.add(Subject(name=name, teacher=request.form.get('teacher', '').strip(),
                               semester_id=get_current_semester_id(), source='grade'))
        db.session.commit()
        flash(f'科目「{name}」已添加')
    return redirect(url_for('grades'))


@app.route('/subject/<int:id>/delete', methods=['POST'])
def subject_delete(id):
    s = db.get_or_404(Subject, id)
    name = s.name
    Grade.query.filter_by(subject=name, semester_id=get_current_semester_id()).delete()
    db.session.delete(s)
    db.session.commit()
    flash(f'科目「{name}」已删除')
    return redirect(url_for('grades'))


# ── 实训管理 ──
# ══════════════════════════════════════════════

@app.route('/export/training')
def export_training():
    fmt = request.args.get('format', 'excel')
    projects = get_semester_projects()
    students = get_semester_students()

    headers = ['姓名', '学号']
    for p in projects:
        headers.append(f'{p.name}(平均分)')
        headers.append(f'{p.name}(次数)')
    headers.append('总项目数')

    rows = []
    for s in students:
        records = TrainingRecord.query.filter_by(student_id=s.id, semester_id=get_current_semester_id()).all()
        row = [s.name, s.student_id]
        total_projects = 0
        for p in projects:
            project_records = [r for r in records if r.project_id == p.id]
            if project_records:
                avg = round(sum(r.score for r in project_records) / len(project_records), 1)
                row.append(avg)
                row.append(len(project_records))
                total_projects += 1
            else:
                row.append('')
                row.append(0)
        row.append(total_projects)
        rows.append(row)

    if fmt == 'pdf':
        return _export_pdf_generic('实训统计报表', headers, rows, '实训统计.pdf')
    return _export_excel_generic(headers, rows, '实训统计.xlsx')


@app.route('/export/schedule')
def export_schedule():
    fmt = request.args.get('format', 'excel')
    headers = ['节次', '周一', '周二', '周三', '周四', '周五']
    rows = []
    schedule_data = get_semester_schedule()
    week = {d: {} for d in range(5)}
    for s in schedule_data:
        if s.day_of_week in week:
            week[s.day_of_week][s.period] = s

    for p in range(1, MAX_PERIOD + 1):
        row = [f'第{p}节']
        for d in range(5):
            s = week[d].get(p)
            if s:
                parts = [s.course_name]
                if s.teacher:
                    parts.append(s.teacher)
                if s.location:
                    parts.append(s.location)
                row.append(' / '.join(parts))
            else:
                row.append('')
        rows.append(row)

    if fmt == 'pdf':
        return _export_pdf_generic('班级课表', headers, rows, '班级课表.pdf')
    return _export_excel_generic(headers, rows, '班级课表.xlsx')


# ══════════════════════════════════════════════
# 数据管理（全量导出+恢复+加密备份）
# ══════════════════════════════════════════════

# S1：备份目录从 static 移出（static 免登录直出，明文库泄露源）
# fnOS 部署走 TRIM_PKGVAR 持久化目录；本地走 instance/
if _trim_pkgvar:
    BACKUP_DIR = os.path.join(_trim_pkgvar, 'backups')
else:
    BACKUP_DIR = os.path.join(BASE_DIR, 'instance', 'backups')
os.makedirs(BACKUP_DIR, exist_ok=True)
try:
    os.chmod(BACKUP_DIR, 0o700)
except Exception:
    pass

# 当前数据库 schema 版本号（每修改表结构时递增）
SCHEMA_VERSION = '1.0.36'


def _get_db_path():
    """获取当前用户的数据库文件路径（支持旧路径回退）"""
    try:
        uid = session.get('user_id')
        if uid:
            new_path = os.path.join(USER_DB_DIR, f'u{uid}.db')
            # 新路径存在则直接返回
            if os.path.exists(new_path):
                return new_path
            # 新路径不存在，检查旧路径（升级兼容）
            old_path = os.path.join(BASE_DIR, 'instance', 'users', f'u{uid}.db')
            if os.path.exists(old_path):
                return old_path
            return new_path  # 都不存在也返回新路径（后续会自动创建）
    except Exception:
        pass
    trim_pkgvar = os.environ.get('TRIM_PKGVAR', '')
    if trim_pkgvar:
        return os.path.join(trim_pkgvar, 'master.db')
    return MASTER_DB_PATH


def _get_db_size():
    """获取数据库文件大小（人类可读）"""
    path = _get_db_path()
    if not os.path.exists(path):
        return '文件不存在'
    size = os.path.getsize(path)
    for unit in ['B', 'KB', 'MB', 'GB']:
        if size < 1024:
            return f'{size:.1f} {unit}'
        size /= 1024
    return f'{size:.1f} GB'


# ── 加密备份辅助函数 ──

def _get_user_key(user_id):
    """获取用户的独立备份密钥（backup_key 随机生成，首次使用时初始化）。
    H1：不再从 password_hash 派生，用户改密不影响旧备份解密。"""
    old_uri = app.config.get('SQLALCHEMY_DATABASE_URI', '')
    switch_db(MASTER_DB_URI)
    try:
        user = db.session.get(MasterUser, user_id)
        if not user:
            return None
        if not user.backup_key:
            user.backup_key = urlsafe_b64encode(os.urandom(32)).decode()
            db.session.commit()
        return user.backup_key.encode()
    finally:
        if old_uri != MASTER_DB_URI:
            switch_db(old_uri)


def _get_legacy_key(user):
    """旧版备份密钥（password_hash 派生，仅用于解密旧备份的兼容 fallback）"""
    return urlsafe_b64encode(hashlib.sha256(user.password_hash.encode()).digest())


def _encrypt_backup(data: bytes, user_id: int) -> bytes:
    """加密备份数据，返回 CMB1 格式的字节流"""
    key = _get_user_key(user_id)
    f = Fernet(key)
    # 头部格式: CMB1|user_id|timestamp|schema_version
    header = f'CMB1|{user_id}|{datetime.now().isoformat()}|{SCHEMA_VERSION}\n'.encode()
    encrypted = f.encrypt(data)
    return header + encrypted


def _decrypt_backup(data: bytes, user_id: int):
    """解密 CMB1 备份数据，验证用户ID是否匹配"""
    header_end = data.index(b'\n')
    header = data[:header_end].decode()
    parts = header.split('|')
    if parts[0] != 'CMB1':
        raise ValueError('不支持的备份格式')
    file_user_id = int(parts[1])
    # file_timestamp = parts[2]
    file_schema_version = parts[3] if len(parts) >= 4 else ''
    if file_user_id != user_id:
        raise ValueError('此备份不属于当前用户')
    encrypted = data[header_end + 1:]
    key = _get_user_key(user_id)
    if not key:
        raise ValueError('用户不存在，无法解密')
    try:
        f = Fernet(key)
        return f.decrypt(encrypted), file_schema_version
    except Exception:
        # H1 兼容：旧版备份用 password_hash 派生密钥加密，改密前的老备份仍可解密
        old_uri = app.config.get('SQLALCHEMY_DATABASE_URI', '')
        switch_db(MASTER_DB_URI)
        try:
            user = db.session.get(MasterUser, user_id)
            if user:
                legacy = Fernet(_get_legacy_key(user))
                return legacy.decrypt(encrypted), file_schema_version
        finally:
            if old_uri != MASTER_DB_URI:
                switch_db(old_uri)
        raise ValueError('备份解密失败：密码可能已修改（旧备份请用修改前的密码重试，或重新导出）')


def _parse_cmb_header(data: bytes):
    """解析 CMB 文件头部，返回 dict 或 None"""
    try:
        header_end = data.index(b'\n')
        header = data[:header_end].decode()
        parts = header.split('|')
        return {
            'magic': parts[0],
            'user_id': int(parts[1]),
            'timestamp': parts[2],
            'schema_version': parts[3] if len(parts) >= 4 else '',
        }
    except (ValueError, IndexError, UnicodeDecodeError):
        return None


def _backup_owner(fname):
    """从备份文件名解析归属用户ID（字符串）；无法确认归属返回 None。
    .cmb 解析头部 user_id；.db 从自动备份文件名尾部的 _uid 解析。"""
    fname = os.path.basename(fname)
    if fname.endswith('.cmb'):
        try:
            with open(os.path.join(BACKUP_DIR, fname), 'rb') as f:
                head = _parse_cmb_header(f.read(512))
            if head:
                return str(head['user_id'])
        except Exception:
            pass
        return None
    if fname.endswith('.db'):
        # 格式：auto_backup_before_restore_{ts}_{uid}.db / auto_backup_before_reset_{ts}_{uid}.db
        m = re.search(r'^auto_backup_before_(?:restore|reset)_\d{8}_\d{6}_(\d+)\.db$', fname)
        if m:
            return m.group(1)
        return None
    return None


def _migrate_db_schema(db_path: str, from_version: str = ''):
    """前向兼容：对旧版本的备份数据库执行 schema 迁移（ALTER TABLE 增加缺失列）。
    v1.1.4：统一委托 _run_alter_migrations（完整迁移，覆盖 subject.source/
    schedule_image.semester_id/teacher_schedule.courses_json/communication_record visit_* 等
    全部历史新增列），修复旧 .cmb 备份恢复后缺列导致页面 500 的问题。"""
    _run_alter_migrations(db_path)


@app.route('/data')
@login_required
def data_management():
    """数据管理主页面"""
    stats = {
        'db_size': _get_db_size(),
        'student_count': Student.query.count(),
        'semester_count': Semester.query.count(),
        'attendance_count': Attendance.query.count(),
        'grade_count': Grade.query.count(),
        'discipline_count': Discipline.query.count(),
        'violation_count': ViolationRecord.query.count(),
        'fund_count': ClassFund.query.count(),
        'training_record_count': TrainingRecord.query.count(),
        'schedule_count': Schedule.query.count(),
        'subject_count': Subject.query.count(),
    }

    current_user_id = session.get('user_id')
    backups = []
    if os.path.exists(BACKUP_DIR):
        for fname in sorted(os.listdir(BACKUP_DIR), reverse=True):
            fpath = os.path.join(BACKUP_DIR, fname)
            if not os.path.isfile(fpath):
                continue
            mtime = datetime.fromtimestamp(os.path.getmtime(fpath))
            size = os.path.getsize(fpath)
            size_str = ''
            for unit in ['B', 'KB', 'MB', 'GB']:
                if size < 1024:
                    size_str = f'{size:.1f} {unit}'
                    break
                size /= 1024

            backup_item = {
                'name': fname,
                'size': size_str,
                'mtime': mtime.strftime('%Y-%m-%d %H:%M:%S'),
                'version': '-',
                'user_id': '-',
            }

            # .cmb 文件：解析头部获取版本号和用户信息
            if fname.endswith('.cmb'):
                try:
                    with open(fpath, 'rb') as f:
                        head = _parse_cmb_header(f.read(512))
                    if head:
                        backup_item['version'] = head['schema_version']
                        backup_item['user_id'] = head['user_id']
                except Exception:
                    pass
            # .db 文件：传统格式（归属从自动备份文件名解析）
            elif fname.endswith('.db'):
                backup_item['version'] = '旧版'
                backup_item['user_id'] = _backup_owner(fname)

            # 只显示当前用户的备份（含 .db 自动备份，按归属过滤）
            if str(backup_item['user_id']) != str(current_user_id):
                continue

            backups.append(backup_item)

    return render_template('data.html', stats=stats, backups=backups)


@app.route('/data/export')
@login_required
def data_export():
    """全量导出 - 下载原始数据库文件"""
    db_path = _get_db_path()
    if not os.path.exists(db_path):
        flash('数据库文件不存在')
        return redirect(url_for('data_management'))
    return send_file(
        db_path,
        mimetype='application/octet-stream',
        as_attachment=True,
        download_name='class_manager.db',
        max_age=0
    )


@app.route('/data/export-backup', methods=['POST'])
@login_required
def data_export_backup():
    """生成加密的 CMB 格式备份文件到 static/backups/"""
    db_path = _get_db_path()
    if not os.path.exists(db_path):
        flash('数据库文件不存在')
        return redirect(url_for('data_management'))

    user_id = session.get('user_id')

    try:
        import shutil

        # 先复制一份临时 .db 文件
        tmp_path = os.path.join(BACKUP_DIR, f'_tmp_{user_id}.db')
        shutil.copy2(db_path, tmp_path)

        # 读取数据库内容
        with open(tmp_path, 'rb') as f:
            db_data = f.read()
        os.remove(tmp_path)

        # 加密
        encrypted_data = _encrypt_backup(db_data, user_id)

        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        backup_name = f'backup_{timestamp}_u{user_id}.cmb'
        backup_path = os.path.join(BACKUP_DIR, backup_name)

        with open(backup_path, 'wb') as f:
            f.write(encrypted_data)

        flash(f'加密备份已创建：{backup_name}（Schema 版本: {SCHEMA_VERSION}）')
    except Exception as e:
        flash(f'备份失败：{_safe_err(e)}')

    return redirect(url_for('data_management'))


def _verify_user_password(user_id, password):
    """切换到主库验证用户密码（S2 注入端防护：.db 恢复也需密码）"""
    old_uri = app.config.get('SQLALCHEMY_DATABASE_URI', '')
    try:
        switch_db(MASTER_DB_URI)
        user = db.session.get(MasterUser, user_id)
        return bool(user and user.check_password(password))
    finally:
        if old_uri != MASTER_DB_URI:
            switch_db(old_uri)


@app.route('/data/upload', methods=['POST'])
@login_required
def data_upload():
    """上传 .cmb 加密备份或 .db 文件恢复数据"""
    file = request.files.get('backup_file')
    password = request.form.get('password_hash', '').strip()

    if not file:
        flash('请选择要上传的备份文件')
        return redirect(url_for('data_management'))

    user_id = session.get('user_id')
    db_path = _get_db_path()

    try:
        # 自动备份当前数据库
        if os.path.exists(db_path):
            import shutil
            timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            auto_backup_path = os.path.join(BACKUP_DIR, f'auto_backup_before_restore_{timestamp}_{user_id}.db')
            shutil.copy2(db_path, auto_backup_path)

        file_bytes = file.read()

        if file.filename.endswith('.cmb'):
            # 加密 CMB 格式 — 需要密码
            if not password:
                flash('恢复加密备份需要输入当前登录密码')
                return redirect(url_for('data_management'))

            # 用输入的密码验证用户身份（防跨用户恢复）
            if not _verify_user_password(user_id, password):
                flash('密码验证失败，无法解密备份')
                return redirect(url_for('data_management'))

            # 解密
            decrypted_data, schema_version = _decrypt_backup(file_bytes, user_id)

            # 关闭连接
            db.session.remove()
            db.engine.dispose()

            # 写入数据库文件
            with open(db_path, 'wb') as f:
                f.write(decrypted_data)

            # 如果备份来自旧版本，执行 schema 迁移
            if schema_version and schema_version != SCHEMA_VERSION:
                _migrate_db_schema(db_path, schema_version)
                flash(f'数据已恢复！（Schema 从 {schema_version} 迁移至 {SCHEMA_VERSION}）')
            else:
                flash('加密备份已恢复！')
            # H4：重建缺失的表（旧备份可能缺表缺列），避免"no such table"
            db.create_all()
        elif file.filename.endswith('.db'):
            # 传统 .db 格式 — 同样需要密码验证（防恶意库注入）
            if not password:
                flash('恢复数据库文件需要输入当前登录密码')
                return redirect(url_for('data_management'))
            if not _verify_user_password(user_id, password):
                flash('密码验证失败，恢复已取消')
                return redirect(url_for('data_management'))
            if not file_bytes.startswith(b'SQLite format 3\x00'):
                flash('无效的数据库文件（不是有效的 SQLite 数据库）')
                return redirect(url_for('data_management'))
            db.session.remove()
            db.engine.dispose()
            with open(db_path, 'wb') as f:
                f.write(file_bytes)
            # 执行 schema 迁移
            _run_alter_migrations(db_path)
            # H4：重建缺失的表
            db.create_all()
            flash('数据已恢复！（传统 .db 格式）')
        else:
            flash('请上传 .cmb 或 .db 格式的文件')
            return redirect(url_for('data_management'))

    except ValueError as e:
        flash(f'恢复失败：{_safe_err(e)}')
    except Exception as e:
        flash(f'恢复失败：{_safe_err(e)}')

    return redirect(url_for('data_management'))


@app.route('/data/backups')
@login_required
def data_backups():
    """列出当前用户的所有备份文件（JSON）"""
    user_id = session.get('user_id')
    backups = []
    if os.path.exists(BACKUP_DIR):
        for fname in sorted(os.listdir(BACKUP_DIR), reverse=True):
            fpath = os.path.join(BACKUP_DIR, fname)
            if not os.path.isfile(fpath):
                continue
            mtime = datetime.fromtimestamp(os.path.getmtime(fpath))
            size = os.path.getsize(fpath)
            # .cmb 文件：验证用户归属
            if fname.endswith('.cmb'):
                try:
                    with open(fpath, 'rb') as f:
                        head = _parse_cmb_header(f.read(512))
                    if head and head['user_id'] == user_id:
                        backups.append({
                            'name': fname,
                            'size': size,
                            'mtime': mtime.isoformat(),
                            'version': head['schema_version'],
                        })
                except Exception:
                    pass
            elif fname.endswith('.db'):
                # M10：.db 自动备份同样校验归属（文件名带 uid 后缀）
                if _backup_owner(fname) == str(user_id):
                    backups.append({
                        'name': fname,
                        'size': size,
                        'mtime': mtime.isoformat(),
                        'version': '旧版',
                    })
    return jsonify(backups)


@app.route('/data/backups/<filename>/download')
@login_required
def data_backup_download(filename):
    """下载指定的备份文件（校验归属，防跨用户访问）"""
    safe_name = os.path.basename(filename)
    backup_path = os.path.join(BACKUP_DIR, safe_name)
    if not os.path.exists(backup_path):
        flash('备份文件不存在')
        return redirect(url_for('data_management'))
    if _backup_owner(safe_name) != str(session.get('user_id')):
        flash('无权访问该备份文件')
        return redirect(url_for('data_management'))
    return send_file(
        backup_path,
        mimetype='application/octet-stream',
        as_attachment=True,
        download_name=safe_name,
        max_age=0
    )


@app.route('/data/backups/<filename>/delete', methods=['POST'])
@login_required
def data_backup_delete(filename):
    """删除指定的备份文件（校验归属，防跨用户删除）"""
    safe_name = os.path.basename(filename)
    backup_path = os.path.join(BACKUP_DIR, safe_name)
    if _backup_owner(safe_name) != str(session.get('user_id')):
        flash('无权删除该备份文件')
        return redirect(url_for('data_management'))
    if os.path.exists(backup_path):
        try:
            os.remove(backup_path)
            flash(f'备份文件 {safe_name} 已删除')
        except Exception as e:
            flash(f'删除失败：{_safe_err(e)}')
    else:
        flash('备份文件不存在')
    return redirect(url_for('data_management'))


@app.route('/data/restore/<filename>', methods=['POST'])
@login_required
def data_restore_from_backup(filename):
    """从服务器上的已有 .cmb 备份恢复数据"""
    safe_name = os.path.basename(filename)
    password = request.form.get('password', '').strip()

    if not safe_name.endswith('.cmb'):
        flash('仅支持从 .cmb 加密备份恢复')
        return redirect(url_for('data_management'))

    backup_path = os.path.join(BACKUP_DIR, safe_name)
    if not os.path.exists(backup_path):
        flash('备份文件不存在')
        return redirect(url_for('data_management'))

    user_id = session.get('user_id')
    db_path = _get_db_path()

    try:
        # 验证密码 — 切换到主数据库查询
        old_uri = app.config.get('SQLALCHEMY_DATABASE_URI', '')
        switch_db(MASTER_DB_URI)
        user = db.session.get(MasterUser, user_id)
        if not user or not user.check_password(password):
            if old_uri != MASTER_DB_URI:
                switch_db(old_uri)
            flash('密码错误，无法解密备份')
            return redirect(url_for('data_management'))
        if old_uri != MASTER_DB_URI:
            switch_db(old_uri)

        # 读取并解密备份
        with open(backup_path, 'rb') as f:
            file_bytes = f.read()
        decrypted_data, schema_version = _decrypt_backup(file_bytes, user_id)

        # 自动备份当前数据库
        if os.path.exists(db_path):
            import shutil
            timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            auto_backup_path = os.path.join(BACKUP_DIR, f'auto_backup_before_restore_{timestamp}_{user_id}.db')
            shutil.copy2(db_path, auto_backup_path)

        # 关闭连接并替换数据库
        db.session.remove()
        db.engine.dispose()
        with open(db_path, 'wb') as f:
            f.write(decrypted_data)

        # 前向兼容：schema 迁移
        if schema_version and schema_version != SCHEMA_VERSION:
            _migrate_db_schema(db_path, schema_version)
            flash(f'数据已从「{safe_name}」恢复！（Schema 从 {schema_version} 迁移至 {SCHEMA_VERSION}）')
        else:
            flash(f'数据已从「{safe_name}」恢复！')
        # H4：重建缺失的表（旧备份可能缺表缺列），避免"no such table"
        db.create_all()

    except ValueError as e:
        flash(f'恢复失败：{_safe_err(e)}')
    except Exception as e:
        flash(f'恢复失败：{_safe_err(e)}')

    return redirect(url_for('data_management'))


@app.route('/data/reset', methods=['POST'])
@login_required
def data_reset():
    """【危险】清空当前用户的所有数据（三重确认）"""
    confirm_text = request.form.get('confirm_text', '').strip()
    password = request.form.get('password', '').strip()
    user_id = session.get('user_id')
    db_path = _get_db_path()

    # 第一重：必须输入 "确认初始化"
    if confirm_text != '确认初始化':
        flash('❌ 请准确输入「确认初始化」以验证操作意图')
        return redirect(url_for('data_management'))

    # 第二重：密码验证
    old_uri = app.config.get('SQLALCHEMY_DATABASE_URI', '')
    try:
        switch_db(MASTER_DB_URI)
        user = db.session.get(MasterUser, user_id)
        if not user or not user.check_password(password):
            if old_uri != MASTER_DB_URI:
                switch_db(old_uri)
            flash('❌ 密码错误，初始化操作已取消')
            return redirect(url_for('data_management'))
    finally:
        if old_uri != MASTER_DB_URI:
            switch_db(old_uri)

    # 第三重：已经在 HTML 层面通过 `confirm()` 拦截了
    # 后端也要有保护：检查是否有数据
    try:
        # 自动备份当前数据库
        import shutil
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        if os.path.exists(db_path):
            auto_backup_path = os.path.join(BACKUP_DIR, f'auto_backup_before_reset_{timestamp}_{user_id}.db')
            shutil.copy2(db_path, auto_backup_path)

        # 清空所有业务表（按外键依赖顺序从子到父）
        # 先清理物理文件（沟通附件/课表图片）— 全部经 _safe_remove 防路径穿越
        for cr in CommunicationRecord.query.all():
            communication_delete_files(cr.attachments)
        for si in ScheduleImage.query.all():
            _safe_remove(os.path.join(BASE_DIR, 'static'), si.image_path)
        for ts in TeacherSchedule.query.all():
            _safe_remove(os.path.join(BASE_DIR, 'static'), ts.image_path)
        # P1-3：补清处分图/考勤图/班费凭据物理文件
        for d in Discipline.query.all():
            for key in ('image_notification', 'image_letter'):
                for p in json.loads(getattr(d, key) or '[]'):
                    _safe_remove(os.path.join(BASE_DIR, 'static'), p)
        for a in Attendance.query.all():
            _safe_remove(os.path.join(BASE_DIR, 'static'), a.image_path)
        for f in ClassFund.query.all():
            _safe_remove(UPLOAD_FOLDER, f.voucher)
        db.session.execute(db.text('DELETE FROM attendance'))
        db.session.execute(db.text('DELETE FROM grade'))
        db.session.execute(db.text('DELETE FROM teaching_grade'))
        db.session.execute(db.text('DELETE FROM discipline'))
        db.session.execute(db.text('DELETE FROM violation_record'))
        db.session.execute(db.text('DELETE FROM class_fund'))
        db.session.execute(db.text('DELETE FROM training_record'))
        db.session.execute(db.text('DELETE FROM training_group_student'))
        db.session.execute(db.text('DELETE FROM training_group'))
        db.session.execute(db.text('DELETE FROM training_project'))
        db.session.execute(db.text('DELETE FROM schedule'))
        db.session.execute(db.text('DELETE FROM schedule_image'))
        db.session.execute(db.text('DELETE FROM teacher_schedule'))
        db.session.execute(db.text('DELETE FROM course_student'))
        db.session.execute(db.text('DELETE FROM seat_assignment'))
        db.session.execute(db.text('DELETE FROM seat'))
        db.session.execute(db.text('DELETE FROM student'))
        db.session.execute(db.text('DELETE FROM subject'))
        db.session.execute(db.text('DELETE FROM communication_record'))

        # 清空学期，创建一个默认学期
        db.session.execute(db.text('DELETE FROM semester'))
        from datetime import date
        now_year = date.today().year
        s = Semester(name=f'{now_year}-{now_year+1}学年度第1学期', start_date=date(now_year, 9, 1),
                     end_date=date(now_year+1, 1, 15), is_current=True)
        db.session.add(s)
        db.session.commit()
        session['semester_id'] = s.id

        flash(f'✅ 数据已全部清空！自动备份已保存：auto_backup_before_reset_{timestamp}_{user_id}.db')
    except Exception as e:
        db.session.rollback()
        flash(f'❌ 初始化失败：{_safe_err(e)}')

    return redirect(url_for('data_management'))


def _run_alter_migrations(db_file):
    """对指定的数据库文件执行ALTER TABLE迁移（新增列）"""
    if not os.path.exists(db_file):
        return
    import sqlite3
    try:
        conn = sqlite3.connect(db_file)
        c = conn.cursor()
        for col, typ in [('dormitory','VARCHAR(32)'),('special_family','VARCHAR(64)'),
                         ('special_family_note','TEXT'),('special_physical','VARCHAR(8)'),
                         ('special_physical_note','TEXT'),('remark','TEXT')]:
            try: c.execute(f'ALTER TABLE student ADD COLUMN {col} {typ} DEFAULT ""')
            except Exception: pass
        for col, typ in [('status','VARCHAR(16)')]:
            try: c.execute(f'ALTER TABLE student ADD COLUMN {col} {typ} DEFAULT "active"')
            except Exception: pass
        for col, typ in [('withdrawn_reason','TEXT')]:
            try: c.execute(f'ALTER TABLE student ADD COLUMN {col} {typ} DEFAULT ""')
            except Exception: pass
        try: c.execute('ALTER TABLE subject ADD COLUMN class_name VARCHAR(64) DEFAULT ""')
        except Exception: pass
        try: c.execute('ALTER TABLE subject ADD COLUMN source VARCHAR(16) DEFAULT "grade"')
        except Exception: pass
        # 沟通记录附件JSON（预留列，实际表由 db.create_all 创建）
        try: c.execute('ALTER TABLE schedule_image ADD COLUMN semester_id INTEGER')
        except Exception: pass
        # 教师课表课程数据（v1.0.8：xlsx解析）
        try: c.execute('ALTER TABLE teacher_schedule ADD COLUMN courses_json TEXT DEFAULT "[]"')
        except Exception: pass
        # 沟通记录-家访专属字段（v1.0.8：家访信息收集表模板）
        _comm_cols = [
            ('visit_form', 'VARCHAR(32)', '""'), ('visit_companion', 'VARCHAR(64)', '""'),
            ('visit_category', 'VARCHAR(64)', '""'), ('visit_summary', 'VARCHAR(200)', '""'),
            ('visit_family_members', 'TEXT', '[]'), ('visit_parent_relation', 'VARCHAR(32)', '""'),
            ('visit_atmosphere', 'VARCHAR(32)', '""'), ('visit_living_together', 'VARCHAR(8)', '""'),
            ('visit_generation_foster', 'VARCHAR(8)', '""'), ('visit_physiology', 'TEXT', '""'),
            ('visit_psychology', 'TEXT', '""'), ('visit_study_attitude', 'TEXT', '""'),
            ('visit_study_habit', 'TEXT', '""'), ('visit_academic_level', 'TEXT', '""'),
            ('visit_strengths', 'TEXT', '""'), ('visit_problems', 'TEXT', '""'),
            ('visit_parenting_style', 'TEXT', '""'), ('visit_parent_needs', 'TEXT', '""'),
            ('visit_teacher_advice', 'TEXT', '""'),
        ]
        for col, typ, dflt in _comm_cols:
            try:
                c.execute(f'ALTER TABLE communication_record ADD COLUMN {col} {typ} DEFAULT {dflt}')
            except Exception:
                pass
        # 迁移现有数据：有CourseStudent的科目设为teaching
        try:
            c.execute("UPDATE subject SET source='teaching' WHERE id IN (SELECT DISTINCT course_id FROM course_student)")
        except Exception:
            pass
        # 已有 Grade 记录的科目保持 source='grade'（默认值）
        conn.commit(); conn.close()
    except Exception:
        pass


def _do_migration(old_db_path):
    """从旧 class_manager.db 迁移数据到新的多用户数据库结构"""
    import sqlite3

    try:
        old_conn = sqlite3.connect(old_db_path)
        old_c = old_conn.cursor()
    except Exception as e:
        print(f'❌ 无法打开旧数据库: {_safe_err(e)}')
        return

    # 检查旧数据库是否有 user 表
    old_c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='user'")
    if not old_c.fetchone():
        print('⚠️ 旧数据库没有 user 表，跳过用户迁移')
        old_conn.close()
        return

    # 读取旧用户
    old_c.execute('SELECT id, username, password_hash FROM "user" ORDER BY id')
    old_users = old_c.fetchall()
    migrated_user_ids = set()

    for uid, uname, pw_hash in old_users:
        # 在master.db中创建MasterUser
        if not MasterUser.query.filter_by(username=uname).first():
            mu = MasterUser(username=uname, password_hash=pw_hash if pw_hash else '')
            if not mu.password_hash:
                mu.set_password('123456')
            db.session.add(mu)
            db.session.commit()
        else:
            mu = MasterUser.query.filter_by(username=uname).first()

        migrated_user_ids.add(mu.id)

    print(f'📋 迁移了 {len(old_users)} 个用户到主数据库')

    if not migrated_user_ids:
        old_conn.close()
        return

    # 第一个用户（通常是admin，id最小的）接收所有旧业务数据
    admin_id = sorted(migrated_user_ids)[0]
    old_tables = []
    old_c.execute("SELECT name FROM sqlite_master WHERE type='table'")
    old_tables = [r[0] for r in old_c.fetchall() if r[0] not in ('user', 'sqlite_sequence', 'master_user')]

    if not old_tables:
        old_conn.close()
        print('⚠️ 旧数据库没有业务表，跳过数据迁移')
        # 重命名旧数据库以防重复迁移
        _rename_old_db(old_db_path)
        return

    # 切换到admin的业务数据库
    switch_to_user_db(admin_id)

    # 先检查新db中是否有数据，避免重复迁移
    for tbl in old_tables:
        try:
            old_c.execute(f'SELECT COUNT(*) FROM "{tbl}"')
            old_count = old_c.fetchone()[0]
        except Exception:
            old_count = 0

        new_cursor = db.session.execute(db.text(f'SELECT COUNT(*) FROM "{tbl}"')) if old_count > 0 else None
        new_count = 0
        if new_cursor:
            try:
                new_count = new_cursor.fetchone()[0]
            except Exception:
                pass

        if old_count > 0 and new_count == 0:
            # 读取所有数据
            table_info = []
            try:
                old_c.execute(f'PRAGMA table_info("{tbl}")')
                table_info = old_c.fetchall()
            except Exception:
                continue

            col_names = [col[1] for col in table_info if col[1]]
            if not col_names:
                continue

            # 读取旧数据
            try:
                old_c.execute(f'SELECT * FROM "{tbl}"')
                rows = old_c.fetchall()
            except Exception:
                continue

            # 逐行插入
            placeholders = ','.join(['?' for _ in col_names])
            for row in rows:
                try:
                    sql = f'INSERT INTO "{tbl}" ({",".join(col_names)}) VALUES ({placeholders})'
                    db.session.connection().exec_driver_sql(sql, tuple(row))
                except Exception as insert_err:
                    pass  # 跳过冲突行

            print(f'  📄 迁移 {tbl}: {len(rows)} 条')

    db.session.commit()
    old_conn.close()

    # 执行ALTER TABLE迁移
    user_db_path = os.path.join(BASE_DIR, 'instance', 'users', f'u{admin_id}.db')
    _run_alter_migrations(user_db_path)

    # 重命名旧数据库以防重复迁移
    _rename_old_db(old_db_path)

    # 切回主数据库
    switch_db(MASTER_DB_URI)


def _rename_old_db(old_db_path):
    """重命名旧数据库文件，标记为已迁移"""
    try:
        import shutil
        if os.path.exists(old_db_path):
            backup_name = old_db_path + '.migrated'
            if not os.path.exists(backup_name):
                shutil.move(old_db_path, backup_name)
                print(f'📦 旧数据库已备份为: {backup_name}')
            else:
                os.remove(old_db_path)
    except Exception:
        pass


# ══════════════════════════════════════════════
# 启动
# ══════════════════════════════════════════════

if __name__ == '__main__':
    with app.app_context():
        # ── 第1步：初始化主数据库（master.db） ──
        switch_db(MASTER_DB_URI)
        print('✅ 主数据库已就绪')

        # ── 第2步：检查旧数据库，执行数据迁移 ──
        old_db_path = os.path.join(BASE_DIR, 'instance', 'class_manager.db')
        if os.path.exists(old_db_path):
            print('📦 检测到旧数据库，正在迁移数据...')
            _do_migration(old_db_path)
            print('✅ 旧数据库数据已迁移完成')

        # ── 第3步：创建默认管理员（首次运行）── 默认密码 admin123
        if not MasterUser.query.filter_by(username='admin').first():
            admin_password = 'admin123'
            admin = MasterUser(username='admin')
            admin.set_password(admin_password)
            db.session.add(admin)
            db.session.commit()
            # 密码写入 0600 权限文件，仅本机可读
            _pw_file = os.path.join(_secret_dir, 'admin_initial_password.txt')
            try:
                with open(_pw_file, 'w') as f:
                    f.write(f'admin / {admin_password}\n')
                os.chmod(_pw_file, 0o600)
            except Exception:
                pass
            print(f'已创建默认管理员: admin / {admin_password}（密码文件: {_pw_file}）')
            # 为admin创建业务数据库并初始化
            switch_to_user_db(admin.id)
            from datetime import date
            now_year = date.today().year
            if Semester.query.count() == 0:
                s = Semester(name=f'{now_year}-{now_year+1}学年度第1学期', start_date=date(now_year,9,1),
                             end_date=date(now_year+1,1,15), is_current=True)
                db.session.add(s)
                db.session.commit()
                print('已创建默认学期')
            # 切回主数据库（启动后 before_request 会处理）
            switch_db(MASTER_DB_URI)
        else:
            # 确保所有已有用户都有业务数据库
            for mu in MasterUser.query.all():
                user_db_path = os.path.join(BASE_DIR, 'instance', 'users', f'u{mu.id}.db')
                if not os.path.exists(user_db_path):
                    switch_to_user_db(mu.id)
                    # 执行ALTER TABLE迁移
                    _run_alter_migrations(user_db_path)
                    from datetime import date
                    now_year = date.today().year
                    if Semester.query.count() == 0:
                        s = Semester(name=f'{now_year}-{now_year+1}学年度第1学期', start_date=date(now_year,9,1),
                                     end_date=date(now_year+1,1,15), is_current=True)
                        db.session.add(s)
                        db.session.commit()
                        print(f'已为用户 {mu.username} 创建业务数据库和默认学期')
                else:
                    # 对已有数据库执行ALTER TABLE迁移
                    _run_alter_migrations(user_db_path)
            switch_db(MASTER_DB_URI)

    print(f'✅ 班级管理系统启动成功！')
    print(f'🌐 请访问: http://localhost:5800')
    print(f'🔑 首次运行管理员密码见 {os.path.join(_secret_dir, "admin_initial_password.txt")}')
    import sys
    port = 5800
    for i, a in enumerate(sys.argv[1:], 1):
        if a == '--port' and i < len(sys.argv[1:])+1:
            try: port = int(sys.argv[i+1])
            except Exception: pass
    # 使用 waitress 生产级服务器（反代兼容）
    try:
        from waitress import serve
        print(f'🚀 使用 waitress 服务器 (生产模式)')
        serve(app, host='0.0.0.0', port=port, threads=4)
    except ImportError:
        # 回退 Flask 开发服务器（带 threaded=True）
        print(f'⚠️ 使用 Flask 开发服务器（建议安装 waitress: pip install waitress）')
        app.run(host='0.0.0.0', port=port, threaded=True, debug=False)
