from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import json
import os
import threading

from botocore.config import Config
from strands.hooks import HookProvider, BeforeToolCallEvent, AfterToolCallEvent
from strands.models import BedrockModel, CacheConfig

def dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)

@dataclass(frozen=True)
class ModelSettings:
    region: str
    model_id: str
    max_tokens: int
    temperature: float | None
    additional_fields: dict

    @classmethod
    def from_env(cls):
        region = os.environ.get('AWS_REGION') or os.environ.get('AWS_DEFAULT_REGION')
        model_id = os.environ.get('BEDROCK_MODEL_ID')
        if not region or not model_id:
            raise ValueError('先设置 AWS_REGION 与 BEDROCK_MODEL_ID；实验不会隐式选用另一模型。')
        temperature = os.environ.get('MODEL_TEMPERATURE', '').strip()
        return cls(region, model_id, int(os.environ.get('MODEL_MAX_TOKENS', '8192')),
                   float(temperature) if temperature else None,
                   json.loads(os.environ.get('MODEL_ADDITIONAL_FIELDS', '{}')))

    def strands_model(self) -> BedrockModel:
        config = dict(model_id=self.model_id, region_name=self.region, max_tokens=self.max_tokens,
                      boto_client_config=Config(retries={'mode': 'standard', 'total_max_attempts': 3},
                                                connect_timeout=10, read_timeout=120))
        if os.environ.get('MODEL_CACHING', 'auto') != 'off':
            config['cache_config'] = CacheConfig(strategy='auto')
        if self.temperature is not None:
            config['temperature'] = self.temperature
        if self.additional_fields:
            config['additional_request_fields'] = self.additional_fields
        return BedrockModel(**config)

    def langchain_model(self):
        from langchain_aws import ChatBedrockConverse
        options = dict(model_id=self.model_id, region_name=self.region, max_tokens=self.max_tokens,
                       config=Config(retries={'mode': 'standard', 'total_max_attempts': 3},
                                     connect_timeout=10, read_timeout=120))
        if self.temperature is not None:
            options['temperature'] = self.temperature
        if self.additional_fields:
            options['additional_model_request_fields'] = self.additional_fields
        return ChatBedrockConverse(**options)

class Trace(HookProvider):
    """Persist actual tool calls and their complete results, including raw MCP JSON."""
    def __init__(self, folder: Path):
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / 'tools.jsonl'
        self._lock = threading.Lock()

    def write(self, stage: str, **fields):
        event = {'at': datetime.now(timezone.utc).isoformat(), 'stage': stage, **fields}
        with self._lock, self.path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(event, ensure_ascii=False, default=str) + '\n')

    def register_hooks(self, registry):
        registry.add_callback(BeforeToolCallEvent, self.before_tool)
        registry.add_callback(AfterToolCallEvent, self.after_tool)

    def before_tool(self, event):
        self.write('before_tool', tool_use=event.tool_use)

    def after_tool(self, event):
        self.write('after_tool', tool_use=event.tool_use, result=event.result)

def save_strands_result(folder: Path, agent, result, elapsed: float, config: dict) -> dict:
    folder.mkdir(parents=True, exist_ok=True)
    # One file per invocation keeps prior answers and evidence reviewable.
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')
    summary = {'stop_reason': result.stop_reason, 'answer': str(result), 'elapsed_seconds': elapsed,
               'session_id': agent.session_id, 'config': config,
               'main_agent_usage': getattr(result.metrics, 'accumulated_usage', {}),
               'main_agent_metrics': getattr(result.metrics, 'accumulated_metrics', {}),
               'interrupts': [{'id': interrupt.id, 'reason': getattr(interrupt, 'reason', None)}
                              for interrupt in (getattr(result, 'interrupts', None) or [])]}
    (folder / f'result-{stamp}.json').write_text(dump(summary), encoding='utf-8')
    (folder / 'messages.json').write_text(dump(agent.messages), encoding='utf-8')
    (folder / 'latest.json').write_text(dump(summary), encoding='utf-8')
    return summary
