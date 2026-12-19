"""Discover current AWS Context tools, including every tools/list page."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
import json
import os
import re
import shutil
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from common.runtime import Trace
from mcp import StdioServerParameters
from mcp.client.stdio import stdio_client
from strands.tools.mcp import MCPClient
from strands.interventions import Deny, InterventionHandler, Proceed

READ_OPERATIONS = {
    'AgenticRetrieve', 'AgenticRetrieveStream', 'QueryAgentContext',
    'SearchAgentContext', 'TraverseAgentContext', 'ExecuteSql',
    'RetrieveKnowledgeBase', 'GetAgentContext', 'ListAgentContexts',
}
MANAGED_OPERATIONS = ['AgenticRetrieve', 'QueryAgentContext', 'AgenticRetrieveStream']
LOW_LEVEL_OPERATIONS = {'SearchAgentContext', 'TraverseAgentContext', 'ExecuteSql', 'RetrieveKnowledgeBase', 'GetAgentContext'}

def operation(name: str) -> str:
    # The current server uses context___Operation. Client prefixes may precede it.
    return name.rsplit('___', 1)[-1]

def schema_of(tool) -> dict:
    schema = tool.tool_spec['inputSchema']
    return schema.get('json', schema)

def enrich_retrieve_knowledge_base_schema(tools) -> bool:
    """Complete the gateway's open RetrieveKnowledgeBase schema.

    AWS Context currently advertises this tool with properties={} and
    additionalProperties=true. Tool-calling models then tend to send an empty
    object and receive a ValidationException. Fill the two common required
    fields while keeping the other Bedrock Agent Runtime Retrieve API fields
    open. Returns True when the schema was changed.
    """
    for tool in tools:
        if operation(tool.tool_name) != 'RetrieveKnowledgeBase':
            continue
        schema = schema_of(tool)
        if schema.get('properties'):
            return False
        schema['properties'] = {
            'knowledgeBaseId': {
                'type': 'string', 'minLength': 1,
                'description': 'Required. Knowledge base ID (10 letters or digits) or ARN.',
            },
            'retrievalQuery': {
                'type': 'object',
                'properties': {'text': {'type': 'string', 'minLength': 1,
                                         'description': 'Question or keywords used to retrieve passages.'}},
                'required': ['text'],
                'description': 'Required. For example {"text": "Ivan exchange"}.',
            },
        }
        schema['required'] = ['knowledgeBaseId', 'retrievalQuery']
        schema['additionalProperties'] = True
        return True
    return False

def list_all_tools(client) -> tuple[list, list]:
    tools, pages, seen_tokens = [], [], set()
    token = None
    while True:
        page = client.list_tools_sync(pagination_token=token, prefix='')
        tools.extend(page)
        next_token = page.pagination_token
        pages.append({'page': len(pages) + 1, 'tool_count': len(page), 'has_next_cursor': bool(next_token)})
        if not next_token:
            break
        if next_token in seen_tokens:
            raise ValueError('MCP tools/list 返回重复游标；请检查代理与服务。')
        seen_tokens.add(next_token)
        token = next_token
    unique = {tool.tool_name: tool for tool in tools}
    return list(unique.values()), pages

def managed_tool(tools):
    for preferred in MANAGED_OPERATIONS:
        found = next((tool for tool in tools if operation(tool.tool_name) == preferred), None)
        if found:
            return found
    raise ValueError('没有发现 AgenticRetrieve / QueryAgentContext；确认已读取全部工具分页和 Context 检索权限。')

def normalized(value: str) -> str:
    return re.sub(r'[^a-z0-9]', '', value.lower())

def make_arguments(tool, context_id: str, *, question=None, node_id=None, direction='OUTGOING', depth=1, supplied=None) -> dict:
    schema = schema_of(tool)
    properties = schema.get('properties', {})
    arguments = dict(supplied or {})
    for key, prop in properties.items():
        field = normalized(key)
        if field in {'agentcontextid', 'agentcontextidentifier', 'contextid'}:
            arguments[key] = context_id
        elif question is not None and field in {'query', 'question', 'querytext', 'inputtext'}:
            arguments[key] = question
        elif question is not None and field == 'messages':
            arguments[key] = [{'role': 'USER', 'content': question}]
        elif node_id is not None and field in {'nodeid', 'startnodeid', 'startingnodeid'}:
            arguments[key] = node_id
        elif node_id is not None and field in {'nodeids', 'startnodeids', 'startingnodeids'}:
            arguments[key] = [node_id]
        elif node_id is not None and field == 'direction':
            arguments[key] = direction
        elif node_id is not None and field in {'depth', 'maxdepth', 'hops'}:
            arguments[key] = depth
        elif node_id is not None and field == 'traversalstrategy' and isinstance(prop, dict):
            children = {}
            for child_key in prop.get('properties', {}):
                child_field = normalized(child_key)
                if child_field == 'direction':
                    children[child_key] = direction
                elif child_field in {'maxdepth', 'depth', 'hops'}:
                    children[child_key] = depth
            arguments[key] = children
    # Region is a compatibility parameter that the current service ignores.
    missing = [key for key in schema.get('required', []) if key not in arguments]
    if missing:
        raise ValueError('实时 schema 还有必填参数 ' + ', '.join(missing) + '；查看 tool-schemas.json 并使用 --arguments-json。')
    from jsonschema import validate
    validate(arguments, schema)
    return arguments

def decode_result(result: dict) -> list:
    """Decode every text block; retain the original response separately."""
    decoded = []
    for block in result.get('content', []):
        if 'text' in block:
            try:
                decoded.append(json.loads(block['text']))
            except json.JSONDecodeError:
                decoded.append({'text': block['text']})
        elif 'json' in block:
            decoded.append(block['json'])
    if result.get('structuredContent'):
        decoded.append(result['structuredContent'])
    return decoded

@dataclass(frozen=True)
class ContextSettings:
    region: str
    context_id: str
    endpoint: str

    @classmethod
    def from_env(cls):
        region = os.environ.get('AWS_REGION') or os.environ.get('AWS_DEFAULT_REGION')
        context_id = os.environ.get('AGENT_CONTEXT_ID')
        if not region or not context_id or not context_id.startswith('ac-'):
            raise ValueError('先设置 AWS_REGION 与控制台 Integration 页复制的 AGENT_CONTEXT_ID（ac- 开头）。')
        endpoint = os.environ.get('CONTEXT_MCP_URL') or f'https://context-mcp.{region}.api.aws/mcp'
        if not endpoint.startswith('https://'):
            raise ValueError('Context MCP endpoint 必须使用控制台提供的 HTTPS 地址。')
        return cls(region, context_id, endpoint)

class RecordingMCPClient(MCPClient):
    def __init__(self, transport, trace: Trace):
        self.trace = trace
        super().__init__(transport)

    async def call_tool_async(self, *args, **kwargs):
        result = await super().call_tool_async(*args, **kwargs)
        self.trace.write('raw_mcp', tool_name=kwargs.get('name', args[1] if len(args) > 1 else None),
                         arguments=kwargs.get('arguments'), response=result, decoded=decode_result(result))
        return result

def proxy_executable() -> str:
    configured = os.environ.get('MCP_PROXY_COMMAND')
    if configured:
        return configured
    found = shutil.which('mcp-proxy-for-aws')
    if not found:
        candidates = [Path(sys.executable).parent / 'mcp-proxy-for-aws.exe',
                      Path(sys.executable).parent / 'mcp-proxy-for-aws']
        found = next((str(path) for path in candidates if path.exists()), None)
    if not found:
        raise ValueError('没有找到锁定版本的 mcp-proxy-for-aws；激活虚拟环境并安装根目录 requirements.txt。')
    return found

def connect(settings: ContextSettings, trace: Trace):
    parameters = StdioServerParameters(command=proxy_executable(),
        args=[settings.endpoint, '--service', 'context-mcp', '--region', settings.region])
    # Keep the default AWS credential chain. Do not force AWS_PROFILE=default
    # on EC2, where the instance role supplies temporary credentials.
    return RecordingMCPClient(lambda: stdio_client(parameters), trace)

class ReadOnlyContextScope(InterventionHandler):
    name = 'read-only-context-scope'

    def __init__(self, context_id: str, tools):
        self.context_id = context_id
        self.schemas = {tool.tool_name: schema_of(tool) for tool in tools}

    def before_tool_call(self, event):
        name = event.tool_use['name']
        if name == 'retrieve_context':
            return Proceed()
        if name not in self.schemas or operation(name) not in READ_OPERATIONS:
            return Deny(reason='本实验只调用所选 Context 的只读查询工具。')
        if operation(name) == 'RetrieveKnowledgeBase':
            arguments = event.tool_use.get('input') or {}
            query = arguments.get('retrievalQuery') if isinstance(arguments, dict) else None
            if not (isinstance(arguments, dict) and str(arguments.get('knowledgeBaseId', '')).strip()
                    and isinstance(query, dict) and str(query.get('text', '')).strip()):
                return Deny(reason='调用 RetrieveKnowledgeBase 必须传 knowledgeBaseId 和 retrievalQuery.text；请按 inputSchema 补齐参数，不要空参数重试。')
        for key, value in event.tool_use.get('input', {}).items():
            if normalized(key) in {'agentcontextid', 'agentcontextidentifier', 'contextid'} and value != self.context_id:
                return Deny(reason='Agent Context ID 与当前实验配置不符。')
        return Proceed()
