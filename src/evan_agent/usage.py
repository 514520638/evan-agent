"""按北京时间汇总本地审计数据，密钥、输入和模型正文均不进入报表。"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import json
import os

import httpx
from langchain_core.callbacks import BaseCallbackHandler

from evan_agent.monitor import estimate
from evan_agent.middleware import AuditWriter, DEFAULT_AUDIT_DIR

writer = AuditWriter()
ZONE = ZoneInfo('Asia/Shanghai')


def record(feature, usage=None, error=None, **details):
    if not isinstance(details.get('model'),str):
        details.pop('model',None)
    writer.write('usage.error' if error else 'usage.end', {}, None, feature=feature,
                 usage=usage, error_type=type(error).__name__ if error else None, **details)


class Meter(BaseCallbackHandler):
    def __init__(self, feature, model=None):
        self.model = model
        self.feature = feature

    def on_llm_end(self, response, **kwargs):
        for group in response.generations:
            for generation in group:
                record(self.feature, getattr(getattr(generation,'message',None),'usage_metadata',None),model=self.model)

    def on_llm_error(self, error, **kwargs):
        record(self.feature, error=error,model=self.model)


def report(days, directory=DEFAULT_AUDIT_DIR):
    today = datetime.now(ZONE).date()
    dates = [(today-timedelta(days=i)).isoformat() for i in reversed(range(days))]
    rows = {}
    for filename in sorted(directory.glob('*.jsonl')):
        if filename.stem < (today-timedelta(days=days)).isoformat():
            continue
        try:
            with filename.open(encoding='utf-8') as stream:
                for line in stream:
                    try:
                        item = json.loads(line)
                        date = datetime.fromisoformat(item['timestamp']).astimezone(ZONE).date().isoformat()
                        if date not in dates:
                            continue
                        event = item['event']
                        if event in ('model.end','model.error'):
                            feature = '本人聊天' if item.get('role')=='owner' else '访客聊天'
                        elif event in ('tool.end','tool.error') and item.get('mcp'):
                            feature = 'MCP 工具'
                        elif event in ('usage.end','usage.error'):
                            feature = item['feature']
                        elif event in ('summary.end','summary.error') and not item.get('metered'):
                            feature = '对话摘要'
                        else:
                            continue
                        error = item.get('error_type') or ''
                        model = item.get('model') or item.get('requested_model') or '历史未记录'
                        key = (date,feature,error,model)
                        row = rows.setdefault(key,dict(date=date,feature=feature,model=model,error=error,calls=0,unknown=0,images=0,imageInput=0,cost=0,priced=0,
                                                       input=0,output=0,total=0,failed=0))
                        row['calls'] += 1
                        row['failed'] += int(event.endswith('.error'))
                        usage = item.get('usage') or {}
                        row['images'] += int(usage.get('generated_images') or 0)
                        row['imageInput'] += int((usage.get('input_tokens_details') or {}).get('image_tokens') or 0)
                        if item.get('seconds') or item.get('characters') and model.startswith('speech-'):
                            price=estimate(model,0,0,item)
                            if price is not None:
                                row['cost']+=price
                                row['priced']+=1
                        if not any(usage.get(k) is not None for k in ('input_tokens','output_tokens','total_tokens','prompt_tokens','completion_tokens')):
                            row['unknown'] += 1
                            continue
                        incoming = int(usage.get('input_tokens',usage.get('prompt_tokens')) or 0)
                        outgoing = int(usage.get('output_tokens',usage.get('completion_tokens')) or 0)
                        if 'input_tokens' in usage and 'output_tokens' in usage:
                            price=estimate(model,incoming,outgoing,{'imageInput':(usage.get('input_tokens_details') or {}).get('image_tokens',0)})
                            if price is not None:
                                row['cost']+=price
                                row['priced']+=1
                        row['input'] += incoming
                        row['output'] += outgoing
                        row['total'] += int(usage.get('total_tokens') or incoming+outgoing)
                    except (KeyError,ValueError,TypeError,AttributeError):
                        continue
        except FileNotFoundError:
            continue
    return dict(dates=dates,rows=list(rows.values()))


def quota():
    key=os.getenv('MINIMAX_API_KEY')
    if not key:
        return []
    try:
        with httpx.Client(timeout=5,trust_env=False) as client:
            result=client.get('https://api.minimaxi.com/v1/api/openplatform/coding_plan/remains',
                              headers={'Authorization':'Bearer '+key})
            result.raise_for_status()
            return [dict(model=row.get('model_name','MiniMax'),weekly=row.get('current_weekly_remaining_percent'),
                         window=row.get('current_interval_remaining_percent'),reset=row.get('weekly_end_time'))
                    for row in result.json().get('model_remains',[]) if 'current_weekly_remaining_percent' in row]
    except (httpx.HTTPError,ValueError,TypeError,AttributeError):
        return []
