"""Generate Shorts web app: Flask application factory and entrypoint.

Module layout
-------------
config.py         paths and environment variables
font_manager.py   fontconfig setup, font library, FONT_MAP
ffmpeg_utils.py   ffmpeg env, ffprobe helpers
ass_utils.py      colour helpers, SRT/title -> ASS
gpu.py            hardware encoder detection, ffmpeg capability probes
db.py             SQLite cache + editor templates
jobs.py           job state, naming, cancel/delete
pipeline.py       download/cut -> unsilence -> crop -> subtitles, submit_job()
auth.py           session login (web UI)
routes_ui.py      web UI routes
routes_editor.py  editor route
api_v1.py         REST API (/api/v1, token auth)
"""
import logging
import os
import sys

logging.basicConfig(
    level=os.getenv('LOG_LEVEL', 'INFO').upper(),
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
)

from flask import Flask
from flask_login import current_user
from flask_socketio import SocketIO, join_room

import api_v1
import auth
import config
import db
import font_manager
import gpu
import jobs
import routes_editor
import routes_ui
from config import BASE_DIR, DOWNLOADS_DIR, Config


def create_app(test_config=None):
    app = Flask(__name__)
    app.config.from_object(Config())
    if test_config:
        app.config.update(test_config)
    if not app.config.get('TESTING') and os.getenv('TESTING') != '1':
        config.validate_security_config()
    app.secret_key = app.config.get('SECRET_KEY') or config.SECRET_KEY

    font_manager.init()
    db.init()

    auth.login_manager.init_app(app)
    auth.register(app)
    routes_ui.register(app)
    routes_editor.register(app)
    app.register_blueprint(api_v1.bp)
    return app


app = create_app()
_cors_origins = os.getenv('CORS_ALLOWED_ORIGINS') or None
socketio = SocketIO(app, cors_allowed_origins=_cors_origins)
jobs.set_event_emitter(
    lambda event, job_id, payload: socketio.emit(event, payload, to=f"job_{job_id}")
)


@socketio.on('join_job')
def handle_join_job(data):
    if not current_user.is_authenticated:
        return
    job_id = (data or {}).get('job_id') if isinstance(data, dict) else None
    if job_id:
        join_room(f"job_{job_id}")


def main():
    print("=" * 70)
    print("Generate Shorts - Video Processing App")
    print("=" * 70)
    print(f"Python: {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")
    print(f"GPU Available: {gpu.GPU_AVAILABLE}")
    gpu_encoder = gpu.select_auto_gpu_encoder()
    if gpu_encoder:
        print(f"FFmpeg GPU Encoder: {gpu_encoder} "
              f"(NVIDIA={gpu._NVIDIA_SMI_OK}, IntelQSV={gpu._INTEL_QSV_OK})")
    else:
        print("No GPU encoder available; using CPU for rendering")
    gemini_keys = [k for k in ('GOOGLE_API_KEY_1', 'GOOGLE_API_KEY_2') if os.getenv(k)]
    if gemini_keys:
        print(f"Gemini API: {len(gemini_keys)} env key(s) configured -> cloud subtitling enabled")
    else:
        print("Gemini API: no env keys set -> using Whisper unless user supplies a key in UI")
    print(f"REST API: {'enabled (/api/v1)' if os.getenv('API_TOKEN') else 'disabled (set API_TOKEN)'}")
    print(f"Base Directory: {BASE_DIR}")
    print(f"Downloads: {DOWNLOADS_DIR}")
    print("=" * 70)
    port = int(os.getenv('PORT', 5015))
    host = os.getenv('HOST', '127.0.0.1')
    debug = os.getenv('FLASK_DEBUG', '0') == '1'
    print(f"Starting Flask on http://{host}:{port} (debug={debug})")
    sys.stdout.flush()
    socketio.run(app, host=host, port=port, debug=debug, use_reloader=False)


if __name__ == '__main__':
    main()
