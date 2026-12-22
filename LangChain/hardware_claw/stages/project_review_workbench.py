"""Version-bound engineering review with scoped, source-bound runtime assessments."""
import copy
import json
import threading
from ..contracts.project_review import CATEGORIES, REVIEW_MAX_ITEMS, REVIEW_MAX_REQUESTS, REVIEW_BATCH_MAX_BYTES
from ..coordinator.store import WorkflowError
from ..projects.service import atomic_json, digest
from .verification_cases import VerificationInputError
from .verification_context import project_identity
from .verification_resources import VerificationResources


class ProjectReviewWorkbench:
    def __init__(self, coordinator, request, folder, context, *, simulation_policy=None):
        self.coordinator, self.request, self.folder, self.context = coordinator, request, folder, context
        self.lock = threading.RLock()
        self.items, self.requests = {}, {}
        self.behaviors = {}
        self.revision, self.next_item, self.next_request = 0, 1, 1
        self.record, self.brief_delivered = None, False
        self.static_screening = False
        self.resources = VerificationResources(context, folder, {})
        self.resources.aliases["report:readiness"] = "report:checks"
        self.resources.report_providers.update({
            "report:checks": lambda: self.context["input_checks"],
            "report:design": lambda: self.context["design"],
            "report:overview": self.overview,
            "report:draft": self.draft,
        })
        from .review_history import changes_resource
        self.history = context.get("review_history", {"items": [], "previous_review_ref": None})
        self.resources.report_providers["report:review_history"] = lambda: {
            k: v for k, v in self.history.items() if k != "source_files"}
        self.resources.report_providers["report:changes"] = lambda: changes_resource(self.history, context["project_files"])
        self.host_items = self._host_checks()
        for item in self.history["items"]:
            self.resources.report_providers["history:item:" + item["item_id"]] = lambda item=item: item
        for ident, item in self.host_items.items():
            self.resources.report_providers["host:" + ident] = lambda item=item: item
        from .review_simulation import ReviewSimulation
        from .controller_review import ControllerReview
        self.controller = ControllerReview(self)
        self.simulation = ReviewSimulation(self, simulation_policy)
        self.persist()

    def guard(self, *, writing=False):
        self.coordinator.check_budget()
        self.guard_revision(writing=writing)

    def guard_revision(self, *, writing=False):
        if project_identity(self.coordinator.project) != self.context["project_identity"]:
            raise WorkflowError("STALE_REVIEW", "当前工程已变化，不能把旧证据用于新版本审查。")
        if writing and self.record is not None:
            raise WorkflowError("REVIEW_FINALIZED", "报告已提交，结束本阶段。")
        if writing and self.simulation.active is not None:
            raise WorkflowError("OBSERVATION_BUSY", "观测正在执行，不能同时修改审查或提交报告。")

    def _host_checks(self):
        c = self.context["input_checks"]
        values = [
            ("基础文件与结构检查", c["static_check"].get("verdict", "unverified"),
             "仅基础结构规则，不证明设计/固件功能", c["static_check"].get("issues", [])),
            ("当前修订构建证据", "pass" if c["build"]["status"] == "verified" else "unverified",
             "构建记录属于当前源码及驱动指纹；编译不等于功能通过", c["build"]["status"]),
            ("当前交付身份与完整性", "pass" if c["delivery"]["status"] == "verified" else "unverified",
             "交付文件及索引属于当前修订；缺失或不一致须补交付证据", c["delivery"]["status"]),
            ("仿真目标配置登记", "pass" if c["target"]["status"] == "registered" else "unverified",
             "仅登记目标匹配，不代表实物板或电气条件已验证", c["target"]["status"]),
        ]
        return {f"H{i}": {
            "item_id": f"H{i}", "producer": "host_program", "category": "engineering_delivery",
            "scope": "static", "priority": "required", "criterion": name,
            "verdict": verdict, "actual": json.dumps(actual, ensure_ascii=False),
            "reason": scope, "requirement_lines": [],
            "severity": "blocking" if verdict == "fail" else "none",
            "next_action": "modify_project" if verdict == "fail" else "collect_evidence" if verdict == "unverified" else "none",
            "recommendation": "依据基础检查修正工程" if verdict == "fail" else
                              "补充当前版本的构建/交付/目标证据，不把缺证据当作固件功能失败" if verdict == "unverified" else None,
            "evidence": [{"ref": "report:checks", "sha256": digest(json.dumps(c, ensure_ascii=False, sort_keys=True)),
                          "kind": "static"}],
        } for i, (name, verdict, scope, actual) in enumerate(values, 1)}

    def persist(self):
        self.revision += 1
        atomic_json(self.folder / "review-draft.json", {"revision": self.revision,
            "host_items": self.host_items, "items": self.items, "behaviors": self.behaviors, "evidence_requests": self.requests,
            "experiment_coverage": self.simulation.coverage(),
            "execution_performed": self.simulation.execution_performed})

    def overview(self):
        c = self.context
        from .review_history import history_overview
        if self.static_screening:
            return {"project_id": c["project_id"], "project_version": c["project_version"],
                    "mode": "static_screening", "host_checks": list(self.host_items.values()),
                    "files": ["file:" + name for name in c["project_files"]],
                    "reports": ["report:wiring", "report:design", "report:checks"],
                    "documents": [{"ref": ref, "purpose": d["purpose"]} for ref, d in c["documents"].items()],
                    "next_action": "批读接线、固件引脚配置与必要资料，交接确证问题、阻塞及依据。"}
        return {"project_id": c["project_id"], "project_version": c["project_version"],
            "mode": "engineering_review_not_test_plan", "execution_available": self.simulation.sessions_remaining > 0,
            "controller": self.controller.capabilities,
            "categories": list(CATEGORIES),
            "source_lines": [{"line": i, "ref": f"requirement:{i}", "text": text}
                             for i, text in enumerate(c["spec_lines"], 1) if text.strip()],
            "request": c["request"], "baseline_note": "原始需求未必覆盖后续变更；当前审核指令及实现自述不能悄悄替代验收基线。",
            "host_checks": [{k: v for k, v in item.items() if k != "evidence"} | {"ref": "host:" + ident}
                            for ident, item in self.host_items.items()],
            "files": [{"ref": "file:" + name, "characters": len(text),
                       "purpose": "实现/配置证据，不是正确性标准"} for name, text in c["project_files"].items()],
            "documents": [{"ref": ref, "purpose": d["purpose"], "role": d.get("role"),
                           "characters": len(d["text"])} for ref, d in c["documents"].items()],
            "reports": [{"ref": "report:wiring", "purpose": "程序派生的完整GPIO与连线表；不是运行证据"},
                        {"ref": "report:design", "purpose": "设计/依赖/器件属性，与源码对照时读取"},
                        {"ref": "report:checks", "purpose": "H检查的完整依据，排查具体异常时读取；readiness为同一资源别名"}],
            "review_workflow": {"first_read": ("沿用本节点已登记的B编号，不重复登记。" if self.behaviors else
                                              "先批读相关应用源码，对照原需求追踪输入、状态、计时与输出，再登记必要行为。"),
                "further_reads": "仅为具体待判断问题读对应器件/API段落；不审核整套驱动实现，不为next_read机械通读",
                "batch_policy": {"fixed_eight_item_limit": False, "payload_max_bytes": REVIEW_BATCH_MAX_BYTES,
                    "saved_review_items_max": REVIEW_MAX_ITEMS, "saved_evidence_requests_max": REVIEW_MAX_REQUESTS,
                    "instruction": "可一次提交当前全部必要项；仅在正文过大时精简或分批，不为凑固定数量拆轮"},
                "suggested_scope": "每个B都需要必要运行项；同一需求行可能包含多个行为。静态评价不能代替。",
                "reuse_host_checks": "直接引用host:H编号，不重复创建同内容工程交付项",
                "host_owned_files": ["diagram.json", "platformio.ini", "wokwi.toml"],
                "delivery_ownership": "固件复制和VS Code导出由宿主负责；无当前交付是缺证据，不默认要求Agent2手写受控文件"},
            "capabilities": c["capabilities"] | {"execution_available": self.simulation.sessions_remaining > 0},
            "simulation": self.simulation.capabilities(), "source_gaps": c["source_gaps"],
            "review_history": history_overview(self.history),
            "next_action": (("依据已有B编号选择实验，按需回读依据。" if self.behaviors else
                             "先read_review_resources核对实现和观测表，再按原需求用save_review_behaviors登记实验目标。") +
                            "静态错误可据源码/配置判失败，运行结论没有实际观测只能未验证。")}

    def inspect(self, section="overview"):
        if section == "draft":
            if self.static_screening:
                raise ValueError("静态筛查只读基础工程概况；使用overview。")
            return self.draft()
        if self.brief_delivered:
            return {"status": "already_provided", "instruction": "概况已提供；按需续读，不重查全部资料。",
                    "refresh_request": {"ref": "report:overview", "reread": True}}
        self.brief_delivered = True
        return self.overview()

    def draft(self):
        return {"revision": self.revision, "controller_tests": self.controller.tests.copy(),
                "behaviors": self.behaviors.copy(), "items": [
            {k: v[k] for k in ("item_id", "category", "criterion", "verdict", "next_action")}
            | {"ref": "item:" + v["item_id"]} for v in self.items.values()], "host_check_ids": list(self.host_items),
            "evidence_requests": list(self.requests.values()), "submitted": self.record is not None,
            "coverage": self._coverage(), "comparison": self.comparison(),
            "simulation": {"prepared_plan_ids": list(self.simulation.plans),
                           "experiment_coverage": self.simulation.coverage(),
                           "observation_ids": list(self.simulation.observations),
                           **self.simulation.capabilities()}}

    def read_many(self, requests):
        if self.static_screening:
            basic = {"report:wiring", "report:design", "report:checks", "report:overview",
                     *self.context["documents"], *("host:" + key for key in self.host_items)}
            for request in requests:
                ref = self.resources.canonical(request["ref"])
                if ref not in basic and not (ref.startswith("file:") and ref[5:] in self.context["project_files"]):
                    raise ValueError("静态筛查只读当前工程文件、器件资料及基础检查；不能读取功能草稿或历史评价。")
        elif not self.brief_delivered:
            raise ValueError("先inspect_project读取原始需求和资源索引。")
        return self.resources.read_many(requests)

    def save_behaviors(self, behaviors):
        self.guard(writing=True)
        if self.static_screening:
            raise ValueError("只有功能审查节点可登记行为。")
        if not self.brief_delivered:
            raise ValueError("先inspect_project读取原始需求。")
        staged = self.behaviors.copy()
        lines = {i for i, text in enumerate(self.context["spec_lines"], 1) if text.strip()}
        saved = []
        for row in behaviors:
            row = dict(row, requirement_lines=sorted(set(row["requirement_lines"])))
            if row["observable"] == "controller" and row.get("firmware_interval"):
                raise ValueError("控制实验使用注入时间，不填串口 firmware_interval。")
            if row.get("firmware_interval") is not None:
                events = self.context["capabilities"].get("observability", {}).get("events", {})
                if set(row["firmware_interval"]) - set(events) - {"?"}:
                    raise ValueError(f"firmware_interval 只接受观测表事件键 {list(events)}；未打印端点用 ?。")
            if not row["requirement_lines"] or set(row["requirement_lines"]) - lines:
                raise ValueError("行为须引用有效的原始需求行。")
            ident = next((k for k, v in staged.items() if v == row), f"B{len(staged)+1}")
            staged[ident] = row
            saved.append({"behavior_id": ident, **row})
        if len(staged) > REVIEW_MAX_ITEMS:
            raise ValueError("行为总数超限；保留独立的用户可观察要求。")
        if staged != self.behaviors:
            self.behaviors = staged
            self.persist()
        unavailable = {"physical": "当前仿真不能直接证明实物效果。"}
        if "vcd" not in self.context["io_map"]["outputs"]:
            unavailable["waveform"] = "本版没有 VCD 通道，截图、串口和单次电平都不能证明波形。"
        gaps = {item["behavior_id"]: unavailable[item["observable"]] for item in saved
                if item["observable"] in unavailable}
        if gaps:
            return {"saved": saved, "unavailable": gaps,
                    "next": "保留这些要求为未验证，不要将其绑定到无关读数。可另测有独立意义的可见变化或固件报告。"}
        return {"saved": saved}

    def _citations(self, citations):
        output = []
        for citation in citations:
            ref = self.resources.canonical(citation["ref"])
            if ref.startswith("requirement:") and self.brief_delivered:
                try:
                    line = int(ref.removeprefix("requirement:"))
                    if not 1 <= line <= len(self.context["spec_lines"]):
                        raise ValueError()
                    text = self.context["spec_lines"][line - 1]
                except (ValueError, IndexError):
                    raise ValueError("未知需求引用：" + ref)
                kind, ranges = "requirements", [[1, 1]]
            elif ref.startswith("host:") and ref[5:] in self.host_items and self.brief_delivered:
                text = json.dumps(self.host_items[ref[5:]], ensure_ascii=False, sort_keys=True)
                kind, ranges = "static", None
            else:
                text = self.resources.resolve(ref)
                state = self.resources.delivered.get(ref)
                if not state or not state["ranges"] or state["sha256"] != digest(text):
                    raise ValueError(f"{ref}尚未读取；用read_review_resources读取具体范围。")
                ranges = state["ranges"]
                kind = ("history" if ref.startswith("history:item:") or ref in {"report:review_history", "report:changes"}
                        else "runtime" if ref in self.simulation.evidence_refs
                        else "source" if ref.startswith("file:") else "document" if ref in self.context["documents"]
                        else "assessment" if ref.startswith("item:") or ref in {"report:draft", "report:overview"}
                        else "static")
            start, end = citation.get("start_line"), citation.get("end_line")
            if start is not None and (not ranges or self.resources.first_unread(start, ranges) <= end):
                raise ValueError(f"{ref}所引行范围未实际提供，不能把未读内容记作证据。")
            output.append({"ref": ref, "sha256": digest(text), "kind": kind,
                           "delivered_ranges": copy.deepcopy(ranges), "start_line": start, "end_line": end})
            if kind == "runtime":
                output[-1]["observation"] = copy.deepcopy(self.simulation.evidence_refs[ref])
                delivery = self.simulation.image_deliveries.get(ref)
                if delivery:
                    output[-1]["observation"].update(scope="screenshot_pixels", image_delivery=copy.deepcopy(delivery))
        return output

    def save_items(self, items):
        issues, prepared, next_id = [], [], self.next_item
        known_lines = {i for i, t in enumerate(self.context["spec_lines"], 1) if t.strip()}
        ids = set()
        for index, value in enumerate(items):
            item = copy.deepcopy(value)
            ident = item.get("item_id") or f"A{next_id}"
            if item.get("item_id") is None:
                next_id += 1
            try:
                if item.get("item_id") and ident not in self.items:
                    raise ValueError("替换只能使用已返回的A编号，程序H检查不可修改。")
                if ident in ids:
                    raise ValueError("同一批次不能重复替换同一编号。")
                ids.add(ident)
                bids = set(item.get("behavior_ids", []))
                if bids - self.behaviors.keys():
                    raise ValueError("behavior_ids只接受已登记的B编号。")
                if bids:
                    item["requirement_lines"] = sorted(set(item["requirement_lines"]).union(
                        *(self.behaviors[b]["requirement_lines"] for b in bids)))
                oid = item.get("experiment_observation_id")
                cid = item.get("controller_test_id")
                if item["scope"] == "runtime" and item["verdict"] in {"pass", "fail"} and not cid and any(
                        self.behaviors[b]["observable"] == "controller" for b in bids):
                    choices = [k for k, test in self.controller.tests.items()
                               if all(test["matches"].get(b) == item["verdict"] for b in bids)]
                    raise ValueError("PC 比较不填 experiment_observation_id。核实后填 controller_test_id，"
                                     f"本批行为同方向候选：{choices}；无匹配则拆项或 unverified。")
                if cid and (oid or item["scope"] != "runtime" or item["verdict"] not in {"pass", "fail"}):
                    raise ValueError("controller_test_id 只用于独立控制逻辑 runtime/pass 或 fail，不与仿真混用。")
                if oid:
                    if item["scope"] != "runtime" or item["verdict"] not in {"pass", "fail"}:
                        raise ValueError("只有实际运行pass/fail使用experiment_observation_id。其余删除此字段；"
                                         "unverified 保留行为编号，填 next_action=collect_evidence 和具体补测 recommendation。")
                    existing = {e["ref"] for e in item["evidence"]}
                    item["evidence"].extend({"ref": ref} for ref in self.simulation.experiment_refs(oid, bids)
                                            if ref not in existing)
                if set(item["requirement_lines"]) - known_lines:
                    raise ValueError("requirement_lines包含不存在或空白的原文行。")
                prior = {i["item_id"] for i in self.history["items"] if i["producer"] != "host_program"}
                if set(item.get("previous_item_ids", [])) - prior:
                    raise ValueError("previous_item_ids只接受上轮概况中的模型A编号；H项由程序对比。")
                if item["category"] == "runtime_quality" and item["scope"] != "runtime":
                    raise ValueError("runtime_quality只记录实际运行要求；源码推断放firmware_logic/static。")
                if item["verdict"] in {"pass", "fail", "not_applicable"} and not item["evidence"] and not cid:
                    raise ValueError("明确结论必须附已提供的依据/证据引用；不适用也要说明范围依据。")
                if item["verdict"] == "fail":
                    if item["severity"] == "none" or item["next_action"] == "none" or not item["recommendation"]:
                        raise ValueError("失败项须给出严重程度、下一步类型及具体建议。")
                    if item["severity"] in {"blocking", "major"} and item["priority"] != "required":
                        raise ValueError("阻断/主要错误必须为required，不能用advisory绕过整体结论。")
                elif item["severity"] not in {"none", "suggestion"}:
                    raise ValueError("没有失败证据时不得标记阻断/主要错误。")
                if item["verdict"] == "unverified" and (item["next_action"] == "none" or not item["recommendation"]):
                    raise ValueError("未验证项须说明如何补证据/澄清或排查环境；不能只留一句未知。")
                if item["verdict"] == "unverified" and item["next_action"] == "modify_project":
                    raise ValueError("证据不足不能直接要求修改工程；先补证据或澄清。")
                item["evidence"] = self._citations(item["evidence"])
                if cid:
                    if any(e["kind"] == "runtime" for e in item["evidence"]):
                        raise ValueError("控制实验不与仿真证据混用。")
                    self.controller.bind(item, bids)
                    if item["verdict"] == "fail" and item["next_action"] == "modify_project":
                        from .project_review_records import localized_runtime_cause
                        if not localized_runtime_cause(item):
                            raise ValueError("派发修复须给出 root_cause、alternative_check 和当前源码行范围。")
                elif item["scope"] == "runtime" and item["verdict"] in {"pass", "fail"}:
                    if not any(e["kind"] == "runtime" for e in item["evidence"]):
                        raise ValueError("运行通过/失败须引用本轮实际采集且已读取的observation资源，不能只用源码或启动确认。")
                    metadata_only = {"simulator_status_only", "screenshot_artifact_not_visual_input",
                                     "mcp_inventory_only", "project_resource_not_runtime_behavior"}
                    if not any(e["kind"] == "runtime" and e["observation"]["scope"] not in metadata_only
                               for e in item["evidence"]):
                        raise ValueError("状态、资源或PNG元数据不能证明固件行为/画面正确；需要实际行为观测或独立视觉分析。")
                    if not item["requirement_lines"] and not any(
                            e["kind"] in {"document", "requirements"} for e in item["evidence"]):
                        raise ValueError("运行结论须关联需求行或规格文档，不能只按实现声明自证正确。")
                    self.simulation.validate_behavior_result(item, metadata_only)
                    if item["verdict"] == "fail" and item["next_action"] == "modify_project":
                        from .project_review_records import localized_runtime_cause
                        if not localized_runtime_cause(item):
                            raise ValueError("运行现象可以判fail。派发修复须填写root_cause并引用已读的当前工程"
                                             "源码或配置行范围，alternative_check说明已核对的替代解释/API语义；未定位时保留fail并改用collect_evidence。")
                elif item["verdict"] in {"pass", "fail"} and not any(
                        e["kind"] in {"static", "source", "document"} for e in item["evidence"]):
                    raise ValueError("静态通过/失败需要具体源码、资料或宿主检查；需求或模型自评不能独自证明实现正确。")
                item.update(item_id=ident, producer="model_review", basis_semantics="model_assessment_not_independent_proof")
                prepared.append(item)
            except (ValueError, WorkflowError) as exc:
                issues.append({"path": f"items[{index}]", "message": str(exc)})
        if len(set(self.items) | {i["item_id"] for i in prepared}) > REVIEW_MAX_ITEMS:
            issues.append({"path": "items", "message": f"整个审查最多保存{REVIEW_MAX_ITEMS}项；合并重叠项或替换已有A编号，分批不能绕过总量保护。"})
        if issues:
            raise VerificationInputError("REVIEW_ITEMS_INVALID", issues)
        self.items.update({i["item_id"]: i for i in prepared})
        for item in prepared:
            ident = item["item_id"]
            self.resources.report_providers["item:" + ident] = lambda ident=ident: self.items[ident]
        self.next_item = next_id
        self.persist()
        followup = self._followup()
        return {"saved": [{k: i[k] for k in ("item_id", "criterion", "verdict")} for i in prepared],
                "revision": self.revision, "coverage": self._coverage(),
                **({"followup": followup} if followup else {}),
                "instruction": "coverage 只检查报告完整性。先处理可补测的 followup，用原 item_id 更新；否则检查并提交。"}

    def _followup(self):
        """Advisory only: an assessed requirement can still be missing runnable evidence."""
        sim = self.simulation
        remaining = sim.sessions_remaining
        if not remaining or not sim.execution_performed:
            return None
        unresolved = {bid: item["item_id"] for item in self.items.values()
                      if item["scope"] == "runtime" and item["priority"] == "required"
                      and item["verdict"] == "unverified" for bid in item.get("behavior_ids", [])}
        pending = {bid: aid for bid, aid in unresolved.items()
                   if self.behaviors[bid]["observable"] not in {"physical", "controller"}
                   and "?" not in (self.behaviors[bid].get("firmware_interval") or [])}
        if pending:
            return {"sessions_remaining": remaining, "unverified": pending,
                    "instruction": "逐项核对原需求。仍能取得新证据的，先用新会话补测未施加的输入或未采集的输出，"
                                   "只安排最短必要路径；已有读数先复用。不可测、仅额外要求或无新办法则不重跑。"}

    def remove_item(self, item_id):
        if item_id not in self.items:
            raise WorkflowError("UNKNOWN_REVIEW_ITEM", "只允许删除已返回的模型A审查项，不能删除程序检查。")
        del self.items[item_id]
        self.resources.report_providers.pop("item:" + item_id, None)
        self.persist()
        return {"removed": item_id}

    def request_evidence(self, items):
        saved, issues, next_id, ids = [], [], self.next_request, set()
        for n, item in enumerate(items):
            ident = item.get("request_id") or f"Q{next_id}"
            if item.get("request_id") is None:
                next_id += 1
            if (ident in ids or set(item["item_ids"]) - (set(self.items) | set(self.host_items))
                    or (item.get("request_id") and ident not in self.requests)):
                issues.append({"path": f"items[{n}]", "message": "使用已返回的审查项编号；替换使用已返回Q编号，同批不可重复。"})
            ids.add(ident)
            saved.append(item | {"request_id": ident, "execution_status": "not_executed", "execution_available": False})
        if len(set(self.requests) | ids) > REVIEW_MAX_REQUESTS:
            issues.append({"path": "items", "message": f"整个审查最多保存{REVIEW_MAX_REQUESTS}项补证据请求；合并重复目标，分批不能绕过总量保护。"})
        if issues:
            raise VerificationInputError("EVIDENCE_REQUEST_INVALID", issues)
        self.requests.update({r["request_id"]: r for r in saved})
        self.next_request = next_id
        self.persist()
        return {"saved": saved, "note": "只记录补证据目标，不启动编译、仿真或新增子Agent。"}

    def _coverage(self):
        lines = {i for i, t in enumerate(self.context["spec_lines"], 1) if t.strip()}
        covered = {i for item in self.items.values() for i in item["requirement_lines"]}
        categories = {i["category"] for i in [*self.items.values(), *self.host_items.values()]}
        assessed = {b for i in self.items.values() if i["scope"] == "runtime" and i["priority"] == "required"
                    and i["verdict"] != "not_applicable" for b in i.get("behavior_ids", [])}
        missing = sorted(self.behaviors.keys() - assessed)
        gaps = {b: {"linked_items": [{k: i[k] for k in ("item_id", "scope", "priority", "verdict")}
                                     for i in self.items.values() if b in i.get("behavior_ids", [])],
                    "next_action": "需要 required + runtime 的非 not_applicable 评价；已有同义运行项请用原 item_id 更新，否则新增。证据不足写 unverified，保留独立的静态评价。"}
                for b in missing}
        return {"missing_categories": sorted(set(CATEGORIES) - categories),
                "unassessed_behaviors": missing, "behavior_gaps": gaps,
                "unreviewed_requirement_lines": sorted(lines - covered)}

    def comparison(self):
        from .review_history import comparison_result
        return comparison_result(self.history, self.items, self.host_items)

    def check(self):
        coverage, errors = self._coverage(), []
        if not self.behaviors or coverage["unassessed_behaviors"]:
            errors.append("先登记独立行为，并逐项关联必要运行评价；无证据用unverified，不以静态通过代替。")
        if not self.items:
            errors.append("尚无模型审查项，程序基础检查不能替代工程审核。")
        if coverage["missing_categories"] or coverage["unreviewed_requirement_lines"]:
            errors.append("审查维度/需求范围存在遗漏，按coverage补充明确评价或未验证说明。")
        comparison = self.comparison()
        if comparison["missing_previous_items"]:
            errors.append("上轮审查项未复核：" + ", ".join(comparison["missing_previous_items"])
                          + "；用previous_item_ids关联当前评价，不能静默遗忘或继承旧通过。")
        runtime = [i for i in self.items.values() if i["scope"] == "runtime" and i["priority"] == "required"]
        if not runtime or all(i["verdict"] == "not_applicable" for i in runtime):
            errors.append("嵌入式功能工程至少保留一个必要运行验收项，不能用全部静态通过绕过运行证据。")
        for request in self.requests.values():
            if set(request["item_ids"]) - (set(self.items) | set(self.host_items)):
                errors.append(f"{request['request_id']}引用了已删除的审查项，须修正该请求。")
        from .controller_review import read_test
        for binding in self.controller.tests.values():
            try:
                read_test(self.folder, binding)
            except WorkflowError as exc:
                errors.append(str(exc))
        for item in self.items.values():
            for citation in item["evidence"]:
                if citation["kind"] == "runtime":
                    try:
                        if digest(self.resources.resolve(citation["ref"])) != citation["sha256"]:
                            raise ValueError("changed")
                    except (ValueError, WorkflowError):
                        errors.append(f"{item['item_id']}的运行证据已变化或不可读取，不能提交旧结论。")
        all_items = [*self.host_items.values(), *self.items.values()]
        required = [i for i in all_items if i["priority"] == "required"]
        counts = {v: sum(i["verdict"] == v for i in all_items) for v in ("pass", "fail", "unverified", "not_applicable")}
        overall = "fail" if any(i["verdict"] == "fail" for i in required) else (
            "unverified" if any(coverage.values()) or any(i["verdict"] == "unverified" for i in required) else "pass")
        functional = ("fail" if any(i["verdict"] == "fail" for i in runtime) else
                      "unverified" if not runtime or coverage["unassessed_behaviors"] or any(i["verdict"] == "unverified" for i in runtime)
                      or not any(i["verdict"] == "pass" for i in runtime) else "pass")
        followup = self._followup()
        # Portable checks cannot by themselves establish embedded end-to-end behavior.
        if self.controller.tests and not any(
                i["verdict"] == "pass" and any(e["kind"] == "runtime" for e in i["evidence"]) for i in runtime):
            if functional == "pass":
                functional = "unverified"
            if overall == "pass":
                overall = "unverified"
        return {"valid": not errors, "errors": errors, "coverage": coverage, "counts": counts,
                **({"followup": followup} if followup else {}),
                "comparison": comparison,
                "overall": overall, "functional_verdict": functional,
                "verdict_basis": "model_assessment_of_cited_evidence_not_independent_physical_proof",
                "execution_performed": self.simulation.execution_performed,
                "score": None, "score_note": "按项统计，不由模型自由给分；静态通过不抵消运行未验证。"}

    def submit(self, summary):
        checked = self.check()
        if not checked["valid"]:
            raise VerificationInputError("REVIEW_INCOMPLETE", [{"message": e, **checked["coverage"]} for e in checked["errors"]])
        record = {"run_id": self.folder.name, "kind": "project_review", "schema_version": 2,
            "behaviors": copy.deepcopy(self.behaviors),
            "stage_run_id": self.request["run_id"], "project_id": self.context["project_id"],
            "project_version": self.context["project_version"], "project_identity": self.context["project_identity"],
            "execution_performed": self.simulation.execution_performed,
            "simulation_execution_attempted": bool(self.simulation.observations),
            "controller_tests": copy.deepcopy(self.controller.tests),
            "simulation_observations": [self.simulation._summary(o) for o in self.simulation.observations.values()],
            "image_deliveries": copy.deepcopy(self.simulation.image_deliveries),
            "summary": summary, "result": checked,
            "comparison": checked["comparison"],
            "change_summary": self.history.get("changed_files", []),
            "requirements": self.context["spec_lines"], "baseline_request": self.context["request"],
            "items": [*self.host_items.values(), *self.items.values()],
            "evidence_requests": list(self.requests.values()),
            "input_checks_sha256": digest(json.dumps(self.context["input_checks"], ensure_ascii=False, sort_keys=True)),
            "knowledge_sources": {ref: d["sha256"] for ref, d in self.context["documents"].items()}}
        record["repair_requests"] = [copy.deepcopy(i) for i in record["items"]
                                      if i["verdict"] == "fail" and i["next_action"] == "modify_project"]
        record["report_sha256"] = digest(json.dumps(record, ensure_ascii=False, sort_keys=True))
        from .project_review_records import render_review
        atomic_json(self.folder / "review.json", record)
        atomic_json(self.folder / "repair-requests.json", record["repair_requests"])
        atomic_json(self.folder / "evidence-requests.json", record["evidence_requests"])
        (self.folder / "review.md").write_text(render_review(record), encoding="utf8")
        with self.coordinator.store.connect() as con:
            self.coordinator.store.save_record(con, self.coordinator.task_id, record)
        self.record = record
        return {"review_report_ref": record["run_id"], "overall": checked["overall"],
                "functional_verdict": checked["functional_verdict"], "counts": checked["counts"],
                "repair_requests": len(record["repair_requests"]),
                "execution_performed": self.simulation.execution_performed,
                "instruction": "工程审查已完成；整体结论见overall，不能把阶段完成说成工程通过。"}
