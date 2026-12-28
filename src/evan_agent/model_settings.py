"""按用途保存模型选择。仅允许已接入的模型，默认读取部署配置。"""
import os
from contextlib import closing
from pathlib import Path

from evan_agent.conversation_db import private_connection

DATABASE = Path(__file__).resolve().parents[2] / '.local' / 'model_settings.sqlite3'
TEXT = ('MiniMax-M3.1-Flash', 'MiniMax-M3', 'MiniMax-M4', 'MiniMax-M4-Highspeed')
IMAGE = ('MiniMax-H3-Image', 'MiniMax-H3-Image-Highspeed')
OPTIONS = {key: TEXT for key in ('chat','summary','wiki','blog','search','vision')}
OPTIONS.update(generate=IMAGE, edit=IMAGE, voice=('speech-2.8-turbo','speech-2.8-hd'))


def settings():
    defaults = {key: os.getenv('MODEL') or 'MiniMax-M4' for key in OPTIONS}
    defaults['generate'] = defaults['edit'] = os.getenv('MINIMAX_IMAGE_MODEL') or IMAGE[0]
    defaults['voice'] = OPTIONS['voice'][0]
    if DATABASE.exists():
        with closing(private_connection(DATABASE)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='models'").fetchone():
                defaults.update(db.execute('SELECT feature,model FROM models'))
    return defaults


def save_models(changes):
    if not changes or any(model not in OPTIONS.get(key, ()) for key,model in changes.items()):
        raise ValueError('所选功能与模型不匹配。')
    with closing(private_connection(DATABASE)) as db,db:
        db.execute('CREATE TABLE IF NOT EXISTS models(feature TEXT PRIMARY KEY,model TEXT NOT NULL)')
        db.executemany('INSERT OR REPLACE INTO models VALUES (?,?)', changes.items())
    return settings()
