from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
from datetime import timedelta
from pathlib import Path
import argparse
import importlib.metadata
import json
import re
import sys
import time
import uuid
import zipfile

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))
from common.runtime import ModelSettings, Trace, dump, save_strands_result
from strands_harness import create_harness
from strands.types.exceptions import MaxTokensReachedException
from strands.hooks import BeforeModelCallEvent
from mcp_access import (ContextSettings, ReadOnlyContextScope, READ_OPERATIONS, LOW_LEVEL_OPERATIONS,
    connect, decode_result, enrich_retrieve_knowledge_base_schema, list_all_tools, make_arguments,
    managed_tool, operation, proxy_executable)

def safe_name(value):
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', value):
        raise ValueError('run 与 session 使用小写字母、数字、连字符或下划线。')
    return value

def pending_question(order_id: str) -> str:
    if not re.fullmatch(r'[A-Za-z0-9-]{3,40}', order_id):
        raise ValueError('请填入本次样例中查询到的真实订单号。')
    return f'订单 {order_id} 现在符合取消条件吗？请先查询当前订单状态，再引用政策原文解释结论；分别给出交易数据和政策依据。'

def question(args):
    if args.question:
        return args.question
    if args.question_id == 'q5':
        if not args.order_id:
            raise ValueError('q5 需要 --order-id；不要在题面添加已查询到的状态。')
        return pending_question(args.order_id)
    return json.loads((ROOT / 'questions.json').read_text(encoding='utf-8'))[args.question_id]

class DropReplayedKimiReasoning:
    """Do not replay prior-turn reasoningContent to Kimi through Converse.

    The Kimi K3.1 model card warns about the Converse multi-turn limitation
    when reasoning blocks from earlier turns are included, and recommends
    removing them for Converse requests.
    """

    def register_hooks(self, registry):
        registry.add_callback(BeforeModelCallEvent, self.drop_previous_reasoning)

    @staticmethod
    def drop_previous_reasoning(event):
        model = getattr(event.agent, 'model', None)
        config = getattr(model, 'config', {}) or {}
        model_id = str(config.get('model_id', '')).lower()
        if 'moonshot' not in model_id and 'kimi' not in model_id:
            return
        for message in event.agent.messages:
            content = message.get('content', [])
            if any('reasoningContent' in block for block in content):
                message['content'] = [block for block in content if 'reasoningContent' not in block]

def save_discovery(folder, tools, pages):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'tool-schemas.json').write_text(dump([tool.tool_spec for tool in tools]), encoding='utf-8')
    discovery = {'pages': pages, 'all_tools': [tool.tool_name for tool in tools],
                 'read_tools': [tool.tool_name for tool in tools if operation(tool.tool_name) in READ_OPERATIONS]}
    (folder / 'discovery.json').write_text(dump(discovery), encoding='utf-8')
    return discovery

def raw_call(args, traverse=False):
    settings = ContextSettings.from_env()
    folder = ROOT / 'runs' / safe_name(args.run)
    trace = Trace(folder / 'raw-calls')
    with connect(settings, trace) as client:
        tools, pages = list_all_tools(client)
        save_discovery(folder, tools, pages)
        if traverse:
            selected = next((tool for tool in tools if operation(tool.tool_name) == 'TraverseAgentContext'), None)
            if selected is None:
                raise ValueError('未发现 TraverseAgentContext；检查完整分页与权限。')
            text = None
        else:
            selected = managed_tool(tools)
            text = ('从 orders 表选择一笔当前真实的 pending 订单，返回订单号、状态及本次 SQL 和查询结果作为依据。只读查询，不执行取消。'
                    if args.command == 'pick-pending' else question(args))
        supplied = json.loads(Path(args.arguments_json).read_text(encoding='utf-8')) if args.arguments_json else None
        arguments = make_arguments(selected, settings.context_id, question=text,
            node_id=getattr(args, 'node_id', None), direction=getattr(args, 'direction', 'OUTGOING'),
            depth=getattr(args, 'depth', 1), supplied=supplied)
        start = time.perf_counter()
        response = client.call_tool_sync(tool_use_id='lab-' + uuid.uuid4().hex, name=selected.tool_name,
                                        arguments=arguments, read_timeout_seconds=timedelta(seconds=180))
        output = {'settings': asdict(settings), 'question': text, 'tool_name': selected.tool_name,
                  'arguments': arguments, 'elapsed_seconds': time.perf_counter() - start,
                  'raw': response, 'decoded': decode_result(response)}
        name = ('traverse' if traverse else ('pending-selection' if args.command == 'pick-pending' else args.question_id + '-raw')) + '.json'
        path = folder / name
        if path.exists():
            path = folder / (path.stem + '-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f') + '.json')
        path.write_text(dump(output), encoding='utf-8')
        print(dump(output['decoded']))
        print('原始响应：', path)
        if response.get('status') == 'error':
            raise ValueError('服务返回工具错误；原始响应已保存，请先处理错误再验收。')

def run_agent(args):
    settings = ContextSettings.from_env()
    model_settings = ModelSettings.from_env()
    session = safe_name(args.session)
    parent = ROOT / 'runs' / safe_name(args.run)
    folder = parent / session
    trace = Trace(folder)
    text = question(args)
    config = {'settings': asdict(settings), 'model': asdict(model_settings), 'path': args.path,
              'question_id': args.question_id, 'question': text, 'session': session}
    config_path = folder / 'config.json'
    if config_path.exists() and json.loads(config_path.read_text(encoding='utf-8')) != config:
        raise ValueError('每个题目与路径使用独立会话；此 ID 已对应另一配置。')
    config_path.write_text(dump(config), encoding='utf-8')
    with connect(settings, trace) as client:
        tools, pages = list_all_tools(client)
        enrich_retrieve_knowledge_base_schema(tools)
        save_discovery(parent, tools, pages)
        if args.path == 'managed':
            selected = [managed_tool(tools)]
        else:
            selected = [tool for tool in tools if operation(tool.tool_name) in LOW_LEVEL_OPERATIONS]
            operations = {operation(tool.tool_name) for tool in selected}
            if not {'ExecuteSql', 'RetrieveKnowledgeBase'}.issubset(operations):
                raise ValueError('低层参考路径需要 ExecuteSql 和 RetrieveKnowledgeBase；确认完整分页及原始资料查询权限。')
        for selected_tool in selected:
            selected_tool.timeout = timedelta(seconds=180)
        instructions = f'''你是网店售后查询 Agent。当前 Agent Context ID：{settings.context_id}。
每次 Context 工具调用都使用该 ID。当前题目必须重新调用工具查证，不依靠记忆或猜测。
只做只读查询。订单状态与实付来自交易数据，客户诉求来自客服记录，业务条件来自政策原文。
不得根据用户曾申请换货就猜测当前订单状态。不得把订单总价等同于实付，或在订单明细与支付连接后重复汇总支付金额。
需要多来源的问题必须给出分开的客服、交易和政策依据；政策引用原文，注明文档名和原始来源定位。
工具返回错误或缺少证据时明确说明尚未查证，不补造原文、SQL、订单号或状态。
最终答复按事实、规则、结论和来源组织；保留工具返回的 citations / retrievedContext / 来源编号。
{'使用托管检索工具完成问题，并保留其来源信息。' if args.path == 'managed' else '你自己编排实体发现、SQL 和知识库段落检索；先发现字段与连接，再执行查询，最后应用政策。'}'''
        if args.path == 'lowlevel':
            instructions += '\n调用 context___RetrieveKnowledgeBase 时必须提供 knowledgeBaseId 与 retrievalQuery（例如 {"text": "..."}），不得发送空参数；先从工具结果确认当前知识库 ID。'
        agent = create_harness(model=model_settings.strands_model(), tools=selected,
            instructions=instructions, builtin_tools=[], memory=False,
            session={'id': session, 'dir': str(parent / 'sessions')},
            interventions=[ReadOnlyContextScope(settings.context_id, selected)], hooks=[trace, DropReplayedKimiReasoning()], callback_handler=None)
        try:
            start = time.perf_counter()
            continuation = ('请从上次中断处继续完成最终回答。请直接给出结论和关键依据，'
                            '不要重复已经输出的内容。')
            max_attempts = 12
            max_stalled_attempts = 2
            stalled_attempts = 0

            def success_count():
                return sum(
                    1 for message in agent.messages for block in message.get('content', [])
                    if isinstance(block, dict) and (block.get('toolResult') or {}).get('status') == 'success'
                )

            previous_successes = success_count()
            for attempt in range(max_attempts):
                try:
                    # After a max-token stop Strands keeps the partial assistant
                    # message in history; agent() resumes from that history.
                    result = agent(text if attempt == 0 else None if attempt == 1 else continuation)
                except MaxTokensReachedException:
                    current_successes = success_count()
                    stalled_attempts = stalled_attempts + 1 if current_successes == previous_successes else 0
                    previous_successes = current_successes
                    if attempt + 1 == max_attempts:
                        raise
                    if stalled_attempts >= max_stalled_attempts:
                        raise RuntimeError(
                            f'连续 {max_stalled_attempts} 次续写没有新增成功的工具结果，已停止自动续写。'
                            '请检查 tools.jsonl 中的重复错误和 tool-schemas.json 中的调用参数，并换用新的 --session。'
                        ) from None
                    print(f'模型达到单次输出上限，正在同一会话中继续未完成的回答（第 {attempt + 1} 次续写）……', flush=True)
                    continue
                # A truncated toolUse is replaced by this sentence and returned as a
                # normal end_turn result (no exception), so detect that answer too.
                if 'tool use was incomplete due to maximum token limits being reached.' in str(result):
                    current_successes = success_count()
                    stalled_attempts = stalled_attempts + 1 if current_successes == previous_successes else 0
                    previous_successes = current_successes
                    if attempt + 1 == max_attempts:
                        raise RuntimeError('模型连续达到单次输出上限，仍未得到可用的最终回答。请保留 tools.jsonl 后重试。')
                    if stalled_attempts >= max_stalled_attempts:
                        raise RuntimeError(
                            f'连续 {max_stalled_attempts} 次续写没有新增成功的工具结果，已停止自动续写。'
                            '请检查 tools.jsonl 中的重复错误和 tool-schemas.json 中的调用参数，并换用新的 --session。'
                        )
                    print(f'模型的一次工具调用因单次输出上限被截断，正在同一会话中继续未完成的回答（第 {attempt + 1} 次续写）……', flush=True)
                    continue
                break
            summary = save_strands_result(folder, agent, result, time.perf_counter() - start, config)
            print(summary['answer'])
            print('原始 MCP 响应、回答与消息：', folder)
        finally:
            agent.shutdown()

def main():
    parser = argparse.ArgumentParser(description='AWS Context 官方样例与 Kimi / Strands 只读客户端')
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ['doctor', 'discover', 'query', 'agent', 'traverse', 'pick-pending', 'make-pending-question', 'export']:
        command = sub.add_parser(name)
        command.add_argument('--run', default='cohort01')
        if name in ['query', 'agent']:
            command.add_argument('--question-id', choices=['q1', 'q2', 'q3', 'q4', 'q5'], default='q4')
            command.add_argument('--question')
            command.add_argument('--order-id')
        if name == 'agent':
            command.add_argument('--path', choices=['managed', 'lowlevel'], default='managed')
            command.add_argument('--session', required=True)
        if name in ['query', 'traverse', 'pick-pending']:
            command.add_argument('--arguments-json')
        if name == 'traverse':
            command.add_argument('--node-id', required=True)
            command.add_argument('--direction', choices=['OUTGOING', 'INCOMING', 'BOTH'], default='OUTGOING')
            command.add_argument('--depth', type=int, choices=[1, 2, 3], default=1)
        if name == 'make-pending-question':
            command.add_argument('--order-id', required=True)
    args = parser.parse_args()
    try:
        safe_name(args.run)
        if args.command == 'doctor':
            settings = ContextSettings.from_env()
            print(dump({'context': asdict(settings), 'model': asdict(ModelSettings.from_env()),
                        'proxy': proxy_executable(), 'versions': {name: importlib.metadata.version(name)
                            for name in ['strands-harness', 'strands-agents', 'mcp', 'mcp-proxy-for-aws']},
                        'check_scope': '本地配置与依赖检查；尚未调用 AWS。'}))
        elif args.command == 'discover':
            folder = ROOT / 'runs' / args.run
            with connect(ContextSettings.from_env(), Trace(folder / 'discovery-calls')) as client:
                tools, pages = list_all_tools(client)
                print(dump(save_discovery(folder, tools, pages)))
        elif args.command in ['query', 'pick-pending']:
            raw_call(args)
        elif args.command == 'traverse':
            raw_call(args, traverse=True)
        elif args.command == 'agent':
            run_agent(args)
        elif args.command == 'make-pending-question':
            folder = ROOT / 'runs' / args.run
            folder.mkdir(parents=True, exist_ok=True)
            text = pending_question(args.order_id)
            (folder / 'q5-question.txt').write_text(text, encoding='utf-8')
            print(text)
        elif args.command == 'export':
            folder = ROOT / 'runs' / args.run
            destination = ROOT / 'exports'
            destination.mkdir(exist_ok=True)
            path = destination / (args.run + '-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S') + '.zip')
            with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
                for item in folder.rglob('*'):
                    if item.is_file():
                        archive.write(item, item.relative_to(ROOT))
            print(path)
    except (ValueError, FileNotFoundError) as exc:
        parser.exit(2, '实验未完成：' + str(exc) + '\n')

if __name__ == '__main__':
    main()
