import atexit
import logging
import os
import re
import threading
import time
from functools import wraps
from xml.sax.saxutils import escape

import redis
from dotenv import load_dotenv
from flask import Flask, make_response, jsonify, render_template, request, send_from_directory
from flask_cors import CORS
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from werkzeug.middleware.proxy_fix import ProxyFix

load_dotenv()

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
CORS(app)

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# ------------------ Rate Limiting ------------------
limiter = Limiter(
    key_func=get_remote_address,
    default_limits=["100 per minute"],
    storage_uri=os.getenv("COUNTAPI_REDIS_URL") or "memory://",
    enabled=os.getenv("ENABLE_RATE_LIMIT", "false").lower() == "true",
    app=app
)

PAGE_HITS_KEY = 'count.api.page.hits'
WRITE_PROTECTED_KEYS = {PAGE_HITS_KEY}
HEX_COLOR = re.compile(r'^[0-9a-fA-F]{3,8}$')


# ------------------ Redis Wrapper ------------------
class Server:
    def __init__(self, url=None):
        redis_url = url or "redis://127.0.0.1:6379/0"
        self.client = redis.from_url(
            redis_url,
            decode_responses=True,
            socket_connect_timeout=1,
            socket_timeout=2,
            socket_keepalive=True,
            health_check_interval=30,
            retry_on_timeout=False,
            max_connections=8
        )
        safe_url = redis_url.rsplit('@', 1)[-1]
        try:
            self.client.ping()
            logger.info("Successfully connected to Redis at %s", safe_url)
        except redis.RedisError as e:
            logger.warning("Could not reach Redis at %s at startup: %s", safe_url, e)

    def get(self, key): return self.client.get(key)
    def set(self, key, value): return self.client.set(key, value)

    def set_and_get_old(self, key, value):
        try:
            return self.client.set(key, value, get=True)
        except TypeError:
            return self.client.getset(key, value)

    def increase(self, key, amount=1): return self.client.incrby(key, amount)
    def get_total_keys(self): return self.client.dbsize()


# ------------------ Initialize Redis ------------------
try:
    r = Server(url=os.getenv("COUNTAPI_REDIS_URL"))
except Exception as e:
    logger.critical("Failed to initialize Redis: %s", e)
    r = None


# ------------------ Buffered Page Hit Counter ------------------
_pending_hits = 0
_hits_lock = threading.Lock()
FLUSH_INTERVAL = float(os.getenv("HIT_FLUSH_INTERVAL", "1"))


def track_hit():
    global _pending_hits
    with _hits_lock:
        _pending_hits += 1


def flush_hits():
    global _pending_hits
    with _hits_lock:
        count = _pending_hits
        _pending_hits = 0
    if not count:
        return
    if r is None:
        with _hits_lock:
            _pending_hits += count
        return
    try:
        r.increase(PAGE_HITS_KEY, count)
    except redis.RedisError as e:
        with _hits_lock:
            _pending_hits += count
        logger.warning("Failed to flush %d page hits: %s", count, e)


def _flush_loop():
    while True:
        time.sleep(FLUSH_INTERVAL)
        flush_hits()


threading.Thread(target=_flush_loop, name="hit-flusher", daemon=True).start()
atexit.register(flush_hits)


# ------------------ Helpers ------------------
def is_write_protected(key):
    return key in WRITE_PROTECTED_KEYS


def validate_key(key):
    if not key or len(key) > 200: return False
    forbidden = ['/', '\\', '\0', ' ', '\n', '\r', '\t']
    return not any(char in key for char in forbidden)


def handle_redis_errors(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if r is None: return jsonify({"error": "Service temporarily unavailable"}), 503
        try:
            return f(*args, **kwargs)
        except (redis.ConnectionError, redis.TimeoutError) as e:
            logger.error("Redis unavailable in %s: %s", f.__name__, e)
            return jsonify({"error": "Service temporarily unavailable"}), 503
        except redis.RedisError as e:
            logger.error("Redis error in %s: %s", f.__name__, e)
            return jsonify({"error": "Database error occurred"}), 500
        except Exception as e:
            logger.error("Unexpected error in %s: %s", f.__name__, e)
            return jsonify({"error": "Internal server error"}), 500
    return wrapper


def clean_color(value, default):
    value = str(value).lstrip('#')
    return value if HEX_COLOR.fullmatch(value) else default


def generate_shield(label, value, color, textcolor, style):
    label = escape(str(label)[:100])
    value = escape(str(value))
    label_width = len(label) * 7 + 14
    value_width = len(value) * 7 + 14
    total_width = label_width + value_width

    color = clean_color(color, '007ec6')
    textcolor = clean_color(textcolor, 'fff')

    if style == 'plastic':
        gradient = """<linearGradient id="b" x2="0" y2="100%">
    <stop offset="0" stop-color="#fff" stop-opacity=".7"/>
    <stop offset="0.1" stop-color="#aaa" stop-opacity=".1"/>
    <stop offset="0.9" stop-color="#000" stop-opacity=".3"/>
    <stop offset="1" stop-color="#000" stop-opacity=".5"/>
  </linearGradient>"""
    else:
        gradient = """<linearGradient id="b" x2="0" y2="100%">
    <stop offset="0" stop-color="#bbb" stop-opacity=".1"/>
    <stop offset="1" stop-opacity=".1"/>
  </linearGradient>"""

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="{total_width}" height="20">
  {gradient}
  <mask id="a">
    <rect width="{total_width}" height="20" rx="3" fill="#fff"/>
  </mask>
  <g mask="url(#a)">
    <rect width="{label_width}" height="20" fill="#555"/>
    <rect x="{label_width}" width="{value_width}" height="20" fill="#{color}"/>
    <rect width="{total_width}" height="20" fill="url(#b)"/>
  </g>
  <g fill="#{textcolor}" text-anchor="middle" font-family="DejaVu Sans,Verdana,Geneva,sans-serif" font-size="11">
    <text x="{label_width/2}" y="15" fill="#010101" fill-opacity=".3">{label}</text>
    <text x="{label_width/2}" y="14">{label}</text>
    <text x="{label_width + value_width/2}" y="15" fill="#010101" fill-opacity=".3">{value}</text>
    <text x="{label_width + value_width/2}" y="14">{value}</text>
  </g>
</svg>"""
    return svg


# ------------------ Page Hit Tracker ------------------
@app.before_request
def track_hits():
    if request.endpoint not in ['static', 'favicon', 'health_check', 'status_handler']:
        track_hit()


# ------------------ Routes ------------------
@app.route('/')
def index():
    response = make_response(render_template('index.html'))
    response.headers['Cache-Control'] = 'public, max-age=60, s-maxage=60'
    return response


@app.route('/favicon.ico')
def favicon():
    return send_from_directory(os.path.join(app.root_path, 'static'),
                               'icon.png', mimetype='image/png')


@app.route('/api/v1/get/<key>', methods=['GET'])
@limiter.limit("10 per second")
@handle_redis_errors
def get_handler(key):
    if not validate_key(key): return jsonify({"error": "Invalid key"}), 400
    value = r.get(key)
    if value is None: return jsonify({"error": "Key not found"}), 404
    return jsonify({"key": key, "value": int(value) if value.lstrip('-').isdigit() else value}), 200


@app.route('/api/v1/get/<key>/shield', methods=['GET'])
@limiter.limit("10 per second")
@handle_redis_errors
def get_shield_handler(key):
    if not validate_key(key): return jsonify({"error": "Invalid key"}), 400
    value = r.get(key)
    if value is None: value = 0

    label = request.args.get('text', request.args.get('label', 'visits'))
    color = request.args.get('bgcolor', request.args.get('color', '007ec6'))
    textcolor = request.args.get('textcolor', 'fff')
    style = request.args.get('style', 'flat')

    response = make_response(generate_shield(label, value, color, textcolor, style))
    response.headers['Content-Type'] = 'image/svg+xml'
    response.headers['Cache-Control'] = 'public, max-age=10, s-maxage=10'
    return response, 200


@app.route('/api/v1/set/<key>', methods=['GET', 'POST'])
@limiter.limit("10 per second")
@handle_redis_errors
def set_handler(key):
    if not validate_key(key):
        return jsonify({"error": "Invalid key"}), 400

    if is_write_protected(key):
        return jsonify({"error": "This key is write-protected"}), 403

    value = request.get_json(silent=True, force=True) or {}
    value = value.get('value') if request.method == 'POST' else request.args.get('value')

    if value is None:
        return jsonify({"error": "No value provided"}), 400

    try:
        int_value = int(value)
    except ValueError:
        return jsonify({"error": "Value must be integer"}), 400

    old_value = r.set_and_get_old(key, int_value)

    resp = {"key": key, "value": int_value}
    if old_value:
        resp["old_value"] = int(old_value) if old_value.lstrip('-').isdigit() else old_value

    return jsonify(resp), 200


@app.route('/api/v1/hit/<key>', methods=['GET', 'POST'])
@limiter.limit("10 per second")
@handle_redis_errors
def hit_handler(key):
    if not validate_key(key): return jsonify({"error": "Invalid key"}), 400
    if is_write_protected(key): return jsonify({"error": "This key is write-protected"}), 403
    try:
        amount = int(request.args.get('amount', 1))
        if not (1 <= amount <= 100): raise ValueError
    except ValueError: return jsonify({"error": "Amount must be 1-100"}), 400
    new_value = r.increase(key, amount)
    return jsonify({"key": key, "value": int(new_value)}), 200


@app.route('/api/v1/hit/<key>/shield', methods=['GET', 'POST'])
@limiter.limit("10 per second")
@handle_redis_errors
def hit_shield_handler(key):
    if not validate_key(key): return jsonify({"error": "Invalid key"}), 400
    if is_write_protected(key): return jsonify({"error": "This key is write-protected"}), 403
    try:
        amount = int(request.args.get('amount', 1))
        if not (1 <= amount <= 100): raise ValueError
    except ValueError: return jsonify({"error": "Amount must be 1-100"}), 400

    new_value = r.increase(key, amount)

    label = request.args.get('text', request.args.get('label', 'visits'))
    color = request.args.get('bgcolor', request.args.get('color', '007ec6'))
    textcolor = request.args.get('textcolor', 'fff')
    style = request.args.get('style', 'flat')

    response = make_response(generate_shield(label, new_value, color, textcolor, style))
    response.headers['Content-Type'] = 'image/svg+xml'
    response.headers['Cache-Control'] = 'max-age=0, no-cache, no-store, must-revalidate'
    return response, 200


@app.route('/api/v1/status', methods=['GET'])
@limiter.limit("30 per minute")
@handle_redis_errors
def status_handler():
    pipe = r.client.pipeline(transaction=False)
    pipe.get(PAGE_HITS_KEY)
    pipe.dbsize()
    pipe.info('server')
    pipe.info('clients')
    pipe.info('memory')
    pipe.info('stats')
    page_hits, total_keys, server_info, clients_info, memory_info, stats_info = pipe.execute()

    uptime = server_info.get("uptime_in_seconds", 0)
    days = uptime // 86400
    hours = (uptime % 86400) // 3600
    return jsonify({
        "status": "operational",
        "version": "2.1",
        "uptime_seconds": uptime,
        "uptime": f"{days}d {hours}h",
        "total_requests": int(page_hits or 0),
        "total_keys": total_keys,
        "redis_version": server_info.get("redis_version"),
        "connected_clients": clients_info.get("connected_clients"),
        "used_memory_human": memory_info.get("used_memory_human"),
        "total_commands_processed": stats_info.get("total_commands_processed")
    }), 200


# ------------------ Error Handlers ------------------
@app.errorhandler(429)
def ratelimit_handler(e): return jsonify({"error": "Rate limit exceeded"}), 429
@app.errorhandler(404)
def not_found(e): return jsonify({"error": "Endpoint not found"}), 404
@app.errorhandler(500)
def internal_error(e): return jsonify({"error": "Internal server error"}), 500


@app.route('/health', methods=['GET'])
def health_check():
    if r is None:
        return jsonify({"status": "unhealthy", "reason": "Redis not initialized"}), 503
    try:
        r.client.ping()
        return jsonify({"status": "healthy"}), 200
    except Exception as e:
        return jsonify({"status": "unhealthy", "reason": str(e)}), 503


if __name__ == '__main__':
    debug_mode = os.getenv("FLASK_DEBUG", "false").lower() == "true"
    app.run(host='0.0.0.0', port=5000, debug=debug_mode)
