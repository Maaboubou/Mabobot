"""Per-attempt usage, pricing and sanitized business request/response history."""
import json


def attempt_pricing(candidate, result, usage, *, scope="engine_attempt"):
    if candidate.engine == "antigravity":
        return {"amount": None, "currency": None, "status": "unknown", "reason": "subscription_usage",
                "snapshot": {"source": "google_ai_pro"}}
    from app.services.llm_pricing import normalize_usage, price_usage
    from app.utils.network_env import get_litellm
    litellm = get_litellm()
    from importlib.metadata import version
    connection = json.loads(candidate.profile_config_json).get('connection') or {}
    gemini = getattr(result, 'billing_provider', '') == 'gemini'
    subscription = not gemini and candidate.engine in {'codex', 'opencode'} and connection.get('auth_type') != 'api_key'
    provider = connection.get('catalog_provider') or ('anthropic' if connection.get('protocol') == 'anthropic' else 'openai')
    config = {'model': result.actual_model or result.target_model, 'provider': provider,
              'api_base': connection.get('base_url', '')}
    if gemini:
        provider = 'gemini'
        config.update(provider=provider, model=f"gemini/{config['model'].rsplit('/', 1)[-1]}",
                      api_base='https://generativelanguage.googleapis.com/v1beta')
    if candidate.engine == 'api':
        from app.services.llm_manager import get_llm_manager
        from app.services.execution_contracts import digest
        manager = get_llm_manager()
        card = manager.config.get('models', {}).get(candidate.card_id)
        if not card or digest(card) != candidate.generation:
            return {'amount': None, 'currency': None, 'status': 'unknown',
                    'reason': 'configuration_unavailable', 'snapshot': {'source': 'none'}}
        config = dict(card)
        config['api_base'] = manager._resolve_env(config.get('api_base') or '')
        provider = config.get('custom_llm_provider') or config.get('provider') or 'openai'
    normalized = normalize_usage(usage, provider)
    pricing = price_usage(config, result.actual_model or result.target_model, normalized, codex=subscription,
                          catalog=litellm.model_cost, catalog_version=version('litellm'))
    # ACP and unsegmented Codex turns report only a turn sum; multiple short
    # requests must not be billed as one long-context request.
    if subscription and scope != 'request' and normalized.get('prompt_tokens', 0) > 272_000:
        pricing.update(amount=None, status='unknown', reason='context_tier_unavailable')
    if gemini and scope != 'request' and normalized.get('prompt_tokens', 0) > 200_000:
        pricing.update(amount=None, status='unknown', reason='context_tier_unavailable')
    return pricing


def _aggregate_segment_pricing(segment_pricings):
    if not segment_pricings:
        return {'amount': None, 'currency': None, 'status': 'unknown',
                'reason': 'missing_usage_or_currency', 'snapshot': {'source': 'none'}}
    from decimal import Decimal
    from app.services.llm_pricing import decimal
    amounts = [decimal(item.get('amount')) for item in segment_pricings]
    currencies = {item.get('currency') for item in segment_pricings if item.get('currency')}
    statuses = {item.get('status') for item in segment_pricings if item.get('status')}
    if all(a is not None for a in amounts) and len(currencies) == 1:
        total = sum(amounts, Decimal(0))
        status = next(iter(statuses)) if len(statuses) == 1 else (
            'api_equivalent' if 'api_equivalent' in statuses else 'estimated'
        )
        return {
            'amount': format(total, 'f'),
            'currency': next(iter(currencies)),
            'status': status,
            'snapshot': dict(segment_pricings[-1].get('snapshot') or {'source': 'none'}),
        }
    return {
        'amount': None,
        'currency': next(iter(currencies)) if len(currencies) == 1 else None,
        'status': 'unknown',
        'reason': next((item.get('reason') for item in segment_pricings if item.get('reason')), 'missing_usage_or_currency'),
        'snapshot': dict(segment_pricings[-1].get('snapshot') or {'source': 'none'}),
    }


def record_attempt(context, route, candidate, result, duration):
    from app.services.llm_manager import get_llm_manager
    from app.services.execution_service import get_execution_service
    from app.services.llm_pricing import normalize_usage
    manager = get_llm_manager()
    usage = json.loads(result.usage_json) or {}
    timing = json.loads(result.generation_timing_json)
    native = result.engine == 'antigravity'
    model = result.actual_model or ('unknown' if native else result.target_model)
    raw_usage = {'usage_source': result.usage_source}
    if native:
        raw_usage.update(target_model=result.target_model, actual_model=result.actual_model or None, quota_remaining=None)
    if result.engine == 'opencode':
        from app.services.opencode_usage import normalize_usage as normalize_opencode_usage
        usage = normalize_opencode_usage(usage) or {}
    success = result.status in {'completed', 'skipped'}
    chat = context.source_chat_id
    if chat.startswith('wechat:'):
        from app.services.execution_authority import chat_name
        from app.services.execution_contracts import ExecutionError
        try:
            chat = chat_name(context)
        except (ExecutionError, ValueError):
            pass  # Deleted chats retain their immutable identity in history.
    subject = {'key': context.source_chat_id or 'system', 'name': chat or '系统任务', 'kind': context.source_kind}
    reply_turn_id = context.run_id if context.component == 'assistant' and context.task_type == 'chat' else None
    connection_info = {'id': candidate.card_id, 'provider': result.billing_provider or result.engine,
                       'engine': result.engine, 'profile_id': result.profile_id, 'channel': result.channel}
    task_name = context.component + '.' + context.task_type

    try:
        parsed_segments = json.loads(getattr(result, 'usage_segments_json', '[]') or '[]')
    except (TypeError, ValueError):
        parsed_segments = []
    raw_segments = [seg for seg in parsed_segments if isinstance(seg, dict) and seg] if isinstance(parsed_segments, list) else []

    if result.engine == 'codex' and raw_segments:
        segment_pricings = []
        for index, segment in enumerate(raw_segments):
            seg_scope = str(segment.get('billing_scope') or 'request')
            seg_pricing = attempt_pricing(candidate, result, segment, scope=seg_scope)
            segment_pricings.append(seg_pricing)
            seg_usage = normalize_usage(segment, result.billing_provider)
            seg_timing = segment.get('generation_timing') or (timing if len(raw_segments) == 1 else None)
            manager.usage_service.record(
                task=task_name, subject=subject, model=model, success=success,
                usage=seg_usage, duration=duration if index == len(raw_segments) - 1 else None,
                pricing=seg_pricing, request_id=f"{result.attempt_id}:{index}", logical_id=context.run_id,
                connection=connection_info,
                raw={**raw_usage, 'segment_index': index, 'segment_count': len(raw_segments)},
                scope=seg_scope, generation_timing=seg_timing, reply_turn_id=reply_turn_id,
            )
        pricing = _aggregate_segment_pricing(segment_pricings)
        if usage:
            usage = normalize_usage(usage, result.billing_provider)
    else:
        pricing = attempt_pricing(candidate, result, usage)
        if usage and result.engine == 'codex':
            usage = normalize_usage(usage, result.billing_provider)
        manager.usage_service.record(task=task_name, subject=subject,
            model=model, success=success, usage=usage, duration=duration,
            pricing=pricing, request_id=result.attempt_id, logical_id=context.run_id,
            connection=connection_info, raw=raw_usage, scope='engine_attempt',
            generation_timing=timing, reply_turn_id=reply_turn_id)
    metadata = {'task_id': context.task_id, 'run_id': context.run_id, 'attempt_id': result.attempt_id,
        'engine': result.engine, 'profile_id': result.profile_id, 'mode': route.mode, 'route_revision': route.revision,
        'channel': result.channel, 'usage_source': result.usage_source, 'error_code': result.error_code,
        'history_mode': 'full', 'trace_id': result.attempt_id, 'chat_name': chat, 'pricing': pricing}
    history_usage = usage
    if result.engine == 'codex' or timing:
        history_usage = dict(usage)
        if usage.get('cache_data_available') is not False and 'cached_tokens' in usage and usage.get('prompt_tokens'):
            history_usage['cache_miss_tokens'] = usage['prompt_tokens'] - usage['cached_tokens']
            history_usage['cache_hit_rate'] = round(usage['cached_tokens'] / usage['prompt_tokens'], 6)
        if timing:
            history_usage['generation_timing'] = timing
    row = get_execution_service().store.get(context.run_id)
    envelope = json.loads(row['input_json']) if row.get('input_json') else {}
    messages = []
    if envelope.get('instructions'):
        messages.append({'role': 'system', 'content': envelope['instructions']})
    data = json.loads(envelope.get('input_json', 'null'))
    if isinstance(data, list) and all(isinstance(m, dict) and 'role' in m and 'content' in m for m in data):
        messages.extend(data)
    elif data is not None:
        messages.append({'role': 'user', 'content': data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)})
    tokens = usage.get('total_tokens') if native else int(usage.get('total_tokens') or 0)
    manager._record_call_history(context.component, context.task_type, result.target_model if native else candidate.card_id,
        messages, result.text, duration, model, tokens, success,
        error=result.error or result.error_code, token_usage=history_usage, metadata=metadata,
        response_attachments=json.loads(result.assets_json))
