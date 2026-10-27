"""Narrative layer for the ERP tool-using assistant.

The ERP tools run locally and return structured, read-only data. An optional
OpenAI-compatible chat endpoint may turn that evidence into a natural-language
answer; it is disabled unless all ERP_AI_* settings are configured.
"""
import json
import os
import urllib.error
import urllib.request


def _local_answer(tool_name, data):
    if tool_name == 'inventory_alerts':
        items = data.get('items', [])
        if not items:
            return '当前没有低于安全库存的商品。'
        parts = [f"{item['product_name']}（库存{item['current_stock']}，安全库存{item['safety_stock']}，建议补货{item['suggested_replenishment']}）" for item in items[:8]]
        return '库存预警：' + '；'.join(parts) + '。建议补货量按补至安全库存的2倍估算，请结合采购计划确认。'
    if tool_name == 'product_stock':
        item = data['product']
        return f"{item['product_name']}（编码{item['product_code']}）当前库存{item['current_stock']} {item['unit']}，安全库存{item['safety_stock']}，状态：{item['status']}。"
    if tool_name == 'inventory_summary':
        return f"当前共有{data['product_count']}种商品，其中{data['alert_count']}种低于安全库存，库存总值约为¥{data['inventory_value']:.2f}。"
    if tool_name == 'sales_rank':
        items = data.get('items', [])
        if not items:
            return '目前没有已发货或已完成的销售记录，暂时无法生成销量排行。'
        return '销量排行（系统累计口径）：' + '；'.join(f"{i + 1}. {item['product_name']}，销量{item['total_quantity']}，销售额¥{item['total_amount']:.2f}" for i, item in enumerate(items[:5])) + '。'
    if tool_name == 'sales_summary':
        return f"最近30天（按订单更新时间统计）已发货或已完成订单{data['order_count']}笔，销售额¥{data['sales_amount']:.2f}。"
    return '我可以查询库存预警、商品库存、销量排行和近30天销售概况。请换一种问法。'


def _proxy_error_message(status=None, detail=''):
    """Return useful diagnostics without reflecting provider text or credentials."""
    normalized = (detail or '').lower()
    if status == 402 or any(term in normalized for term in (
        '额度不足', '余额不足', '用户额度', 'insufficient', 'quota exceeded', 'balance', 'credit'
    )):
        return '中转站余额或调用额度不足，请充值后再试。'
    if status in (401, 403):
        return f'中转站鉴权失败（HTTP {status}），请检查 API Key 和模型权限。'
    if status == 404:
        return '中转站接口或模型不存在（HTTP 404），请检查 Base URL 和模型 ID。'
    if status == 429:
        return '中转站限流（HTTP 429），请稍后重试或检查账号限额。'
    if status:
        return f'中转站请求失败（HTTP {status}），请检查中转站调用日志。'
    return '中转站返回了无法识别的响应格式，请确认其兼容 OpenAI Chat Completions。'


def create_answer(question, tool_name, tool_data):
    """Return (answer, mode, warning); external inference is strictly opt-in."""
    local = _local_answer(tool_name, tool_data)
    base_url = os.getenv('ERP_AI_BASE_URL', '').strip().rstrip('/')
    api_key = os.getenv('ERP_AI_API_KEY', '').strip()
    model = os.getenv('ERP_AI_MODEL', '').strip()
    if not (base_url and api_key and model):
        return local, '本地工具助手', None

    payload = {
        'model': model,
        'temperature': 0.2,
        'messages': [
            {'role': 'system', 'content': '你是企业进销存只读分析助手。只根据用户问题和系统工具返回的JSON数据回答；不得编造数字。库存建议必须说明是参考建议，不得声称已创建订单、审批、收付款或修改库存。用简洁中文回答，若证据不足就明确说明。'},
            {'role': 'user', 'content': json.dumps({'question': question, 'tool': tool_name, 'evidence': tool_data}, ensure_ascii=False)}
        ]
    }
    request = urllib.request.Request(
        base_url + '/chat/completions',
        data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        headers={'Content-Type': 'application/json', 'Authorization': f'Bearer {api_key}'},
        method='POST'
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            result = json.loads(response.read().decode('utf-8'))
        if isinstance(result, dict) and result.get('error'):
            error = result['error']
            detail = error.get('message', '') if isinstance(error, dict) else str(error)
            return local, '本地工具助手', _proxy_error_message(detail=detail)
        answer = result['choices'][0]['message']['content'].strip()
        if not answer:
            raise ValueError('empty model response')
        return answer, 'AI模型+本地工具', None
    except urllib.error.HTTPError as error:
        try:
            detail = error.read().decode('utf-8', errors='replace')
        except Exception:
            detail = ''
        return local, '本地工具助手', _proxy_error_message(error.code, detail)
    except (urllib.error.URLError, TimeoutError):
        return local, '本地工具助手', '无法连接中转站或请求超时（15秒），请检查 Base URL 和网络后重试。'
    except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError):
        return local, '本地工具助手', _proxy_error_message()

