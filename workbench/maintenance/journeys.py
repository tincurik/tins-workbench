"""Declarative acceptance plans. Models supply actions, never executable test code."""

SCHEMA = {'type': 'object', 'properties': {
    'journeys': {'type': 'array', 'minItems': 1, 'maxItems': 6, 'items': {
        'type': 'object', 'properties': {
            'name': {'type': 'string'}, 'width': {'type': 'integer', 'enum': [390, 768, 1440]},
            'steps': {'type': 'array', 'minItems': 1, 'maxItems': 25, 'items': {
                'type': 'object', 'properties': {
                    'action': {'type': 'string', 'enum': ['click', 'fill', 'visible', 'hidden',
                                'text', 'count', 'reload', 'goto']},
                    'selector': {'type': 'string'}, 'value': {'type': 'string'}},
                'required': ['action', 'selector', 'value'], 'additionalProperties': False}}},
        'required': ['name', 'width', 'steps'], 'additionalProperties': False}}},
    'required': ['journeys'], 'additionalProperties': False}


def validate_plan(plan):
    tests = plan.get('journeys') if isinstance(plan, dict) else None
    if not isinstance(tests, list) or not 1 <= len(tests) <= 6:
        raise ValueError('planner must supply 1-6 journeys')
    for test in tests:
        steps = test.get('steps') if isinstance(test, dict) else None
        if not isinstance(steps, list) or test.get('width') not in (390, 768, 1440) or not 1 <= len(steps) <= 25:
            raise ValueError('invalid journey dimensions or steps')
        if not any(isinstance(s, dict) and s.get('action') in ('visible', 'hidden', 'text', 'count') for s in steps):
            raise ValueError('each journey needs a behavioral assertion')
        for step in steps:
            if not isinstance(step, dict) or step.get('action') not in ('click', 'fill', 'visible', 'hidden', 'text', 'count', 'reload', 'goto'):
                raise ValueError('unknown browser action')
            if not isinstance(step.get('selector'), str) or not isinstance(step.get('value'), str):
                raise ValueError('step selector and value must be strings')
            if step['action'] == 'goto' and (not step['value'].startswith(('/', '#')) or step['value'].startswith('//') or '\\' in step['value']):
                raise ValueError('journeys can navigate only inside the scratch app')
    return plan


async def execute(page, base_url, steps):
    for step in steps:
        action, selector, value = step['action'], step['selector'], step['value']
        if action == 'goto':
            await page.goto(base_url + value, wait_until='domcontentloaded')
        elif action == 'reload':
            await page.reload(wait_until='domcontentloaded')
        else:
            target = page.locator(selector)
            if action == 'click':
                await target.click(timeout=5000)
            elif action == 'fill':
                await target.fill(value, timeout=5000)
            elif action in ('visible', 'hidden'):
                await target.wait_for(state=action, timeout=5000)
            elif action == 'text':
                from playwright.async_api import expect
                await expect(target).to_contain_text(value, timeout=5000)
            elif action == 'count':
                from playwright.async_api import expect
                await expect(target).to_have_count(int(value), timeout=5000)
