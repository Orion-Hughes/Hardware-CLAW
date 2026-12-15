"""Small FTA-style handoffs: requirements -> scenarios -> timed input/observation events."""
from typing import Any, Literal
import math
import re
from pydantic import Field, model_validator
from ..coordinator.contracts import StrictModel

TIMELINE_EVENT_LIMIT = 32

class Requirement(StrictModel):
    id: str = Field(pattern=r'^R[1-9][0-9]*$')
    description: str = Field(min_length=1, max_length=1000)
    source_line: int = Field(ge=1)
    threshold: float | None = None
    time_value_ms: int | None = Field(default=None, ge=0)
    ambiguous: bool = False


class Requirements(StrictModel):
    requirements: list[Requirement] = Field(min_length=1, max_length=24)


class Scenario(StrictModel):
    test_id: str = Field(pattern=r'^T[1-9][0-9]*$')
    requirement_ids: list[str] = Field(min_length=1, max_length=24)
    fault_type: Literal['nominal', 'boundary', 'state_transition', 'combined', 'communication']
    channel: str
    reason: str = Field(min_length=1, max_length=1000)
    expected_observable: str = Field(min_length=1, max_length=1500)


class Gap(StrictModel):
    requirement_ids: list[str] = Field(min_length=1, max_length=24)
    reason: str = Field(min_length=1, max_length=1000)


class TestPlan(StrictModel):
    test_plan: list[Scenario] = Field(default_factory=list, max_length=8)
    gaps: list[Gap] = Field(default_factory=list, max_length=24)


class ObservationRule(StrictModel):
    """Small declarative checks, not executable code or project-specific log parsers."""
    kind: Literal["numeric", "text", "digital", "review"]
    operator: Literal["eq", "ne", "lt", "le", "gt", "ge", "between",
                      "contains", "increases", "decreases", "unchanged", "capture"] | None = None
    value: float | str | None = None
    upper: float | None = None
    tolerance: float = Field(default=0, ge=0)
    pattern: str | None = Field(default=None, max_length=256,
        description="numeric串口提取规则，恰好一个命名捕获组value；只声明，不在规划时执行正则。")
    reference_event: int | None = Field(default=None, ge=0,
        description="相对比较使用同一时间线中更早的numeric采证事件索引，从0开始。")
    unit: str | None = Field(default=None, max_length=40)
    basis_type: Literal["requirement", "documentation", "assumption"] = "requirement"
    basis_ref: str | None = Field(default=None, max_length=240)
    reason: str = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def coherent(self):
        for value in (self.value, self.upper, self.tolerance):
            if isinstance(value, (int, float)) and not math.isfinite(value):
                raise ValueError("规则数值必须有限")
        relative = self.operator in {"increases", "decreases", "unchanged"}
        if self.kind == "review":
            if (self.operator is not None or self.value is not None or self.upper is not None
                    or self.pattern is not None or self.reference_event is not None or self.tolerance != 0
                    or self.unit is not None):
                raise ValueError("review只提供依据和原因，不接受假装可执行的比较参数")
            return self
        if not self.basis_ref:
            raise ValueError("机器规则需要basis_ref，指向需求ID或已提供资料")
        if self.kind == "numeric":
            if self.operator not in {"eq", "ne", "lt", "le", "gt", "ge", "between",
                                     "increases", "decreases", "unchanged", "capture"}:
                raise ValueError("numeric比较符无效")
            if not self.pattern:
                raise ValueError("numeric需要串口pattern提取value")
            try:
                compiled = re.compile(self.pattern)
            except re.error as exc:
                raise ValueError("pattern语法无效") from exc
            if compiled.groups != 1 or set(compiled.groupindex) != {"value"}:
                raise ValueError("pattern需要且只能有一个命名捕获组value")
            if self.operator == "capture":
                if self.value is not None or self.upper is not None or self.reference_event is not None or self.tolerance != 0:
                    raise ValueError("capture只提取基线，不接受比较值、引用或容差，不产生通过/失败")
            elif relative:
                if self.reference_event is None or self.value is not None or self.upper is not None:
                    raise ValueError("相对比较需要reference_event，不接受固定value/upper")
            elif (type(self.value) not in (int, float) or self.reference_event is not None
                  or (self.operator == "between") != (self.upper is not None)):
                raise ValueError("绝对比较需要数值value；between还需upper；不接受reference_event")
            if self.upper is not None and self.value > self.upper:
                raise ValueError("between的value不能大于upper")
        elif self.kind == "text":
            if (self.operator not in {"eq", "contains"} or not isinstance(self.value, str) or not self.value
                    or self.pattern is not None or self.reference_event is not None
                    or self.upper is not None or self.tolerance != 0 or self.unit is not None):
                raise ValueError("text只接受eq/contains和非空文本value")
        elif (self.operator not in {"eq", "ne"} or type(self.value) not in (int, float)
              or self.value not in (0, 1) or self.pattern is not None or self.reference_event is not None
              or self.upper is not None or self.tolerance != 0 or self.unit is not None):
            raise ValueError("digital只接受eq/ne和0/1，不能表达电压或PWM测量")
        return self


class Event(StrictModel):
    at_ms: int = Field(ge=0, le=60000)
    action: Literal['set', 'read', 'write']
    channel: str
    value: Any = None
    expected: str | None = Field(default=None, max_length=1000)
    rule: ObservationRule | None = None


class Timeline(StrictModel):
    test_id: str
    requirement_ids: list[str] = Field(min_length=1, max_length=24)
    duration_ms: int = Field(ge=1, le=60000)
    # Advertise the same contract to the model, but defer count enforcement to
    # compile_timeline so it can report event AND expanded-action limits together.
    events: list[Event] = Field(min_length=1, json_schema_extra={'maxItems':TIMELINE_EVENT_LIMIT})


def check_requirements(value, spec_lines):
    ids = [r.id for r in value.requirements]
    if len(ids) != len(set(ids)):
        raise ValueError('requirement id重复')
    if any(r.source_line > len(spec_lines) for r in value.requirements):
        raise ValueError('source_line超出提供的需求原文行号')


def check_plan(value, requirements, io_map):
    required = {r.id for r in requirements.requirements}
    ids = [s.test_id for s in value.test_plan]
    if len(ids) != len(set(ids)):
        raise ValueError('test_id重复')
    covered = {r for item in [*value.test_plan, *value.gaps] for r in item.requirement_ids}
    if covered != required:
        raise ValueError(f'需求覆盖缺失={sorted(required-covered)}；未知引用={sorted(covered-required)}')
    channels = set(io_map['inputs']) | set(io_map['outputs'])
    for scenario in value.test_plan:
        if scenario.channel not in channels:
            raise ValueError(f'{scenario.test_id}:未知channel={scenario.channel}；可用={sorted(channels)}')


def compile_timeline(value, scenario, io_map, *, source_refs=()):
    """Translate explicit events only. No simulator import, dispatch or behavioral verdict."""
    from .simulation_mcp import MCPAction, InspectSimulationInput, MCP_ACTION_LIMIT
    errors = []
    if value.test_id != scenario.test_id or set(value.requirement_ids) != set(scenario.requirement_ids):
        errors.append('test_id/requirement_ids必须与当前场景一致')
    count = len(value.events)
    if count > TIMELINE_EVENT_LIMIT:
        errors.append(f'events数量为{count}，上限{TIMELINE_EVENT_LIMIT}，至少减少{count-TIMELINE_EVENT_LIMIT}个事件。')
    times = [0, *[event.at_ms for event in value.events], value.duration_ms]
    if all(a <= b for a,b in zip(times,times[1:])):
        waits = sum((b-a+9999)//10000 for a,b in zip(times,times[1:]))
        total = count + waits
        if total > MCP_ACTION_LIMIT:
            errors.append(f'按当前时间表转换后共{total}操作（{count}个事件+{waits}个等待），上限{MCP_ACTION_LIMIT}，'
                f'需至少减少{total-MCP_ACTION_LIMIT}个最终操作。'
                '每个事件占1操作，正时间差每10000ms向上取整增加wait，末尾duration_ms也可能增加wait。'
                '请修改events列表或确实不需要间隔的观察时刻，保留必要刺激、响应等待与采证；'
                '只缩短expected文字不会减少数量。减少事件后等待数也需重新计算。')
    actions, observations, previous = [], [], 0
    for index, event in enumerate(value.events):
        prefix = f'events[{index}]'
        if event.at_ms < previous or event.at_ms > value.duration_ms:
            errors.append(f'{prefix}:at_ms必须有序且不超过duration_ms')
            continue
        delay = event.at_ms - previous
        while delay:
            wait = min(delay, 10000)
            actions.append(MCPAction(operation='wait', arguments={'milliseconds':wait}))
            delay -= wait
        previous = event.at_ms
        table = io_map['outputs'] if event.action == 'read' else io_map['inputs']
        binding = table.get(event.channel)
        if not binding or event.action != binding['action']:
            errors.append(f'{prefix}: {event.action}/{event.channel}不可用；检查io_map')
            continue
        args = dict(binding['arguments'])
        if event.action == 'set':
            import math
            if type(event.value) not in (float,int) or not math.isfinite(event.value):
                errors.append(f'{prefix}:value需要有限数值'); continue
            bounds = binding.get('range')
            if bounds and not bounds[0] <= event.value <= bounds[1]:
                errors.append(f'{prefix}:value超出{bounds}'); continue
            if binding.get('type') == 'int' and not float(event.value).is_integer():
                errors.append(f'{prefix}:value需要整数'); continue
            args['value'] = event.value
        elif event.action == 'write':
            if not isinstance(event.value, str):
                errors.append(f'{prefix}:value需要串口文本'); continue
            args['text'] = event.value
        elif event.value is not None:
            errors.append(f'{prefix}:read不接受value'); continue
        if event.action == 'read':
            if not event.expected or not event.expected.strip():
                errors.append(f'{prefix}:采证read需要expected，说明如何评估和证据限制'); continue
            rule = event.rule or ObservationRule(kind="review", reason=event.expected)
            if rule.basis_type == "requirement" and rule.basis_ref and rule.basis_ref not in scenario.requirement_ids:
                errors.append(f'{prefix}:basis_ref不属于当前场景的需求')
            if rule.basis_type == "documentation" and rule.basis_ref not in source_refs:
                errors.append(f'{prefix}:basis_ref不是提供的资料引用')
            if rule.kind in {"numeric", "text"} and binding['operation'] != 'wokwi_read_serial':
                errors.append(f'{prefix}:numeric/text只适用于当前串口观测，不能测电压、波形或状态')
            if rule.kind == "digital" and binding['operation'] != 'wokwi_read_pin':
                errors.append(f'{prefix}:digital需要已登记的数字引脚通道')
            if rule.reference_event is not None:
                earlier = rule.reference_event
                prior = value.events[earlier] if earlier < index else None
                if (prior is None or prior.action != "read" or prior.channel != event.channel
                        or prior.rule is None or prior.rule.kind != "numeric"
                        or prior.rule.pattern != rule.pattern or prior.rule.unit != rule.unit):
                    errors.append(f'{prefix}:reference_event须为更早的同通道、同提取方式和单位的numeric读取')
            observations.append({'event_index':index, 'action_index':len(actions),
                                 'channel':event.channel, 'expected':event.expected,
                                 'rule':rule.model_dump(),
                                 'checkability':'manual_review' if rule.kind == 'review' else 'declarative',
                                 'acceptance_eligible':rule.kind != 'review' and rule.operator != 'capture'
                                                       and rule.basis_type != 'assumption',
                                 'basis_semantics':'not_reviewed',
                                 'evidence_scope':('firmware_serial_report_only'
                                     if binding['operation'] == 'wokwi_read_serial' else
                                     'digital_logic_only' if binding['operation'] == 'wokwi_read_pin'
                                     else 'manual_review_only'),
                                 'evaluation':'not_executed; rule basis still requires overall review'})
        elif event.expected is not None or event.rule is not None:
            errors.append(f'{prefix}:expected/rule只用于read采证事件'); continue
        try:
            actions.append(MCPAction(operation=binding['operation'], arguments=args))
        except ValueError as exc:
            errors.append(f'{prefix}:工具参数无效：{exc}')
    if not observations:
        errors.append('至少需要一个read采证事件；设置输入的回执不是功能证据')
    if errors:
        raise ValueError('\n'.join(errors))
    remaining = value.duration_ms - previous
    while remaining:
        wait = min(remaining,10000)
        actions.append(MCPAction(operation='wait', arguments={'milliseconds':wait}))
        remaining -= wait
    validated = InspectSimulationInput(expected_version=0, actions=actions)
    return {'test_id':scenario.test_id, 'expected_observable':scenario.expected_observable,
            'requirement_ids':scenario.requirement_ids, 'actions':[a.model_dump() for a in validated.actions],
            'observations':observations, 'time_basis':'host_wall_schedule_not_simulation_time',
            'session':'independent; host starts/closes if executed later', 'execution_performed':False,
            'rule_schema_version':1, 'functional_verdict':'unverified'}
